"""FCPXML / .fcpxmld (and SRT fallback) parser.

Accurately extracts:
1. Main timeline shots (per-clip cut timestamps for per-shot vertical reframing)
2. Valid subtitle titles (filtering out zoom/effect titles with no text), exact global timestamps
   including nested Secondary Storyline (<spine>) offsets, FCP (X, Y) coordinates, alignment & font
3. Ending animation start timestamp (T_end) if present
4. AI badge overlay time ranges if present
"""

import os
import re
import xml.etree.ElementTree as ET
from fractions import Fraction
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


def parse_fcpxml_time(s: Optional[str]) -> Fraction:
    if not s:
        return Fraction(0)
    s = s.strip()
    if s.endswith("s"):
        s = s[:-1]
    if "/" in s:
        num, den = s.split("/", 1)
        return Fraction(int(num), int(den))
    return Fraction(float(s)).limit_denominator(1_000_000)


def resolve_fcpxml_path(path_str: str) -> Path:
    p = Path(path_str)
    if p.is_dir():
        info = p / "Info.fcpxml"
        if info.exists():
            return info
        for child in p.iterdir():
            if child.suffix.lower() == ".fcpxml":
                return child
    return p


def parse_srt(path: Path) -> Dict[str, Any]:
    text = path.read_text(encoding="utf-8-sig", errors="replace")
    blocks = re.split(r"\r?\n\r?\n+", text.strip())
    subtitles = []
    time_re = re.compile(
        r"(\d{1,2}):(\d{2}):(\d{2})[,.](\d{3})\s*-->\s*(\d{1,2}):(\d{2}):(\d{2})[,.](\d{3})"
    )

    def to_sec(h, m, s, ms):
        return int(h) * 3600 + int(m) * 60 + int(s) + int(ms) / 1000.0

    for blk in blocks:
        lines = [ln.strip() for ln in blk.splitlines() if ln.strip()]
        if not lines:
            continue
        m = None
        body_start = 0
        for idx, ln in enumerate(lines):
            m = time_re.search(ln)
            if m:
                body_start = idx + 1
                break
        if not m:
            continue
        st = to_sec(*m.groups()[:4])
        ed = to_sec(*m.groups()[4:])
        body = "\n".join(lines[body_start:]).strip()
        if not body:
            continue
        subtitles.append({
            "index": len(subtitles) + 1,
            "start": round(st, 3),
            "end": round(ed, 3),
            "duration": round(max(0.1, ed - st), 3),
            "fade_in": 0.0,
            "fade_out": 0.0,
            "source_text": body,
            "fcp_x": -760.0,
            "fcp_y": -415.0,
            "align": "left",
            "is_custom_pos": False,
            "font_family": "Source Han Sans CN",
            "font_size": 45.0,
        })

    return {
        "source_type": "srt",
        "project_name": path.stem,
        "fps": 25.0,
        "width": 3840,
        "height": 2160,
        "subtitles": subtitles,
        "shots": [],
        "ending_start": None,
        "ending_timing": None,
        "watermark_timing": None,
        "ai_badges": [],
    }


