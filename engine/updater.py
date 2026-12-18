"""In-app online update engine supporting GitHub Releases, Gitee Releases, and custom latest.json URLs.

Features:
- Supports public & private GitHub / Gitee repositories (optional access token)
- Semantic version comparison (e.g. 1.1.0 > 1.0.0)
- Streaming download with live progress reporting & optional SHA256 verification
- Safe hot-swap update preserving colleague's embedded `brand_assets/`, settings, drafts, and history
- Seamless macOS `.app` relaunch after update
"""

import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.request
import zipfile
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from .config import APP_DATA_DIR, PROJECT_ROOT
from .logger import LOGGER, load_version_info

LIVE_APP_DIR = APP_DATA_DIR / "live_app" / "kf-delivery-studio"


def parse_semver(ver: str) -> Tuple[int, ...]:
    cleaned = (ver or "0.0.0").strip().lstrip("vV")
    cleaned = cleaned.split("-", 1)[0].split("+", 1)[0]
    parts = []
    for seg in cleaned.split("."):
        m = re.match(r"(\d+)", seg)
        parts.append(int(m.group(1)) if m else 0)
    while len(parts) < 3:
        parts.append(0)
    return tuple(parts[:4])


def is_newer_version(remote_ver: str, local_ver: str) -> bool:
    return parse_semver(remote_ver) > parse_semver(local_ver)


def _http_get_json(url: str, token: str = "", timeout: int = 12, bust_cache: bool = False) -> Any:
    headers = {
        "User-Agent": "KF-Video-Delivery-Studio-Updater/1.1",
        "Accept": "application/json",
        "Cache-Control": "no-cache",
        "Pragma": "no-cache",
    }
    if bust_cache:
        sep = "&" if "?" in url else "?"
        url = f"{url}{sep}_t={int(time.time())}"
    if token:
        if "gitee.com" in url:
            sep = "&" if "?" in url else "?"
            url = f"{url}{sep}access_token={token}"
        else:
            headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _parse_github_owner_repo(repo_or_url: str) -> Optional[Tuple[str, str]]:
    s = (repo_or_url or "").strip().rstrip("/")
    gh_m = re.match(r"^https?://github\.com/([^/]+)/([^/]+?)(?:\.git|/releases.*)?$", s, re.I)
    if gh_m:
        return gh_m.group(1), gh_m.group(2)
    short_m = re.match(r"^([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)$", s)
    if short_m:
        return short_m.group(1), short_m.group(2)
    return None


def _resolve_release_source(repo_or_url: str) -> Tuple[str, str]:
    """Return (provider, api_url) for GitHub, Gitee, or custom latest.json URL."""
    s = (repo_or_url or "").strip().rstrip("/")
    if not s:
        raise ValueError("尚未在「偏好设置」中配置 Gitee / GitHub 更新仓库地址")

    if s.endswith(".json"):
        return "json", s

    gh = _parse_github_owner_repo(s)
    if gh:
        owner, repo = gh
        return "github", f"https://api.github.com/repos/{owner}/{repo}/releases/latest"

    gt_m = re.match(r"^https?://gitee\.com/([^/]+)/([^/]+?)(?:\.git|/releases.*)?$", s, re.I)
    if gt_m:
        owner, repo = gt_m.group(1), gt_m.group(2)
        return "gitee", f"https://gitee.com/api/v5/repos/{owner}/{repo}/releases/latest"

    raise ValueError("更新源地址格式无法识别，请填写 Gitee/GitHub 仓库链接或 latest.json 地址")


def _pick_release_assets(assets: List[Dict[str, Any]]) -> Tuple[str, str, int, str]:
    """Pick preferred update zip and optional latest.json metadata URL from release assets."""
    update_url = ""
    update_name = ""
    update_size = 0
    manifest_url = ""

    # First pass: locate manifest & preferred lightweight `kf-studio-update-*.zip`
    for a in assets:
        name = (a.get("name") or "").strip()
        dl = a.get("browser_download_url") or a.get("download_url") or ""
        if not dl:
            continue
        low = name.lower()
        if low == "latest.json":
            manifest_url = dl
        elif low.endswith(".zip") and "update" in low:
            update_url = dl
            update_name = name
            update_size = int(a.get("size") or 0)

    # Fallback: any .zip release archive (e.g. full bundle zip)
    if not update_url:
        for a in assets:
            name = (a.get("name") or "").strip()
            dl = a.get("browser_download_url") or a.get("download_url") or ""
            if dl and name.lower().endswith(".zip"):
                update_url = dl
                update_name = name
                update_size = int(a.get("size") or 0)
                break

    return update_url, update_name, update_size, manifest_url


