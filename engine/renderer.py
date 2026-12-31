"""FFmpeg 12-version delivery renderer, per-shot vertical reframer, WYSIWYG frame previewer, and Auto-QA."""

import csv
import json
import math
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from .config import find_binary
from .layout_engine import TextMeasurer, compute_same_band_box_pct, compute_subtitle_layout, get_text_renderer_bin
from .xmp_tagger import SYNTHETIC_TAG, write_synthetic_performer_tag


def get_ffmpeg() -> str:
    return find_binary("ffmpeg")


def get_ffprobe() -> str:
    return find_binary("ffprobe")


def probe_media(path_str: str) -> Dict[str, Any]:
    cmd = [
        get_ffprobe(),
        "-v", "quiet",
        "-print_format", "json",
        "-show_format",
        "-show_streams",
        path_str,
    ]
    out = subprocess.check_output(cmd)
    info = json.loads(out)
    fmt = info.get("format", {})
    v_streams = [s for s in info.get("streams", []) if s.get("codec_type") == "video"]
    a_streams = [s for s in info.get("streams", []) if s.get("codec_type") == "audio"]
    v = v_streams[0] if v_streams else {}
    a = a_streams[0] if a_streams else {}

    fps_str = v.get("r_frame_rate", "25/1")
    try:
        if "/" in fps_str:
            n, d = fps_str.split("/")
            fps = round(float(n) / float(d), 3) if float(d) else 25.0
        else:
            fps = round(float(fps_str), 3)
    except Exception:
        fps = 25.0

    size_bytes = int(fmt.get("size", 0))
    return {
        "path": path_str,
        "filename": os.path.basename(path_str),
        "width": int(v.get("width", 0)),
        "height": int(v.get("height", 0)),
        "fps": fps,
        "duration": round(float(fmt.get("duration", 0.0)), 3),
        "size_bytes": size_bytes,
        "size_mb": round(size_bytes / (1024 * 1024), 2),
        "codec": v.get("codec_name", ""),
        "pix_fmt": v.get("pix_fmt", ""),
        "color_space": v.get("color_space", ""),
        "has_audio": bool(a),
        "audio_codec": a.get("codec_name", ""),
        "sample_rate": int(a.get("sample_rate", 48000)) if a else 48000,
    }


def extract_shot_thumbnails(
    video_path: str,
    shots: List[Dict[str, Any]],
    out_dir: str,
) -> Dict[str, str]:
    """Extract lightweight JPEG thumbnails at the midpoint of each FCPXML shot in parallel."""
    os.makedirs(out_dir, exist_ok=True)
    ffmpeg = get_ffmpeg()
    result: Dict[str, str] = {}
    todo: List[Tuple[str, float, str]] = []

    for sh in shots:
        sid = sh["id"]
        mid = round((sh["start"] + sh["end"]) / 2.0, 3)
        out_path = os.path.join(out_dir, f"{sid}_{int(round(mid * 100))}.jpg")
        if os.path.exists(out_path) and os.path.getsize(out_path) > 0:
            result[sid] = out_path
        else:
            todo.append((sid, mid, out_path))

    if todo:
        def _grab(item: Tuple[str, float, str]) -> Tuple[str, str]:
            sid, mid, out_path = item
            cmd = [
                ffmpeg, "-y",
                "-ss", f"{mid:.3f}",
                "-i", video_path,
                "-vframes", "1",
                "-vf", "scale=320:-2",
                "-q:v", "6",
                out_path,
            ]
            subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return sid, out_path

        with ThreadPoolExecutor(max_workers=min(4, len(todo))) as pool:
            for sid, out_path in pool.map(_grab, todo):
                if os.path.exists(out_path):
                    result[sid] = out_path

    return result


def detect_scene_shots(
    video_path: str,
    total_duration: float,
    max_end: Optional[float] = None,
    threshold: float = 0.28,
    min_shot_dur: float = 0.8,
) -> List[Dict[str, Any]]:
    """Fast FFmpeg visual scene-cut detector used when FCPXML only contains a single flattened master clip."""
    end_limit = round(min(total_duration, max_end) if (max_end and max_end > 1.0) else total_duration, 3)
    if end_limit < 2.0:
        return []

    ffmpeg = get_ffmpeg()
    cmd = [
        ffmpeg, "-hide_banner", "-i", video_path,
        "-t", f"{end_limit:.3f}",
        "-vf", f"fps=5,scale=320:-2,select='gt(scene,{threshold:.2f})',showinfo",
        "-an", "-f", "null", "-",
    ]
    try:
        proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=45)
        raw_cuts = [round(float(m), 3) for m in re.findall(r"pts_time:([0-9.]+)", proc.stderr)]
    except Exception:
        return []

    # Filter & deduplicate cuts respecting minimum shot duration
    boundaries = [0.0]
    for c in sorted(raw_cuts):
        if c - boundaries[-1] >= min_shot_dur and end_limit - c >= min_shot_dur:
            boundaries.append(c)
    boundaries.append(end_limit)

    if len(boundaries) <= 2:
        return []

    shots: List[Dict[str, Any]] = []
    for idx, (s, e) in enumerate(zip(boundaries[:-1], boundaries[1:]), 1):
        shots.append({
            "id": f"shot_{idx:02d}",
            "index": idx,
            "name": f"自动识镜头 {idx}",
            "start": round(s, 3),
            "end": round(e, 3),
            "duration": round(e - s, 3),
            "mode": "crop",
            "offset_x": 0.0,
            "scale": 1.0,
            "ratios": {
                "3:4": {"mode": "crop", "offset_x": 0.0, "scale": 1.0},
                "9:16": {"mode": "crop", "offset_x": 0.0, "scale": 1.0},
            },
        })
    return shots


