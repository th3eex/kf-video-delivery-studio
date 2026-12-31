"""Local HTTP JSON API server powering the native macOS desktop app (and future cross-platform shells).

Binds strictly to 127.0.0.1 on an ephemeral or configured port.
Serves:
- Static UI assets from `ui/`
- Project auto-discovery (drag-and-drop single files or a whole project folder)
- FCPXML + CSV/XLSX parsing, alignment, and 3-color risk radar analysis
- Real-time WYSIWYG single-frame preview JPEG generation
- Shot thumbnail extraction for per-shot vertical reframing
- Concurrent 12-version batch delivery job execution with live polling status
- Settings, brand asset library, and delivery history persistence
"""

import argparse
import csv
import hashlib
import json
import mimetypes
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, urlparse

from .config import (
    PROJECT_ROOT,
    THUMBS_DIR,
    WORKSPACE_ROOT,
    append_history,
    build_native_vertical_presets,
    clear_session_cache,
    default_fonts,
    default_presets,
    detect_vertical_ratio_bucket,
    discover_default_brand_assets,
    load_history,
    load_project_draft,
    load_session_cache,
    load_settings,
    save_project_draft,
    save_session_cache,
    save_settings,
)
from .fcpxml_parser import parse_timeline_file
from .layout_engine import TextMeasurer, analyze_project_risks, compute_same_band_box_pct, compute_subtitle_layout
from .logger import LOGGER, LOGS_DIR, collect_diagnostics, load_version_info
from .renderer import (
    detect_scene_shots,
    extract_shot_thumbnails,
    probe_media,
    render_preset_video,
    render_preview_frame,
    write_qa_report_csv,
)
from .subtitle_table import TARGET_LANGS, _mark_concurrent_groups, align_timeline_and_table, parse_subtitle_table
from .updater import check_for_updates, download_and_install_update
from .xmp_tagger import SYNTHETIC_TAG, has_synthetic_tag

UI_DIR = PROJECT_ROOT / "ui"
CACHE_DIR = Path(tempfile.gettempdir()) / "kf_delivery_studio_cache"
CACHE_DIR.mkdir(parents=True, exist_ok=True)


class AppState:
    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.settings = load_settings()
        self.measurer = TextMeasurer()
        self.current_project: Optional[Dict[str, Any]] = None
        self.ui_state: Dict[str, Any] = {}
        self.jobs: Dict[str, Dict[str, Any]] = {}
        self.undo_stack: List[Dict[str, Any]] = []
        self.redo_stack: List[Dict[str, Any]] = []
        self.update_status: Dict[str, Any] = {
            "state": "idle",       # idle | downloading | verifying | installing | ready_restart | error
            "progress": 0.0,
            "message": "",
            "latest": None,
            "app_bundle": "",
        }
        self.restored_from_cache: bool = False
        self.last_saved_at: str = ""
        vinfo = load_version_info()
        LOGGER.info("Startup", f"{vinfo['app_name']} v{vinfo['version']} (build {vinfo['build']}) 正在初始化")
        self._restore_last_session()

    def _snapshot_project(self, label: str = "操作") -> Optional[Dict[str, Any]]:
        if not self.current_project:
            return None
        return {
            "label": label,
            "base_name": self.current_project.get("base_name", ""),
            "ending_start": (self.current_project.get("timeline") or {}).get("ending_start"),
            "subtitles": json.loads(json.dumps(self.current_project.get("subtitles", []))),
            "shots": json.loads(json.dumps(self.current_project.get("shots", []))),
        }

    def push_undo(self, label: str = "操作") -> None:
        snap = self._snapshot_project(label)
        if not snap:
            return
        self.undo_stack.append(snap)
        if len(self.undo_stack) > 40:
            self.undo_stack.pop(0)
        self.redo_stack.clear()

    def apply_snapshot(self, snap: Dict[str, Any]) -> None:
        if not self.current_project:
            return
        self.current_project["base_name"] = snap["base_name"]
        if "timeline" in self.current_project:
            self.current_project["timeline"]["ending_start"] = snap["ending_start"]
        self.current_project["subtitles"] = snap["subtitles"]
        self.current_project["shots"] = snap["shots"]
        _mark_concurrent_groups(self.current_project["subtitles"])
        self.current_project["risk"] = analyze_project_risks(
            self.current_project["subtitles"], self.settings["fonts"], self.measurer
        )

    def undo_meta(self) -> Dict[str, Any]:
        return {
            "can_undo": len(self.undo_stack) > 0,
            "can_redo": len(self.redo_stack) > 0,
            "undo_label": self.undo_stack[-1]["label"] if self.undo_stack else "",
            "redo_label": self.redo_stack[-1]["label"] if self.redo_stack else "",
        }

    def _restore_last_session(self) -> None:
        """Instant (<20ms) session restore without blocking startup on FFmpeg or font subprocesses."""
        cached = load_session_cache()
        if not cached:
            return
        self.ui_state = cached.get("ui_state") or {}
        proj = cached.get("project")
        if not proj:
            return
        vpath = (proj.get("video") or {}).get("path", "")
        tpath = (proj.get("timeline") or {}).get("path", "")
        bpath = (proj.get("table") or {}).get("path", "")
        if vpath and tpath and bpath and os.path.exists(vpath) and os.path.exists(tpath) and os.path.exists(bpath):
            dkey = proj.get("draft_key") or compute_draft_key(vpath, tpath, bpath)
            proj["draft_key"] = dkey
            thumb_dir = str(THUMBS_DIR / dkey)
            missing_thumbs = False
            for sh in proj.get("shots", []):
                tp = os.path.join(thumb_dir, f"{sh['id']}.jpg")
                if os.path.exists(tp):
                    sh["thumb_url"] = f"/api/file?path={tp}"
                else:
                    missing_thumbs = True
            # Reuse cached risk immediately; recompute if missing or layout engine upgraded
            if not proj.get("risk") or proj.get("risk", {}).get("layout_engine_ver") != 2:
                proj["risk"] = analyze_project_risks(proj.get("subtitles", []), self.settings["fonts"], self.measurer)
            self.current_project = proj
            self.restored_from_cache = True
            self.last_saved_at = cached.get("saved_at", "")
            # Backfill any missing thumbnails asynchronously so app opens instantly!
            if missing_thumbs:
                def _bg_thumbs():
                    thumbs = extract_shot_thumbnails(vpath, proj.get("shots", []), thumb_dir)
                    with self.lock:
                        if self.current_project and self.current_project.get("draft_key") == dkey:
                            for sh in self.current_project.get("shots", []):
                                if sh["id"] in thumbs:
                                    sh["thumb_url"] = f"/api/file?path={thumbs[sh['id']]}"
                threading.Thread(target=_bg_thumbs, daemon=True).start()

    def persist_session(self) -> str:
        with self.lock:
            now_str = datetime.now().strftime("%H:%M:%S")
            self.last_saved_at = now_str
            payload = {
                "saved_at": now_str,
                "ui_state": self.ui_state,
                "project": self.current_project,
            }
            save_session_cache(payload)
            if self.current_project and self.current_project.get("draft_key"):
                save_project_draft(
                    self.current_project["draft_key"],
                    {
                        "saved_at": now_str,
                        "base_name": self.current_project.get("base_name"),
                        "ending_start": (self.current_project.get("timeline") or {}).get("ending_start"),
                        "subtitles": [
                            {
                                "id": s["id"],
                                "enabled": s.get("enabled", True),
                                "start": s["start"],
                                "end": s["end"],
                                "duration": s["duration"],
                                "fade_in": s.get("fade_in", 0.0),
                                "fade_out": s.get("fade_out", 0.0),
                                "overrides": s.get("overrides", {}),
                            }
                            for s in self.current_project.get("subtitles", [])
                        ],
                        "shots": [
                            {
                                "id": sh["id"],
                                "mode": sh.get("mode", "crop"),
                                "offset_x": sh.get("offset_x", 0.0),
                                "scale": sh.get("scale", 1.0),
                            }
                            for sh in self.current_project.get("shots", [])
                        ],
                    },
                )
            return now_str


STATE = AppState()


def compute_draft_key(video_path: str, timeline_path: str, table_path: str) -> str:
    raw = f"{os.path.abspath(video_path)}|{os.path.abspath(timeline_path)}|{os.path.abspath(table_path)}"
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]


def auto_detect_inputs(paths: List[str]) -> Dict[str, str]:
    """Classify dropped files or scan a dropped folder to find (video, fcpxml, subtitle_table)."""
    found = {"video": "", "timeline": "", "table": ""}
    video_cands: List[Tuple[int, str]] = []

    def inspect_path(p: Path, depth: int = 0) -> None:
        if p.name.startswith("."):
            return
        low = p.name.lower()
        if p.is_dir():
            if low.endswith(".fcpxmld"):
                if not found["timeline"]:
                    found["timeline"] = str(p)
                return
            if depth >= 3:
                return
            for child in sorted(p.iterdir()):
                inspect_path(child, depth + 1)
            return

        ext = p.suffix.lower()
        if ext in (".fcpxml", ".srt"):
            if not found["timeline"] or ext == ".fcpxml":
                found["timeline"] = str(p)
        elif ext in (".xlsx", ".xlsm", ".csv"):
            if "qa_report" not in low:
                found["table"] = str(p)
        elif ext in (".mp4", ".mov", ".m4v", ".mkv"):
            # Skip brand ending videos and already-delivered labeled outputs
            if "片尾" in p.name or "角标" in p.name:
                return
            score = 0
            if "无字幕" in p.name or "clean" in low or "master" in low:
                score += 100
            if "(cn)" not in low and "(us)" not in low and "(de)" not in low and "b2b" not in low and "tiktok" not in low:
                score += 20
            score += int(p.stat().st_size / (1024 * 1024))
            video_cands.append((score, str(p)))

    for raw in paths:
        if raw and os.path.exists(raw):
            inspect_path(Path(raw), 0)

    if video_cands:
        video_cands.sort(key=lambda x: x[0], reverse=True)
        found["video"] = video_cands[0][1]

    return found