def check_for_updates(repo_or_url: str, token: str = "") -> Dict[str, Any]:
    """Query Gitee / GitHub Releases or latest.json and compare against local VERSION.json."""
    local_info = load_version_info()
    local_ver = local_info.get("version", "1.0.0")

    provider, api_url = _resolve_release_source(repo_or_url)
    gh_pair = _parse_github_owner_repo(repo_or_url) if provider == "github" else None

    # For public GitHub repos (no token), prefer direct static release CDN `latest.json`:
    # Zero API rate limit (completely avoids shared office/VPN IP HTTP 403 rate limits!).
    if provider == "github" and gh_pair and not token:
        owner, repo = gh_pair
        direct_manifest_url = f"https://github.com/{owner}/{repo}/releases/latest/download/latest.json"
        LOGGER.info("Updater", f"正在检查更新 (github-cdn): {direct_manifest_url}")
        try:
            mf = _http_get_json(direct_manifest_url, token="", timeout=12, bust_cache=True)
            remote_ver = str(mf.get("version", "")).lstrip("vV")
            if remote_ver:
                asset_name = str(mf.get("asset_name", "")).strip()
                download_url = str(mf.get("download_url", "")).strip()
                if not download_url and asset_name:
                    download_url = f"https://github.com/{owner}/{repo}/releases/latest/download/{asset_name}"
                ch = mf.get("changelog") or []
                notes_lines = ch if isinstance(ch, list) else [str(ch)]
                asset_size = int(mf.get("size") or 0)
                has_update = bool(is_newer_version(remote_ver, local_ver))
                result = {
                    "provider": "github",
                    "local_version": local_ver,
                    "remote_version": remote_ver,
                    "has_update": has_update,
                    "release_date": str(mf.get("release_date", "")),
                    "changelog": notes_lines[:20],
                    "download_url": download_url,
                    "asset_name": asset_name,
                    "asset_size_mb": round(asset_size / (1024 * 1024), 2) if asset_size else None,
                    "sha256": str(mf.get("sha256", "")).strip().lower(),
                    "release_page": f"https://github.com/{owner}/{repo}/releases/latest",
                }
                LOGGER.info(
                    "Updater",
                    f"检查更新完成 (CDN直链)：本地 v{local_ver} vs 远端 v{remote_ver} -> {'有新版本' if has_update else '已是最新'}",
                )
                return result
        except Exception as e:
            LOGGER.warn("Updater", f"GitHub CDN 直链读取 latest.json 未命中，回退至 API 检查: {e}")

    LOGGER.info("Updater", f"正在检查更新 ({provider}): {api_url}")

    try:
        data = _http_get_json(api_url, token=token)
    except urllib.error.HTTPError as e:
        if e.code == 404:
            raise ValueError("未找到该仓库的 Release（请确认仓库地址正确，且已发布至少一个 Release）")
        if e.code == 403:
            rem = (e.headers.get("X-RateLimit-Remaining") or "").strip() if e.headers else ""
            if rem == "0":
                raise ValueError("GitHub API 当前共享 IP 限流 (HTTP 403)，请稍后重试或在偏好设置填写 GitHub Token")
            raise ValueError("仓库访问受限 (HTTP 403)：可能是当前网络节点被限流或仓库为私有，可稍后重试或填写访问 Token")
        if e.code == 401:
            raise ValueError("身份认证失败 (HTTP 401)：请检查偏好设置中的访问 Token 是否有效")
        raise ValueError(f"检查更新请求失败: HTTP {e.code}")
    except Exception as e:
        raise ValueError(f"无法连接更新服务器: {e}")

    remote_ver = ""
    release_date = ""
    notes_lines: List[str] = []
    download_url = ""
    asset_name = ""
    asset_size = 0
    sha256 = ""
    release_page = ""

    if provider == "json":
        remote_ver = str(data.get("version", "")).lstrip("vV")
        release_date = str(data.get("release_date", ""))
        ch = data.get("changelog") or []
        notes_lines = ch if isinstance(ch, list) else [str(ch)]
        download_url = str(data.get("download_url", ""))
        asset_name = os.path.basename(download_url) if download_url else ""
        asset_size = int(data.get("size") or 0)
        sha256 = str(data.get("sha256", "")).strip().lower()
        release_page = str(data.get("release_url", ""))
    else:
        tag = str(data.get("tag_name") or data.get("name") or "").strip()
        remote_ver = tag.lstrip("vV")
        pub = str(data.get("published_at") or data.get("created_at") or "")
        release_date = pub[:10] if len(pub) >= 10 else pub
        body_txt = str(data.get("body") or "").strip()
        notes_lines = [ln.strip("-*• ").strip() for ln in body_txt.splitlines() if ln.strip()]
        release_page = str(data.get("html_url") or "")
        assets = data.get("assets") or []
        download_url, asset_name, asset_size, manifest_url = _pick_release_assets(assets)

        # If release includes `latest.json`, read sha256 & structured changelog from it
        if manifest_url:
            try:
                mf = _http_get_json(manifest_url, token=token, timeout=8)
                if mf.get("sha256"):
                    sha256 = str(mf["sha256"]).strip().lower()
                if not notes_lines and mf.get("changelog"):
                    notes_lines = mf["changelog"] if isinstance(mf["changelog"], list) else [str(mf["changelog"])]
                if not download_url and mf.get("download_url"):
                    download_url = str(mf["download_url"])
                    asset_name = os.path.basename(download_url)
            except Exception as e:
                LOGGER.warn("Updater", f"读取 Release 附带 latest.json 失败（将继续使用 Release 信息）: {e}")

    has_update = bool(remote_ver and is_newer_version(remote_ver, local_ver))
    result = {
        "provider": provider,
        "local_version": local_ver,
        "remote_version": remote_ver or local_ver,
        "has_update": has_update,
        "release_date": release_date,
        "changelog": notes_lines[:20],
        "download_url": download_url,
        "asset_name": asset_name,
        "asset_size_mb": round(asset_size / (1024 * 1024), 2) if asset_size else None,
        "sha256": sha256,
        "release_page": release_page,
    }
    LOGGER.info(
        "Updater",
        f"检查更新完成：本地 v{local_ver} vs 远端 v{result['remote_version']} -> {'有新版本' if has_update else '已是最新'}",
    )
    return result


