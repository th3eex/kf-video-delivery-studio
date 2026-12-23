"""Configuration, 12-version delivery preset matrix, brand asset profiles, and persistence."""

import json
import os
import shutil
import unicodedata
from pathlib import Path
from typing import Any, Dict, List, Optional

ENGINE_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = ENGINE_DIR.parent
WORKSPACE_ROOT = PROJECT_ROOT.parent
_emb_env = os.environ.get("KF_EMBEDDED_RESOURCES_ROOT", "").strip()
_bundle_env = os.environ.get("KF_APP_BUNDLE_PATH", "").strip()
if _emb_env and os.path.isdir(_emb_env):
    EMBEDDED_RESOURCES_ROOT = Path(_emb_env)
elif _bundle_env and os.path.isdir(os.path.join(_bundle_env, "Contents", "Resources", "kf-delivery-studio")):
    EMBEDDED_RESOURCES_ROOT = Path(_bundle_env) / "Contents" / "Resources" / "kf-delivery-studio"
else:
    EMBEDDED_RESOURCES_ROOT = None
def _resolve_app_data_dir() -> Path:
    preferred = Path.home() / "Library" / "Application Support" / "KFVideoDeliveryStudio"
    try:
        preferred.mkdir(parents=True, exist_ok=True)
        probe = preferred / ".write_test"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
        return preferred
    except Exception:
        fallback = PROJECT_ROOT / "data"
        fallback.mkdir(parents=True, exist_ok=True)
        return fallback


APP_DATA_DIR = _resolve_app_data_dir()

SETTINGS_FILE = APP_DATA_DIR / "settings.json"
HISTORY_FILE = APP_DATA_DIR / "history.json"
SESSION_FILE = APP_DATA_DIR / "session_cache.json"
DRAFTS_DIR = APP_DATA_DIR / "drafts"
THUMBS_DIR = APP_DATA_DIR / "thumbs"
DRAFTS_DIR.mkdir(parents=True, exist_ok=True)
THUMBS_DIR.mkdir(parents=True, exist_ok=True)


def find_binary(name: str, extra_paths: Optional[List[str]] = None) -> str:
    candidates = list(extra_paths or [])
    candidates.append(str(PROJECT_ROOT / "bin" / name))
    if EMBEDDED_RESOURCES_ROOT:
        candidates.append(str(EMBEDDED_RESOURCES_ROOT / "bin" / name))
    candidates.extend([
        f"/opt/homebrew/bin/{name}",
        f"/usr/local/bin/{name}",
    ])
    for c in candidates:
        if os.path.isfile(c) and os.access(c, os.X_OK):
            return c
    found = shutil.which(name)
    return found or name


def discover_default_brand_assets() -> Dict[str, Any]:
    """Auto-discover K&F brand asset directory (bundled in .app or sibling workspace folder)."""
    candidates = [
        WORKSPACE_ROOT / "K&F中英文视频LOGO",
        PROJECT_ROOT / "brand_assets" / "K&F中英文视频LOGO",
        PROJECT_ROOT.parent / "K&F中英文视频LOGO",
    ]
    if EMBEDDED_RESOURCES_ROOT:
        candidates.insert(1, EMBEDDED_RESOURCES_ROOT / "brand_assets" / "K&F中英文视频LOGO")

    brand_root = next((c for c in candidates if c.is_dir()), candidates[0])

    # Build Unicode-normalized (NFC + lowercase) filename lookup index for macOS APFS/HFS+ resilience
    norm_index: Dict[str, str] = {}
    if brand_root.is_dir():
        for fp in brand_root.rglob("*"):
            if fp.is_file() and not fp.name.startswith("."):
                k_name = unicodedata.normalize("NFC", fp.name).lower()
                norm_index[k_name] = str(fp)

    def pick(rel: str) -> str:
        p = brand_root / rel
        if p.is_file():
            return str(p)
        target_name = unicodedata.normalize("NFC", Path(rel).name).lower()
        return norm_index.get(target_name, "")

    return {
        "slots": {
            "cn_16x9": {
                "label": "16:9 中文专属 (CN 4K)",
                "watermark": pick("K&F 中文版本/1920x1080 CN版本/K&F 1920x1080 角标CN.png"),
                "ending": pick("K&F 中文版本/1920x1080 CN版本/K&F 1920x1080 片尾 CN.mov"),
            },
            "intl_16x9": {
                "label": "16:9 海外通用 (US/DE/JP/ES/IT/FR & B2B)",
                "watermark": pick("K&F 英文版本/1920x1080 US版本/K&F 1920x1080 角标 US.png"),
                "ending": pick("K&F 英文版本/1920x1080 US版本/K&F 1920x1080 片尾 US.mov"),
            },
            "cn_3x4": {
                "label": "3:4 中文专属 (1500×2000)",
                "watermark": pick("K&F 中文版本/1500X2000 CN版本/K&F 1500x2000 角标CN.png"),
                "ending": pick("K&F 中文版本/1500X2000 CN版本/K&F 1500x2000 片尾 CN.mov"),
            },
            "en_3x4": {
                "label": "3:4 英文专属 (1500×2000)",
                "watermark": pick("K&F 英文版本/1500X2000 US版本/K&F 1500x2000 角标 US.png"),
                "ending": pick("K&F 英文版本/1500X2000 US版本/K&F 1500x2000 片尾 US.mov"),
            },
            "cn_9x16": {
                "label": "9:16 中文专属 (原生竖版)",
                "watermark": pick("K&F 中文版本/1080x1920 CN版本/K&F 1080x1920 角标CN.png"),
                "ending": pick("K&F 中文版本/1080x1920 CN版本/K&F 1080x1920 片尾 CN.mov"),
            },
            "en_9x16": {
                "label": "9:16 海外通用 (原生竖版)",
                "watermark": pick("K&F 英文版本/1080x1920 US版本/K&F 1080x1920 角标 US.png"),
                "ending": pick("K&F 英文版本/1080x1920 US版本/K&F 1080x1920 片尾 US.mov"),
            },
        },
        "ai_badges": {
            "16:9": pick("AI-标识/US 16比9-AI标识.png"),
            "3:4": pick("AI-标识/US 3比4-AI标识.png"),
            "9:16": pick("AI-标识/US 9比16-AI标识.png"),
        },
    }