def derive_base_name(video_path: str, sku: str = "", xml_project_name: str = "") -> str:
    stem = Path(video_path).stem if video_path else xml_project_name
    # Strip trailing '(无字幕)', '(CN)', etc. to match benchmark `{base}(US).mp4`
    cleaned = re.sub(r"[（(]\s*(无字幕|CN|US|DE|JP|ES|IT|FR|Master|Clean)\s*[)）]\s*$", "", stem, flags=re.I).strip()
    if cleaned:
        return cleaned
    return sku or stem or "KF_Video"


def load_project_bundle(video_path: str, timeline_path: str, table_path: str, force_fresh: bool = False) -> Dict[str, Any]:
    if not video_path or not os.path.exists(video_path):
        raise ValueError("请提供有效的 4K 无字幕母版视频")
    if not timeline_path or not os.path.exists(timeline_path):
        raise ValueError("请提供有效的 FCPXML / .fcpxmld（或 SRT）时间轴文件")
    if not table_path or not os.path.exists(table_path):
        raise ValueError("请提供有效的字幕需求表（.csv / .xlsx）")

    video_info = probe_media(video_path)
    tl_info = parse_timeline_file(timeline_path)
    tbl_info = parse_subtitle_table(table_path)

    aligned_subs, align_warnings = align_timeline_and_table(tl_info["subtitles"], tbl_info["entries"])

    # Auto-detect native vertical master vs standard 16:9 landscape master
    is_native_vertical = int(video_info.get("height", 0)) > int(video_info.get("width", 0))
    project_mode = "vertical_native" if is_native_vertical else "landscape_12"
    native_ratio = detect_vertical_ratio_bucket(video_info["width"], video_info["height"]) if is_native_vertical else "16:9"
    vertical_presets = (
        build_native_vertical_presets(video_info["width"], video_info["height"], watermark_enabled=True, ending_enabled=True)
        if is_native_vertical else []
    )

    # Clip shots cleanly to master video duration
    src_dur = video_info["duration"]
    shots = []
    for sh in tl_info.get("shots", []):
        if sh["start"] >= src_dur - 0.05:
            continue
        sh_copy = dict(sh)
        sh_copy["end"] = round(min(src_dur, sh["end"]), 3)
        sh_copy["duration"] = round(max(0.05, sh_copy["end"] - sh_copy["start"]), 3)
        shots.append(sh_copy)
    if (not is_native_vertical) and len(shots) <= 1 and src_dur >= 4.0:
        # Landscape FCPXML had only a single flattened video clip (or SRT mode): auto-detect visual scene cuts!
        auto_shots = detect_scene_shots(video_path, src_dur, max_end=tl_info.get("ending_start"))
        if len(auto_shots) >= 2:
            LOGGER.info("Parser", f"FCPXML 仅含单个整段镜头，已自动通过画面转场检测切分为 {len(auto_shots)} 个镜头")
            shots = auto_shots
    if not shots:
        shots = [{
            "id": "shot_01",
            "index": 1,
            "name": "全片",
            "start": 0.0,
            "end": src_dur,
            "duration": src_dur,
            "mode": "crop",
            "offset_x": 0.0,
            "scale": 1.0,
        }]

    # Extract shot thumbnails into persistent THUMBS_DIR (reused instantaneously across restarts!)
    proj_id = uuid.uuid4().hex[:10]
    draft_key = compute_draft_key(video_path, timeline_path, table_path)
    thumb_dir = str(THUMBS_DIR / draft_key)

    existing_draft = None if force_fresh else load_project_draft(draft_key)
    draft_restored = False

    if existing_draft:
        # Restore per-project saved subtitle overrides, timing edits, enabled flags & per-shot reframe modes
        saved_subs = {s["id"]: s for s in existing_draft.get("subtitles", [])}
        for sub in aligned_subs:
            sv = saved_subs.get(sub["id"])
            if sv:
                sub["enabled"] = sv.get("enabled", True)
                sub["start"] = sv.get("start", sub["start"])
                sub["end"] = sv.get("end", sub["end"])
                sub["duration"] = sv.get("duration", sub["duration"])
                if "fade_in" in sv:
                    sub["fade_in"] = sv["fade_in"]
                if "fade_out" in sv:
                    sub["fade_out"] = sv["fade_out"]
                sub["overrides"] = sv.get("overrides", {})
        saved_shot_list = existing_draft.get("shots", [])
        if len(saved_shot_list) > 1 and len(saved_shot_list) == len(shots):
            saved_shots = {sh["id"]: sh for sh in saved_shot_list}
            for sh in shots:
                sv = saved_shots.get(sh["id"])
                if sv:
                    sh["mode"] = sv.get("mode", sh["mode"])
                    sh["offset_x"] = sv.get("offset_x", sh["offset_x"])
                    sh["scale"] = sv.get("scale", sh["scale"])
                    if isinstance(sv.get("ratios"), dict):
                        sh["ratios"] = json.loads(json.dumps(sv["ratios"]))
                    else:
                        base_r = {"mode": sh["mode"], "offset_x": sh["offset_x"], "scale": sh["scale"]}
                        sh["ratios"] = {"3:4": dict(base_r), "9:16": dict(base_r)}
        elif len(saved_shot_list) > 1 and len(shots) <= 1:
            # Preserve user's custom manually-split or previously detected shots when XML had only 1 clip
            shots = [dict(sh) for sh in saved_shot_list]
        if existing_draft.get("ending_start") is not None:
            tl_info["ending_start"] = existing_draft["ending_start"]
        _mark_concurrent_groups(aligned_subs)
        draft_restored = True

    thumbs = extract_shot_thumbnails(video_path, shots, thumb_dir)
    for sh in shots:
        sh["thumb_url"] = f"/api/file?path={thumbs[sh['id']]}" if sh["id"] in thumbs else ""

    risk = analyze_project_risks(aligned_subs, STATE.settings["fonts"], STATE.measurer)
    base_name = (existing_draft.get("base_name") if existing_draft and existing_draft.get("base_name") else None) or derive_base_name(video_path, tbl_info.get("sku", ""), tl_info.get("project_name", ""))
    source_has_ai_tag = has_synthetic_tag(video_path)
    has_ai_content = bool(tl_info["ai_badges"]) or source_has_ai_tag

    project = {
        "project_id": proj_id,
        "draft_key": draft_key,
        "draft_restored": draft_restored,
        "project_mode": project_mode,
        "native_ratio": native_ratio,
        "vertical_presets": vertical_presets,
        "base_name": base_name,
        "sku": tbl_info.get("sku", ""),
        "product_summary": tbl_info.get("product_summary", ""),
        "has_ai_content": has_ai_content,
        "source_has_ai_tag": source_has_ai_tag,
        "ai_tag_name": SYNTHETIC_TAG,
        "video": video_info,
        "timeline": {
            "path": timeline_path,
            "source_type": tl_info["source_type"],
            "project_name": tl_info["project_name"],
            "fps": tl_info["fps"],
            "ending_start": tl_info["ending_start"],
            "ending_timing": tl_info.get("ending_timing"),
            "watermark_timing": tl_info.get("watermark_timing"),
            "ai_badges": tl_info["ai_badges"],
        },
        "table": {
            "path": table_path,
            "header_row": tbl_info["header_row"],
            "detected_langs": tbl_info["detected_langs"],
            "entry_count": len(tbl_info["entries"]),
        },
        "subtitles": aligned_subs,
        "shots": shots,
        "align_warnings": align_warnings,
        "risk": risk,
    }
    with STATE.lock:
        STATE.current_project = project
        STATE.undo_stack.clear()
        STATE.redo_stack.clear()
        STATE.persist_session()
    LOGGER.info(
        "Project",
        f"加载项目「{base_name}」完成 | {video_info['width']}x{video_info['height']} {video_info['fps']}fps {video_info['duration']}s | "
        f"字幕 {len(aligned_subs)} 条 | 镜头 {len(shots)} 个 | AI标识={has_ai_content} | fresh={force_fresh}",
    )
    for w in align_warnings:
        LOGGER.warn("Align", w)
    return project


