"""Fault-tolerant CSV / XLSX multilingual subtitle table parser.

Handles real-world K&F demand tables:
- Metadata header block in top rows (automatically extracts SKU)
- Multi-line header cells (e.g., '中文解说\\n（标红核心卖点）', 'EN', 'DE', 'JP', 'ES', 'IT', 'FR')
- Inline note rows (e.g., '其他站点只翻译红色文字的内容')
- Footer disclaimer rows (e.g., '（注：部分内容由豆包 AI 生成）')
- Aligns by row order with normalized Chinese similarity check against FCPXML subtitles
"""

import csv
import difflib
import re
from pathlib import Path
from typing import Any, Dict, List, Tuple

TARGET_LANGS = ["CN", "US", "DE", "JP", "ES", "IT", "FR"]

HEADER_ALIASES = {
    "CN": ["cn", "zh", "zh-cn", "chinese", "中文", "中文解说", "中文文案", "中文字幕", "简体中文", "繁体中文", "繁體中文", "汉语", "漢語"],
    "US": ["us", "en", "en-us", "en-gb", "uk", "eng", "english", "英文", "英语", "英語", "美语"],
    "DE": ["de", "deu", "ger", "german", "deutsch", "德文", "德语", "德語"],
    "JP": ["jp", "ja", "jpn", "japanese", "日本語", "日本语", "日文", "日语", "日語", "にほんご"],
    "ES": ["es", "esp", "spa", "spanish", "español", "espanol", "西文", "西语", "西語", "西班牙语", "西班牙語"],
    "IT": ["it", "ita", "italian", "italiano", "意文", "意语", "意語", "意大利语", "義大利語"],
    "FR": ["fr", "fra", "fre", "french", "français", "francais", "法文", "法语", "法語"],
}

SHORT_ASCII_CODES = {
    "cn": "CN", "zh": "CN", "zh-cn": "CN",
    "us": "US", "en": "US", "en-us": "US", "en-gb": "US", "uk": "US", "eng": "US",
    "de": "DE", "deu": "DE", "ger": "DE",
    "jp": "JP", "ja": "JP", "jpn": "JP",
    "es": "ES", "esp": "ES", "spa": "ES",
    "it": "IT", "ita": "IT",
    "fr": "FR", "fra": "FR", "fre": "FR",
}


def _norm_text(s: str) -> str:
    s = re.sub(r"[\s\u3000，。、,.;；:：!！?？—–\-()（）\"'“”‘’]+", "", s or "")
    return s.lower()


def _match_lang_col_scored(cell: str) -> Tuple[str, int]:
    """Match a header cell to a target language and return (lang, confidence_score).

    Rejects long instruction/description cells (e.g. '用精简的文字...中文总字数不超过100字，英文总字数不超过90个词')
    that happen to mention language names inside explanatory prose.
    """
    raw = (cell or "").strip()
    if not raw:
        return "", 0
    first_line = raw.splitlines()[0].strip().lower()
    cleaned = re.sub(r"[（(].*?[)）]", "", first_line).strip()

    # Reject multi-clause instructional sentences (real language column headers are short labels)
    if len(cleaned) > 18:
        return "", 0

    # Reject cells that mention 2+ different languages in prose (e.g. "中文...英文...")
    mentioned_langs = set()
    for lg_k, aliases in HEADER_ALIASES.items():
        for al in aliases:
            if len(al) >= 2 and al not in SHORT_ASCII_CODES and al in first_line:
                mentioned_langs.add(lg_k)
                break
    if len(mentioned_langs) >= 2:
        return "", 0

    # 1. Exact cleaned match (highest priority: e.g. "中文（标红关键卖点）" -> cleaned="中文", "EN" -> "en")
    for lang, aliases in HEADER_ALIASES.items():
        if cleaned in aliases or first_line in aliases:
            return lang, 100

    # 2. Explicit ISO/language codes inside parentheses, e.g. "日本語 (JP)", "English (EN)"
    for m in re.findall(r"[（(]\s*([a-z0-9_-]{2,6})\s*[)）]", first_line):
        if m in SHORT_ASCII_CODES:
            return SHORT_ASCII_CODES[m], 95

    # 3. Prefix / short-label match
    for lang, aliases in HEADER_ALIASES.items():
        for al in aliases:
            if len(al) >= 2 and (cleaned.startswith(al) or al in cleaned):
                if al in SHORT_ASCII_CODES:
                    if re.fullmatch(rf"{re.escape(al)}(\b|[^a-z])*", cleaned):
                        return lang, 85
                else:
                    return lang, 80 if cleaned.startswith(al) else 65
    return "", 0