def default_presets() -> List[Dict[str, Any]]:
    """The locked 12-version K&F CONCEPT standard delivery matrix."""
    return [
        # Group A: 7x 4K Multi-language (<100MB)
        {
            "id": "cn_4k",
            "code": "CN",
            "name": "CN 中文 4K 版",
            "category": "4k_multilang",
            "enabled": True,
            "width": 3840,
            "height": 2160,
            "ratio": "16:9",
            "lang": "CN",
            "subtitle_enabled": True,
            "brand_slot": "cn_16x9",
            "watermark_enabled": True,
            "ending_enabled": True,
            "ai_badge_enabled": True,
            "max_size_mb": 100,
            "sweet_spot_kbps": 18500,
            "filename_pattern": "{base}(CN).mp4",
        },
        {
            "id": "us_4k",
            "code": "US",
            "name": "US 英语 4K 版",
            "category": "4k_multilang",
            "enabled": True,
            "width": 3840,
            "height": 2160,
            "ratio": "16:9",
            "lang": "US",
            "subtitle_enabled": True,
            "brand_slot": "intl_16x9",
            "watermark_enabled": True,
            "ending_enabled": True,
            "ai_badge_enabled": True,
            "max_size_mb": 100,
            "sweet_spot_kbps": 18500,
            "filename_pattern": "{base}(US).mp4",
        },
        {
            "id": "de_4k",
            "code": "DE",
            "name": "DE 德语 4K 版",
            "category": "4k_multilang",
            "enabled": True,
            "width": 3840,
            "height": 2160,
            "ratio": "16:9",
            "lang": "DE",
            "subtitle_enabled": True,
            "brand_slot": "intl_16x9",
            "watermark_enabled": True,
            "ending_enabled": True,
            "ai_badge_enabled": True,
            "max_size_mb": 100,
            "sweet_spot_kbps": 18500,
            "filename_pattern": "{base}(DE).mp4",
        },
        {
            "id": "jp_4k",
            "code": "JP",
            "name": "JP 日语 4K 版",
            "category": "4k_multilang",
            "enabled": True,
            "width": 3840,
            "height": 2160,
            "ratio": "16:9",
            "lang": "JP",
            "subtitle_enabled": True,
            "brand_slot": "intl_16x9",
            "watermark_enabled": True,
            "ending_enabled": True,
            "ai_badge_enabled": True,
            "max_size_mb": 100,
            "sweet_spot_kbps": 18500,
            "filename_pattern": "{base}(JP).mp4",
        },
        {
            "id": "es_4k",
            "code": "ES",
            "name": "ES 西语 4K 版",
            "category": "4k_multilang",
            "enabled": True,
            "width": 3840,
            "height": 2160,
            "ratio": "16:9",
            "lang": "ES",
            "subtitle_enabled": True,
            "brand_slot": "intl_16x9",
            "watermark_enabled": True,
            "ending_enabled": True,
            "ai_badge_enabled": True,
            "max_size_mb": 100,
            "sweet_spot_kbps": 18500,
            "filename_pattern": "{base}(ES).mp4",
        },
        {
            "id": "it_4k",
            "code": "IT",
            "name": "IT 意语 4K 版",
            "category": "4k_multilang",
            "enabled": True,
            "width": 3840,
            "height": 2160,
            "ratio": "16:9",
            "lang": "IT",
            "subtitle_enabled": True,
            "brand_slot": "intl_16x9",
            "watermark_enabled": True,
            "ending_enabled": True,
            "ai_badge_enabled": True,
            "max_size_mb": 100,
            "sweet_spot_kbps": 18500,
            "filename_pattern": "{base}(IT).mp4",
        },
        {
            "id": "fr_4k",
            "code": "FR",
            "name": "FR 法语 4K 版",
            "category": "4k_multilang",
            "enabled": True,
            "width": 3840,
            "height": 2160,
            "ratio": "16:9",
            "lang": "FR",
            "subtitle_enabled": True,
            "brand_slot": "intl_16x9",
            "watermark_enabled": True,
            "ending_enabled": True,
            "ai_badge_enabled": True,
            "max_size_mb": 100,
            "sweet_spot_kbps": 18500,
            "filename_pattern": "{base}(FR).mp4",
        },
        # Group B: 2x B2B 1080P English
        {
            "id": "b2b_1080p",
            "code": "B2B",
            "name": "B2B 版本 (1080P)",
            "category": "b2b",
            "enabled": True,
            "width": 1920,
            "height": 1080,
            "ratio": "16:9",
            "lang": "US",
            "subtitle_enabled": True,
            "brand_slot": "intl_16x9",
            "watermark_enabled": True,
            "ending_enabled": True,
            "ai_badge_enabled": True,
            "max_size_mb": 50,
            "sweet_spot_kbps": 9500,
            "filename_pattern": "{base}(B2B).mp4",
        },
        {
            "id": "b2b_nologo_1080p",
            "code": "B2B_NoLogo",
            "name": "B2B 无角标版本 (1080P)",
            "category": "b2b",
            "enabled": True,
            "width": 1920,
            "height": 1080,
            "ratio": "16:9",
            "lang": "US",
            "subtitle_enabled": True,
            "brand_slot": "intl_16x9",
            "watermark_enabled": False,
            "ending_enabled": True,
            "ai_badge_enabled": True,
            "max_size_mb": 50,
            "sweet_spot_kbps": 9500,
            "filename_pattern": "{base}(B2B)无角标.mp4",
        },
        # Group C: 2x 3:4 Vertical (1500x2000)
        {
            "id": "cn_3x4",
            "code": "CN_3x4",
            "name": "3:4 中文竖屏版",
            "category": "vertical_3x4",
            "enabled": True,
            "width": 1500,
            "height": 2000,
            "ratio": "3:4",
            "lang": "CN",
            "subtitle_enabled": True,
            "brand_slot": "cn_3x4",
            "watermark_enabled": True,
            "ending_enabled": True,
            "ai_badge_enabled": True,
            "max_size_mb": 100,
            "sweet_spot_kbps": 20000,
            "filename_pattern": "{base}(CN)3比4.mp4",
        },
        {
            "id": "us_3x4",
            "code": "US_3x4",
            "name": "3:4 英文竖屏版",
            "category": "vertical_3x4",
            "enabled": True,
            "width": 1500,
            "height": 2000,
            "ratio": "3:4",
            "lang": "US",
            "subtitle_enabled": True,
            "brand_slot": "en_3x4",
            "watermark_enabled": True,
            "ending_enabled": True,
            "ai_badge_enabled": True,
            "max_size_mb": 100,
            "sweet_spot_kbps": 20000,
            "filename_pattern": "{base}(US)3比4.mp4",
        },
        # Group D: 1x 9:16 English TikTok (No Watermark, No Ending)
        {
            "id": "us_9x16",
            "code": "US_9x16",
            "name": "9:16 英文纯净版 (TikTok)",
            "category": "vertical_9x16",
            "enabled": True,
            "width": 1080,
            "height": 1920,
            "ratio": "9:16",
            "lang": "US",
            "subtitle_enabled": True,
            "brand_slot": None,
            "watermark_enabled": False,
            "ending_enabled": False,
            "ai_badge_enabled": True,
            "max_size_mb": 100,
            "sweet_spot_kbps": 18000,
            "filename_pattern": "{base}(US)9比16_tiktok.mp4",
        },
    ]