def _sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            chunk = f.read(256 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest().lower()


def _copy_tree_replace(src: Path, dst: Path) -> None:
    if dst.exists():
        shutil.rmtree(dst)
    shutil.copytree(src, dst)


def _is_dir_writable(path: Path) -> bool:
    """True only when `path` is NOT inside a macOS App Translocation mount and actually accepts writes."""
    if "/AppTranslocation/" in str(path):
        return False
    try:
        path.mkdir(parents=True, exist_ok=True)
        probe = path / ".kf_write_probe"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
        return True
    except OSError:
        return False


def _apply_inc_code_to_dir(inc_code: Path, tgt: Path) -> None:
    tgt.mkdir(parents=True, exist_ok=True)
    for sub_dir in ("engine", "ui"):
        if (inc_code / sub_dir).is_dir():
            _copy_tree_replace(inc_code / sub_dir, tgt / sub_dir)
    # Merge `bin/` files individually so bundled standalone `ffmpeg` & `ffprobe` are ALWAYS preserved!
    if (inc_code / "bin").is_dir():
        tgt_bin = tgt / "bin"
        tgt_bin.mkdir(parents=True, exist_ok=True)
        for item in (inc_code / "bin").iterdir():
            if item.is_file():
                dst_item = tgt_bin / item.name
                shutil.copy2(item, dst_item)
                os.chmod(dst_item, 0o755)
    for fn in ("VERSION.json", "CHANGELOG.md"):
        if (inc_code / fn).is_file():
            shutil.copy2(inc_code / fn, tgt / fn)


def resolve_app_bundle_path() -> Optional[Path]:
    env_p = os.environ.get("KF_APP_BUNDLE_PATH", "").strip()
    if env_p and os.path.isdir(env_p) and env_p.endswith(".app"):
        return Path(env_p)
    # Check if PROJECT_ROOT is embedded inside `<App>.app/Contents/Resources/kf-delivery-studio`
    parts = PROJECT_ROOT.parts
    for i, part in enumerate(parts):
        if part.endswith(".app"):
            return Path(*parts[: i + 1])
    # Check sibling `.app` in dev workspace
    sib = PROJECT_ROOT.parent / "K&F Video Delivery Studio.app"
    if sib.is_dir():
        return sib
    return None


def download_and_install_update(
    download_url: str,
    expected_sha256: str = "",
    token: str = "",
    progress_cb: Optional[Callable[[str, float, str], None]] = None,
) -> Dict[str, Any]:
    """Download update ZIP, verify SHA256, hot-swap app code while preserving brand_assets, and prepare relaunch."""
    if not download_url:
        raise ValueError("该 Release 中未找到可下载的 .zip 更新包")

    app_bundle = resolve_app_bundle_path()
    tmp_dir = Path(tempfile.mkdtemp(prefix="kf_update_"))
    zip_path = tmp_dir / "update.zip"

    def emit(stage: str, pct: float, msg: str):
        if progress_cb:
            progress_cb(stage, pct, msg)

    try:
        emit("downloading", 2.0, "正在连接下载服务器...")
        LOGGER.info("Updater", f"开始下载更新包: {download_url}")

        req_url = download_url
        headers = {"User-Agent": "KF-Video-Delivery-Studio-Updater/1.1"}
        if token:
            if "gitee.com" in req_url:
                sep = "&" if "?" in req_url else "?"
                req_url = f"{req_url}{sep}access_token={token}"
            else:
                headers["Authorization"] = f"Bearer {token}"

        req = urllib.request.Request(req_url, headers=headers)
        with urllib.request.urlopen(req, timeout=60) as resp:
            total = int(resp.headers.get("Content-Length") or 0)
            downloaded = 0
            with open(zip_path, "wb") as out_f:
                while True:
                    chunk = resp.read(128 * 1024)
                    if not chunk:
                        break
                    out_f.write(chunk)
                    downloaded += len(chunk)
                    if total > 0:
                        pct = min(75.0, 5.0 + (downloaded / total) * 70.0)
                        emit("downloading", pct, f"下载中 {downloaded/1024/1024:.1f} / {total/1024/1024:.1f} MB")
                    else:
                        emit("downloading", 40.0, f"已下载 {downloaded/1024/1024:.1f} MB...")

        emit("verifying", 80.0, "正在校验更新包完整性...")
        actual_sha = _sha256_file(str(zip_path))
        if expected_sha256 and actual_sha != expected_sha256.lower():
            raise ValueError(f"SHA256 校验失败（预期 {expected_sha256[:12]}...，实际 {actual_sha[:12]}...），已中止安装")
        LOGGER.info("Updater", f"更新包校验通过 sha256={actual_sha[:16]}...")

        emit("installing", 86.0, "正在解压并热替换程序文件...")
        extract_dir = tmp_dir / "extracted"
        with zipfile.ZipFile(zip_path, "r") as zf:
            zf.extractall(extract_dir)

        # Case A: Lightweight incremental update package (`kf-studio-update` layout)
        # Contains `kf-delivery-studio/` and optional `MacOS/KFVideoDeliveryStudio`, `Info.plist`, `AppIcon.icns`
        inc_code = next((p for p in extract_dir.rglob("kf-delivery-studio") if (p / "engine" / "server.py").is_file()), None)
        full_app = next((p for p in extract_dir.rglob("*.app") if (p / "Contents" / "Info.plist").is_file()), None)

        hot_reload = False
        if full_app and app_bundle and _is_dir_writable(app_bundle.parent):
            # Preserve colleague's existing bundled brand_assets & standalone ffmpeg/ffprobe if absent in new app
            old_res = app_bundle / "Contents" / "Resources" / "kf-delivery-studio"
            new_res = full_app / "Contents" / "Resources" / "kf-delivery-studio"
            old_brand = old_res / "brand_assets"
            new_brand = new_res / "brand_assets"
            if old_brand.exists() and not new_brand.exists():
                shutil.copytree(old_brand, new_brand)
            for tool_name in ("ffmpeg", "ffprobe"):
                old_tool = old_res / "bin" / tool_name
                new_tool = new_res / "bin" / tool_name
                if old_tool.is_file() and not new_tool.exists():
                    new_tool.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(old_tool, new_tool)
                    os.chmod(new_tool, 0o755)

            backup_bundle = app_bundle.with_name(app_bundle.name + ".old_backup")
            if backup_bundle.exists():
                shutil.rmtree(backup_bundle)
            os.replace(app_bundle, backup_bundle)
            try:
                shutil.copytree(full_app, app_bundle, symlinks=True)
                shutil.rmtree(backup_bundle, ignore_errors=True)
            except Exception:
                # Rollback cleanly on any failure
                if app_bundle.exists():
                    shutil.rmtree(app_bundle, ignore_errors=True)
                os.replace(backup_bundle, app_bundle)
                raise
            installed_target = str(app_bundle)
        elif inc_code:
            # Prefer writing directly into `.app` + active PROJECT_ROOT when writable;
            # if running inside a read-only mount (e.g. macOS App Translocation), seamlessly
            # install into user-writable `~/Library/Application Support/KFVideoDeliveryStudio/live_app/`!
            candidates: List[Path] = []
            if app_bundle:
                candidates.append(app_bundle / "Contents" / "Resources" / "kf-delivery-studio")
            if PROJECT_ROOT.exists() and (not candidates or PROJECT_ROOT.resolve() != candidates[0].resolve()):
                candidates.append(PROJECT_ROOT)

            writable_targets = [c for c in candidates if _is_dir_writable(c)]
            if writable_targets:
                for tgt in writable_targets:
                    _apply_inc_code_to_dir(inc_code, tgt)
                if LIVE_APP_DIR.exists() and LIVE_APP_DIR.resolve() not in {t.resolve() for t in writable_targets}:
                    _apply_inc_code_to_dir(inc_code, LIVE_APP_DIR)

                # Also update native host binary / Info.plist / AppIcon if app_bundle itself is writable
                if app_bundle and _is_dir_writable(app_bundle / "Contents" / "MacOS"):
                    host_bin = next((p for p in extract_dir.rglob("KFVideoDeliveryStudio") if p.is_file()), None)
                    if host_bin:
                        dst_bin = app_bundle / "Contents" / "MacOS" / "KFVideoDeliveryStudio"
                        shutil.copy2(host_bin, dst_bin)
                        os.chmod(dst_bin, 0o755)
                    plist_src = next((p for p in extract_dir.rglob("Info.plist") if p.is_file()), None)
                    if plist_src:
                        shutil.copy2(plist_src, app_bundle / "Contents" / "Info.plist")
                    icns_src = next((p for p in extract_dir.rglob("AppIcon.icns") if p.is_file()), None)
                    if icns_src:
                        shutil.copy2(icns_src, app_bundle / "Contents" / "Resources" / "AppIcon.icns")
                installed_target = str(writable_targets[0])
            else:
                LOGGER.warn("Updater", f"检测到只读运行环境（如 App Translocation），自动切换至用户目录热更新: {LIVE_APP_DIR}")
                _apply_inc_code_to_dir(inc_code, LIVE_APP_DIR)
                hot_reload = True
                installed_target = str(LIVE_APP_DIR)
        else:
            raise ValueError("更新包结构无效：未找到 .app 或 kf-delivery-studio 更新目录")

        # Clear macOS quarantine attribute & refresh bundle timestamp when writable
        if app_bundle and app_bundle.exists() and not hot_reload and _is_dir_writable(app_bundle / "Contents"):
            subprocess.run(["xattr", "-cr", str(app_bundle)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            subprocess.run(["touch", str(app_bundle)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

        emit("ready_restart", 100.0, "更新安装完成，正在重启软件...")
        LOGGER.info("Updater", f"更新安装成功，目标路径: {installed_target} (hot_reload={hot_reload})")
        return {
            "ok": True,
            "installed_target": installed_target,
            "app_bundle": str(app_bundle) if app_bundle else "",
            "hot_reload": hot_reload,
            "sha256": actual_sha,
        }
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)
