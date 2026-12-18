"""End-to-end verification against the real K&F KF0104.0211.0010 sample project."""

import json
import os
import sys
import time
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
WORKSPACE_ROOT = PROJECT_ROOT.parent
sys.path.insert(0, str(PROJECT_ROOT))

from engine.config import load_settings
from engine.renderer import render_preset_video, render_preview_frame, write_qa_report_csv
from engine.server import auto_detect_inputs, load_project_bundle

OUT_DIR = Path("/Users/th3eex/.gemini/antigravity/brain/f9faa28c-d15e-49cb-9782-fd81c25f7246/scratch/e2e_test")
OUT_DIR.mkdir(parents=True, exist_ok=True)


def main():
    t0 = time.time()
    sample_dir = WORKSPACE_ROOT / "测试"
    detected = auto_detect_inputs([str(sample_dir)])
    print("=== 1. AUTO DETECT ===")
    print(json.dumps(detected, ensure_ascii=False, indent=2))
    assert detected["video"] and detected["timeline"] and detected["table"], "Auto detect failed!"

    proj = load_project_bundle(detected["video"], detected["timeline"], detected["table"])
    settings = load_settings()

    print("\n=== 2. PARSED PROJECT SUMMARY ===")
    print(f"Base name: {proj['base_name']} | SKU: {proj['sku']}")
    print(f"Video: {proj['video']['width']}x{proj['video']['height']} @ {proj['video']['fps']}fps, dur={proj['video']['duration']}s")
    print(f"Subtitles: {len(proj['subtitles'])} | Shots: {len(proj['shots'])} | Ending start: {proj['timeline']['ending_start']}s | AI badges: {proj['timeline']['ai_badges']}")
    print("Risk Summary:", json.dumps(proj["risk"]["summary"], ensure_ascii=False))

    print("\n--- DE Auto-Wrapped Subtitles Preview ---")
    for sub in proj["subtitles"]:
        r = proj["risk"]["matrix"][sub["id"]]["DE"]
        print(f"  #{sub['index']} [{sub['start']:.2f}-{sub['end']:.2f}s] ({r['risk_level']} {r['auto_scale_pct']}%): {r['wrapped_text']!r}")

    # Configure per-shot vertical modes matching benchmark shots:
    # Shot containing 2.5s -> right pan; Shot containing 12.5s -> lr_to_tb; Shot containing 23.0s -> fit_blur
    for sh in proj["shots"]:
        if sh["start"] <= 2.5 <= sh["end"]:
            sh["mode"] = "crop"
            sh["offset_x"] = 0.25
        elif sh["start"] <= 12.5 <= sh["end"]:
            sh["mode"] = "lr_to_tb"
        elif sh["start"] <= 23.0 <= sh["end"]:
            sh["mode"] = "fit_blur"

    print("\n=== 3. WYSIWYG SINGLE-FRAME PREVIEWS ===")
    prev_dir = OUT_DIR / "previews"
    prev_dir.mkdir(exist_ok=True)
    presets_by_id = {p["id"]: p for p in settings["presets"]}
    prev_jobs = [
        ("de_4k", 10.0, "prev_de_10s.jpg"),
        ("de_4k", 15.5, "prev_de_15s_ai.jpg"),
        ("de_4k", 24.5, "prev_de_245s_end.jpg"),
        ("cn_3x4", 10.0, "prev_cn34_10s.jpg"),
        ("cn_3x4", 12.5, "prev_cn34_125s_lrtb.jpg"),
        ("cn_3x4", 23.0, "prev_cn34_23s_fitblur.jpg"),
        ("us_9x16", 10.0, "prev_us916_10s.jpg"),
    ]
    for pid, ts, fn in prev_jobs:
        p0 = time.time()
        res = render_preview_frame(
            video_path=proj["video"]["path"],
            video_duration=proj["video"]["duration"],
            timestamp=ts,
            preset=presets_by_id[pid],
            subtitles=proj["subtitles"],
            shots=proj["shots"],
            ending_start=proj["timeline"]["ending_start"],
            ai_badges=proj["timeline"]["ai_badges"],
            settings=settings,
            out_jpg=str(prev_dir / fn),
        )
        print(f"  {fn}: {res['width']}x{res['height']} in {(time.time()-p0)*1000:.0f}ms")

    print("\n=== 4. FULL VIDEO RENDER VERIFICATION (4 REPRESENTATIVE PRESETS) ===")
    ren_dir = OUT_DIR / "renders"
    ren_dir.mkdir(exist_ok=True)
    test_ids = ["de_4k", "b2b_nologo_1080p", "cn_3x4", "us_9x16"]
    results = []
    for pid in test_ids:
        preset = presets_by_id[pid]
        r0 = time.time()
        res = render_preset_video(
            video_path=proj["video"]["path"],
            video_info=proj["video"],
            preset=preset,
            base_name=proj["base_name"],
            output_dir=str(ren_dir),
            subtitles=proj["subtitles"],
            shots=proj["shots"],
            ending_start=proj["timeline"]["ending_start"],
            ai_badges=proj["timeline"]["ai_badges"],
            settings=settings,
        )
        results.append(res)
        print(
            f"  {res['filename']}: {res['width']}x{res['height']} | dur={res['duration']}s | "
            f"{res['size_mb']}MB (limit={res['max_size_mb']}) | QA={'PASS' if res['qa_passed'] else 'FAIL'} "
            f"| elapsed={time.time()-r0:.1f}s"
        )
        assert res["qa_passed"], f"QA failed for {pid}: {res['qa_issues']}"

    qa_csv = write_qa_report_csv(str(ren_dir), results)
    print(f"\nQA Report written: {qa_csv}")
    print(f"ALL E2E CHECKS PASSED in {time.time()-t0:.1f}s!")


if __name__ == "__main__":
    main()