def detect_vertical_ratio_bucket(width: int, height: int) -> str:
    """Classify a native vertical video as `3:4` or `9:16` based on aspect ratio."""
    if height <= 0:
        return "9:16"
    ar = width / float(height)
    return "3:4" if abs(ar - 0.75) <= 0.085 else "9:16"


def build_native_vertical_presets(
    width: int,
    height: int,
    watermark_enabled: bool = True,
    ending_enabled: bool = True,
) -> List[Dict[str, Any]]:
    """Build the 7-language native vertical passthrough matrix matching the imported video's exact resolution."""
    ratio = detect_vertical_ratio_bucket(width, height)
    cn_slot = "cn_3x4" if ratio == "3:4" else "cn_9x16"
    intl_slot = "en_3x4" if ratio == "3:4" else "en_9x16"
    lang_defs = [
        ("CN", "中文竖版", cn_slot),
        ("US", "英语竖版", intl_slot),
        ("DE", "德语竖版", intl_slot),
        ("JP", "日语竖版", intl_slot),
        ("ES", "西语竖版", intl_slot),
        ("IT", "意语竖版", intl_slot),
        ("FR", "法语竖版", intl_slot),
    ]
    presets: List[Dict[str, Any]] = []
    for code, label, slot in lang_defs:
        presets.append({
            "id": f"vert_{code.lower()}",
            "code": code,
            "name": f"{code} {label}",
            "category": "native_vertical",
            "enabled": True,
            "width": int(width),
            "height": int(height),
            "ratio": ratio,
            "lang": code,
            "native_passthrough": True,
            "subtitle_enabled": True,
            "brand_slot": slot,
            "watermark_enabled": bool(watermark_enabled),
            "ending_enabled": bool(ending_enabled),
            "ai_badge_enabled": True,
            "max_size_mb": 100,
            "sweet_spot_kbps": 45000,
            "filename_pattern": f"{{base}}({code}).mp4",
        })
    return presets