def _match_lang_col(cell: str) -> str:
    return _match_lang_col_scored(cell)[0]


def _is_placeholder_cell(val: str) -> bool:
    s = (val or "").strip()
    if not s:
        return True
    # Pure slash / placeholder cells like "/", "／", "//", "///", "-", "—", "N/A"
    if re.fullmatch(r"[/／\\\-—–_]+", s):
        return True
    return s.lower() in ("n/a", "none", "null")


def _read_xlsx_stdlib(path: Path) -> List[List[str]]:
    """Zero-dependency pure-stdlib .xlsx reader fallback (works on colleague Macs without openpyxl)."""
    import xml.etree.ElementTree as ET
    import zipfile

    ns = {"s": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
    with zipfile.ZipFile(path, "r") as zf:
        shared: List[str] = []
        if "xl/sharedStrings.xml" in zf.namelist():
            sroot = ET.fromstring(zf.read("xl/sharedStrings.xml"))
            for si in sroot.findall("s:si", ns):
                shared.append("".join(si.itertext()))

        sheet_name = "xl/worksheets/sheet1.xml"
        if sheet_name not in zf.namelist():
            sheets = sorted(n for n in zf.namelist() if n.startswith("xl/worksheets/sheet") and n.endswith(".xml"))
            if not sheets:
                raise ValueError("XLSX 文件中未找到工作表")
            sheet_name = sheets[0]

        root = ET.fromstring(zf.read(sheet_name))
        rows: List[List[str]] = []

        def col_to_idx(ref: str) -> int:
            letters = re.match(r"([A-Za-z]+)", ref or "")
            if not letters:
                return 0
            idx = 0
            for ch in letters.group(1).upper():
                idx = idx * 26 + (ord(ch) - ord("A") + 1)
            return idx - 1

        for row_el in root.findall(".//s:sheetData/s:row", ns):
            cells_map: Dict[int, str] = {}
            max_c = 0
            for c_el in row_el.findall("s:c", ns):
                ci = col_to_idx(c_el.attrib.get("r", "A1"))
                max_c = max(max_c, ci)
                ctype = c_el.attrib.get("t", "")
                val = ""
                if ctype == "s":
                    v_el = c_el.find("s:v", ns)
                    if v_el is not None and v_el.text:
                        idx = int(v_el.text)
                        val = shared[idx] if 0 <= idx < len(shared) else ""
                elif ctype == "inlineStr":
                    val = "".join(c_el.itertext())
                else:
                    v_el = c_el.find("s:v", ns)
                    val = (v_el.text or "") if v_el is not None else ""
                cells_map[ci] = val
            rows.append([cells_map.get(i, "") for i in range(max_c + 1)])
        return rows


def _read_rows(path: Path) -> List[List[str]]:
    ext = path.suffix.lower()
    if ext == ".csv":
        for enc in ("utf-8-sig", "utf-8", "gb18030", "gbk"):
            try:
                with path.open("r", encoding=enc, newline="") as f:
                    return [[str(c or "") for c in row] for row in csv.reader(f)]
            except UnicodeDecodeError:
                continue
        raise ValueError("无法解码 CSV 文件编码")
    elif ext in (".xlsx", ".xlsm"):
        try:
            import openpyxl

            wb = openpyxl.load_workbook(path, data_only=True)
            ws = wb.active
            rows = []
            for row in ws.iter_rows(values_only=True):
                rows.append(["" if c is None else str(c) for c in row])
            return rows
        except ImportError:
            return _read_xlsx_stdlib(path)
    else:
        raise ValueError(f"不支持的字幕表格式: {ext}（仅支持 .csv / .xlsx）")


def parse_subtitle_table(path_str: str) -> Dict[str, Any]:
    path = Path(path_str)
    if not path.exists():
        raise FileNotFoundError(f"字幕需求表不存在: {path}")

    rows = _read_rows(path)

    # 1. Extract SKU from metadata rows if available
    sku = ""
    product_summary = ""
    for row in rows[:12]:
        for idx, cell in enumerate(row):
            c = cell.strip()
            if c.upper() == "SKU" and idx + 1 < len(row):
                sku = row[idx + 1].strip()
            elif "产品简介" in c and idx + 1 < len(row):
                product_summary = row[idx + 1].strip()

    # 2. Locate the header row containing language columns (keep highest-confidence column per language!)
    header_idx = -1
    col_map: Dict[str, int] = {}
    best_hits = 0
    best_score_sum = 0
    for r_idx, row in enumerate(rows[:30]):
        candidate: Dict[str, int] = {}
        cand_scores: Dict[str, int] = {}
        for c_idx, cell in enumerate(row):
            lang, sc = _match_lang_col_scored(cell)
            if lang and sc > cand_scores.get(lang, 0):
                candidate[lang] = c_idx
                cand_scores[lang] = sc
        score_sum = sum(cand_scores.values())
        if len(candidate) >= 3 and (len(candidate) > best_hits or (len(candidate) == best_hits and score_sum > best_score_sum)):
            best_hits = len(candidate)
            best_score_sum = score_sum
            header_idx = r_idx
            col_map = candidate

    if header_idx < 0:
        raise ValueError("未在表格前 30 行中识别到多语言表头（需包含 CN/EN/DE/JP/ES/IT/FR 等列）")

    # 3. Extract valid subtitle rows while filtering inline instructions & footer notes
    entries: List[Dict[str, Any]] = []
    for r_idx in range(header_idx + 1, len(rows)):
        row = rows[r_idx]
        joined = "".join(c.strip() for c in row)
        if not joined:
            continue
        # Skip footer AI generation disclaimers
        if joined.startswith("（注：") or joined.startswith("(注:") or "由豆包" in joined or "AI 生成" in joined:
            continue

        langs_data: Dict[str, str] = {}
        non_empty_langs = 0
        for lang in TARGET_LANGS:
            c_idx = col_map.get(lang)
            raw_val = row[c_idx].strip() if (c_idx is not None and c_idx < len(row)) else ""
            val = "" if _is_placeholder_cell(raw_val) else raw_val
            langs_data[lang] = val
            if val:
                non_empty_langs += 1

        # Skip pure placeholder rows (e.g. "/") and helper note lines
        if non_empty_langs == 0:
            continue
        if not langs_data.get("CN") and non_empty_langs < 2:
            continue
        if non_empty_langs == 1 and ("只翻译" in joined or "备注" in joined or "说明" in joined):
            continue

        entries.append({
            "row_number": r_idx + 1,
            "index": len(entries) + 1,
            "texts": langs_data,
        })

    return {
        "path": str(path),
        "sku": sku,
        "product_summary": product_summary,
        "header_row": header_idx + 1,
        "detected_langs": sorted(col_map.keys(), key=lambda x: TARGET_LANGS.index(x)),
        "entries": entries,
    }


def _pair_similarity(xml_cn: str, tbl_cn: str) -> float:
    a = _norm_text(xml_cn)
    b = _norm_text(tbl_cn)
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    seq = difflib.SequenceMatcher(None, a, b).ratio()
    # Bonus if one is a substantial substring of the other (e.g. split-screen half matched to combined row)
    if len(a) >= 3 and len(b) >= 3 and (a in b or b in a):
        sub_ratio = min(len(a), len(b)) / max(len(a), len(b))
        seq = max(seq, 0.55 + 0.40 * sub_ratio)
    return seq


def _mark_concurrent_groups(aligned: List[Dict[str, Any]]) -> None:
    """Detect subtitles that overlap substantially in time (e.g. split-screen simultaneous titles)."""
    for sub in aligned:
        sub["concurrent_count"] = 1
        sub["concurrent_slot"] = 0

    for i, a in enumerate(aligned):
        group = [i]
        for j, b in enumerate(aligned):
            if i == j:
                continue
            ov = min(a["end"], b["end"]) - max(a["start"], b["start"])
            if ov > 0.15:
                group.append(j)
        if len(group) > 1:
            # Sort co-occurring titles left-to-right (by fcp_x), then top-to-bottom (by -fcp_y)
            group_sorted = sorted(set(group), key=lambda k: (aligned[k]["fcp_x"], -aligned[k]["fcp_y"], k))
            a["concurrent_count"] = len(group_sorted)
            a["concurrent_slot"] = group_sorted.index(i)


def align_timeline_and_table(
    timeline_subs: List[Dict[str, Any]],
    table_entries: List[Dict[str, Any]],
) -> Tuple[List[Dict[str, Any]], List[str]]:
    """Align FCPXML subtitles with Excel/CSV multilingual entries without shifting subsequent rows.

    Uses monotonic dynamic programming (sequence alignment) scored by normalized Chinese similarity:
    - When counts match and all sequential pairs align cleanly, preserves 1:1 order.
    - When XML contains extra simultaneous split-screen labels or decorative titles not in the table,
      leaves them safely unmatched (retaining XML source text + warning) so subsequent subtitles
      NEVER get shifted onto wrong timestamps!
    """
    warnings: List[str] = []
    n = len(timeline_subs)
    m = len(table_entries)

    if n != m:
        warnings.append(
            f"时间轴解析出 {n} 条字幕，字幕表有 {m} 行：已启用智能文本对齐，防止后续字幕时间错位，请在校对台确认标黄项。"
        )

    # Decide mapping: xml_index -> table_index (or None if unmatched)
    mapping: Dict[int, int] = {}

    if n > 0 and m > 0:
        # Check if exact 1:1 sequential pairing already has high similarity everywhere
        if n == m:
            seq_sims = [
                _pair_similarity(timeline_subs[i].get("source_text", ""), table_entries[i]["texts"].get("CN", ""))
                for i in range(n)
            ]
            if all(s >= 0.45 for s in seq_sims):
                mapping = {i: i for i in range(n)}

        if not mapping:
            # Monotonic DP alignment: maximize total similarity; require >= 0.35 to pair
            MATCH_THRESHOLD = 0.35
            GAP_PENALTY = 0.02
            sim_mat = [
                [
                    _pair_similarity(timeline_subs[i].get("source_text", ""), table_entries[j]["texts"].get("CN", ""))
                    for j in range(m)
                ]
                for i in range(n)
            ]
            dp = [[0.0] * (m + 1) for _ in range(n + 1)]
            back = [[0] * (m + 1) for _ in range(n + 1)]  # 1=match, 2=skip xml, 3=skip table

            for i in range(1, n + 1):
                for j in range(1, m + 1):
                    # Option 2: skip xml[i-1]
                    best = dp[i - 1][j] - GAP_PENALTY
                    choice = 2
                    # Option 3: skip table[j-1]
                    if dp[i][j - 1] - GAP_PENALTY > best:
                        best = dp[i][j - 1] - GAP_PENALTY
                        choice = 3
                    # Option 1: match xml[i-1] with table[j-1]
                    s = sim_mat[i - 1][j - 1]
                    if s >= MATCH_THRESHOLD:
                        # Small positional proximity tie-breaker
                        pos_bonus = 0.05 * (1.0 - abs(i / n - j / m))
                        cand = dp[i - 1][j - 1] + s + pos_bonus
                        if cand > best:
                            best = cand
                            choice = 1
                    dp[i][j] = best
                    back[i][j] = choice

            i, j = n, m
            while i > 0 and j > 0:
                ch = back[i][j]
                if ch == 1:
                    mapping[i - 1] = j - 1
                    i -= 1
                    j -= 1
                elif ch == 2:
                    i -= 1
                else:
                    j -= 1

            # Secondary pass: if two simultaneous split-screen XML titles share one combined table row
            # (or if DP missed an out-of-order simultaneous title at the exact same timestamp),
            # check unmatched XML entries against remaining/nearby rows without stealing already-matched rows
            # unless substring match is very clear.
            used_table = set(mapping.values())
            for xi in range(n):
                if xi in mapping:
                    continue
                xml_cn = timeline_subs[xi].get("source_text", "")
                best_j = -1
                best_s = 0.0
                for tj in range(m):
                    if tj in used_table:
                        continue
                    s = _pair_similarity(xml_cn, table_entries[tj]["texts"].get("CN", ""))
                    if s > best_s:
                        best_s = s
                        best_j = tj
                if best_j >= 0 and best_s >= 0.45:
                    mapping[xi] = best_j
                    used_table.add(best_j)

            # Fallback if XML has no Chinese text at all (e.g. English XML) and DP matched nothing
            if not mapping:
                for i in range(min(n, m)):
                    mapping[i] = i

    aligned: List[Dict[str, Any]] = []
    for i, sub in enumerate(timeline_subs):
        tj = mapping.get(i)
        entry = table_entries[tj] if tj is not None else None
        texts: Dict[str, str] = {}
        similarity = 1.0
        match_warning = ""
        xml_cn = sub.get("source_text", "").strip()

        if entry:
            for lang in TARGET_LANGS:
                texts[lang] = entry["texts"].get(lang, "").strip()
            tbl_cn = texts.get("CN", "").strip()
            if xml_cn and tbl_cn:
                similarity = _pair_similarity(xml_cn, tbl_cn)
                if similarity < 0.72:
                    match_warning = f"中文与 XML 原文有差异（相似度 {int(similarity*100)}%，已按表第 {entry['index']} 行对齐）"
            elif xml_cn and not tbl_cn:
                texts["CN"] = xml_cn
                match_warning = "字幕表缺少 CN 文案，已沿用 XML 原文"
        else:
            for lang in TARGET_LANGS:
                texts[lang] = xml_cn if lang == "CN" else ""
            match_warning = "未在字幕表找到匹配行（可能是分屏独立标签或装饰字），已保留原文防止后续错位"
            similarity = 0.0

        # Preserve explicit XML line breaks in CN if normalized content matches identically
        if "\n" in xml_cn and _norm_text(xml_cn) == _norm_text(texts.get("CN", "")):
            texts["CN"] = xml_cn

        aligned.append({
            "id": f"sub_{i+1:02d}",
            "index": i + 1,
            "enabled": True,
            "table_row_index": entry["index"] if entry else None,
            "start": sub["start"],
            "end": sub["end"],
            "duration": sub["duration"],
            "fade_in": round(float(sub.get("fade_in", 0.0)), 3),
            "fade_out": round(float(sub.get("fade_out", 0.0)), 3),
            "fcp_x": sub["fcp_x"],
            "fcp_y": sub["fcp_y"],
            "align": sub["align"],
            "is_custom_pos": sub.get("is_custom_pos", False),
            "font_family": sub.get("font_family", "Source Han Sans CN"),
            "font_size": float(sub.get("font_size", 45.0) or 45.0),
            "font_weight": sub.get("font_weight", "Heavy"),
            "xml_secondary_style": sub.get("xml_secondary_style"),
            "xml_source_text": xml_cn,
            "similarity": round(similarity, 3),
            "match_warning": match_warning,
            "texts": texts,
            "overrides": {},
        })

    _mark_concurrent_groups(aligned)
    return aligned, warnings