def parse_timeline_file(path_str: str) -> Dict[str, Any]:
    path = resolve_fcpxml_path(path_str)
    if not path.exists():
        raise FileNotFoundError(f"时间轴文件不存在: {path}")

    if path.suffix.lower() == ".srt":
        return parse_srt(path)

    tree = ET.parse(path)
    root = tree.getroot()

    # Map format IDs to resolution & fps
    formats: Dict[str, Dict[str, Any]] = {}
    for fmt in root.findall(".//resources/format"):
        fid = fmt.attrib.get("id", "")
        fd = parse_fcpxml_time(fmt.attrib.get("frameDuration"))
        fps = float(1 / fd) if fd > 0 else 25.0
        formats[fid] = {
            "width": int(fmt.attrib.get("width", 3840)),
            "height": int(fmt.attrib.get("height", 2160)),
            "fps": round(fps, 3),
        }

    project = root.find(".//project")
    project_name = project.attrib.get("name", path.stem) if project is not None else path.stem
    sequence = project.find("sequence") if project is not None else root.find(".//sequence")
    if sequence is None:
        raise ValueError("FCPXML 中未找到 <sequence> 时间线节点")

    seq_fmt = formats.get(sequence.attrib.get("format", ""), {"width": 3840, "height": 2160, "fps": 25.0})
    main_spine = sequence.find("spine")
    if main_spine is None:
        raise ValueError("FCPXML 中未找到主轨道 <spine>")

    subtitles: List[Dict[str, Any]] = []
    shots: List[Dict[str, Any]] = []
    ai_badges: List[Dict[str, float]] = []
    ending_start: Optional[float] = None
    ending_timing: Optional[Dict[str, float]] = None
    watermark_timing: Optional[Dict[str, float]] = None

    # Index Compound Clip <media id="..."> sequences so <ref-clip> shots can be expanded into real cuts
    media_spines: Dict[str, ET.Element] = {}
    for media_el in root.findall(".//resources/media"):
        mid = media_el.attrib.get("id", "")
        mseq = media_el.find("sequence")
        if mid and mseq is not None:
            msp = mseq.find("spine")
            if msp is not None:
                media_spines[mid] = msp

    # 1. Extract primary storyline shots (for per-shot vertical reframing), expanding Compound Clips (<ref-clip>),
    #    every <gap> container's upper-lane video shots, AND upper-lane B-roll cutaways inside main clips!
    shot_idx = 0
    raw_shot_spans: List[Tuple[float, float, str]] = []

    skip_upper_kw = (
        "片尾", "角标", "ai标识", "ai-标识", "调整片段", "adjustment", "自定",
        "watermark", "ending", "outro", "bgm", "music", "audio", "sfx",
        "无字幕", "解说视频",
    )
    upper_video_tags = ("asset-clip", "clip", "video", "ref-clip", "mc-clip", "sync-clip")

    def _collect_upper_video_in(
        parent_el: ET.Element,
        parent_tl: Fraction,
        parent_st: Fraction,
        win_start: Fraction,
        win_end: Fraction,
        inherited_lane: int = 0,
    ) -> List[Tuple[float, float, str, int]]:
        found: List[Tuple[float, float, str, int]] = []
        for sub_el in parent_el:
            if sub_el.attrib.get("enabled", "1") == "0":
                continue
            lane = int(sub_el.attrib.get("lane", str(inherited_lane)) or str(inherited_lane))
            if sub_el.tag == "spine" and lane > 0:
                sp_off = parse_fcpxml_time(sub_el.attrib.get("offset"))
                sp_tl = parent_tl + (sp_off - parent_st)
                found.extend(_collect_upper_video_in(sub_el, sp_tl, Fraction(0), win_start, win_end, inherited_lane=lane))
                continue
            if sub_el.tag not in upper_video_tags or lane <= 0:
                continue
            role = (sub_el.attrib.get("role") or "").lower()
            if "adjustment" in role or "audio" in role or "dialogue" in role or "music" in role or "effects" in role:
                continue
            sname = sub_el.attrib.get("name", "")
            low_n = sname.lower()
            if any(k in low_n for k in skip_upper_kw):
                continue
            s_off = parse_fcpxml_time(sub_el.attrib.get("offset"))
            s_dur = parse_fcpxml_time(sub_el.attrib.get("duration"))
            if s_dur < Fraction(1, 3):
                continue
            tl_s = max(win_start, parent_tl + (s_off - parent_st))
            tl_e = min(win_end, parent_tl + (s_off - parent_st) + s_dur)
            if tl_e - tl_s >= Fraction(1, 4):
                found.append((round(float(tl_s), 3), round(float(tl_e), 3), sname, lane))
        return found

    def _expand_span_with_upper(
        elem: ET.Element,
        tl_s: Fraction,
        clip_st: Fraction,
        clamped_s: Fraction,
        clamped_e: Fraction,
        fallback_name: str,
        is_gap: bool,
    ) -> List[Tuple[float, float, str]]:
        upper = _collect_upper_video_in(elem, tl_s, clip_st, clamped_s, clamped_e, inherited_lane=0)
        cs = round(float(clamped_s), 3)
        ce = round(float(clamped_e), 3)
        if not upper:
            return [(cs, ce, fallback_name)]
        # For a <gap>, always adopt its upper-lane video cuts; for a normal clip, split if upper B-roll creates internal cuts
        pts = sorted({cs, ce, *[s for s, _, _, _ in upper], *[e for _, e, _, _ in upper]})
        merged = [pts[0]]
        for p in pts[1:]:
            if p - merged[-1] >= 0.30:
                merged.append(p)
            else:
                merged[-1] = p
        if merged[0] > cs:
            merged[0] = cs
        if merged[-1] < ce:
            merged[-1] = ce
        if len(merged) <= 2 and not is_gap:
            return [(cs, ce, fallback_name)]
        # Prefer lowest real video lane (lane=1 camera cut) for naming
        upper.sort(key=lambda x: (x[3], x[0]))
        out: List[Tuple[float, float, str]] = []
        for a, b in zip(merged[:-1], merged[1:]):
            if b - a < 0.08:
                continue
            mid = (a + b) / 2.0
            lbl = next((n for s, e, n, _ in upper if s <= mid <= e), fallback_name)
            out.append((round(a, 3), round(b, 3), lbl))
        return out or [(cs, ce, fallback_name)]

    def _collect_spine_spans(
        spine_el: ET.Element,
        base_tl: Fraction,
        clip_start: Fraction,
        win_start: Fraction,
        win_end: Fraction,
        depth: int = 0,
    ) -> None:
        if depth > 4:
            return
        for child in spine_el:
            if child.tag not in ("asset-clip", "clip", "gap", "video", "mc-clip", "ref-clip", "sync-clip"):
                continue
            cname = child.attrib.get("name", "")
            if "片尾" in cname or "ending" in cname.lower() or "outro" in cname.lower():
                continue
            off = parse_fcpxml_time(child.attrib.get("offset"))
            dur = parse_fcpxml_time(child.attrib.get("duration"))
            if dur <= 0:
                continue
            tl_s = base_tl + (off - clip_start)
            tl_e = tl_s + dur
            clamped_s = max(win_start, tl_s)
            clamped_e = min(win_end, tl_e)
            if clamped_e - clamped_s <= Fraction(1, 20):
                continue

            # If this is a Compound Clip (<ref-clip>) referencing an internal <media><sequence><spine>, expand it!
            if child.tag == "ref-clip":
                ref_id = child.attrib.get("ref", "")
                inner_spine = media_spines.get(ref_id)
                if inner_spine is not None:
                    inner_st = parse_fcpxml_time(child.attrib.get("start"))
                    before_cnt = len(raw_shot_spans)
                    _collect_spine_spans(inner_spine, tl_s, inner_st, clamped_s, clamped_e, depth + 1)
                    if len(raw_shot_spans) > before_cnt:
                        continue

            c_st = parse_fcpxml_time(child.attrib.get("start"))
            expanded = _expand_span_with_upper(
                child, tl_s, c_st, clamped_s, clamped_e, cname, is_gap=(child.tag == "gap")
            )
            raw_shot_spans.extend(expanded)

    seq_dur = parse_fcpxml_time(sequence.attrib.get("duration"))
    max_win = seq_dur if seq_dur > 0 else Fraction(36000)
    _collect_spine_spans(main_spine, Fraction(0), Fraction(0), Fraction(0), max_win, depth=0)

    for st_s, ed_s, sname in raw_shot_spans:
        if ed_s - st_s < 0.08:
            continue
        shot_idx += 1
        shots.append({
            "id": f"shot_{shot_idx:02d}",
            "index": shot_idx,
            "name": sname or f"镜头 {shot_idx}",
            "start": st_s,
            "end": ed_s,
            "duration": round(ed_s - st_s, 3),
            "mode": "crop",        # "crop" | "fit_blur" | "lr_to_tb" | "custom_scale"
            "offset_x": 0.0,       # -1.0 (far left) .. 0.0 (center) .. +1.0 (far right)
            "scale": 1.0,
            "ratios": {
                "3:4":  {"mode": "crop", "offset_x": 0.0, "scale": 1.0},
                "9:16": {"mode": "crop", "offset_x": 0.0, "scale": 1.0},
            },
        })

    # Helper: extract FCPXML <timeMap> retiming (speed factor, source_start, reverse) on a clip
    def extract_clip_retiming(clip_elem: ET.Element, clip_start_sec: float, clip_dur_sec: float) -> Dict[str, Any]:
        tm = clip_elem.find("timeMap")
        if tm is None:
            for sub in clip_elem:
                if sub.tag in ("video", "asset-clip", "clip"):
                    tm = sub.find("timeMap")
                    if tm is not None:
                        break
        if tm is None:
            return {
                "has_timemap": False,
                "speed": 1.0,
                "source_start": round(max(0.0, clip_start_sec), 3),
                "reverse": False,
            }

        pts: List[Tuple[float, float]] = []
        for tp in tm.findall("timept"):
            t_out = float(parse_fcpxml_time(tp.attrib.get("time")))
            t_src = float(parse_fcpxml_time(tp.attrib.get("value")))
            pts.append((t_out, t_src))
        pts.sort(key=lambda x: x[0])
        if len(pts) < 2:
            return {
                "has_timemap": False,
                "speed": 1.0,
                "source_start": round(max(0.0, clip_start_sec), 3),
                "reverse": False,
            }

        def interp_src(t_q: float) -> float:
            if t_q <= pts[0][0]:
                dt0 = pts[1][0] - pts[0][0]
                if dt0 > 1e-6:
                    return pts[0][1] + (t_q - pts[0][0]) * ((pts[1][1] - pts[0][1]) / dt0)
                return pts[0][1]
            if t_q >= pts[-1][0]:
                dt1 = pts[-1][0] - pts[-2][0]
                if dt1 > 1e-6:
                    return pts[-1][1] + (t_q - pts[-1][0]) * ((pts[-1][1] - pts[-2][1]) / dt1)
                return pts[-1][1]
            for (t0, v0), (t1, v1) in zip(pts[:-1], pts[1:]):
                if t0 <= t_q <= t1 and t1 > t0:
                    ratio = (t_q - t0) / (t1 - t0)
                    return v0 + ratio * (v1 - v0)
            return pts[0][1]

        t_a = max(pts[0][0], clip_start_sec)
        t_b = min(pts[-1][0], clip_start_sec + clip_dur_sec) if clip_dur_sec > 0 else pts[-1][0]
        if t_b - t_a < 0.05:
            t_a, t_b = pts[0][0], pts[-1][0]
        v_a = interp_src(t_a)
        v_b = interp_src(t_b)
        dt = max(0.01, t_b - t_a)
        dv = v_b - v_a
        speed = abs(dv) / dt if abs(dv) > 0.01 else 1.0
        speed = max(0.1, min(10.0, speed))
        return {
            "has_timemap": True,
            "speed": round(speed, 4),
            "source_start": round(max(0.0, min(v_a, v_b)), 3),
            "reverse": dv < -0.01,
        }

    # Helper: extract opacity keyframe fade-in / fade-out durations on a <title> element
    def extract_opacity_fades(title_elem: ET.Element) -> Tuple[float, float]:
        fi, fo = 0.0, 0.0
        # Inspect <adjust-blend> opacity keyframes or <param name="opacity|不透明度"> keyframes
        candidate_params: List[ET.Element] = []
        for ab in title_elem.findall("adjust-blend"):
            for p in ab.findall(".//param"):
                candidate_params.append(p)
        for p in title_elem.findall("param"):
            pn = (p.attrib.get("name") or "").lower()
            if "opacity" in pn or "不透明" in pn:
                candidate_params.append(p)
        for p in candidate_params:
            kfs = p.findall(".//keyframe")
            if len(kfs) < 2:
                continue
            pts = []
            for k in kfs:
                try:
                    kt = float(parse_fcpxml_time(k.attrib.get("time")))
                    kv = float(k.attrib.get("value", "1").split()[0])
                    # Normalize 0..100 opacity percentage to 0..1 if needed
                    if kv > 1.5:
                        kv /= 100.0
                    pts.append((kt, kv))
                except Exception:
                    continue
            pts.sort(key=lambda x: x[0])
            if len(pts) >= 2:
                if pts[0][1] <= 0.05 and pts[1][1] >= 0.5 and pts[1][0] > pts[0][0]:
                    fi = max(fi, round(pts[1][0] - pts[0][0], 3))
                if pts[-1][1] <= 0.05 and pts[-2][1] >= 0.5 and pts[-1][0] > pts[-2][0]:
                    fo = max(fo, round(pts[-1][0] - pts[-2][0], 3))
        return fi, fo

    # 2. Recursive walk to extract subtitles, ending start, and AI badge segments with exact timestamps
    container_tags = ("asset-clip", "clip", "gap", "video", "title", "spine", "mc-clip", "ref-clip", "sync-clip")

    def walk(
        elem: ET.Element,
        parent_tl: Fraction,
        parent_start: Fraction,
        is_root_spine: bool = False,
        sib_fade_in: float = 0.0,
        sib_fade_out: float = 0.0,
    ):
        nonlocal ending_start, ending_timing, watermark_timing
        tag = elem.tag
        name = elem.attrib.get("name", "")
        is_ai_badge = "AI标识" in name or "AI-标识" in name or "ai标识" in name.lower()
        enabled = elem.attrib.get("enabled", "1")
        if enabled == "0" and not is_ai_badge:
            return

        off = parse_fcpxml_time(elem.attrib.get("offset"))
        st = parse_fcpxml_time(elem.attrib.get("start"))
        dur = parse_fcpxml_time(elem.attrib.get("duration"))

        if is_root_spine:
            tl = Fraction(0)
            cur_st = Fraction(0)
        elif elem in list(main_spine):
            tl = off
            cur_st = st
        else:
            tl = parent_tl + (off - parent_start)
            cur_st = st

        if tag == "title":
            # Only accept titles with real non-empty text (filters out Zoom In Smooth/Linear etc.)
            raw_texts = []
            for tnode in elem.findall(".//text"):
                txt = "".join(tnode.itertext()).strip()
                if txt:
                    raw_texts.append(txt)
            if raw_texts:
                full_text = "\n".join(raw_texts).strip()
                # Extract position & alignment params.
                # In FCP Basic Title, default position is (0, 0) (exact screen center) and default
                # alignment is "center". FCPXML omits <param name="位置"/> whenever a title sits at
                # screen center (0, 0), so defaulting to (0.0, 0.0) restores exact centered titles!
                fcp_x, fcp_y = 0.0, 0.0
                align: Optional[str] = None
                for p in elem.findall("param"):
                    pname = p.attrib.get("name", "")
                    pval = p.attrib.get("value", "")
                    if pname in ("位置", "Position") and pval:
                        parts = pval.split()
                        if len(parts) >= 2:
                            try:
                                fcp_x = float(parts[0])
                                fcp_y = float(parts[1])
                            except ValueError:
                                pass
                    elif pname in ("对齐", "Alignment") and pval:
                        if "1" in pval or "中" in pval or "center" in pval.lower():
                            align = "center"
                        elif "2" in pval or "右" in pval or "right" in pval.lower():
                            align = "right"
                        else:
                            align = "left"

                # Also honor Video Inspector Transform (<adjust-transform position="tx ty"/>) on <title>
                # (FCPXML transform uses height-percentage units: 100 units = 1080px -> 1 unit = 10.8px)
                adj_tf = elem.find("adjust-transform")
                if adj_tf is not None and adj_tf.attrib.get("position"):
                    tf_parts = adj_tf.attrib["position"].split()
                    if len(tf_parts) >= 2:
                        try:
                            fcp_x += float(tf_parts[0]) * 10.8
                            fcp_y += float(tf_parts[1]) * 10.8
                        except ValueError:
                            pass

                if align is None:
                    ts_align = None
                    for ts_el in elem.findall(".//text-style-def/text-style"):
                        a_attr = (ts_el.attrib.get("alignment") or "").strip().lower()
                        if a_attr in ("left", "center", "right"):
                            ts_align = a_attr
                            break
                    align = ts_align or "center"

                # Parse ALL <text-style-def> definitions and per-run <text-style ref="..."> spans
                def _norm_weight(face: str, bold_flag: str) -> str:
                    f = (face or "").strip().lower()
                    if "black" in f or "heavy" in f or "extrabold" in f or "ultra" in f:
                        return "Heavy"
                    if "semibold" in f or "demibold" in f:
                        return "SemiBold"
                    if "bold" in f:
                        return "Bold"
                    if "medium" in f:
                        return "Medium"
                    if "light" in f or "thin" in f or "extralight" in f:
                        return "Light"
                    if "regular" in f or "normal" in f or "book" in f:
                        return "Bold" if bold_flag == "1" else "Regular"
                    return "Heavy" if bold_flag == "1" else "Regular"

                style_defs: Dict[str, Dict[str, Any]] = {}
                for tsd in elem.findall(".//text-style-def"):
                    tid = tsd.attrib.get("id", "")
                    ts = tsd.find("text-style")
                    if tid and ts is not None:
                        try:
                            fs = float(ts.attrib.get("fontSize", 45.0))
                        except ValueError:
                            fs = 45.0
                        style_defs[tid] = {
                            "font": ts.attrib.get("font", "Source Han Sans CN"),
                            "font_size": fs,
                            "font_weight": _norm_weight(ts.attrib.get("fontFace", ""), ts.attrib.get("bold", "")),
                        }

                # Fallback size from <param name="大小|Size"> if text-style-def lacks fontSize
                param_size = None
                for p in elem.findall("param"):
                    if p.attrib.get("name", "") in ("大小", "Size") and p.attrib.get("value"):
                        try:
                            param_size = float(p.attrib["value"].split()[0])
                        except ValueError:
                            pass

                styled_lines: List[Tuple[str, float, str, str]] = []
                for tnode in elem.findall(".//text"):
                    runs = tnode.findall("text-style")
                    if runs:
                        for run in runs:
                            ref_id = run.attrib.get("ref", "")
                            sd = style_defs.get(ref_id, {})
                            r_font = sd.get("font", "Source Han Sans CN")
                            r_size = float(sd.get("font_size", param_size or 45.0))
                            r_weight = sd.get("font_weight", "Heavy")
                            r_txt = "".join(run.itertext())
                            for ln in r_txt.splitlines():
                                sln = ln.strip()
                                if sln:
                                    styled_lines.append((sln, r_size, r_weight, r_font))
                    else:
                        txt = "".join(tnode.itertext()).strip()
                        if txt:
                            first_sd = next(iter(style_defs.values()), {})
                            for ln in txt.splitlines():
                                sln = ln.strip()
                                if sln:
                                    styled_lines.append((
                                        sln,
                                        float(first_sd.get("font_size", param_size or 45.0)),
                                        first_sd.get("font_weight", "Heavy"),
                                        first_sd.get("font", "Source Han Sans CN"),
                                    ))

                font_family = "Source Han Sans CN"
                font_size = float(param_size or 45.0)
                font_weight = "Heavy"
                xml_secondary_style: Optional[Dict[str, Any]] = None
                if styled_lines:
                    font_size = styled_lines[0][1]
                    font_weight = styled_lines[0][2]
                    font_family = styled_lines[0][3]
                    # Detect mixed-style trailing footnote/sub-lines (e.g. 45pt Heavy headline + 40pt Regular note)
                    if len(styled_lines) >= 2:
                        last_sz = styled_lines[-1][1]
                        last_wt = styled_lines[-1][2]
                        if abs(last_sz - font_size) >= 1.5 or last_wt != font_weight:
                            tail_cnt = 0
                            for _, lsz, lwt, _ in reversed(styled_lines[1:]):
                                if abs(lsz - last_sz) < 1.5 and lwt == last_wt:
                                    tail_cnt += 1
                                else:
                                    break
                            if tail_cnt > 0:
                                xml_secondary_style = {
                                    "font_size": round(last_sz, 2),
                                    "font_weight": last_wt,
                                    "size_ratio": round(max(0.55, min(1.3, last_sz / max(10.0, font_size))), 4),
                                    "tail_line_count": tail_cnt,
                                    "primary_line_count": max(1, len(styled_lines) - tail_cnt),
                                }
                elif style_defs:
                    first_sd = next(iter(style_defs.values()))
                    font_family = first_sd["font"]
                    font_size = first_sd["font_size"]
                    font_weight = first_sd["font_weight"]

                # Determine whether this subtitle sits in a custom non-bottom region (e.g. side avoidance)
                is_custom_pos = fcp_y > -280.0

                # Combine sibling <transition> fade durations + opacity keyframe fade durations
                kf_fi, kf_fo = extract_opacity_fades(elem)
                dur_sec = float(dur)
                fade_in = max(sib_fade_in, kf_fi)
                fade_out = max(sib_fade_out, kf_fo)
                # Ensure fade_in + fade_out never exceeds subtitle duration
                if fade_in + fade_out > dur_sec and dur_sec > 0:
                    scale_f = (dur_sec * 0.95) / (fade_in + fade_out)
                    fade_in *= scale_f
                    fade_out *= scale_f

                subtitles.append({
                    "start": round(float(tl), 3),
                    "end": round(float(tl + dur), 3),
                    "duration": round(dur_sec, 3),
                    "fade_in": round(fade_in, 3),
                    "fade_out": round(fade_out, 3),
                    "source_text": full_text,
                    "fcp_x": round(fcp_x, 2),
                    "fcp_y": round(fcp_y, 2),
                    "align": align,
                    "is_custom_pos": is_custom_pos,
                    "font_family": font_family,
                    "font_size": round(font_size, 2),
                    "font_weight": font_weight,
                    "xml_secondary_style": xml_secondary_style,
                })
        elif ("片尾" in name or "ending" in name.lower() or "outro" in name.lower()) and dur > 0:
            t_val = round(float(tl), 3)
            dur_sec = round(float(dur), 3)
            kf_fi, kf_fo = extract_opacity_fades(elem)
            e_fi = round(max(sib_fade_in, kf_fi), 3)
            e_fo = round(max(sib_fade_out, kf_fo), 3)
            rt = extract_clip_retiming(elem, float(st), dur_sec)
            if ending_start is None or t_val < ending_start:
                ending_start = t_val
                ending_timing = {
                    "start": t_val,
                    "end": round(t_val + dur_sec, 3),
                    "duration": dur_sec,
                    "fade_in": e_fi,
                    "fade_out": e_fo,
                    "speed": rt["speed"],
                    "source_start": rt["source_start"],
                    "reverse": rt["reverse"],
                    "has_timemap": rt["has_timemap"],
                }
        elif ("角标" in name or "watermark" in name.lower()) and dur > 0:
            t_val = round(float(tl), 3)
            dur_sec = round(float(dur), 3)
            kf_fi, kf_fo = extract_opacity_fades(elem)
            w_fi = round(max(sib_fade_in, kf_fi), 3)
            w_fo = round(max(sib_fade_out, kf_fo), 3)
            if watermark_timing is None:
                watermark_timing = {
                    "start": t_val,
                    "end": round(t_val + dur_sec, 3),
                    "duration": dur_sec,
                    "fade_in": w_fi,
                    "fade_out": w_fo,
                }
        elif ("AI标识" in name or "AI-标识" in name or "ai标识" in name.lower()) and dur > 0:
            ai_badges.append({
                "start": round(float(tl), 3),
                "end": round(float(tl + dur), 3),
                "name": name,
            })

        children = list(elem)
        for c_idx, child in enumerate(children):
            if child.tag in container_tags:
                c_fi, c_fo = 0.0, 0.0
                # Inside any <spine>, adjacent <transition> elements immediately before/after a clip/title/video
                # represent FCP Cross Dissolve fade-in / fade-out (applies to subtitles, watermarks, and endings!).
                if tag == "spine" and child.tag in ("title", "video", "asset-clip", "clip"):
                    if c_idx > 0 and children[c_idx - 1].tag == "transition":
                        c_fi = round(float(parse_fcpxml_time(children[c_idx - 1].attrib.get("duration"))), 3)
                    if c_idx + 1 < len(children) and children[c_idx + 1].tag == "transition":
                        c_fo = round(float(parse_fcpxml_time(children[c_idx + 1].attrib.get("duration"))), 3)
                walk(child, tl, cur_st, is_root_spine=False, sib_fade_in=c_fi, sib_fade_out=c_fo)

    walk(main_spine, Fraction(0), Fraction(0), is_root_spine=True)

    # Sort subtitles chronologically and assign 1-based index
    subtitles.sort(key=lambda x: (x["start"], x["end"]))
    for i, sub in enumerate(subtitles, 1):
        sub["index"] = i

    # Merge adjacent/overlapping AI badge windows
    ai_badges.sort(key=lambda x: x["start"])

    return {
        "source_type": "fcpxml",
        "project_name": project_name,
        "fps": seq_fmt["fps"],
        "width": seq_fmt["width"],
        "height": seq_fmt["height"],
        "sequence_duration": round(float(seq_dur), 3) if seq_dur > 0 else None,
        "subtitles": subtitles,
        "shots": shots,
        "ending_start": ending_start,
        "ending_timing": ending_timing,
        "watermark_timing": watermark_timing,
        "ai_badges": ai_badges,
    }