def default_fonts() -> Dict[str, Dict[str, Any]]:
    return {
        "CN": {"family": "Source Han Sans CN", "weight": "Heavy", "base_size_1080p": 46},
        "JP": {"family": "Noto Sans JP", "weight": "ExtraBold", "base_size_1080p": 44},
        "US": {"family": "Montserrat", "weight": "ExtraBold", "base_size_1080p": 44},
        "DE": {"family": "Montserrat", "weight": "ExtraBold", "base_size_1080p": 44},
        "ES": {"family": "Montserrat", "weight": "ExtraBold", "base_size_1080p": 44},
        "IT": {"family": "Montserrat", "weight": "ExtraBold", "base_size_1080p": 44},
        "FR": {"family": "Montserrat", "weight": "ExtraBold", "base_size_1080p": 44},
    }


def _default_output_root() -> str:
    # When running as a standalone shared .app (or live_app hot-update), NEVER output inside internal folders!
    pr = str(PROJECT_ROOT)
    if ".app/Contents/Resources" in pr or "Application Support/KFVideoDeliveryStudio" in pr:
        return str(Path.home() / "Desktop" / "K&F交付输出")
    return str(WORKSPACE_ROOT / "交付输出")


DEFAULT_UPDATE_REPO = "https://github.com/th3eex/kf-video-delivery-studio"


def _is_valid_asset_file(path: Any) -> bool:
    if not isinstance(path, str):
        return False
    p = path.strip()
    if not p or "/AppTranslocation/" in p:
        return False
    return os.path.isfile(p)