def _build_shot_reframe_filter(
    in_label: str,
    out_label: str,
    target_w: int,
    target_h: int,
    mode: str,
    offset_x: float = 0.0,
    custom_scale: float = 1.0,
) -> str:
    """Build FFmpeg filter expression transforming a 16:9 segment into target_w x target_h."""
    offset_x = max(-1.0, min(1.0, float(offset_x)))
    # Helper expression for centered + shifted horizontal crop
    # Scale height to target_h, keeping aspect ratio, then crop target_w
    if mode == "fit_blur":
        # Full 16:9 frame centered over strong Gaussian-blurred background (matches 23s flat-lay benchmark)
        bg = f"{in_label}_bg"
        fg = f"{in_label}_fg"
        return (
            f"[{in_label}]split=2[{bg}][{fg}];"
            f"[{bg}]scale={target_w}:{target_h}:force_original_aspect_ratio=increase,"
            f"crop={target_w}:{target_h},boxblur=36:3,setsar=1[{bg}2];"
            f"[{fg}]scale={target_w}:-2:flags=lanczos,setsar=1[{fg}2];"
            f"[{bg}2][{fg}2]overlay=(W-w)/2:(H-h)/2,setsar=1[{out_label}]"
        )
    elif mode == "lr_to_tb":
        # Split 16:9 left/right half into vertical top/bottom stack (matches 12.5s ND16 comparison benchmark)
        half_h = target_h // 2
        divider = 4
        top_h = half_h - (divider // 2)
        bot_h = target_h - top_h - divider
        l_lbl = f"{in_label}_l"
        r_lbl = f"{in_label}_r"
        return (
            f"[{in_label}]split=2[{l_lbl}][{r_lbl}];"
            f"[{l_lbl}]crop=iw/2:ih:0:0,scale={target_w}:{top_h}:force_original_aspect_ratio=increase:flags=lanczos,"
            f"crop={target_w}:{top_h},pad={target_w}:{top_h + divider}:0:0:white,setsar=1[{l_lbl}2];"
            f"[{r_lbl}]crop=iw/2:ih:iw/2:0,scale={target_w}:{bot_h}:force_original_aspect_ratio=increase:flags=lanczos,"
            f"crop={target_w}:{bot_h},setsar=1[{r_lbl}2];"
            f"[{l_lbl}2][{r_lbl}2]vstack=inputs=2,setsar=1[{out_label}]"
        )
    elif mode == "custom_scale":
        sc = max(0.55, min(1.0, float(custom_scale)))
        fg_w = int((target_w * sc) // 2 * 2)
        bg = f"{in_label}_bg"
        fg = f"{in_label}_fg"
        return (
            f"[{in_label}]split=2[{bg}][{fg}];"
            f"[{bg}]scale={target_w}:{target_h}:force_original_aspect_ratio=increase,"
            f"crop={target_w}:{target_h},boxblur=36:3,setsar=1[{bg}2];"
            f"[{fg}]scale={fg_w}:-2:flags=lanczos,setsar=1[{fg}2];"
            f"[{bg}2][{fg}2]overlay=(W-w)/2:(H-h)/2,setsar=1[{out_label}]"
        )
    else:
        # Default "crop": full-bleed vertical crop with horizontal pan offset_x (-1..+1)
        # x = (iw - target_w) * (0.5 + 0.5 * offset_x)
        factor = 0.5 + 0.5 * offset_x
        return (
            f"[{in_label}]scale=-2:{target_h}:flags=lanczos,"
            f"crop={target_w}:{target_h}:(iw-{target_w})*{factor:.4f}:0,setsar=1[{out_label}]"
        )


def _shot_mode_at(shots: List[Dict[str, Any]], ts: float) -> str:
    for sh in shots:
        if sh["start"] <= ts <= sh["end"]:
            return sh.get("mode", "crop")
    return "crop"


def resolve_shot_for_ratio(sh: Dict[str, Any], ratio: str) -> Tuple[str, float, float]:
    """Resolve (mode, offset_x, scale) for a specific vertical ratio ('3:4' or '9:16'), backward-compatible with flat shots."""
    ratios = sh.get("ratios")
    if isinstance(ratios, dict) and isinstance(ratios.get(ratio), dict):
        r = ratios[ratio]
        return (
            str(r.get("mode", sh.get("mode", "crop"))),
            float(r.get("offset_x", sh.get("offset_x", 0.0)) or 0.0),
            float(r.get("scale", sh.get("scale", 1.0)) or 1.0),
        )
    return (
        str(sh.get("mode", "crop")),
        float(sh.get("offset_x", 0.0) or 0.0),
        float(sh.get("scale", 1.0) or 1.0),
    )


def _shot_params_at(shots: List[Dict[str, Any]], ts: float, ratio: str = "3:4") -> Tuple[str, float]:
    for sh in shots:
        if sh["start"] <= ts <= sh["end"]:
            m, _, sc = resolve_shot_for_ratio(sh, ratio)
            return m, sc
    return "crop", 1.0


def _render_subtitle_pngs(
    subtitles: List[Dict[str, Any]],
    lang: str,
    canvas_w: int,
    canvas_h: int,
    ratio: str,
    fonts: Dict[str, Dict[str, Any]],
    out_dir: str,
    measurer: Optional[TextMeasurer] = None,
    shots: Optional[List[Dict[str, Any]]] = None,
    native_vertical: bool = False,
) -> List[Dict[str, Any]]:
    """Batch-render all enabled subtitle overlays for a specific (lang, canvas) into transparent PNGs via CoreText."""
    measurer = measurer or TextMeasurer()
    shots = shots or []
    os.makedirs(out_dir, exist_ok=True)
    fcfg = fonts.get(lang, fonts.get("US", {}))
    us_fcfg = fonts.get("US", {})
    brand_family = us_fcfg.get("family", "Montserrat")
    brand_weight = us_fcfg.get("weight", "ExtraBold")
    render_items = []
    meta_list = []

    for sub in subtitles:
        if not sub.get("enabled", True):
            continue
        ov = sub.get("overrides", {}).get(lang, {})
        mid_ts = (float(sub["start"]) + float(sub["end"])) / 2.0
        sh_mode, sh_scale = ("crop", 1.0) if native_vertical else _shot_params_at(shots, mid_ts, ratio)
        lay = compute_subtitle_layout(
            text=sub["texts"].get(lang, ""),
            lang=lang,
            canvas_w=canvas_w,
            canvas_h=canvas_h,
            ratio=ratio,
            fcp_x=sub["fcp_x"],
            fcp_y=sub["fcp_y"],
            align=sub["align"],
            is_custom_pos=sub.get("is_custom_pos", False),
            font_cfg=fcfg,
            measurer=measurer,
            override=ov,
            concurrent_count=int(sub.get("concurrent_count", 1)),
            concurrent_slot=int(sub.get("concurrent_slot", 0)),
            shot_mode=sh_mode,
            native_vertical=native_vertical,
            shot_scale=sh_scale,
            xml_font_size=sub.get("font_size"),
            xml_font_weight=sub.get("font_weight"),
            xml_secondary_style=sub.get("xml_secondary_style"),
            concurrent_box_pct=compute_same_band_box_pct(sub, subtitles, lang),
        )
        if not lay["text"]:
            continue
        png_path = os.path.join(out_dir, f"{sub['id']}_{lang}_{canvas_w}x{canvas_h}.png")
        default_mx = round(canvas_w * (0.06 if ratio != "3:4" else 0.08), 1)
        default_my = round(canvas_h * (0.06 if ratio == "16:9" else 0.07), 1)
        item_spec = {
            "id": sub["id"],
            "text": lay["text"],
            "output_path": png_path,
            "canvas_width": canvas_w,
            "canvas_height": canvas_h,
            "font_family": lay["font_family"],
            "font_weight": lay["font_weight"],
            "font_size": lay["font_size"],
            "brand_font_family": brand_family,
            "brand_font_weight": brand_weight,
            "x": lay["x"],
            "y": lay["y"],
            "align": lay["align"],
            "anchor": lay["anchor"],
            "safe_margin_x": lay.get("safe_margin_x", default_mx),
            "safe_margin_y": lay.get("safe_margin_y", default_my),
        }
        if lay.get("line_styles"):
            item_spec["line_styles"] = lay["line_styles"]
        render_items.append(item_spec)
        meta_list.append({
            "id": sub["id"],
            "start": sub["start"],
            "end": sub["end"],
            "fade_in": round(float(sub.get("fade_in", 0.0)), 3),
            "fade_out": round(float(sub.get("fade_out", 0.0)), 3),
            "fcp_x": sub["fcp_x"],
            "fcp_y": sub["fcp_y"],
            "concurrent_count": int(sub.get("concurrent_count", 1)),
            "png_path": png_path,
            "layout": lay,
        })

    if render_items:
        req_path = os.path.join(out_dir, "render_req.json")
        with open(req_path, "w", encoding="utf-8") as f:
            json.dump({"items": render_items}, f, ensure_ascii=False)
        subprocess.run(
            [get_text_renderer_bin(), "render", req_path],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )

    return meta_list


def render_preview_frame(
    video_path: str,
    video_duration: float,
    timestamp: float,
    preset: Dict[str, Any],
    subtitles: List[Dict[str, Any]],
    shots: List[Dict[str, Any]],
    ending_start: Optional[float],
    ai_badges: List[Dict[str, Any]],
    settings: Dict[str, Any],
    out_jpg: str,
    watermark_timing: Optional[Dict[str, Any]] = None,
    ending_timing: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Render a WYSIWYG single-frame preview JPEG (~250ms) matching the exact production pipeline."""
    ffmpeg = get_ffmpeg()
    w = int(preset["width"])
    h = int(preset["height"])
    ratio = preset["ratio"]
    lang = preset["lang"]
    native_pass = bool(preset.get("native_passthrough"))

    # Scale preview canvas to max 1440px on long side so 200% zoom in vertical review stays razor-sharp!
    preview_scale = min(1.0, 1440.0 / max(w, h))
    pw = max(2, int(round(w * preview_scale)) // 2 * 2)
    ph = max(2, int(round(h * preview_scale)) // 2 * 2)

    t_end = ending_start if ending_start is not None else max(0.0, video_duration - float(settings.get("ending_default_overlap", 1.48)))
    ending_enabled = bool(preset.get("ending_enabled", False))
    fade_dur = float(settings.get("ending_fade_duration", 1.0))

    # Resolve assets
    brand_assets = settings.get("brand_assets", {})
    slot = brand_assets.get("slots", {}).get(preset.get("brand_slot") or "", {})
    wm_path = slot.get("watermark", "") if preset.get("watermark_enabled") else ""
    end_path = slot.get("ending", "") if ending_enabled else ""
    ai_path = ""
    if settings.get("ai_badge_auto", True) and preset.get("ai_badge_enabled", True):
        for ab in ai_badges:
            if ab["start"] <= timestamp <= ab["end"]:
                ai_path = brand_assets.get("ai_badges", {}).get(ratio, "")
                break

    # Determine active shot mode strictly for this output ratio (3:4 vs 9:16)
    shot_mode, offset_x, custom_scale = "crop", 0.0, 1.0
    for sh in shots:
        if sh["start"] <= timestamp <= sh["end"]:
            shot_mode, offset_x, custom_scale = resolve_shot_for_ratio(sh, ratio)
            break

    # Find ALL active subtitles at timestamp (supports simultaneous split-screen titles!)
    active_subs = [
        sub for sub in subtitles
        if sub.get("enabled", True) and (sub["start"] <= timestamp < sub["end"])
    ]

    tmp_dir = tempfile.mkdtemp(prefix="kf_prev_")
    try:
        sub_rendered: List[Dict[str, Any]] = []
        active_layout = None
        if active_subs and preset.get("subtitle_enabled", True):
            rendered = _render_subtitle_pngs(
                subtitles=active_subs,
                lang=lang,
                canvas_w=pw,
                canvas_h=ph,
                ratio=ratio,
                fonts=settings.get("fonts", {}),
                out_dir=tmp_dir,
                shots=shots,
                native_vertical=native_pass,
            )
            if rendered:
                sub_rendered = rendered
                active_layout = rendered[0]["layout"]

        inputs = []
        filter_parts = []
        cur = "base"

        # Input 0: main video frame (or pure black if timestamp >= video_duration during ending)
        if timestamp < video_duration:
            inputs.extend(["-ss", f"{max(0.0, timestamp):.3f}", "-i", video_path])
            if ratio == "16:9" or native_pass:
                filter_parts.append(f"[0:v]scale={pw}:{ph}:flags=lanczos,setsar=1,format=rgba[{cur}]")
            else:
                filter_parts.append(
                    _build_shot_reframe_filter("0:v", "ref0", pw, ph, shot_mode, offset_x, custom_scale)
                )
                filter_parts.append(f"[ref0]format=rgba[{cur}]")
        else:
            inputs.extend(["-f", "lavfi", "-i", f"color=c=black:s={pw}x{ph}:d=0.1"])
            filter_parts.append(f"[0:v]format=rgba[{cur}]")

        in_idx = 1

        # Overlay ALL active subtitle PNGs simultaneously, honoring fade-in / fade-out alpha at `timestamp`
        for rsub in sub_rendered:
            spng = rsub["png_path"]
            if spng and os.path.exists(spng):
                st_s = float(rsub["start"])
                ed_s = float(rsub["end"])
                fi = float(rsub.get("fade_in", 0.0))
                fo = float(rsub.get("fade_out", 0.0))
                alpha = 1.0
                if fi > 0.01 and timestamp < st_s + fi:
                    alpha = min(alpha, max(0.0, (timestamp - st_s) / fi))
                if fo > 0.01 and timestamp > ed_s - fo:
                    alpha = min(alpha, max(0.0, (ed_s - timestamp) / fo))

                inputs.extend(["-i", spng])
                nxt = f"s{in_idx}"
                if alpha < 0.995:
                    slbl = f"sa{in_idx}"
                    filter_parts.append(
                        f"[{in_idx}:v]format=rgba,colorchannelmixer=aa={alpha:.3f}[{slbl}];"
                        f"[{cur}][{slbl}]overlay=0:0:format=auto[{nxt}]"
                    )
                else:
                    filter_parts.append(f"[{cur}][{in_idx}:v]overlay=0:0:format=auto[{nxt}]")
                cur = nxt
                in_idx += 1

        # Overlay corner watermark (respecting XML start/end & fade-in/fade-out!)
        wm_st = float((watermark_timing or {}).get("start", 0.0))
        wm_ed = float((watermark_timing or {}).get("end", t_end if ending_enabled else video_duration))
        if ending_enabled:
            wm_ed = min(wm_ed, t_end)
        wm_fi = float((watermark_timing or {}).get("fade_in", 0.0))
        wm_fo = float((watermark_timing or {}).get("fade_out", 0.0))
        show_wm = bool(wm_path and os.path.exists(wm_path) and (wm_st <= timestamp < wm_ed))
        if show_wm:
            wm_alpha = 1.0
            if wm_fi > 0.01 and timestamp < wm_st + wm_fi:
                wm_alpha = min(wm_alpha, max(0.0, (timestamp - wm_st) / wm_fi))
            if wm_fo > 0.01 and timestamp > wm_ed - wm_fo:
                wm_alpha = min(wm_alpha, max(0.0, (wm_ed - timestamp) / wm_fo))
            inputs.extend(["-i", wm_path])
            nxt = f"w{in_idx}"
            if wm_alpha < 0.995:
                filter_parts.append(
                    f"[{in_idx}:v]scale={pw}:{ph}:flags=lanczos,format=rgba,colorchannelmixer=aa={wm_alpha:.3f}[wm_s];"
                    f"[{cur}][wm_s]overlay=0:0[{nxt}]"
                )
            else:
                filter_parts.append(f"[{in_idx}:v]scale={pw}:{ph}:flags=lanczos,format=rgba[wm_s];[{cur}][wm_s]overlay=0:0[{nxt}]")
            cur = nxt
            in_idx += 1

        # Overlay AI badge if active
        if ai_path and os.path.exists(ai_path) and (not ending_enabled or timestamp < t_end):
            inputs.extend(["-i", ai_path])
            nxt = f"a{in_idx}"
            filter_parts.append(f"[{in_idx}:v]scale={pw}:{ph}:flags=lanczos,format=rgba[ai_s];[{cur}][ai_s]overlay=0:0[{nxt}]")
            cur = nxt
            in_idx += 1

        # Simulate ending fade-to-black + transparent ending overlay (with optional XML fade-in/fade-out!)
        if ending_enabled and timestamp >= t_end and end_path and os.path.exists(end_path):
            fade_progress = min(1.0, max(0.0, (timestamp - t_end) / max(0.05, fade_dur)))
            dark_alpha = 1.0 - fade_progress
            if dark_alpha < 0.999:
                nxt = "faded"
                filter_parts.append(
                    f"[{cur}]colorchannelmixer=rr={dark_alpha:.3f}:gg={dark_alpha:.3f}:bb={dark_alpha:.3f}[{nxt}]"
                )
                cur = nxt
            end_rel = max(0.0, timestamp - t_end)
            end_speed = max(0.1, min(10.0, float((ending_timing or {}).get("speed", 1.0) or 1.0)))
            end_src_start = max(0.0, float((ending_timing or {}).get("source_start", 0.0) or 0.0))
            end_dur_est = float((ending_timing or {}).get("duration", 4.0)) or 4.0
            end_ts = min(3.92, max(0.0, end_src_start + end_rel * end_speed))
            end_fi = float((ending_timing or {}).get("fade_in", 0.0))
            end_fo = float((ending_timing or {}).get("fade_out", 0.0))
            end_alpha = 1.0
            if end_fi > 0.01 and end_rel < end_fi:
                end_alpha = min(end_alpha, max(0.0, end_rel / end_fi))
            if end_fo > 0.01 and end_rel > end_dur_est - end_fo:
                end_alpha = min(end_alpha, max(0.0, (end_dur_est - end_rel) / end_fo))

            inputs.extend(["-ss", f"{end_ts:.3f}", "-i", end_path])
            nxt = f"e{in_idx}"
            if end_alpha < 0.995:
                filter_parts.append(
                    f"[{in_idx}:v]scale={pw}:{ph}:flags=lanczos,format=rgba,colorchannelmixer=aa={end_alpha:.3f}[end_s];"
                    f"[{cur}][end_s]overlay=0:0[{nxt}]"
                )
            else:
                filter_parts.append(f"[{in_idx}:v]scale={pw}:{ph}:flags=lanczos,format=rgba[end_s];[{cur}][end_s]overlay=0:0[{nxt}]")
            cur = nxt
            in_idx += 1

        filter_parts.append(f"[{cur}]format=yuvj420p[outv]")

        os.makedirs(os.path.dirname(out_jpg), exist_ok=True)
        cmd = [
            ffmpeg, "-y",
            *inputs,
            "-filter_complex", ";".join(filter_parts),
            "-map", "[outv]",
            "-vframes", "1",
            "-q:v", "3",
            out_jpg,
        ]
        subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        return {
            "ok": True,
            "preview_path": out_jpg,
            "width": pw,
            "height": ph,
            "timestamp": timestamp,
            "active_subtitle_id": active_subs[0]["id"] if active_subs else None,
            "active_subtitle_ids": [s["id"] for s in active_subs],
            "layout": active_layout,
        }
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def _compute_target_bitrate_kbps(preset: Dict[str, Any], total_duration: float, audio_kbps: int = 192) -> int:
    """Compute highest visual-quality video bitrate strictly under max_size_mb (both decimal MB & MiB)."""
    w = int(preset.get("width", 3840) or 3840)
    h = int(preset.get("height", 2160) or 2160)
    pixels = w * h
    if pixels >= 6_500_000:      # 4K (3840x2160 / 2160x3840)
        quality_cap = 55000
    elif pixels >= 2_500_000:    # 2K / 3:4 (1500x2000)
        quality_cap = 40000
    else:                        # 1080P (1920x1080 / 1080x1920)
        quality_cap = 28000

    max_mb = preset.get("max_size_mb")
    if not max_mb:
        return quality_cap
    # Target 95.0% of decimal MB (1 MB = 1,000,000 bytes = 8,000 kb) so output is strictly < 100 MB
    # on BOTH macOS Finder / Amazon Seller Central AND binary MiB while maximizing bitrate!
    budget_total = (float(max_mb) * 8000.0 * 0.950) / max(1.0, total_duration)
    budget_video = max(1200.0, budget_total - audio_kbps)
    return int(min(quality_cap, budget_video))


def render_preset_video(
    video_path: str,
    video_info: Dict[str, Any],
    preset: Dict[str, Any],
    base_name: str,
    output_dir: str,
    subtitles: List[Dict[str, Any]],
    shots: List[Dict[str, Any]],
    ending_start: Optional[float],
    ai_badges: List[Dict[str, Any]],
    settings: Dict[str, Any],
    progress_cb: Optional[Callable[[float, str], None]] = None,
    tag_synthetic_performer: bool = False,
    watermark_timing: Optional[Dict[str, Any]] = None,
    ending_timing: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Render one complete delivery preset with full filtergraph, bitrate control, and Auto-QA."""
    ffmpeg = get_ffmpeg()
    w = int(preset["width"])
    h = int(preset["height"])
    ratio = preset["ratio"]
    lang = preset["lang"]
    native_pass = bool(preset.get("native_passthrough"))
    src_w = int(video_info.get("width", w) or w)
    src_h = int(video_info.get("height", h) or h)
    fps = float(video_info.get("fps", 25.0)) or 25.0
    src_dur = float(video_info["duration"])
    has_audio = bool(video_info.get("has_audio", True))

    brand_assets = settings.get("brand_assets", {})
    slot = brand_assets.get("slots", {}).get(preset.get("brand_slot") or "", {})
    wm_path = slot.get("watermark", "") if preset.get("watermark_enabled") else ""
    end_path = slot.get("ending", "") if preset.get("ending_enabled") else ""
    ending_enabled = bool(preset.get("ending_enabled") and end_path and os.path.exists(end_path))

    raw_ending_dur = 4.0
    if ending_enabled:
        try:
            end_info = probe_media(end_path)
            if end_info["duration"] > 0.5:
                raw_ending_dur = float(end_info["duration"])
        except Exception:
            pass

    xml_end_dur = float((ending_timing or {}).get("duration") or 0.0)
    end_speed = max(0.1, min(10.0, float((ending_timing or {}).get("speed", 1.0) or 1.0)))
    end_src_start = max(0.0, float((ending_timing or {}).get("source_start", 0.0) or 0.0))
    end_reverse = bool((ending_timing or {}).get("reverse", False))

    if ending_start is not None:
        t_end = min(float(ending_start), src_dur)
    else:
        # Without XML ending marker, fit ending cleanly inside master video duration (no unexpected extra tail)
        t_end = max(0.0, src_dur - raw_ending_dur)

    if ending_enabled:
        if xml_end_dur > 0.1:
            # Strictly honor exact ending duration from FCPXML (including trimmed or <timeMap>-retimed endings!)
            played_end_dur = round(xml_end_dur, 3)
        else:
            played_end_dur = round(min(raw_ending_dur, max(0.5, src_dur - t_end)), 3)
        xml_end_finish = round(t_end + played_end_dur, 3)
        # Never extend beyond max(clean_master_duration, xml_ending_finish)
        total_dur = round(max(src_dur, xml_end_finish), 3)
    else:
        played_end_dur = 0.0
        total_dur = src_dur

    fade_dur = float(settings.get("ending_fade_duration", 1.0))

    ai_path = ""
    active_ai_ranges: List[Dict[str, Any]] = []
    if settings.get("ai_badge_auto", True) and preset.get("ai_badge_enabled", True) and ai_badges:
        cand = brand_assets.get("ai_badges", {}).get(ratio, "")
        if cand and os.path.exists(cand):
            ai_path = cand
            active_ai_ranges = ai_badges

    # Output paths
    filename = preset["filename_pattern"].replace("{base}", base_name)
    os.makedirs(output_dir, exist_ok=True)
    final_path = os.path.join(output_dir, filename)
    tmp_out = final_path + ".rendering.mp4"

    tmp_dir = tempfile.mkdtemp(prefix=f"kf_ren_{preset['id']}_")
    try:
        if progress_cb:
            progress_cb(3.0, "渲染矢量字幕图层")

        # Render full-resolution transparent subtitle PNGs via CoreText
        sub_png_entries = []
        if preset.get("subtitle_enabled", True) and subtitles:
            sub_png_entries = _render_subtitle_pngs(
                subtitles=subtitles,
                lang=lang,
                canvas_w=w,
                canvas_h=h,
                ratio=ratio,
                fonts=settings.get("fonts", {}),
                out_dir=tmp_dir,
                shots=shots,
                native_vertical=native_pass,
            )

        # Build FFmpeg inputs & filter_complex
        inputs: List[str] = ["-i", video_path]
        fparts: List[str] = []
        in_idx = 1

        # 1. Scale / Per-shot vertical reframing (Iron Rule: ALWAYS crop/scale before overlays!)
        if native_pass:
            # Native vertical passthrough: zero reframing, zero unnecessary rescaling when resolution matches!
            if src_w == w and src_h == h:
                fparts.append(f"[0:v]fps={fps},setsar=1,format=yuv420p[v_base]")
            else:
                fparts.append(f"[0:v]fps={fps},scale={w}:{h}:flags=lanczos,setsar=1,format=yuv420p[v_base]")
        elif ratio == "16:9":
            fparts.append(f"[0:v]fps={fps},scale={w}:{h}:flags=lanczos,setsar=1,format=yuv420p[v_base]")
        else:
            # Build clean continuous shot segments covering [0, src_dur] strictly for this ratio ('3:4' or '9:16')
            valid_shots = [s for s in shots if s["start"] < src_dur and s["end"] > 0]
            resolved_tuples = [resolve_shot_for_ratio(s, ratio) for s in valid_shots]
            # Check if all shots share identical crop parameters (fast path without split/concat)
            if not valid_shots or (
                len(set((m, round(ox, 3), round(sc, 3)) for m, ox, sc in resolved_tuples)) == 1
            ):
                m, ox, sc = resolved_tuples[0] if resolved_tuples else ("crop", 0.0, 1.0)
                fparts.append(f"[0:v]fps={fps}[v_fps]")
                fparts.append(_build_shot_reframe_filter("v_fps", "v_ref", w, h, m, ox, sc))
                fparts.append("[v_ref]format=yuv420p[v_base]")
            else:
                # Per-shot continuous segmentation
                segs = []
                cursor = 0.0
                for s in sorted(valid_shots, key=lambda x: x["start"]):
                    st = max(cursor, float(s["start"]))
                    ed = min(src_dur, float(s["end"]))
                    sm, sox, ssc = resolve_shot_for_ratio(s, ratio)
                    if st > cursor + 0.02:
                        segs.append({"start": cursor, "end": st, "mode": "crop", "offset_x": 0.0, "scale": 1.0})
                    if ed > st + 0.02:
                        segs.append({
                            "start": st,
                            "end": ed,
                            "mode": sm,
                            "offset_x": sox,
                            "scale": ssc,
                        })
                        cursor = ed
                if cursor < src_dur - 0.02:
                    last = segs[-1] if segs else {"mode": "crop", "offset_x": 0.0, "scale": 1.0}
                    segs.append({
                        "start": cursor,
                        "end": src_dur,
                        "mode": last["mode"],
                        "offset_x": last["offset_x"],
                        "scale": last["scale"],
                    })

                split_labels = "".join(f"[sp{i}]" for i in range(len(segs)))
                fparts.append(f"[0:v]fps={fps},split={len(segs)}{split_labels}")
                concat_in = []
                for i, seg in enumerate(segs):
                    fparts.append(f"[sp{i}]trim=start={seg['start']:.4f}:end={seg['end']:.4f},setpts=PTS-STARTPTS[tr{i}]")
                    fparts.append(_build_shot_reframe_filter(f"tr{i}", f"rf{i}", w, h, seg["mode"], seg["offset_x"], seg["scale"]))
                    concat_in.append(f"[rf{i}]")
                fparts.append(f"{''.join(concat_in)}concat=n={len(segs)}:v=1:a=0,format=yuv420p[v_base]")

        cur = "v_base"

        # 2. Overlay subtitle PNGs at exact timestamps using strict half-open [start, end) intervals.
        #    Supports per-subtitle alpha fade-in / fade-out preserved from FCPXML transitions & keyframes!
        #    IMPORTANT: Do NOT truncate simultaneous split-screen titles! Only clamp tiny boundary
        #    touches (<= 0.12s) between sequential non-simultaneous cuts to prevent 1-frame overlap.
        sub_png_entries.sort(key=lambda e: (float(e["start"]), float(e["end"])))
        for idx, entry in enumerate(sub_png_entries):
            st = max(0.0, float(entry["start"]))
            ed = float(entry["end"])
            # Only trim tiny 1-3 frame boundary touch against the next sequential subtitle,
            # NEVER against a genuinely simultaneous (split-screen) co-occurring title!
            for nxt_entry in sub_png_entries[idx + 1 :]:
                next_st = float(nxt_entry["start"])
                overlap = ed - next_st
                if overlap > 0 and overlap <= 0.12 and next_st > st + 0.15:
                    ed = next_st
                    break
            if ed <= st:
                continue

            sub_dur = ed - st
            fi = max(0.0, float(entry.get("fade_in", 0.0)))
            fo = max(0.0, float(entry.get("fade_out", 0.0)))
            if fi + fo > sub_dur and sub_dur > 0:
                sf = (sub_dur * 0.95) / (fi + fo)
                fi *= sf
                fo *= sf

            eps = 0.001
            st_expr = max(0.0, st - eps)
            ed_expr = max(st_expr + 0.001, ed - eps)
            nxt = f"vs{in_idx}"

            if fi > 0.015 or fo > 0.015:
                # Timed looped PNG with smooth Alpha-only fade-in / fade-out (zero darkening of video!)
                inputs.extend(["-loop", "1", "-framerate", f"{fps}", "-t", f"{sub_dur:.4f}", "-i", entry["png_path"]])
                chain = [f"[{in_idx}:v]format=rgba"]
                if fi > 0.015:
                    chain.append(f"fade=t=in:st=0:d={fi:.3f}:alpha=1")
                if fo > 0.015:
                    fo_st = max(0.0, sub_dur - fo)
                    chain.append(f"fade=t=out:st={fo_st:.3f}:d={fo:.3f}:alpha=1")
                chain.append(f"setpts=PTS+{st:.4f}/TB")
                sf_lbl = f"sf{in_idx}"
                fparts.append(",".join(chain) + f"[{sf_lbl}]")
                fparts.append(
                    f"[{cur}][{sf_lbl}]overlay=0:0:enable='gte(t,{st_expr:.4f})*lt(t,{ed_expr:.4f})':eof_action=pass:format=auto[{nxt}]"
                )
            else:
                inputs.extend(["-i", entry["png_path"]])
                fparts.append(
                    f"[{cur}][{in_idx}:v]overlay=0:0:enable='gte(t,{st_expr:.4f})*lt(t,{ed_expr:.4f})':format=auto[{nxt}]"
                )
            cur = nxt
            in_idx += 1

        # 3. Overlay full-canvas corner watermark (preserving XML start/end & alpha fade-in / fade-out!)
        if wm_path and os.path.exists(wm_path):
            wm_st = max(0.0, float((watermark_timing or {}).get("start", 0.0)))
            wm_ed = float((watermark_timing or {}).get("end", t_end if ending_enabled else src_dur))
            if ending_enabled:
                wm_ed = min(wm_ed, t_end)
            else:
                wm_ed = min(wm_ed, src_dur)
            wm_dur = max(0.05, wm_ed - wm_st)
            wm_fi = max(0.0, float((watermark_timing or {}).get("fade_in", 0.0)))
            wm_fo = max(0.0, float((watermark_timing or {}).get("fade_out", 0.0)))
            if wm_fi + wm_fo > wm_dur:
                sf = (wm_dur * 0.95) / (wm_fi + wm_fo)
                wm_fi *= sf
                wm_fo *= sf

            wm_lbl = f"wm{in_idx}"
            nxt = f"vw{in_idx}"
            if wm_fi > 0.015 or wm_fo > 0.015:
                inputs.extend(["-loop", "1", "-framerate", f"{fps}", "-t", f"{wm_dur:.4f}", "-i", wm_path])
                w_chain = [f"[{in_idx}:v]scale={w}:{h}:flags=lanczos,format=rgba"]
                if wm_fi > 0.015:
                    w_chain.append(f"fade=t=in:st=0:d={wm_fi:.3f}:alpha=1")
                if wm_fo > 0.015:
                    w_chain.append(f"fade=t=out:st={max(0.0, wm_dur - wm_fo):.3f}:d={wm_fo:.3f}:alpha=1")
                w_chain.append(f"setpts=PTS+{wm_st:.4f}/TB")
                fparts.append(",".join(w_chain) + f"[{wm_lbl}]")
                fparts.append(
                    f"[{cur}][{wm_lbl}]overlay=0:0:enable='gte(t,{max(0.0, wm_st - 0.001):.4f})*lt(t,{wm_ed:.4f})':eof_action=pass:format=auto[{nxt}]"
                )
            else:
                inputs.extend(["-i", wm_path])
                fparts.append(f"[{in_idx}:v]scale={w}:{h}:flags=lanczos[{wm_lbl}]")
                if ending_enabled or wm_st > 0.01:
                    fparts.append(
                        f"[{cur}][{wm_lbl}]overlay=0:0:enable='gte(t,{max(0.0, wm_st - 0.001):.4f})*lt(t,{wm_ed:.4f})':format=auto[{nxt}]"
                    )
                else:
                    fparts.append(f"[{cur}][{wm_lbl}]overlay=0:0:format=auto[{nxt}]")
            cur = nxt
            in_idx += 1

        # 4. Auto-overlay matching-ratio AI badge during FCPXML AI segments
        if ai_path and active_ai_ranges:
            inputs.extend(["-i", ai_path])
            ai_lbl = f"ai{in_idx}"
            nxt = f"va{in_idx}"
            fparts.append(f"[{in_idx}:v]scale={w}:{h}:flags=lanczos[{ai_lbl}]")
            conds = []
            for r in active_ai_ranges:
                r_end = min(float(r["end"]), t_end) if ending_enabled else float(r["end"])
                if r_end > float(r["start"]):
                    conds.append(f"between(t,{float(r['start']):.3f},{r_end:.3f})")
            if conds:
                expr = "+".join(conds)
                fparts.append(f"[{cur}][{ai_lbl}]overlay=0:0:enable='{expr}':format=auto[{nxt}]")
                cur = nxt
            in_idx += 1

        # 5. Ending composition: fade-to-black on main+sub + transparent ending mov on top
        #    Strictly matches FCPXML ending duration, <timeMap> speed/reverse, source head trim, and fade-in/fade-out!
        if ending_enabled:
            extra_pad = max(0.0, total_dur - src_dur + 0.05)
            v_fade_chain = [f"[{cur}]fade=t=out:st={t_end:.3f}:d={fade_dur:.3f}"]
            if extra_pad > 0.02:
                v_fade_chain.append(f"tpad=stop_mode=add:stop_duration={extra_pad:.3f}:color=black")
            v_fade_chain.append(f"trim=duration={total_dur:.3f},setpts=PTS-STARTPTS")
            fparts.append(",".join(v_fade_chain) + "[v_faded]")

            inputs.extend(["-i", end_path])
            end_lbl = f"end{in_idx}"
            end_fi = max(0.0, float((ending_timing or {}).get("fade_in", 0.0)))
            end_fo = max(0.0, float((ending_timing or {}).get("fade_out", 0.0)))
            if end_fi + end_fo > played_end_dur and played_end_dur > 0:
                sf = (played_end_dur * 0.95) / (end_fi + end_fo)
                end_fi *= sf
                end_fo *= sf

            e_chain = [f"[{in_idx}:v]scale={w}:{h}:flags=lanczos,format=rgba"]
            if end_src_start > 0.02:
                e_chain.append(f"trim=start={end_src_start:.3f},setpts=PTS-STARTPTS")
            else:
                e_chain.append("setpts=PTS-STARTPTS")
            if end_reverse:
                e_chain.append("reverse")
            if abs(end_speed - 1.0) > 0.01:
                e_chain.append(f"setpts=(PTS-STARTPTS)/{end_speed:.5f}")
            e_chain.append(f"fps={fps}")

            avail_after_speed = max(0.1, (raw_ending_dur - end_src_start) / end_speed)
            if played_end_dur > avail_after_speed + 0.02:
                e_chain.append(f"tpad=stop_mode=clone:stop_duration={played_end_dur - avail_after_speed + 0.05:.3f}")
            e_chain.append(f"trim=duration={played_end_dur:.3f},setpts=PTS-STARTPTS")

            if end_fi > 0.015:
                e_chain.append(f"fade=t=in:st=0:d={end_fi:.3f}:alpha=1")
            if end_fo > 0.015:
                e_chain.append(f"fade=t=out:st={max(0.0, played_end_dur - end_fo):.3f}:d={end_fo:.3f}:alpha=1")
            e_chain.append(f"setpts=PTS+{t_end:.3f}/TB")
            fparts.append(",".join(e_chain) + f"[{end_lbl}]")
            fparts.append(
                f"[v_faded][{end_lbl}]overlay=0:0:eof_action=pass:shortest=0,"
                f"trim=duration={total_dur:.3f},format=yuv420p[v_final]"
            )
            in_idx += 1
        else:
            fparts.append(f"[{cur}]trim=duration={total_dur:.3f},format=yuv420p[v_final]")

        # Audio pipeline
        if has_audio:
            if ending_enabled:
                afade_st = max(0.0, t_end)
                afade_d = min(2.0, max(0.5, total_dur - afade_st))
                fparts.append(
                    f"[0:a]aresample=48000,afade=t=out:st={afade_st:.3f}:d={afade_d:.3f},"
                    f"apad=whole_dur={total_dur:.3f},atrim=duration={total_dur:.3f}[a_final]"
                )
            else:
                fparts.append(f"[0:a]aresample=48000[a_final]")

        filter_graph_str = ";".join(fparts)

        target_v_kbps = _compute_target_bitrate_kbps(preset, total_dur, audio_kbps=192)
        use_hw = bool(settings.get("use_hw_accel", True))
        gop_frames = max(24, int(round(fps * 2.0)))

        def run_encode(v_kbps: int, force_sw: bool = False, stage_label: str = "编码渲染中") -> Tuple[bool, str]:
            v_encoder_args: List[str]
            if use_hw and not force_sw:
                v_encoder_args = [
                    "-c:v", "h264_videotoolbox",
                    "-profile:v", "high",
                    "-g", str(gop_frames),
                    "-b:v", f"{v_kbps}k",
                    "-maxrate", f"{int(v_kbps * 1.12)}k",
                    "-bufsize", f"{int(v_kbps * 1.6)}k",
                    "-allow_sw", "1",
                ]
            else:
                v_encoder_args = [
                    "-c:v", "libx264",
                    "-preset", "medium",
                    "-profile:v", "high",
                    "-g", str(gop_frames),
                    "-b:v", f"{v_kbps}k",
                    "-maxrate", f"{int(v_kbps * 1.08)}k",
                    "-bufsize", f"{int(v_kbps * 1.4)}k",
                ]

            cmd = [
                ffmpeg, "-y",
                *inputs,
                "-filter_complex", filter_graph_str,
                "-map", "[v_final]",
            ]
            if has_audio:
                cmd.extend(["-map", "[a_final]", "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2"])
            cmd.extend([
                *v_encoder_args,
                "-pix_fmt", "yuv420p",
                "-colorspace", "bt709",
                "-color_primaries", "bt709",
                "-color_trc", "bt709",
                "-movflags", "+faststart",
                "-progress", "pipe:1",
                "-nostats",
                tmp_out,
            ])

            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            total_us = max(1.0, total_dur * 1_000_000.0)
            if proc.stdout:
                for line in proc.stdout:
                    line = line.strip()
                    if line.startswith("out_time_us="):
                        try:
                            us = float(line.split("=", 1)[1])
                            pct = min(96.0, max(5.0, 5.0 + (us / total_us) * 90.0))
                            if progress_cb:
                                progress_cb(pct, stage_label)
                        except ValueError:
                            pass
            _, stderr_txt = proc.communicate()
            return proc.returncode == 0, stderr_txt

        ok, err_txt = run_encode(target_v_kbps, force_sw=False, stage_label="硬件加速渲染中")
        if not ok:
            # Fallback to libx264 if VideoToolbox fails on unusual resolution/env
            ok, err_txt = run_encode(target_v_kbps, force_sw=True, stage_label="软编兼容渲染中")
            if not ok:
                raise RuntimeError(f"FFmpeg 渲染失败: {err_txt[-800:]}")

        # Auto-QA Check & Strict File Size Guard
        if progress_cb:
            progress_cb(97.0, "Auto-QA 体积与规格体检")

        qa = probe_media(tmp_out)
        max_mb = preset.get("max_size_mb")
        # Guard against BOTH decimal MB (macOS Finder / Amazon = 1,000,000 bytes) and binary MiB
        max_bytes = int(float(max_mb) * 1_000_000) if max_mb else 0
        if max_mb and qa["size_bytes"] >= max_bytes:
            scale_down = (max_bytes * 0.94) / max(qa["size_bytes"], 1)
            tight_kbps = max(1000, int(target_v_kbps * scale_down))
            if progress_cb:
                progress_cb(60.0, f"体积超 {max_mb}MB，自动精准降码率重压")
            ok2, err2 = run_encode(tight_kbps, force_sw=True, stage_label="精准控体积重压中")
            if not ok2:
                raise RuntimeError(f"重压控体积失败: {err2[-600:]}")
            qa = probe_media(tmp_out)

        # Inject XMP `contains-synthetic-performer` metadata if AI content detected
        should_tag_ai = bool(tag_synthetic_performer or ai_badges)
        ai_metadata: Dict[str, Any] = {
            "required": should_tag_ai,
            "applied": False,
            "verified": False,
            "tag": SYNTHETIC_TAG if should_tag_ai else "",
            "method": "none",
            "message": "未检测到 AI 标识，无需写入",
        }
        if should_tag_ai:
            if progress_cb:
                progress_cb(98.5, "写入并验证 AI 元数据标签")
            tag_res = write_synthetic_performer_tag(tmp_out, SYNTHETIC_TAG)
            ai_metadata = {
                "required": True,
                "applied": tag_res["applied"],
                "verified": tag_res["verified"],
                "tag": tag_res["tag"],
                "method": tag_res["method"],
                "message": tag_res["message"],
            }
            # Refresh file size after metadata injection
            qa = probe_media(tmp_out)

        # Atomic move to final deliverable path
        os.replace(tmp_out, final_path)

        qa_issues = []
        if qa["width"] != w or qa["height"] != h:
            qa_issues.append(f"分辨率偏差: 实际 {qa['width']}x{qa['height']} != {w}x{h}")
        if max_mb and qa["size_mb"] >= float(max_mb):
            qa_issues.append(f"体积仍超限: {qa['size_mb']}MB >= {max_mb}MB")
        if abs(qa["duration"] - total_dur) > 0.6:
            qa_issues.append(f"时长偏差: 实际 {qa['duration']}s vs 预期 {total_dur}s")
        if should_tag_ai and not ai_metadata["verified"]:
            qa_issues.append(f"AI 元数据标签写入失败: {ai_metadata['message']}")

        if progress_cb:
            if not qa_issues:
                done_stage = "QA 通过 · AI标签✓" if should_tag_ai else "QA 通过"
            else:
                done_stage = "完成（有警告）"
            progress_cb(100.0, done_stage)

        return {
            "preset_id": preset["id"],
            "name": preset["name"],
            "filename": filename,
            "output_path": final_path,
            "width": qa["width"],
            "height": qa["height"],
            "duration": qa["duration"],
            "size_mb": qa["size_mb"],
            "max_size_mb": max_mb,
            "ai_metadata": ai_metadata,
            "qa_passed": len(qa_issues) == 0,
            "qa_issues": qa_issues,
            "status": "done",
        }
    finally:
        if os.path.exists(tmp_out):
            try:
                os.unlink(tmp_out)
            except OSError:
                pass
        shutil.rmtree(tmp_dir, ignore_errors=True)


def write_qa_report_csv(output_dir: str, results: List[Dict[str, Any]]) -> str:
    report_path = os.path.join(output_dir, "Delivery_QA_Report.csv")
    with open(report_path, "w", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(["版本名称", "输出文件名", "分辨率", "时长(秒)", "体积(MB)", "体积上限(MB)", "AI元数据标签", "QA状态", "备注"])
        for r in results:
            aim = r.get("ai_metadata") or {}
            if aim.get("required"):
                ai_col = f"成功 ({aim.get('tag', '')})" if aim.get("verified") else f"失败 ({aim.get('message', '')})"
            else:
                ai_col = "无需写入"
            writer.writerow([
                r.get("name", ""),
                r.get("filename", ""),
                f"{r.get('width', '')}x{r.get('height', '')}",
                r.get("duration", ""),
                r.get("size_mb", ""),
                r.get("max_size_mb") or "不限",
                ai_col,
                "PASS" if r.get("qa_passed") else ("FAIL" if r.get("status") == "failed" else "WARN"),
                "; ".join(r.get("qa_issues", [])) or r.get("error", ""),
            ])
    return report_path
