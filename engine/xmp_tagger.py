"""MP4 XMP metadata tagger for `contains-synthetic-performer` compliance.

Writes standard Adobe/ISO XMP `dc:subject -> rdf:Bag -> rdf:li` containing
`contains-synthetic-performer` into MP4 files, and verifies by reading back.

Strategy:
1. Primary: use `exiftool` (if installed, e.g. `/usr/local/bin/exiftool` or `/opt/homebrew/bin/exiftool`)
   producing bit-identical XMP structure to standard ExifTool outputs.
2. Fallback (zero external dependency for cross-platform deployment): append a spec-compliant
   ISO/IEC 14496-12 top-level XMP `uuid` box (UUID: BE7ACFCB-97A9-42E8-9C71-999491E3AFAC).
   Appending a top-level box at EOF preserves all `stco`/`co64` chunk offsets safely.
3. Strict read-back verification confirms the tag is genuinely present on disk.
"""

import os
import struct
import subprocess
from typing import Any, Dict, Tuple

from .config import find_binary

SYNTHETIC_TAG = "contains-synthetic-performer"
XMP_UUID = bytes.fromhex("be7acfcb97a942e89c71999491e3afac")

XMP_TEMPLATE = (
    "<?xpacket begin='\ufeff' id='W5M0MpCehiHzreSzNTczkc9d'?>\n"
    "<x:xmpmeta xmlns:x='adobe:ns:meta/' x:xmptk='K&F Video Delivery Studio'>\n"
    "<rdf:RDF xmlns:rdf='http://www.w3.org/1999/02/22-rdf-syntax-ns#'>\n"
    " <rdf:Description rdf:about=''\n"
    "  xmlns:dc='http://purl.org/dc/elements/1.1/'>\n"
    "  <dc:subject>\n"
    "   <rdf:Bag>\n"
    "    <rdf:li>{tag}</rdf:li>\n"
    "   </rdf:Bag>\n"
    "  </dc:subject>\n"
    " </rdf:Description>\n"
    "</rdf:RDF>\n"
    "</x:xmpmeta>\n"
    "<?xpacket end='w'?>"
)


def get_exiftool() -> str:
    p = find_binary("exiftool")
    return p if (os.path.isfile(p) and os.access(p, os.X_OK)) else ""


def verify_synthetic_tag(mp4_path: str, tag: str = SYNTHETIC_TAG) -> Tuple[bool, str]:
    """Read back MP4 XMP metadata to confirm `dc:subject` contains `contains-synthetic-performer`."""
    if not os.path.isfile(mp4_path):
        return False, "文件不存在"

    exiftool = get_exiftool()
    if exiftool:
        try:
            out = subprocess.check_output(
                [exiftool, "-s3", "-XMP-dc:Subject", mp4_path],
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=15,
            ).strip()
            subjects = [s.strip() for s in out.split(",") if s.strip()]
            if tag in subjects or tag in out:
                return True, f"ExifTool 验证通过 (XMP-dc:Subject={out})"
        except Exception:
            pass

    # Fallback binary XMP box inspection (checks both top-level uuid and moov/udta XMP)
    try:
        target_bytes = f"<rdf:li>{tag}</rdf:li>".encode("utf-8")
        with open(mp4_path, "rb") as f:
            size = os.path.getsize(mp4_path)
            # XMP sits either near the front (faststart moov) or at EOF (appended uuid)
            head = f.read(min(size, 4 * 1024 * 1024))
            if b"dc:subject" in head and target_bytes in head:
                return True, "XMP 元数据验证通过 (dc:subject/rdf:Bag/rdf:li)"
            if size > 4 * 1024 * 1024:
                f.seek(max(0, size - 2 * 1024 * 1024))
                tail = f.read()
                if b"dc:subject" in tail and target_bytes in tail:
                    return True, "XMP 元数据验证通过 (dc:subject/rdf:Bag/rdf:li)"
    except Exception as e:
        return False, f"校验读取异常: {e}"

    return False, "未在 MP4 XMP dc:subject 中检测到标签"


def has_synthetic_tag(mp4_path: str) -> bool:
    ok, _ = verify_synthetic_tag(mp4_path, SYNTHETIC_TAG)
    return ok


def _write_via_python_uuid(mp4_path: str, tag: str = SYNTHETIC_TAG) -> None:
    xmp_bytes = XMP_TEMPLATE.format(tag=tag).encode("utf-8")
    box_size = 8 + len(XMP_UUID) + len(xmp_bytes)
    header = struct.pack(">I4s", box_size, b"uuid")
    with open(mp4_path, "ab") as f:
        f.write(header)
        f.write(XMP_UUID)
        f.write(xmp_bytes)


def write_synthetic_performer_tag(mp4_path: str, tag: str = SYNTHETIC_TAG) -> Dict[str, Any]:
    """Inject `contains-synthetic-performer` into MP4 XMP dc:subject and verify success."""
    if not os.path.isfile(mp4_path):
        return {
            "applied": False,
            "verified": False,
            "tag": tag,
            "method": "none",
            "message": "目标 MP4 文件不存在",
        }

    method = "none"
    err_msg = ""
    exiftool = get_exiftool()

    if exiftool:
        try:
            proc = subprocess.run(
                [
                    exiftool,
                    "-overwrite_original",
                    f"-XMP-dc:Subject={tag}",
                    mp4_path,
                ],
                capture_output=True,
                text=True,
                timeout=30,
            )
            if proc.returncode == 0:
                method = "exiftool"
            else:
                err_msg = (proc.stderr or proc.stdout).strip()
        except Exception as e:
            err_msg = str(e)

    # Fallback to pure-Python ISO MP4 XMP uuid box writer if exiftool unavailable or failed
    if method == "none":
        try:
            _write_via_python_uuid(mp4_path, tag)
            method = "mp4_uuid_xmp"
        except Exception as e:
            return {
                "applied": False,
                "verified": False,
                "tag": tag,
                "method": "failed",
                "message": f"写入失败: {err_msg or e}",
            }

    verified, verify_msg = verify_synthetic_tag(mp4_path, tag)
    return {
        "applied": verified,
        "verified": verified,
        "tag": tag,
        "method": method,
        "message": verify_msg if verified else f"写入后回读校验失败: {verify_msg}",
    }