def _heal_brand_assets(saved: Dict[str, Any], fresh: Dict[str, Any]) -> bool:
    """Auto-repair missing, empty, moved, or AppTranslocation brand asset paths from bundled defaults."""
    changed = False
    ba = saved.get("brand_assets")
    if not isinstance(ba, dict):
        saved["brand_assets"] = fresh
        return True

    slots = ba.get("slots")
    if not isinstance(slots, dict):
        ba["slots"] = fresh.get("slots", {})
        changed = True
    else:
        for slot_id, def_slot in (fresh.get("slots") or {}).items():
            cur_slot = slots.get(slot_id)
            if not isinstance(cur_slot, dict):
                slots[slot_id] = dict(def_slot)
                changed = True
                continue
            if not cur_slot.get("label"):
                cur_slot["label"] = def_slot.get("label", slot_id)
                changed = True
            for field in ("watermark", "ending"):
                if not _is_valid_asset_file(cur_slot.get(field)) and _is_valid_asset_file(def_slot.get(field)):
                    cur_slot[field] = def_slot[field]
                    changed = True

    ai_badges = ba.get("ai_badges")
    if not isinstance(ai_badges, dict):
        ba["ai_badges"] = fresh.get("ai_badges", {})
        changed = True
    else:
        for ratio, def_path in (fresh.get("ai_badges") or {}).items():
            if not _is_valid_asset_file(ai_badges.get(ratio)) and _is_valid_asset_file(def_path):
                ai_badges[ratio] = def_path
                changed = True

    return changed


def load_settings() -> Dict[str, Any]:
    defaults = {
        "output_root": _default_output_root(),
        "concurrency": 2,
        "use_hw_accel": True,
        "ai_badge_auto": True,
        "ending_fade_duration": 1.0,
        "ending_default_overlap": 1.48,
        "update_repo_url": DEFAULT_UPDATE_REPO,
        "update_token": "",
        "auto_check_update": True,
        "brand_assets": discover_default_brand_assets(),
        "presets": default_presets(),
        "fonts": default_fonts(),
    }
    if SETTINGS_FILE.exists():
        try:
            saved = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
            # Shallow merge so newly added keys always exist, and populate default repo if still empty
            changed = False
            for k, v in defaults.items():
                if k not in saved:
                    saved[k] = v
                    changed = True
            if not (saved.get("update_repo_url") or "").strip():
                saved["update_repo_url"] = DEFAULT_UPDATE_REPO
                changed = True
            # Auto-heal empty/stale/AppTranslocation output_root or brand asset paths (watermarks, endings, AI badges)
            cur_out = str(saved.get("output_root") or "")
            if not cur_out or "/AppTranslocation/" in cur_out or ".app/Contents/Resources" in cur_out:
                saved["output_root"] = defaults["output_root"]
                changed = True
            if _heal_brand_assets(saved, defaults["brand_assets"]):
                changed = True
            # Auto-unify legacy western base font sizes (DE=42 / ES,IT,FR=43 -> 44) so identical text renders identically
            saved_fonts = saved.get("fonts")
            if isinstance(saved_fonts, dict):
                legacy_sizes = {"DE": 42, "ES": 43, "IT": 43, "FR": 43}
                for lg_k, old_sz in legacy_sizes.items():
                    fc = saved_fonts.get(lg_k)
                    if isinstance(fc, dict) and fc.get("family") == "Montserrat" and fc.get("base_size_1080p") == old_sz:
                        fc["base_size_1080p"] = 44
                        changed = True
            if changed:
                save_settings(saved)
            return saved
        except Exception:
            pass
    save_settings(defaults)
    return defaults


def save_settings(data: Dict[str, Any]) -> Dict[str, Any]:
    APP_DATA_DIR.mkdir(parents=True, exist_ok=True)
    SETTINGS_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    return data


def load_history() -> List[Dict[str, Any]]:
    if HISTORY_FILE.exists():
        try:
            return json.loads(HISTORY_FILE.read_text(encoding="utf-8"))
        except Exception:
            return []
    return []


def append_history(entry: Dict[str, Any]) -> None:
    items = load_history()
    items.insert(0, entry)
    items = items[:100]
    HISTORY_FILE.write_text(json.dumps(items, ensure_ascii=False, indent=2), encoding="utf-8")


def _atomic_write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def save_session_cache(session_data: Dict[str, Any]) -> None:
    _atomic_write_json(SESSION_FILE, session_data)


def load_session_cache() -> Optional[Dict[str, Any]]:
    if not SESSION_FILE.exists():
        return None
    try:
        return json.loads(SESSION_FILE.read_text(encoding="utf-8"))
    except Exception:
        return None


def clear_session_cache() -> None:
    if SESSION_FILE.exists():
        try:
            SESSION_FILE.unlink()
        except OSError:
            pass


def save_project_draft(draft_key: str, draft_data: Dict[str, Any]) -> None:
    if not draft_key:
        return
    _atomic_write_json(DRAFTS_DIR / f"{draft_key}.json", draft_data)


def load_project_draft(draft_key: str) -> Optional[Dict[str, Any]]:
    p = DRAFTS_DIR / f"{draft_key}.json"
    if not p.exists():
        return None
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return None