def start_batch_job(
    preset_ids: List[str],
    output_dir: Optional[str] = None,
    base_name: Optional[str] = None,
    vertical_watermark: bool = True,
    vertical_ending: bool = True,
) -> Dict[str, Any]:
    with STATE.lock:
        proj = STATE.current_project
        if not proj:
            raise ValueError("尚未加载项目素材，请先拖入母版、FCPXML 与字幕表")
        settings = json.loads(json.dumps(STATE.settings))

    if proj.get("project_mode") == "vertical_native":
        pool = build_native_vertical_presets(
            proj["video"]["width"],
            proj["video"]["height"],
            watermark_enabled=bool(vertical_watermark),
            ending_enabled=bool(vertical_ending),
        )
        selected = [p for p in pool if p["id"] in preset_ids]
    else:
        selected = [p for p in settings["presets"] if p["id"] in preset_ids]
    if not selected:
        raise ValueError("请至少勾选 1 个交付版本")

    final_base = (base_name or proj["base_name"]).strip() or "KF_Video"
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    root_out = output_dir or settings.get("output_root") or str(WORKSPACE_ROOT / "交付输出")
    job_out_dir = os.path.join(root_out, f"{final_base}_{stamp}")
    os.makedirs(job_out_dir, exist_ok=True)

    job_id = uuid.uuid4().hex[:10]
    tasks = {}
    for p in selected:
        tasks[p["id"]] = {
            "preset_id": p["id"],
            "code": p["code"],
            "name": p["name"],
            "resolution": f"{p['width']}x{p['height']}",
            "max_size_mb": p.get("max_size_mb"),
            "status": "pending",
            "progress": 0.0,
            "stage": "等待排队",
            "size_mb": None,
            "duration": None,
            "ai_metadata": None,
            "qa_passed": None,
            "qa_issues": [],
            "output_path": "",
            "error": "",
        }

    job = {
        "job_id": job_id,
        "project_id": proj["project_id"],
        "base_name": final_base,
        "output_dir": job_out_dir,
        "created_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "finished_at": None,
        "status": "running",
        "total": len(selected),
        "completed": 0,
        "failed": 0,
        "ai_tag_required": bool(proj.get("has_ai_content", False)),
        "ai_tag_verified_count": 0,
        "ai_tag_failed_count": 0,
        "report_path": "",
        "tasks": tasks,
        "task_order": [p["id"] for p in selected],
    }

    with STATE.lock:
        STATE.jobs[job_id] = job

    # Snapshot immutable inputs for background worker pool
    snap_proj = json.loads(json.dumps(proj))

    def run_pool():
        max_workers = max(1, min(4, int(settings.get("concurrency", 2))))
        LOGGER.info("Render", f"开始批量任务 [{job_id}] 共 {len(selected)} 个版本（并发={max_workers}），输出目录: {job_out_dir}")
        results_list = []

        def worker(preset_obj: Dict[str, Any]):
            pid = preset_obj["id"]
            with STATE.lock:
                job["tasks"][pid]["status"] = "running"
                job["tasks"][pid]["stage"] = "准备渲染"
            t_start = time.time()
            LOGGER.info("Render", f"[{preset_obj['code']}] 开始渲染 {preset_obj['width']}x{preset_obj['height']} ({preset_obj['lang']})")

            def on_prog(pct: float, stage: str):
                with STATE.lock:
                    job["tasks"][pid]["progress"] = round(pct, 1)
                    job["tasks"][pid]["stage"] = stage

            try:
                res = render_preset_video(
                    video_path=snap_proj["video"]["path"],
                    video_info=snap_proj["video"],
                    preset=preset_obj,
                    base_name=final_base,
                    output_dir=job_out_dir,
                    subtitles=snap_proj["subtitles"],
                    shots=snap_proj["shots"],
                    ending_start=snap_proj["timeline"]["ending_start"],
                    ai_badges=snap_proj["timeline"]["ai_badges"],
                    settings=settings,
                    progress_cb=on_prog,
                    tag_synthetic_performer=bool(snap_proj.get("has_ai_content", False)),
                    watermark_timing=snap_proj["timeline"].get("watermark_timing"),
                    ending_timing=snap_proj["timeline"].get("ending_timing"),
                )
                elapsed = time.time() - t_start
                aim = res.get("ai_metadata") or {}
                ai_note = f" | AI标签={'成功' if aim.get('verified') else '失败'}" if aim.get("required") else ""
                LOGGER.info(
                    "Render",
                    f"[{preset_obj['code']}] 完成 ({elapsed:.1f}s) -> {res['filename']} | {res['size_mb']}MB | QA={'PASS' if res['qa_passed'] else 'WARN'}{ai_note}",
                )
                with STATE.lock:
                    job["tasks"][pid].update({
                        "status": "done",
                        "progress": 100.0,
                        "stage": ("QA 通过" if res["qa_passed"] else "完成（注意警告）"),
                        "size_mb": res["size_mb"],
                        "duration": res["duration"],
                        "ai_metadata": aim,
                        "qa_passed": res["qa_passed"],
                        "qa_issues": res["qa_issues"],
                        "output_path": res["output_path"],
                    })
                    job["completed"] += 1
                    if aim.get("required"):
                        if aim.get("verified"):
                            job["ai_tag_verified_count"] += 1
                        else:
                            job["ai_tag_failed_count"] += 1
                return res
            except Exception as e:
                LOGGER.error("Render", f"[{preset_obj['code']}] 渲染失败: {e}")
                with STATE.lock:
                    job["tasks"][pid].update({
                        "status": "failed",
                        "stage": "渲染失败",
                        "error": str(e),
                    })
                    job["failed"] += 1
                return {
                    "preset_id": pid,
                    "name": preset_obj["name"],
                    "filename": preset_obj["filename_pattern"].replace("{base}", final_base),
                    "status": "failed",
                    "qa_passed": False,
                    "error": str(e),
                }

        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            futs = [pool.submit(worker, p) for p in selected]
            for fut in futs:
                results_list.append(fut.result())

        report_path = write_qa_report_csv(job_out_dir, results_list)
        with STATE.lock:
            job["report_path"] = report_path
            job["finished_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            job["status"] = "done" if job["failed"] == 0 else "done_with_errors"
            append_history({
                "job_id": job_id,
                "base_name": final_base,
                "created_at": job["created_at"],
                "finished_at": job["finished_at"],
                "output_dir": job_out_dir,
                "report_path": report_path,
                "total": job["total"],
                "completed": job["completed"],
                "failed": job["failed"],
                "status": job["status"],
                "tasks": [job["tasks"][pid] for pid in job["task_order"]],
            })

    threading.Thread(target=run_pool, daemon=True).start()
    return job


class StudioHandler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:
        pass

    def _send_json(self, obj: Any, status: int = 200) -> None:
        raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    def _read_json(self) -> Dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0"))
        if length <= 0:
            return {}
        return json.loads(self.rfile.read(length).decode("utf-8"))

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        p = parsed.path
        qs = parse_qs(parsed.query)

        try:
            if p == "/api/health":
                self._send_json({"ok": True, "workspace": str(WORKSPACE_ROOT)})
                return

            if p == "/api/bootstrap":
                # Also detect if sample test folder exists for 1-click demo load
                sample_dir = WORKSPACE_ROOT / "测试"
                sample_paths = auto_detect_inputs([str(sample_dir)]) if sample_dir.exists() else {}
                with STATE.lock:
                    self._send_json({
                        "version_info": load_version_info(),
                        "settings": STATE.settings,
                        "project": STATE.current_project,
                        "ui_state": STATE.ui_state,
                        "undo": STATE.undo_meta(),
                        "restored_from_cache": STATE.restored_from_cache,
                        "last_saved_at": STATE.last_saved_at,
                        "history": load_history(),
                        "sample_detected": sample_paths,
                    })
                return

            if p == "/api/logs":
                level = qs.get("level", ["ALL"])[0]
                kw = qs.get("q", [""])[0]
                limit = int(qs.get("limit", ["400"])[0])
                self._send_json({
                    "logs": LOGGER.query(level=level, keyword=kw, limit=limit),
                    "log_file": LOGGER.current_log_path(),
                    "logs_dir": str(LOGS_DIR),
                })
                return

            if p == "/api/diagnostics":
                self._send_json(collect_diagnostics())
                return

            if p == "/api/update/status":
                with STATE.lock:
                    self._send_json(STATE.update_status)
                return

            if p == "/api/project":
                with STATE.lock:
                    self._send_json({"project": STATE.current_project})
                return

            if p == "/api/jobs":
                jid = qs.get("job_id", [""])[0]
                with STATE.lock:
                    if jid and jid in STATE.jobs:
                        self._send_json({"job": STATE.jobs[jid]})
                    else:
                        self._send_json({"jobs": list(STATE.jobs.values())})
                return

            if p == "/api/history":
                self._send_json({"history": load_history()})
                return

            if p == "/api/file":
                fpath = qs.get("path", [""])[0]
                if not fpath or not os.path.isfile(fpath):
                    self.send_error(HTTPStatus.NOT_FOUND)
                    return
                ctype, _ = mimetypes.guess_type(fpath)
                data = Path(fpath).read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", ctype or "application/octet-stream")
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "no-cache")
                self.end_headers()
                self.wfile.write(data)
                return

            # Serve static UI files
            rel = "index.html" if p in ("/", "") else p.lstrip("/")
            file_path = (UI_DIR / rel).resolve()
            if not str(file_path).startswith(str(UI_DIR.resolve())) or not file_path.is_file():
                self.send_error(HTTPStatus.NOT_FOUND)
                return
            ctype, _ = mimetypes.guess_type(str(file_path))
            data = file_path.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", ctype or "application/octet-stream")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)
        except Exception as e:
            self._send_json({"error": str(e)}, status=500)

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        p = parsed.path

        try:
            body = self._read_json()

            if p == "/api/detect-inputs":
                paths = body.get("paths", [])
                detected = auto_detect_inputs(paths)
                self._send_json({"detected": detected})
                return

            if p == "/api/project/load":
                proj = load_project_bundle(
                    body.get("video", ""),
                    body.get("timeline", ""),
                    body.get("table", ""),
                    force_fresh=bool(body.get("force_fresh", False)),
                )
                self._send_json({"project": proj, "undo": STATE.undo_meta()})
                return

            if p == "/api/project/update-subtitle":
                with STATE.lock:
                    proj = STATE.current_project
                    if not proj:
                        raise ValueError("尚未加载项目")
                    sub_id = body.get("sub_id")
                    raw_sub_ids = body.get("sub_ids")
                    if isinstance(raw_sub_ids, list) and raw_sub_ids:
                        target_sub_ids = set(str(x) for x in raw_sub_ids if x)
                    elif sub_id:
                        target_sub_ids = {str(sub_id)}
                    else:
                        target_sub_ids = set()
                    is_batch = len(target_sub_ids) > 1
                    lang = body.get("lang")
                    ratio = body.get("ratio") or "16:9"
                    sync_all = bool(body.get("sync_layout_all_langs", False))
                    apply_font_all = bool(body.get("apply_font_scale_to_lang", False))
                    font_scale = body.get("font_scale")
                    target_langs = TARGET_LANGS if sync_all else [lang]

                    def ensure_ratio_layout(sub_obj: Dict[str, Any], lg_key: str, target_ratio: Optional[str] = None) -> Dict[str, Any]:
                        r_key = target_ratio or ratio
                        ov = sub_obj.setdefault("overrides", {}).setdefault(lg_key, {})
                        if "layouts" not in ov or not isinstance(ov.get("layouts"), dict):
                            # Migrate any legacy flat layout keys strictly into 16:9 bucket
                            leg = {}
                            for lk in ("snap_preset", "offset_x_pct", "offset_y_pct", "font_scale", "align", "follow_16x9"):
                                if lk in ov:
                                    leg[lk] = ov.pop(lk)
                            ov["layouts"] = {"16:9": leg} if leg else {}
                        return ov["layouts"].setdefault(r_key, {})

                    # Build concise human-readable label for Undo button tooltip
                    batch_prefix = f"批量({len(target_sub_ids)}条) " if is_batch else ""
                    if body.get("reset"):
                        undo_lbl = f"{batch_prefix}重置 {ratio} 排版 ({lang})"
                    elif "text" in body:
                        undo_lbl = f"编辑字幕文案 ({lang})"
                    elif "free_x" in body or "free_y" in body:
                        undo_lbl = f"{batch_prefix}{ratio} 点图自由定位"
                    elif "follow_16x9" in body:
                        undo_lbl = f"{batch_prefix}{'开启' if body.get('follow_16x9') else '关闭'}跟随 16:9 位置与比例"
                    elif "snap_preset" in body:
                        undo_lbl = f"{batch_prefix}{ratio} 贴齐安全框"
                    elif "align" in body:
                        undo_lbl = f"{batch_prefix}{ratio} 调整文字对齐"
                    elif "enabled" in body:
                        undo_lbl = f"{batch_prefix}切换字幕启用状态"
                    elif "start" in body or "end" in body:
                        undo_lbl = "调整字幕入出点"
                    elif "fade_in" in body or "fade_out" in body:
                        undo_lbl = f"{batch_prefix}调整字幕淡入淡出"
                    elif apply_font_all:
                        undo_lbl = f"{ratio} 批量调整字号"
                    else:
                        undo_lbl = f"{batch_prefix}微调 {ratio} 字幕排版"
                    STATE.push_undo(undo_lbl)

                    # Strictly ONE-WAY vertical inheritance: 3:4 -> 9:16!
                    # Editing in 3:4 can propagate to 9:16; editing in 9:16 NEVER modifies 3:4.
                    sync_vert_ratios = bool(body.get("sync_vertical_ratios", False)) and ratio == "3:4"
                    target_ratios = ["3:4", "9:16"] if sync_vert_ratios else [ratio]

                    for sub in proj["subtitles"]:
                        if apply_font_all and font_scale is not None:
                            for lg in target_langs:
                                for r_item in target_ratios:
                                    rl = ensure_ratio_layout(sub, lg, r_item)
                                    rl["font_scale"] = float(font_scale)
                        if sub["id"] in target_sub_ids:
                            if "enabled" in body:
                                sub["enabled"] = bool(body["enabled"])
                            if not is_batch and "start" in body and body["start"] is not None:
                                sub["start"] = round(max(0.0, float(body["start"])), 3)
                            if not is_batch and "end" in body and body["end"] is not None:
                                sub["end"] = round(max(sub["start"] + 0.05, float(body["end"])), 3)
                                sub["duration"] = round(sub["end"] - sub["start"], 3)
                            if "fade_in" in body and body["fade_in"] is not None:
                                sub["fade_in"] = round(max(0.0, float(body["fade_in"])), 3)
                            if "fade_out" in body and body["fade_out"] is not None:
                                sub["fade_out"] = round(max(0.0, float(body["fade_out"])), 3)
                            if body.get("reset"):
                                # Reset layout for target_ratios (3:4 -> optionally 9:16; 9:16 NEVER touches 3:4)
                                for lg in target_langs:
                                    ov = sub.get("overrides", {}).get(lg)
                                    if isinstance(ov, dict):
                                        if isinstance(ov.get("layouts"), dict):
                                            for r_item in target_ratios:
                                                ov["layouts"].pop(r_item, None)
                                        elif ratio == "16:9":
                                            for lk in ("snap_preset", "offset_x_pct", "offset_y_pct", "font_scale", "align", "follow_16x9"):
                                                ov.pop(lk, None)
                                        if (not is_batch) and lg == lang:
                                            ov.pop("text", None)
                            else:
                                # Text edits stay on single active subtitle & language
                                if (not is_batch) and "text" in body:
                                    sub.setdefault("overrides", {}).setdefault(lang, {})["text"] = body["text"]
                                # Layout changes (snap, alignment, offsets, font scale, follow_16x9, free_x/y) are strictly isolated per ratio!
                                layout_keys = (
                                    "font_scale", "offset_x_pct", "offset_y_pct", "snap_preset", "align",
                                    "follow_16x9", "free_x", "free_y", "free_anchor", "free_max_w_pct",
                                )
                                if any(k in body for k in layout_keys):
                                    for lg in target_langs:
                                        for r_item in target_ratios:
                                            rl = ensure_ratio_layout(sub, lg, r_item)
                                            if "free_x" in body and body["free_x"] is not None:
                                                rl["free_x"] = round(max(0.01, min(0.99, float(body["free_x"]))), 4)
                                                rl.pop("follow_16x9", None)
                                                rl["snap_preset"] = ""
                                            if "free_y" in body and body["free_y"] is not None:
                                                rl["free_y"] = round(max(0.01, min(0.99, float(body["free_y"]))), 4)
                                                rl.pop("follow_16x9", None)
                                                rl["snap_preset"] = ""
                                            if "free_anchor" in body:
                                                if body["free_anchor"]:
                                                    rl["free_anchor"] = str(body["free_anchor"])
                                                else:
                                                    rl.pop("free_anchor", None)
                                            if "free_max_w_pct" in body:
                                                if body["free_max_w_pct"]:
                                                    rl["free_max_w_pct"] = float(body["free_max_w_pct"])
                                                else:
                                                    rl.pop("free_max_w_pct", None)
                                            if "follow_16x9" in body:
                                                en = bool(body["follow_16x9"])
                                                if en:
                                                    rl["follow_16x9"] = True
                                                    rl["snap_preset"] = ""
                                                    rl["offset_x_pct"] = 0.0
                                                    rl["offset_y_pct"] = 0.0
                                                    rl["font_scale"] = 1.0
                                                    rl.pop("align", None)
                                                    rl.pop("free_x", None)
                                                    rl.pop("free_y", None)
                                                    rl.pop("free_anchor", None)
                                                    rl.pop("free_max_w_pct", None)
                                                else:
                                                    rl.pop("follow_16x9", None)
                                            if font_scale is not None:
                                                rl["font_scale"] = float(font_scale)
                                            if "offset_x_pct" in body:
                                                rl["offset_x_pct"] = float(body["offset_x_pct"])
                                            if "offset_y_pct" in body:
                                                rl["offset_y_pct"] = float(body["offset_y_pct"])
                                            if "snap_preset" in body:
                                                rl["snap_preset"] = body["snap_preset"] or ""
                                                if body["snap_preset"]:
                                                    rl.pop("follow_16x9", None)
                                                    rl.pop("free_x", None)
                                                    rl.pop("free_y", None)
                                                    rl.pop("free_anchor", None)
                                                    rl.pop("free_max_w_pct", None)
                                                if "align" not in body:
                                                    rl.pop("align", None)
                                            if "align" in body:
                                                al_v = str(body["align"] or "").strip().lower()
                                                if al_v in ("left", "center", "right"):
                                                    rl["align"] = al_v
                                                else:
                                                    rl.pop("align", None)
                    _mark_concurrent_groups(proj["subtitles"])
                    proj["risk"] = analyze_project_risks(proj["subtitles"], STATE.settings["fonts"], STATE.measurer)
                    saved_at = STATE.persist_session()
                    self._send_json({"project": proj, "saved_at": saved_at, "undo": STATE.undo_meta()})
                return

            if p == "/api/project/snap-all-safe":
                with STATE.lock:
                    proj = STATE.current_project
                    if not proj:
                        raise ValueError("尚未加载项目")
                    ratio = body.get("ratio") or "16:9"
                    STATE.push_undo(f"{ratio} 全片对齐安全框")
                    for sub in proj["subtitles"]:
                        if ratio == "16:9":
                            fx, fy = float(sub["fcp_x"]), float(sub["fcp_y"])
                            al = sub.get("align", "left")
                            is_bot = fy <= -220.0
                            is_top = fy >= 220.0
                            if al == "right" or fx > 260.0:
                                snap = "bottom-right" if is_bot else ("top-right" if is_top else "middle-right")
                            elif al == "center" and abs(fx) <= 200.0:
                                snap = "bottom-center" if is_bot else ("top-center" if is_top else "center")
                            else:
                                snap = "bottom-left" if is_bot else ("top-left" if is_top else "middle-left")
                        else:
                            # Vertical ratios default cleanly to top-center safe frame
                            snap = "top-center"
                        for lg in TARGET_LANGS:
                            ov = sub.setdefault("overrides", {}).setdefault(lg, {})
                            if "layouts" not in ov or not isinstance(ov.get("layouts"), dict):
                                leg = {}
                                for lk in ("snap_preset", "offset_x_pct", "offset_y_pct", "font_scale", "align"):
                                    if lk in ov:
                                        leg[lk] = ov.pop(lk)
                                ov["layouts"] = {"16:9": leg} if leg else {}
                            rl = ov["layouts"].setdefault(ratio, {})
                            rl["snap_preset"] = snap
                            rl["offset_x_pct"] = 0.0
                            rl["offset_y_pct"] = 0.0
                    proj["risk"] = analyze_project_risks(proj["subtitles"], STATE.settings["fonts"], STATE.measurer)
                    saved_at = STATE.persist_session()
                    self._send_json({"project": proj, "saved_at": saved_at, "undo": STATE.undo_meta()})
                return

            if p == "/api/project/update-shot":
                with STATE.lock:
                    proj = STATE.current_project
                    if not proj:
                        raise ValueError("尚未加载项目")
                    raw_ids = body.get("shot_ids")
                    if isinstance(raw_ids, list) and raw_ids:
                        target_ids = {str(x) for x in raw_ids}
                    elif body.get("shot_id"):
                        target_ids = {str(body["shot_id"])}
                    else:
                        target_ids = set()
                    if not target_ids:
                        raise ValueError("未指定目标镜头")
                    ratio = str(body.get("ratio") or "3:4")
                    if ratio not in ("3:4", "9:16"):
                        ratio = "3:4"
                    inherit_from_3x4 = bool(body.get("inherit_from_3x4", False))
                    # Strictly ONE-WAY inheritance: 3:4 -> 9:16!
                    # Editing in 3:4 propagates to 9:16 when sync_ratios=True; editing in 9:16 NEVER affects 3:4.
                    sync_ratios = bool(body.get("sync_ratios", True)) and (ratio == "3:4") and (not inherit_from_3x4)
                    target_ratios = ["3:4", "9:16"] if sync_ratios else [ratio]

                    mode_lbl_map = {
                        "crop": "满屏裁切",
                        "fit_blur": "完整+模糊底",
                        "lr_to_tb": "左右→上下分屏",
                        "custom_scale": "自由缩放",
                    }
                    scope_tag = "3:4→9:16" if sync_ratios else f"仅 {ratio}"
                    if inherit_from_3x4:
                        undo_lbl = f"还原 {len(target_ids)} 个 9:16 镜头继承自 3:4"
                    elif len(target_ids) > 1:
                        if "mode" in body:
                            ml = mode_lbl_map.get(body["mode"], body["mode"])
                            undo_lbl = f"批量设置 {len(target_ids)} 个镜头为「{ml}」({scope_tag})"
                        else:
                            undo_lbl = f"批量微调 {len(target_ids)} 个镜头构图 ({scope_tag})"
                    else:
                        undo_lbl = f"调整竖屏镜头构图 ({scope_tag})"
                    STATE.push_undo(undo_lbl)
                    for sh in proj["shots"]:
                        if sh["id"] in target_ids:
                            # Ensure independent per-ratio buckets exist before writing
                            if not isinstance(sh.get("ratios"), dict):
                                base_cfg = {
                                    "mode": sh.get("mode", "crop"),
                                    "offset_x": float(sh.get("offset_x", 0.0) or 0.0),
                                    "scale": float(sh.get("scale", 1.0) or 1.0),
                                }
                                sh["ratios"] = {"3:4": dict(base_cfg), "9:16": dict(base_cfg)}
                            for rk in ("3:4", "9:16"):
                                if not isinstance(sh["ratios"].get(rk), dict):
                                    sh["ratios"][rk] = {
                                        "mode": sh.get("mode", "crop"),
                                        "offset_x": float(sh.get("offset_x", 0.0) or 0.0),
                                        "scale": float(sh.get("scale", 1.0) or 1.0),
                                    }
                            if inherit_from_3x4:
                                sh["ratios"]["9:16"] = dict(sh["ratios"]["3:4"])
                            else:
                                for rk in target_ratios:
                                    rcfg = sh["ratios"][rk]
                                    if "mode" in body:
                                        rcfg["mode"] = body["mode"]
                                    if "offset_x" in body:
                                        rcfg["offset_x"] = max(-1.0, min(1.0, float(body["offset_x"])))
                                    if "scale" in body:
                                        rcfg["scale"] = max(0.55, min(1.0, float(body["scale"])))
                            # Keep legacy flat fields aligned with 3:4
                            if ratio == "3:4":
                                sh["mode"] = sh["ratios"]["3:4"]["mode"]
                                sh["offset_x"] = sh["ratios"]["3:4"]["offset_x"]
                                sh["scale"] = sh["ratios"]["3:4"]["scale"]
                    saved_at = STATE.persist_session()
                    self._send_json({"shots": proj["shots"], "saved_at": saved_at, "undo": STATE.undo_meta()})
                return

            if p == "/api/project/detect-shots":
                with STATE.lock:
                    proj = STATE.current_project
                    if not proj:
                        raise ValueError("尚未加载项目")
                    vpath = proj["video"]["path"]
                    vdur = float(proj["video"]["duration"])
                    end_st = proj.get("timeline", {}).get("ending_start")
                    tl_path = proj.get("timeline", {}).get("path", "")
                    cur_shots = list(proj.get("shots") or [])
                    dkey = proj.get("draft_key") or "default"

                detected: List[Dict[str, Any]] = []
                # Prefer exact FCPXML shot expansion first when the timeline yields finer cuts (e.g. expanded <gap>/B-roll)
                if tl_path and os.path.exists(tl_path):
                    try:
                        tl_fresh = parse_timeline_file(tl_path)
                        xml_shots = tl_fresh.get("shots") or []
                        has_gap = any("空隙" in str(s.get("name", "")) for s in cur_shots)
                        if len(xml_shots) > len(cur_shots) or (has_gap and len(xml_shots) >= 2):
                            for ns in xml_shots:
                                mid = (float(ns["start"]) + float(ns["end"])) / 2.0
                                match_old = next((os_ for os_ in cur_shots if os_["start"] <= mid <= os_["end"]), None)
                                if match_old:
                                    ns["mode"] = match_old.get("mode", "crop")
                                    ns["offset_x"] = float(match_old.get("offset_x", 0.0) or 0.0)
                                    ns["scale"] = float(match_old.get("scale", 1.0) or 1.0)
                                    if isinstance(match_old.get("ratios"), dict):
                                        ns["ratios"] = json.loads(json.dumps(match_old["ratios"]))
                                    else:
                                        cfg = {"mode": ns["mode"], "offset_x": ns["offset_x"], "scale": ns["scale"]}
                                        ns["ratios"] = {"3:4": dict(cfg), "9:16": dict(cfg)}
                            detected = xml_shots
                    except Exception:
                        pass

                if not detected:
                    threshold = float(body.get("threshold", 0.28))
                    detected = detect_scene_shots(vpath, vdur, max_end=end_st, threshold=threshold)
                    if len(detected) < 2:
                        # Try slightly more sensitive threshold once
                        detected = detect_scene_shots(vpath, vdur, max_end=end_st, threshold=0.20)
                if len(detected) < 2:
                    raise ValueError("未检测到明显的画面转场切点（可用「✂ 拆分镜头」在任意时间点手动拆分）")
                thumb_dir = str(THUMBS_DIR / dkey)
                thumbs = extract_shot_thumbnails(vpath, detected, thumb_dir)
                for sh in detected:
                    sh["thumb_url"] = f"/api/file?path={thumbs[sh['id']]}" if sh["id"] in thumbs else ""
                with STATE.lock:
                    STATE.push_undo(f"自动识别 {len(detected)} 个镜头")
                    STATE.current_project["shots"] = detected
                    saved_at = STATE.persist_session()
                    self._send_json({"shots": detected, "saved_at": saved_at, "undo": STATE.undo_meta()})
                return

            if p == "/api/project/split-shot":
                with STATE.lock:
                    proj = STATE.current_project
                    if not proj:
                        raise ValueError("尚未加载项目")
                    ts = round(float(body.get("timestamp", 0.0)), 3)
                    shots_cur = list(proj["shots"])
                    target_idx = None
                    for i, sh in enumerate(shots_cur):
                        if sh["start"] + 0.25 < ts < sh["end"] - 0.25:
                            target_idx = i
                            break
                    if target_idx is None:
                        raise ValueError("请先拖动预览进度条到某个镜头中间位置（距首尾至少 0.25 秒）再拆分")
                    STATE.push_undo(f"在 {ts:.1f}s 拆分镜头")
                    orig = shots_cur[target_idx]
                    left_sh = json.loads(json.dumps(orig))
                    left_sh["end"] = ts
                    left_sh["duration"] = round(ts - orig["start"], 3)
                    right_sh = json.loads(json.dumps(orig))
                    right_sh["start"] = ts
                    right_sh["duration"] = round(orig["end"] - ts, 3)
                    new_shots = shots_cur[:target_idx] + [left_sh, right_sh] + shots_cur[target_idx + 1:]
                    for idx, sh in enumerate(new_shots, 1):
                        sh["id"] = f"shot_{idx:02d}"
                        sh["index"] = idx
                        if not sh.get("name") or sh["name"].startswith(("镜头 ", "自动识镜头 ", "全片")):
                            sh["name"] = f"镜头 {idx}"
                    vpath = proj["video"]["path"]
                    dkey = proj.get("draft_key") or "default"
                thumb_dir = str(THUMBS_DIR / dkey)
                thumbs = extract_shot_thumbnails(vpath, new_shots, thumb_dir)
                for sh in new_shots:
                    sh["thumb_url"] = f"/api/file?path={thumbs[sh['id']]}" if sh["id"] in thumbs else ""
                with STATE.lock:
                    STATE.current_project["shots"] = new_shots
                    saved_at = STATE.persist_session()
                    self._send_json({"shots": new_shots, "active_shot_id": new_shots[target_idx + 1]["id"], "saved_at": saved_at, "undo": STATE.undo_meta()})
                return

            if p == "/api/project/undo":
                with STATE.lock:
                    if not STATE.current_project or not STATE.undo_stack:
                        self._send_json({"ok": False, "project": STATE.current_project, "undo": STATE.undo_meta()})
                        return
                    prev = STATE.undo_stack.pop()
                    cur = STATE._snapshot_project(prev["label"])
                    if cur:
                        STATE.redo_stack.append(cur)
                    STATE.apply_snapshot(prev)
                    saved_at = STATE.persist_session()
                    self._send_json({
                        "ok": True,
                        "action_label": prev["label"],
                        "project": STATE.current_project,
                        "saved_at": saved_at,
                        "undo": STATE.undo_meta(),
                    })
                return

            if p == "/api/project/redo":
                with STATE.lock:
                    if not STATE.current_project or not STATE.redo_stack:
                        self._send_json({"ok": False, "project": STATE.current_project, "undo": STATE.undo_meta()})
                        return
                    nxt = STATE.redo_stack.pop()
                    cur = STATE._snapshot_project(nxt["label"])
                    if cur:
                        STATE.undo_stack.append(cur)
                    STATE.apply_snapshot(nxt)
                    saved_at = STATE.persist_session()
                    self._send_json({
                        "ok": True,
                        "action_label": nxt["label"],
                        "project": STATE.current_project,
                        "saved_at": saved_at,
                        "undo": STATE.undo_meta(),
                    })
                return

            if p == "/api/project/update-meta":
                with STATE.lock:
                    proj = STATE.current_project
                    if not proj:
                        raise ValueError("尚未加载项目")
                    if "base_name" in body:
                        proj["base_name"] = str(body["base_name"]).strip()
                    if "ending_start" in body:
                        val = body["ending_start"]
                        proj["timeline"]["ending_start"] = None if val in ("", None) else float(val)
                    saved_at = STATE.persist_session()
                    self._send_json({"project": proj, "saved_at": saved_at})
                return

            if p == "/api/session/save-ui":
                with STATE.lock:
                    STATE.ui_state.update(body or {})
                    saved_at = STATE.persist_session()
                    self._send_json({"ok": True, "saved_at": saved_at})
                return

            if p == "/api/session/clear":
                with STATE.lock:
                    STATE.current_project = None
                    STATE.ui_state = {}
                    STATE.restored_from_cache = False
                    STATE.last_saved_at = ""
                    clear_session_cache()
                    self._send_json({"ok": True})
                return

            if p == "/api/project/export-csv":
                with STATE.lock:
                    proj = STATE.current_project
                    if not proj:
                        raise ValueError("尚未加载项目")
                    out_path = body.get("path") or os.path.join(
                        STATE.settings.get("output_root", str(WORKSPACE_ROOT)),
                        f"{proj['base_name']}_校对后字幕表.csv",
                    )
                    os.makedirs(os.path.dirname(out_path), exist_ok=True)
                    with open(out_path, "w", encoding="utf-8-sig", newline="") as f:
                        w = csv.writer(f)
                        w.writerow(["序号", "开始时间(s)", "结束时间(s)", *TARGET_LANGS])
                        for sub in proj["subtitles"]:
                            row = [sub["index"], sub["start"], sub["end"]]
                            for lg in TARGET_LANGS:
                                ov_txt = sub.get("overrides", {}).get(lg, {}).get("text")
                                row.append(ov_txt if ov_txt is not None else sub["texts"].get(lg, ""))
                            w.writerow(row)
                    self._send_json({"ok": True, "path": out_path})
                return

            if p == "/api/project/refresh-table":
                with STATE.lock:
                    proj = STATE.current_project
                    if not proj:
                        raise ValueError("尚未加载项目")
                    table_path = (proj.get("table") or {}).get("path", "")
                    if not table_path or not os.path.exists(table_path):
                        raise ValueError("字幕需求表文件不存在，无法刷新")
                    overwrite_manual = bool(body.get("overwrite_manual", False))
                    active_lang = str(body.get("lang") or "").strip().upper()

                    tbl_info = parse_subtitle_table(table_path)
                    pseudo_tl = [
                        {
                            "start": s.get("start", 0.0),
                            "end": s.get("end", 0.0),
                            "duration": s.get("duration", 0.0),
                            "fade_in": s.get("fade_in", 0.0),
                            "fade_out": s.get("fade_out", 0.0),
                            "fcp_x": s.get("fcp_x", 0.0),
                            "fcp_y": s.get("fcp_y", -430.0),
                            "align": s.get("align", "left"),
                            "is_custom_pos": s.get("is_custom_pos", False),
                            "font_family": s.get("font_family", "Source Han Sans CN"),
                            "font_size": s.get("font_size", 45.0),
                            "font_weight": s.get("font_weight", "Heavy"),
                            "xml_secondary_style": s.get("xml_secondary_style"),
                            "source_text": s.get("xml_source_text") or (s.get("texts") or {}).get("CN", ""),
                        }
                        for s in proj.get("subtitles", [])
                    ]
                    fresh_aligned, _ = align_timeline_and_table(pseudo_tl, tbl_info["entries"])

                    STATE.push_undo("无损刷新字幕表译文")
                    updated_cells = 0
                    for cur_sub, fresh_sub in zip(proj.get("subtitles", []), fresh_aligned):
                        cur_sub["table_row_index"] = fresh_sub.get("table_row_index")
                        cur_sub["similarity"] = fresh_sub.get("similarity", cur_sub.get("similarity", 1.0))
                        cur_sub["match_warning"] = fresh_sub.get("match_warning", "")
                        cur_texts = cur_sub.setdefault("texts", {})
                        fresh_texts = fresh_sub.get("texts") or {}
                        overrides = cur_sub.setdefault("overrides", {})
                        for lg in TARGET_LANGS:
                            new_val = fresh_texts.get(lg, "")
                            old_val = cur_texts.get(lg, "")
                            if new_val != old_val:
                                cur_texts[lg] = new_val
                                updated_cells += 1
                            ov_lg = overrides.get(lg)
                            if isinstance(ov_lg, dict) and "text" in ov_lg:
                                if (overwrite_manual and lg == active_lang) or (not str(ov_lg.get("text") or "").strip() and new_val):
                                    ov_lg.pop("text", None)
                                    updated_cells += 1

                    proj["table"]["header_row"] = tbl_info["header_row"]
                    proj["table"]["detected_langs"] = tbl_info["detected_langs"]
                    proj["table"]["entry_count"] = len(tbl_info["entries"])
                    proj["risk"] = analyze_project_risks(proj["subtitles"], STATE.settings["fonts"], STATE.measurer)
                    saved_at = STATE.persist_session()
                    LOGGER.info(
                        "Parser",
                        f"无损刷新字幕表完成：识别语种 {tbl_info['detected_langs']}，更新 {updated_cells} 处译文（保留全部排版与镜头）",
                    )
                    self._send_json({
                        "project": proj,
                        "saved_at": saved_at,
                        "undo": STATE.undo_meta(),
                        "updated_cells": updated_cells,
                        "detected_langs": tbl_info["detected_langs"],
                    })
                return

            if p == "/api/project/inherit-subtitle":
                with STATE.lock:
                    proj = STATE.current_project
                    if not proj:
                        raise ValueError("尚未加载项目")
                    sub_id = body.get("sub_id")
                    raw_sub_ids = body.get("sub_ids")
                    if isinstance(raw_sub_ids, list) and raw_sub_ids:
                        target_ids = [str(x) for x in raw_sub_ids if x]
                    elif sub_id:
                        target_ids = [str(sub_id)]
                    else:
                        target_ids = []
                    target_subs = [s for s in proj.get("subtitles", []) if s["id"] in set(target_ids)]
                    if not target_subs:
                        raise ValueError("未找到目标字幕条目")

                    source_lang = str(body.get("source_lang") or "US").strip().upper()
                    ratio = str(body.get("ratio") or "16:9").strip()
                    scope = str(body.get("scope") or "intl").strip().lower()
                    target_langs = TARGET_LANGS if scope == "all" else ["US", "DE", "JP", "ES", "IT", "FR"]

                    layout_keys = (
                        "font_scale", "offset_x_pct", "offset_y_pct", "snap_preset", "align",
                        "follow_16x9", "free_x", "free_y", "free_anchor", "free_max_w_pct",
                    )
                    scope_label = "全 7 语种" if scope == "all" else "海外 6 语种"
                    if len(target_subs) == 1:
                        undo_title = f"继承第 {target_subs[0]['index']} 条（{source_lang}）至{scope_label}"
                    else:
                        undo_title = f"批量继承 {len(target_subs)} 条字幕（{source_lang}）至{scope_label}"
                    STATE.push_undo(undo_title)

                    for target_sub in target_subs:
                        overrides = target_sub.setdefault("overrides", {})
                        src_ov = overrides.get(source_lang) if isinstance(overrides.get(source_lang), dict) else {}
                        if len(target_subs) == 1 and "text" in body and body["text"] is not None:
                            src_text = str(body["text"])
                        elif "text" in src_ov and src_ov["text"] is not None:
                            src_text = str(src_ov["text"])
                        else:
                            src_text = str((target_sub.get("texts") or {}).get(source_lang, ""))

                        if isinstance(src_ov.get("layouts"), dict):
                            src_layout = dict(src_ov["layouts"].get(ratio) or {})
                        elif ratio == "16:9":
                            src_layout = {k: src_ov[k] for k in layout_keys if k in src_ov}
                        else:
                            src_layout = {}

                        for lg in target_langs:
                            ov = overrides.setdefault(lg, {})
                            ov["text"] = src_text
                            if "layouts" not in ov or not isinstance(ov.get("layouts"), dict):
                                legacy = {k: ov.pop(k) for k in layout_keys if k in ov}
                                ov["layouts"] = {"16:9": legacy} if legacy else {}
                            if src_layout:
                                ov["layouts"][ratio] = dict(src_layout)
                            else:
                                ov["layouts"].pop(ratio, None)

                    proj["risk"] = analyze_project_risks(proj["subtitles"], STATE.settings["fonts"], STATE.measurer)
                    saved_at = STATE.persist_session()
                    LOGGER.info(
                        "Review",
                        f"已将 {len(target_subs)} 条字幕 ({source_lang} · {ratio}) 文案与排版继承至 {scope_label}",
                    )
                    self._send_json({
                        "project": proj,
                        "saved_at": saved_at,
                        "undo": STATE.undo_meta(),
                        "sub_count": len(target_subs),
                        "target_count": len(target_langs),
                        "scope_label": scope_label,
                    })
                return

            if p == "/api/project/align-subtitles":
                with STATE.lock:
                    proj = STATE.current_project
                    if not proj:
                        raise ValueError("尚未加载项目")
                    raw_sub_ids = body.get("sub_ids") or []
                    target_ids = [str(x) for x in raw_sub_ids if x]
                    target_subs = [s for s in proj.get("subtitles", []) if s["id"] in set(target_ids)]
                    if len(target_subs) < 2:
                        raise ValueError("请至少多选 2 条字幕后再执行队列对齐")

                    active_sub_id = str(body.get("active_sub_id") or target_subs[0]["id"])
                    lang = str(body.get("lang") or "US").strip().upper()
                    ratio = str(body.get("ratio") or "16:9").strip()
                    mode = str(body.get("mode") or "distribute_h").strip().lower()
                    sync_all = bool(body.get("sync_layout_all_langs", True))
                    target_langs = TARGET_LANGS if sync_all else [lang]

                    is_native_vert = proj.get("project_mode") == "vertical_native"
                    if is_native_vert:
                        cw = int(proj["video"]["width"])
                        ch = int(proj["video"]["height"])
                    elif ratio == "3:4":
                        cw, ch = 1500, 2000
                    elif ratio == "9:16":
                        cw, ch = 1080, 1920
                    else:
                        cw, ch = 3840, 2160

                    shots = proj.get("shots", [])
                    fonts = STATE.settings.get("fonts", {})
                    fcfg = fonts.get(lang, fonts.get("US", {}))

                    def _shot_at(ts: float) -> Tuple[str, float]:
                        for sh in shots:
                            if sh["start"] <= ts <= sh["end"]:
                                rmap = sh.get("ratios")
                                if isinstance(rmap, dict) and isinstance(rmap.get(ratio), dict):
                                    rc = rmap[ratio]
                                    return str(rc.get("mode", sh.get("mode", "crop"))), float(rc.get("scale", sh.get("scale", 1.0)) or 1.0)
                                return sh.get("mode", "crop"), float(sh.get("scale", 1.0) or 1.0)
                        return "crop", 1.0

                    # Compute actual current rendered coordinates for every selected subtitle
                    cur_coords: Dict[str, Dict[str, Any]] = {}
                    for s in target_subs:
                        mid_ts = (float(s["start"]) + float(s["end"])) / 2.0
                        sh_m, sh_sc = ("crop", 1.0) if is_native_vert else _shot_at(mid_ts)
                        lay = compute_subtitle_layout(
                            text=s["texts"].get(lang, ""),
                            lang=lang,
                            canvas_w=cw,
                            canvas_h=ch,
                            ratio=ratio,
                            fcp_x=s["fcp_x"],
                            fcp_y=s["fcp_y"],
                            align=s["align"],
                            is_custom_pos=s.get("is_custom_pos", False),
                            font_cfg=fcfg,
                            measurer=STATE.measurer,
                            override=s.get("overrides", {}).get(lang, {}),
                            concurrent_count=int(s.get("concurrent_count", 1)),
                            concurrent_slot=int(s.get("concurrent_slot", 0)),
                            shot_mode=sh_m,
                            native_vertical=is_native_vert,
                            shot_scale=sh_sc,
                            xml_font_size=s.get("font_size"),
                            xml_font_weight=s.get("font_weight"),
                            xml_secondary_style=s.get("xml_secondary_style"),
                            concurrent_box_pct=compute_same_band_box_pct(s, proj.get("subtitles", []), lang),
                        )
                        cur_coords[s["id"]] = {
                            "nx": max(0.02, min(0.98, float(lay["x"]) / float(cw))),
                            "ny": max(0.02, min(0.98, float(lay["y"]) / float(ch))),
                            "anchor": lay.get("anchor", "center"),
                            "align": lay.get("align", "center"),
                            "shot_mode": sh_m,
                        }

                    ref_info = cur_coords.get(active_sub_id) or cur_coords[target_subs[0]["id"]]
                    mode_names = {
                        "distribute_h": f"水平均分 {len(target_subs)} 列",
                        "align_y": f"水平拉齐 {len(target_subs)} 条字幕",
                        "align_x": f"垂直拉齐 {len(target_subs)} 条字幕",
                    }
                    STATE.push_undo(f"{ratio} {mode_names.get(mode, '队列对齐')}")

                    layout_keys = (
                        "font_scale", "offset_x_pct", "offset_y_pct", "snap_preset", "align",
                        "follow_16x9", "free_x", "free_y", "free_anchor", "free_max_w_pct",
                    )

                    align_sync_vert = bool(body.get("sync_vertical_ratios", False)) and ratio == "3:4"
                    align_target_ratios = ["3:4", "9:16"] if align_sync_vert else [ratio]

                    def set_ratio_layout(sub_obj: Dict[str, Any], lg_key: str, patch: Dict[str, Any]) -> None:
                        ov = sub_obj.setdefault("overrides", {}).setdefault(lg_key, {})
                        if "layouts" not in ov or not isinstance(ov.get("layouts"), dict):
                            leg = {k: ov.pop(k) for k in layout_keys if k in ov}
                            ov["layouts"] = {"16:9": leg} if leg else {}
                        for r_item in align_target_ratios:
                            rl = ov["layouts"].setdefault(r_item, {})
                            rl.pop("follow_16x9", None)
                            rl["snap_preset"] = ""
                            rl["offset_x_pct"] = 0.0
                            rl["offset_y_pct"] = 0.0
                            for k, v in patch.items():
                                if v is None:
                                    rl.pop(k, None)
                                else:
                                    rl[k] = v

                    if mode == "distribute_h":
                        # Sort selected subtitles left-to-right (by current x, then subtitle index)
                        ordered = sorted(target_subs, key=lambda s: (round(cur_coords[s["id"]]["nx"], 3), s["index"]))
                        k = len(ordered)
                        target_ny = ref_info["ny"]
                        # If still near default vertical top margin in fit_blur mode, place cleanly right above the embedded 16:9 picture!
                        if (not is_native_vert) and ratio in ("3:4", "9:16") and ref_info["shot_mode"] == "fit_blur" and target_ny < 0.22:
                            fg_h = round(cw * 9.0 / 16.0)
                            inner_top = ((ch - fg_h) / 2.0) / float(ch)
                            target_ny = max(0.10, round(inner_top - 0.012, 4))
                        col_w_pct = round(0.94 / float(k), 3)
                        for idx_col, s in enumerate(ordered):
                            fx = round((idx_col + 0.5) / float(k), 4)
                            patch = {
                                "free_x": fx,
                                "free_y": round(target_ny, 4),
                                "free_anchor": "bottom-center",
                                "align": "center",
                                "free_max_w_pct": col_w_pct,
                            }
                            for lg_k in target_langs:
                                set_ratio_layout(s, lg_k, patch)
                    elif mode == "align_y":
                        target_ny = round(ref_info["ny"], 4)
                        target_anchor = ref_info["anchor"]
                        for s in target_subs:
                            info = cur_coords[s["id"]]
                            patch = {
                                "free_x": round(info["nx"], 4),
                                "free_y": target_ny,
                                "free_anchor": target_anchor,
                                "align": info["align"],
                            }
                            for lg_k in target_langs:
                                set_ratio_layout(s, lg_k, patch)
                    elif mode == "align_x":
                        target_nx = round(ref_info["nx"], 4)
                        target_anchor = ref_info["anchor"]
                        target_align = ref_info["align"]
                        for s in target_subs:
                            info = cur_coords[s["id"]]
                            patch = {
                                "free_x": target_nx,
                                "free_y": round(info["ny"], 4),
                                "free_anchor": target_anchor,
                                "align": target_align,
                            }
                            for lg_k in target_langs:
                                set_ratio_layout(s, lg_k, patch)

                    proj["risk"] = analyze_project_risks(proj["subtitles"], STATE.settings["fonts"], STATE.measurer)
                    saved_at = STATE.persist_session()
                    self._send_json({
                        "project": proj,
                        "saved_at": saved_at,
                        "undo": STATE.undo_meta(),
                        "label": mode_names.get(mode, "队列对齐"),
                    })
                return

            if p == "/api/preview":
                with STATE.lock:
                    proj = STATE.current_project
                    if not proj:
                        raise ValueError("尚未加载项目")
                    settings = json.loads(json.dumps(STATE.settings))
                    snap = json.loads(json.dumps(proj))

                preset_id = body.get("preset_id")
                if snap.get("project_mode") == "vertical_native":
                    v_wm = bool(body.get("watermark_enabled", True))
                    v_end = bool(body.get("ending_enabled", True))
                    v_pool = build_native_vertical_presets(
                        snap["video"]["width"],
                        snap["video"]["height"],
                        watermark_enabled=v_wm,
                        ending_enabled=v_end,
                    )
                    lang = body.get("lang", "CN")
                    preset = next((x for x in v_pool if x["id"] == preset_id or x["lang"] == lang), v_pool[0])
                else:
                    preset = next((x for x in settings["presets"] if x["id"] == preset_id), None)
                    if not preset:
                        ratio = body.get("ratio", "16:9")
                        lang = body.get("lang", "CN")
                        # 1. Exact (ratio, lang) match
                        preset = next(
                            (x for x in settings["presets"] if x["ratio"] == ratio and x["lang"] == lang),
                            None,
                        )
                        # 2. Same ratio template (prefer US overseas asset slot for non-CN languages)
                        if not preset:
                            preferred_lang = "CN" if lang == "CN" else "US"
                            ratio_tpl = next(
                                (x for x in settings["presets"] if x["ratio"] == ratio and x["lang"] == preferred_lang),
                                next((x for x in settings["presets"] if x["ratio"] == ratio), None),
                            )
                            if ratio_tpl:
                                preset = dict(ratio_tpl)
                                preset["lang"] = lang
                            else:
                                preset = dict(settings["presets"][0])
                                preset["lang"] = lang

                ts = float(body.get("timestamp", 10.0))
                out_jpg = str(CACHE_DIR / f"preview_{uuid.uuid4().hex[:8]}.jpg")
                res = render_preview_frame(
                    video_path=snap["video"]["path"],
                    video_duration=snap["video"]["duration"],
                    timestamp=ts,
                    preset=preset,
                    subtitles=snap["subtitles"],
                    shots=snap["shots"],
                    ending_start=snap["timeline"]["ending_start"],
                    ai_badges=snap["timeline"]["ai_badges"],
                    settings=settings,
                    out_jpg=out_jpg,
                    watermark_timing=snap["timeline"].get("watermark_timing"),
                    ending_timing=snap["timeline"].get("ending_timing"),
                )
                res["image_url"] = f"/api/file?path={out_jpg}&t={int(time.time()*1000)}"
                self._send_json(res)
                return

            if p == "/api/jobs/start":
                job = start_batch_job(
                    preset_ids=body.get("preset_ids", []),
                    output_dir=body.get("output_dir"),
                    base_name=body.get("base_name"),
                    vertical_watermark=bool(body.get("vertical_watermark", True)),
                    vertical_ending=bool(body.get("vertical_ending", True)),
                )
                self._send_json({"job": job})
                return

            if p == "/api/settings/save":
                with STATE.lock:
                    merged = dict(STATE.settings)
                    merged.update(body)
                    STATE.settings = save_settings(merged)
                    if STATE.current_project:
                        STATE.current_project["risk"] = analyze_project_risks(
                            STATE.current_project["subtitles"],
                            STATE.settings["fonts"],
                            STATE.measurer,
                        )
                    self._send_json({"settings": STATE.settings, "project": STATE.current_project})
                return

            if p == "/api/settings/reset-defaults":
                with STATE.lock:
                    STATE.settings["presets"] = default_presets()
                    STATE.settings["fonts"] = default_fonts()
                    STATE.settings["brand_assets"] = discover_default_brand_assets()
                    STATE.settings = save_settings(STATE.settings)
                    self._send_json({"settings": STATE.settings})
                return

            if p == "/api/logs/clear":
                LOGGER.clear_memory()
                LOGGER.info("System", "已清空当前日志视图缓存（磁盘日志文件仍安全保留）")
                self._send_json({"ok": True})
                return

            if p == "/api/update/check":
                repo_url = (body.get("repo_url") if "repo_url" in body else STATE.settings.get("update_repo_url")) or ""
                token = (body.get("token") if "token" in body else STATE.settings.get("update_token")) or ""
                info = check_for_updates(repo_url, token=token)
                with STATE.lock:
                    STATE.update_status["latest"] = info
                self._send_json({"update": info})
                return

            if p == "/api/update/install":
                with STATE.lock:
                    if STATE.update_status.get("state") in ("downloading", "verifying", "installing"):
                        self._send_json({"ok": True, "status": STATE.update_status})
                        return
                    latest = STATE.update_status.get("latest") or {}
                    dl_url = body.get("download_url") or latest.get("download_url") or ""
                    sha = body.get("sha256") or latest.get("sha256") or ""
                    token = STATE.settings.get("update_token") or ""
                    if not dl_url:
                        raise ValueError("未找到可用的更新包下载地址，请先检查更新")
                    STATE.update_status.update({
                        "state": "downloading",
                        "progress": 1.0,
                        "message": "准备下载更新包...",
                        "app_bundle": "",
                    })

                def _run_update():
                    def on_p(stage: str, pct: float, msg: str):
                        with STATE.lock:
                            STATE.update_status.update({"state": stage, "progress": round(pct, 1), "message": msg})

                    try:
                        res = download_and_install_update(
                            download_url=dl_url,
                            expected_sha256=sha,
                            token=token,
                            progress_cb=on_p,
                        )
                        with STATE.lock:
                            STATE.update_status.update({
                                "state": "ready_restart",
                                "progress": 100.0,
                                "message": "更新已安装完成，正在重启进入新版...",
                                "app_bundle": res.get("app_bundle", ""),
                                "hot_reload": bool(res.get("hot_reload", False)),
                            })
                    except Exception as e:
                        LOGGER.error("Updater", f"在线更新失败: {e}")
                        with STATE.lock:
                            STATE.update_status.update({
                                "state": "error",
                                "message": str(e),
                            })

                threading.Thread(target=_run_update, daemon=True).start()
                with STATE.lock:
                    self._send_json({"ok": True, "status": STATE.update_status})
                return

            if p == "/api/open-finder":
                target = body.get("path", "")
                if target and os.path.exists(target):
                    if os.path.isfile(target):
                        subprocess.Popen(["open", "-R", target])
                    else:
                        subprocess.Popen(["open", target])
                    self._send_json({"ok": True})
                else:
                    self._send_json({"ok": False, "error": "路径不存在"}, status=404)
                return

            self.send_error(HTTPStatus.NOT_FOUND)
        except Exception as e:
            LOGGER.error("API", f"POST {p} 异常: {e}")
            self._send_json({"error": str(e)}, status=400)


def main() -> None:
    parser = argparse.ArgumentParser(description="K&F Video Delivery Studio local engine server")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=18765)
    args = parser.parse_args()

    server = ThreadingHTTPServer((args.host, args.port), StudioHandler)
    actual_port = server.server_address[1]
    print(f"KF_STUDIO_READY port={actual_port}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
