"""Structured in-memory + rotating file logging and runtime environment diagnostics."""

import collections
import json
import os
import platform
import subprocess
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Deque, Dict, List

from .config import APP_DATA_DIR, PROJECT_ROOT, find_binary

LOGS_DIR = APP_DATA_DIR / "logs"
LOGS_DIR.mkdir(parents=True, exist_ok=True)


class StudioLogger:
    def __init__(self, max_memory_entries: int = 1200) -> None:
        self._lock = threading.RLock()
        self._entries: Deque[Dict[str, Any]] = collections.deque(maxlen=max_memory_entries)
        self._seq = 0
        self._cleanup_old_logs(keep_days=14)

    def _current_log_file(self) -> Path:
        return LOGS_DIR / f"studio_{datetime.now().strftime('%Y%m%d')}.log"

    def _cleanup_old_logs(self, keep_days: int = 14) -> None:
        cutoff = time.time() - keep_days * 86400
        try:
            for p in LOGS_DIR.glob("studio_*.log"):
                if p.stat().st_mtime < cutoff:
                    p.unlink()
        except Exception:
            pass

    def log(self, level: str, module: str, message: str) -> None:
        lvl = level.upper()
        now = datetime.now().strftime("%H:%M:%S.%f")[:-3]
        date_now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with self._lock:
            self._seq += 1
            entry = {
                "seq": self._seq,
                "time": now,
                "timestamp": date_now,
                "level": lvl,
                "module": module,
                "message": str(message),
            }
            self._entries.append(entry)
            try:
                with self._current_log_file().open("a", encoding="utf-8") as f:
                    f.write(f"[{date_now}] [{lvl:5s}] [{module}] {message}\n")
            except Exception:
                pass

    def info(self, module: str, message: str) -> None:
        self.log("INFO", module, message)

    def warn(self, module: str, message: str) -> None:
        self.log("WARN", module, message)

    def error(self, module: str, message: str) -> None:
        self.log("ERROR", module, message)

    def query(self, level: str = "ALL", keyword: str = "", limit: int = 400) -> List[Dict[str, Any]]:
        lvl = (level or "ALL").upper()
        kw = (keyword or "").strip().lower()
        with self._lock:
            items = list(self._entries)
        out = []
        for e in items:
            if lvl != "ALL" and e["level"] != lvl:
                continue
            if kw and kw not in e["message"].lower() and kw not in e["module"].lower():
                continue
            out.append(e)
        return out[-limit:]

    def clear_memory(self) -> None:
        with self._lock:
            self._entries.clear()

    def current_log_path(self) -> str:
        return str(self._current_log_file())


LOGGER = StudioLogger()


def load_version_info() -> Dict[str, Any]:
    vf = PROJECT_ROOT / "VERSION.json"
    if vf.exists():
        try:
            return json.loads(vf.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {
        "app_name": "K&F Video Delivery Studio",
        "version": "1.0.0",
        "build": "dev",
        "release_date": "",
        "channel": "stable",
        "changelog": [],
    }


def _cmd_version(bin_path: str, args: List[str]) -> Dict[str, Any]:
    if not bin_path or not os.path.isfile(bin_path) or not os.access(bin_path, os.X_OK):
        return {"ok": False, "path": bin_path or "", "detail": "未安装或未找到"}
    try:
        out = subprocess.check_output([bin_path, *args], stderr=subprocess.STDOUT, text=True, timeout=5)
        first = (out.strip().splitlines() or [""])[0]
        return {"ok": True, "path": bin_path, "detail": first[:110]}
    except Exception as e:
        return {"ok": False, "path": bin_path, "detail": str(e)[:110]}


def collect_diagnostics() -> Dict[str, Any]:
    ffmpeg_bin = find_binary("ffmpeg")
    ffprobe_bin = find_binary("ffprobe")
    exiftool_bin = find_binary("exiftool")
    text_bin = find_binary("text-renderer", [str(PROJECT_ROOT / "bin" / "text-renderer")])

    ffmpeg_info = _cmd_version(ffmpeg_bin, ["-version"])
    ffprobe_info = _cmd_version(ffprobe_bin, ["-version"])
    if ffmpeg_info["ok"] and str(PROJECT_ROOT / "bin") in ffmpeg_bin:
        ffmpeg_info["detail"] = f"[内置独立引擎] {ffmpeg_info['detail']}"
    if ffprobe_info["ok"] and str(PROJECT_ROOT / "bin") in ffprobe_bin:
        ffprobe_info["detail"] = f"[内置独立引擎] {ffprobe_info['detail']}"

    text_ok = os.path.isfile(text_bin) and os.access(text_bin, os.X_OK)
    return {
        "version_info": load_version_info(),
        "system": {
            "os": f"macOS {platform.mac_ver()[0]}" if platform.system() == "Darwin" else platform.platform(),
            "arch": platform.machine(),
            "python": platform.python_version(),
            "app_data_dir": str(APP_DATA_DIR),
            "logs_dir": str(LOGS_DIR),
            "current_log_file": LOGGER.current_log_path(),
        },
        "checks": [
            {"name": "FFmpeg 渲染引擎", **ffmpeg_info, "hint": "已内置于全量版 .app（无需 Homebrew）"},
            {"name": "FFprobe 媒体探测", **ffprobe_info, "hint": "已内置于全量版 .app（无需 Homebrew）"},
            {"name": "CoreText 矢量字幕引擎", "ok": text_ok, "path": text_bin, "detail": "已内置就绪" if text_ok else "缺失原生 text-renderer", "hint": "内置于应用程序包中"},
            {"name": "ExifTool 元数据写入", **_cmd_version(exiftool_bin, ["-ver"]), "hint": "可选（未安装时自动启用内置纯 Python XMP 写入）"},
        ],
    }
