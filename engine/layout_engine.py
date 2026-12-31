"""4-Layer Multilingual Adaptive Subtitle Layout & Risk Radar Engine.

Layer 1: Exact pixel width measurement via native macOS CoreText binary (`text-renderer measure`).
Layer 2: Language-aware balanced line wrapping (respecting punctuation, atomic product tokens like
         X6/ND16/7H, Japanese bunsetsu/punctuation, and Western clause delimiters).
Layer 3: Stepped font-size scaling (100% -> 95% -> 90% -> 85% -> 78% floor) to gracefully fit
         long German/French/Spanish/Italian copy into 2 clean lines.
Layer 4: Anchor-aware positioning (bottom-left upward growth for 16:9 bottom titles; exact XML
         coordinates for custom positions; top-center balanced 2-line for 3:4 and 9:16 vertical).
"""

import json
import os
import re
import subprocess
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .config import PROJECT_ROOT, find_binary

# Protected multi-character CJK/alphanumeric tokens that must never be split across lines
ATOMIC_TOKEN_RE = re.compile(r"K\s*[&＆]\s*F\s+CONCEPT|[A-Za-z0-9][A-Za-z0-9.\-+/:°×*]*|\d+\s*[层片倍秒帧度KHP]+|[^\s]", re.I)

# Offline multilingual semantic break dictionaries (zero external API / 100% local)
WESTERN_BREAK_BEFORE = {
    "US": {"and", "or", "but", "for", "with", "without", "while", "when", "so", "yet", "that", "which", "from", "into", "where", "than", "as"},
    "DE": {"und", "oder", "aber", "für", "mit", "ohne", "dass", "weil", "wenn", "als", "wie", "bis", "durch", "bei", "sowie", "doch"},
    "FR": {"et", "ou", "mais", "pour", "avec", "sans", "que", "qui", "dont", "dans", "sur", "par", "alors", "pendant", "comme"},
    "ES": {"y", "e", "o", "u", "pero", "para", "con", "sin", "que", "como", "por", "mientras", "donde", "ni"},
    "IT": {"e", "ed", "o", "ma", "per", "con", "senza", "che", "come", "mentre", "dove", "oppure", "anche"},
}
WESTERN_BREAK_BEFORE_ALL = set().union(*WESTERN_BREAK_BEFORE.values())

# Function words that must NEVER be left stranded alone at the end of line 1
WESTERN_NO_STRAND_END = {
    # EN
    "a", "an", "the", "of", "in", "on", "at", "to", "for", "with", "by", "from",
    "your", "our", "its", "my", "no", "not", "don't", "and", "or", "but",
    # DE
    "der", "die", "das", "den", "dem", "des", "ein", "eine", "einen", "einem", "einer",
    "dein", "deine", "ihr", "ihre", "kein", "keine", "und", "oder", "für", "mit", "am", "im", "zu", "zum", "zur", "nicht",
    # FR
    "le", "la", "les", "un", "une", "des", "du", "de", "à", "au", "aux", "en",
    "et", "ou", "pour", "avec", "sans", "ne", "pas", "vos", "votre", "ce", "cette", "ces",
    # ES
    "el", "la", "los", "las", "un", "una", "unos", "unas", "de", "del", "al", "a",
    "en", "con", "sin", "para", "por", "y", "e", "o", "no", "te", "tu", "su", "mi",
    # IT
    "il", "lo", "la", "i", "gli", "le", "un", "uno", "una", "di", "del", "della", "dei", "degli",
    "al", "alla", "in", "nel", "nella", "con", "senza", "per", "e", "ed", "o", "non", "ti", "su", "da",
}

# Prefixes that glue tightly to the following token (e.g. "Step 1:", "Schritt 2:", "Étape 1", "K&F CONCEPT")
WESTERN_GLUE_NEXT = {"step", "schritt", "étape", "etape", "paso", "passo", "no.", "nr.", "n°", "k&f", "k＆f"}

# Common Chinese e-commerce / photography semantic phrases (kept intact when wrapping)
CN_PHRASES = sorted([
    "防刮抗冲击", "防水防油", "运动模糊", "精密裁切", "秒装秒拆", "无需工具", "卡入到位",
    "电影级", "全搞定", "无漏光", "不遮挡", "抗冲击", "慢门", "镀膜", "强化", "强光",
    "流水", "车流", "滤镜", "镜头", "画面", "过曝", "一团白", "水如丝", "云如缕",
    "高光", "色彩", "细节", "清晰", "轻量化", "便携", "磁吸", "防眩光", "偏振", "减光",
    "步骤 1", "步骤 2", "步骤 3", "步骤1", "步骤2", "步骤3",
], key=len, reverse=True)
CN_PHRASE_RE = re.compile(
    r"K\s*[&＆]\s*F\s+CONCEPT|"
    + "|".join(re.escape(p) for p in CN_PHRASES)
    + r"|[A-Za-z0-9][A-Za-z0-9.\-+/:°×*]*|\d+\s*[层片倍秒帧度KHP]+|.",
    re.I,
)
CN_LEADING_BREAK_CHARS = set("把让与和及或但不无全可就能用")
JP_PARTICLE_END_CHARS = set("はがをにでともへのや")


def get_text_renderer_bin() -> str:
    return find_binary("text-renderer", [str(PROJECT_ROOT / "bin" / "text-renderer")])


def _approx_measure(text: str, font_size: float) -> float:
    """Fast pure-Python fallback pixel width estimator if native binary is unavailable."""
    w = 0.0
    for ch in text:
        code = ord(ch)
        if code > 0x2E80:  # CJK full-width
            w += font_size * 1.02
        elif ch in "ilI1.,:;'|! ":
            w += font_size * 0.34
        elif ch in "MWmw@#%&":
            w += font_size * 0.85
        elif ch.isupper():
            w += font_size * 0.68
        else:
            w += font_size * 0.58
    return w


class TextMeasurer:
    """Batch-measures pixel widths using native CoreText for 0px layout error."""

    def __init__(self) -> None:
        self.bin_path = get_text_renderer_bin()
        self.cache: Dict[Tuple[str, str, str, float], float] = {}
        self.has_native = os.path.isfile(self.bin_path) and os.access(self.bin_path, os.X_OK)

    def batch_measure(self, queries: List[Tuple[str, str, str, float]]) -> None:
        missing = [q for q in queries if q not in self.cache]
        if not missing:
            return
        if not self.has_native:
            for q in missing:
                self.cache[q] = _approx_measure(q[0], q[3])
            return

        payload = {
            "items": [
                {
                    "id": str(idx),
                    "text": q[0],
                    "font_family": q[1],
                    "font_weight": q[2],
                    "font_size": q[3],
                }
                for idx, q in enumerate(missing)
            ]
        }
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8") as tf:
            json.dump(payload, tf, ensure_ascii=False)
            tmp_path = tf.name
        try:
            proc = subprocess.run(
                [self.bin_path, "measure", tmp_path],
                capture_output=True,
                text=True,
                check=True,
            )
            results = json.loads(proc.stdout)
            for res in results:
                idx = int(res["id"])
                self.cache[missing[idx]] = float(res["width"])
        except Exception:
            for q in missing:
                self.cache[q] = _approx_measure(q[0], q[3])
        finally:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass

    def width(self, text: str, family: str, weight: str, size: float) -> float:
        key = (text, family, weight, round(size, 2))
        if key in self.cache:
            return self.cache[key]
        # Fast linear scaling from cached reference size (100px) avoids spawning subprocesses per font size!
        ref_key = (text, family, weight, 100.0)
        if ref_key in self.cache:
            val = self.cache[ref_key] * (size / 100.0)
            self.cache[key] = val
            return val
        self.batch_measure([ref_key])
        val = self.cache[ref_key] * (size / 100.0)
        self.cache[key] = val
        return val


def _western_break_bonus(left_word: str, right_word: str, lang: str) -> int:
    """Semantic score for breaking a Western sentence between `left_word` and `right_word`."""
    lw = left_word.strip()
    rw = right_word.strip()
    lw_clean = lw.strip("\"'()[]«»„“”").lower()
    rw_clean = rw.strip("\"'()[]«»„“”.,;:!?").lower()
    conj_set = WESTERN_BREAK_BEFORE.get(lang, WESTERN_BREAK_BEFORE_ALL)

    bonus = 0
    # 1. Strong punctuation / dash breaks
    if lw.endswith((":", ";", ".", "!", "?")):
        bonus += 44
    elif lw in ("—", "–", "-", "|", "/"):
        # Dash kept neatly at end of line 1 (e.g. "No tools —" / "on and off in seconds.")
        bonus += 42
    elif rw in ("—", "–", "-", "|", "/"):
        # Or dash starting line 2 (e.g. "ND16 slow shutter" / "– silky water, wispy clouds.")
        bonus += 38
    elif lw.endswith((",", "、")):
        bonus += 30
    elif lw.endswith(("—", "–")) or (len(lw) > 1 and lw.endswith("-") and not lw.endswith("--")):
        # Note: hyphenated prefix like "water-" (as in "water- and oil-proof") should NOT break before "and"
        if rw_clean in conj_set:
            bonus -= 18
        else:
            bonus += 20

    # 2. Semantic conjunction / preposition break BEFORE the word (and, und, et, y, e, with, für, pour, con...)
    if rw_clean in conj_set and not lw.endswith("-"):
        bonus += 24

    # 3. Penalties: NEVER strand articles/prepositions/conjunctions at the end of line 1
    if lw_clean in WESTERN_NO_STRAND_END:
        bonus -= 36
    # Never split French/Italian elided prefix or "Step 1" / "Schritt 2" / "Étape 1"
    if lw_clean in WESTERN_GLUE_NEXT or lw_clean.endswith("'") or lw_clean.endswith("’"):
        bonus -= 45
    # Never separate standalone colon in French typography ("Étape 1 :")
    if rw in (":", ";", "!", "?", "»"):
        bonus -= 60
    return bonus


def _candidate_splits_western(text: str, lang: str = "US") -> List[Tuple[str, str, int]]:
    """Return (line1, line2, semantic_bonus) candidate 2-line splits for Western languages."""
    words = text.split()
    if len(words) < 2:
        return []
    candidates = []
    for i in range(1, len(words)):
        l1 = " ".join(words[:i])
        l2 = " ".join(words[i:])
        bonus = _western_break_bonus(words[i - 1], words[i], lang)
        # Mild penalty against leaving a single tiny orphan word on line 2 (unless strong punctuation precedes it)
        if len(words) >= 4 and len(words) - i == 1 and bonus < 28:
            bonus -= 16
        candidates.append((l1, l2, bonus))
    return candidates


def _tokenize_cjk(text: str, lang: str) -> List[str]:
    if lang == "JP":
        # Keep brand name, alphanumeric codes, katakana loanwords, and kanji compounds atomic
        toks = re.findall(r"K\s*[&＆]\s*F\s+CONCEPT|[A-Za-z0-9][A-Za-z0-9.\-+]*|[ァ-ヶー]+|[一-龯々]+|[ぁ-ん]+|.", text, re.I)
    else:
        toks = CN_PHRASE_RE.findall(text)
    return [t for t in toks if t]


def _cjk_break_bonus(left_tok: str, right_tok: str, l1: str, l2: str, lang: str) -> Tuple[int, str]:
    """Semantic score for breaking CJK between `left_tok` and `right_tok`. Returns (bonus, cleaned_l1)."""
    strong_punct = ("。", "！", "？", "：", "；", "　", "—", "–", "-", "|", "/")
    mid_punct = ("，", "、", ",", " ")
    bonus = 0
    out_l1 = l1

    if l1.endswith(strong_punct):
        bonus += 45
    elif l1.endswith("、"):
        # Keep enumeration mark `、` visible and strongly prefer breaking right after it
        bonus += 34
    elif l1.endswith(("，", ",")):
        bonus += 32
        # Clean trailing comma on line 1 for CN aesthetic elegance (matches benchmark cn34_10s)
        if lang == "CN":
            out_l1 = l1[:-1].strip()
    elif l1.endswith(" "):
        bonus += 20
    elif right_tok in ("—", "–", "-", "|", "/"):
        bonus += 36
    elif lang == "JP":
        # Natural Japanese bunsetsu pause right after a particle (は/が/を/に/で/と/も/の/へ/や)
        if left_tok and left_tok[-1] in JP_PARTICLE_END_CHARS:
            bonus += 22
        # Penalize starting line 2 with a standalone hiragana particle
        if right_tok and right_tok[0] in JP_PARTICLE_END_CHARS:
            bonus -= 28
    elif lang == "CN":
        # Prefer breaking right before Chinese conjunctions / modal / preposition lead chars
        if right_tok and right_tok[0] in CN_LEADING_BREAK_CHARS:
            bonus += 12
        # Prefer breaking after "的" / "了"
        if left_tok in ("的", "了"):
            bonus += 10
        # Penalize stranding a single character on line 2
        if len(l2) <= 1:
            bonus -= 25

    return bonus, out_l1


def _candidate_splits_cjk(text: str, lang: str) -> List[Tuple[str, str, int]]:
    """Return (line1, line2, semantic_bonus) candidate 2-line splits for CN / JP."""
    tokens = _tokenize_cjk(text, lang)
    if len(tokens) < 2:
        return []

    closing_punct = ("，", "。", "、", "：", "；", "！", "？", ",", ".", ":", ";", "!", "?", "」", "』", "）", ")")
    opening_punct = ("「", "『", "（", "(", "“")
    candidates = []
    for i in range(1, len(tokens)):
        l1 = "".join(tokens[:i]).strip()
        l2 = "".join(tokens[i:]).strip()
        if not l1 or not l2:
            continue
        if l2[0] in closing_punct or l1[-1] in opening_punct:
            continue
        bonus, clean_l1 = _cjk_break_bonus(tokens[i - 1], tokens[i], l1, l2, lang)
        candidates.append((clean_l1, l2, bonus))
    return candidates


def _wrap_semantic_n_lines(
    text: str,
    lang: str,
    max_px: float,
    family: str,
    weight: str,
    size: float,
    measurer: TextMeasurer,
) -> List[str]:
    """Dynamic-programming semantic balanced multi-line wrapper (fallback for 3+ lines)."""
    if lang in ("CN", "JP"):
        tokens = _tokenize_cjk(text, lang)
        sep = ""
    else:
        tokens = text.split()
        sep = " "
    n = len(tokens)
    if n <= 1:
        return [text]

    # Pre-measure all feasible line slices in one batch at ref size 100.0
    batch_q = []
    for i in range(n):
        cur = ""
        for j in range(i, n):
            cur = (cur + sep + tokens[j]).strip() if cur else tokens[j]
            batch_q.append((cur, family, weight, 100.0))
            if len(cur) > 120:
                break
    measurer.batch_measure(batch_q)

    # DP[i] = (min_cost, line_list) to wrap tokens[i:]
    INF = 1e12
    dp: List[Tuple[float, List[str]]] = [(INF, []) for _ in range(n + 1)]
    dp[n] = (0.0, [])

    for i in range(n - 1, -1, -1):
        cur = ""
        for j in range(i, n):
            cur = (cur + sep + tokens[j]).strip() if cur else tokens[j]
            w = measurer.width(cur, family, weight, size)
            if w > max_px and j > i:
                break
            if dp[j + 1][0] >= INF:
                continue
            # Cost = raggedness squared + line count penalty - semantic break bonus
            slack = max(0.0, (max_px - w) / max(max_px, 1.0))
            is_last_line = (j + 1 == n)
            ragged = 0.0 if is_last_line else (slack * 65.0) ** 2
            sem_bonus = 0.0
            out_line = cur
            if not is_last_line:
                if lang in ("CN", "JP"):
                    b, out_line = _cjk_break_bonus(tokens[j], tokens[j + 1], cur, tokens[j + 1], lang)
                    sem_bonus = b * 25.0
                else:
                    sem_bonus = _western_break_bonus(tokens[j], tokens[j + 1], lang) * 25.0
            cost = dp[j + 1][0] + 1200.0 + ragged - sem_bonus
            if cost < dp[i][0]:
                dp[i] = (cost, [out_line] + dp[j + 1][1])

    return dp[0][1] if dp[0][1] else [text]


def resolve_ratio_override(raw_override: Optional[Dict[str, Any]], ratio: str) -> Dict[str, Any]:
    """Merge shared text override with ratio-isolated layout overrides (`16:9` / `3:4` / `9:16`).

    Legacy flat layout fields (without `layouts` dict) are treated strictly as `16:9`-only
    so they never leak into `3:4` or `9:16` vertical layouts.
    """
    ov = raw_override or {}
    layouts = ov.get("layouts")
    ratio_lay: Dict[str, Any] = {}
    if isinstance(layouts, dict):
        ratio_lay = dict(layouts.get(ratio) or {})
    elif ratio == "16:9":
        # Backward compatibility with older drafts saved before per-ratio isolation
        for k in ("snap_preset", "offset_x_pct", "offset_y_pct", "font_scale", "align"):
            if k in ov:
                ratio_lay[k] = ov[k]

    # Prefer ratio-specific text if explicitly set, else shared text override
    merged = dict(ratio_lay)
    if ratio_lay.get("text") is not None:
        merged["text"] = ratio_lay["text"]
    elif ov.get("text") is not None:
        merged["text"] = ov["text"]
    return merged


def _split_primary_secondary_text(
    raw_text: str,
    tail_line_count: int = 1,
    primary_line_count: Optional[int] = None,
) -> Tuple[str, str]:
    """Split a multi-line/multi-paragraph subtitle into (primary_headline, secondary_note) matching FCPXML mixed styles."""
    text_s = (raw_text or "").strip()
    if not text_s:
        return "", ""

    # 1. Explicit blank-line paragraph break (e.g. "Headline\nSub\n\nNote line 1\nNote line 2")
    paras = [p.strip() for p in re.split(r"\n\s*\n+", text_s) if p.strip()]
    if len(paras) >= 2:
        return "\n".join(paras[:-1]), paras[-1]

    lines = [ln.strip() for ln in text_s.splitlines() if ln.strip()]
    if len(lines) < 2:
        return text_s, ""

    # 2. Footnote/note marker starting on any line after line 0 (keeps ALL subsequent manually-wrapped lines in secondary!)
    note_pat = re.compile(
        r"^(\*|※|[（(]|注\s*[:：]|注意\s*[:：]|提示\s*[:：]|温馨提示|note\s*[:：]|hinweis\s*[:：]|nota\s*[:：]|remarque\s*[:：]|tip\s*[:：]|ご注意)",
        re.I,
    )
    for idx in range(1, len(lines)):
        if note_pat.search(lines[idx]):
            return "\n".join(lines[:idx]), "\n".join(lines[idx:])

    # 3. Fallback: keep FCPXML primary headline line count so manual Enter breaks inside the footnote stay secondary!
    if primary_line_count is not None and 1 <= int(primary_line_count) < len(lines):
        p_cnt = int(primary_line_count)
        return "\n".join(lines[:p_cnt]), "\n".join(lines[p_cnt:])

    k = max(1, min(len(lines) - 1, int(tail_line_count or 1)))
    return "\n".join(lines[:-k]), "\n".join(lines[-k:])


def compute_same_band_box_pct(
    sub: Dict[str, Any],
    all_subs: Optional[List[Dict[str, Any]]],
    lang: str = "US",
) -> Optional[float]:
    """Compute safe 16:9 max width ratio for a subtitle considering only truly competing same-band siblings.

    Subtitles overlapping in time but on different vertical bands (e.g. bottom-left vs top-right
    or bottom-left vs screen center) do NOT compete horizontally and keep full 72% width.
    When a sibling sits on the same horizontal band (|Δfcp_y| < 240px):
      - Short corner tag sibling (<= 16 chars, e.g. 'Sin filtro' / '无滤镜' / 'Antes'): allow 62% width.
      - Full sentence sibling on the opposite half: allow 46% width.
    """
    if not all_subs or len(all_subs) < 2:
        return None
    s_id = sub.get("id")
    s_start = float(sub.get("start", 0.0))
    s_end = float(sub.get("end", 0.0))
    s_y = float(sub.get("fcp_y", -415.0))
    max_sib_chars = 0
    has_same_band = False
    for other in all_subs:
        if other is sub or (s_id and other.get("id") == s_id):
            continue
        if not other.get("enabled", True):
            continue
        ov = min(s_end, float(other.get("end", 0.0))) - max(s_start, float(other.get("start", 0.0)))
        if ov <= 0.15:
            continue
        o_y = float(other.get("fcp_y", -415.0))
        if abs(s_y - o_y) < 240.0:
            has_same_band = True
            ov_other = (other.get("overrides") or {}).get(lang) or {}
            txt = ov_other.get("text") if ov_other.get("text") is not None else (other.get("texts") or {}).get(lang, "")
            if not txt:
                txt = (other.get("texts") or {}).get("US", "") or (other.get("texts") or {}).get("CN", "")
            for ln in str(txt).splitlines():
                max_sib_chars = max(max_sib_chars, len(ln.strip()))
    if not has_same_band:
        return None
    return 0.62 if max_sib_chars <= 16 else 0.46


def compute_subtitle_layout(
    text: str,
    lang: str,
    canvas_w: int,
    canvas_h: int,
    ratio: str,
    fcp_x: float,
    fcp_y: float,
    align: str,
    is_custom_pos: bool,
    font_cfg: Dict[str, Any],
    measurer: TextMeasurer,
    override: Optional[Dict[str, Any]] = None,
    concurrent_count: int = 1,
    concurrent_slot: int = 0,
    shot_mode: str = "crop",
    native_vertical: bool = False,
    shot_scale: float = 1.0,
    xml_font_size: Optional[float] = None,
    xml_font_weight: Optional[str] = None,
    xml_secondary_style: Optional[Dict[str, Any]] = None,
    concurrent_box_pct: Optional[float] = None,
) -> Dict[str, Any]:
    """Compute final lines, font size, pixel coordinates, anchor, and 3-color risk level."""
    raw_override = override
    override = resolve_ratio_override(override, ratio)

    # Pixel-exact proportional inheritance of 16:9 subtitle layout inside vertical fit_blur / custom_scale canvas!
    if ratio in ("3:4", "9:16") and (not native_vertical) and bool(override.get("follow_16x9")):
        ref_w, ref_h = 3840, 2160
        lay16 = compute_subtitle_layout(
            text=text,
            lang=lang,
            canvas_w=ref_w,
            canvas_h=ref_h,
            ratio="16:9",
            fcp_x=fcp_x,
            fcp_y=fcp_y,
            align=align,
            is_custom_pos=is_custom_pos,
            font_cfg=font_cfg,
            measurer=measurer,
            override=raw_override,
            concurrent_count=concurrent_count,
            concurrent_slot=concurrent_slot,
            shot_mode="crop",
            native_vertical=False,
            xml_font_size=xml_font_size,
            xml_font_weight=xml_font_weight,
            xml_secondary_style=xml_secondary_style,
            concurrent_box_pct=concurrent_box_pct,
        )
        if not lay16["text"]:
            return lay16

        # Match exact embedded 16:9 rectangle generated by _build_shot_reframe_filter (fit_blur / custom_scale)
        if shot_mode == "custom_scale":
            sc = max(0.55, min(1.0, float(shot_scale or 1.0)))
            fg_w = float(int((canvas_w * sc) // 2 * 2))
        else:
            fg_w = float(canvas_w)
        fg_h = float(int(round(fg_w * 9.0 / 16.0) // 2 * 2))
        inner_x = (canvas_w - fg_w) / 2.0
        inner_y = (canvas_h - fg_h) / 2.0
        scale_k = fg_w / float(ref_w)

        dx_pct = float(override.get("offset_x_pct", 0.0))
        dy_pct = float(override.get("offset_y_pct", 0.0))
        user_scale = float(override.get("font_scale", 1.0))
        explicit_align = (override.get("align") or "").strip().lower()
        out_align = explicit_align if explicit_align in ("left", "center", "right") else lay16["align"]

        out_x = inner_x + float(lay16["x"]) * scale_k + dx_pct * canvas_w
        out_y = inner_y + float(lay16["y"]) * scale_k + dy_pct * canvas_h
        out_font_size = max(14.0, round(float(lay16["font_size"]) * scale_k * user_scale, 1))
        safe_mx = round(inner_x + fg_w * 0.06, 1) if abs(dx_pct) < 1e-6 else round(canvas_w * 0.015, 1)
        safe_my = round(canvas_h * 0.015, 1)
        out_line_styles = None
        if lay16.get("line_styles"):
            out_line_styles = [
                {
                    "text": ls["text"],
                    "font_size": max(12.0, round(float(ls["font_size"]) * scale_k * user_scale, 1)),
                    "font_weight": ls.get("font_weight"),
                }
                for ls in lay16["line_styles"]
            ]

        res_f16 = {
            "text": lay16["text"],
            "lines": lay16["lines"],
            "line_count": lay16["line_count"],
            "font_family": lay16["font_family"],
            "font_weight": lay16["font_weight"],
            "font_size": out_font_size,
            "auto_scale_pct": lay16["auto_scale_pct"],
            "x": round(out_x, 1),
            "y": round(out_y, 1),
            "align": out_align,
            "anchor": lay16["anchor"],
            "follow_16x9": True,
            "safe_margin_x": safe_mx,
            "safe_margin_y": safe_my,
            "risk_level": lay16["risk_level"],
            "risk_reasons": lay16["risk_reasons"],
        }
        if out_line_styles:
            res_f16["line_styles"] = out_line_styles
        return res_f16

    raw_text = (override.get("text") if override.get("text") is not None else text) or ""
    raw_text = raw_text.strip()

    family = font_cfg.get("family", "Montserrat")
    weight = font_cfg.get("weight", "ExtraBold")
    base_1080 = float(font_cfg.get("base_size_1080p", 44))
    # Pure Latin/numeric subtitles (no Hanzi/Kana) in JP/CN use Montserrat 44 so shared product specs look 100% identical across all languages
    if raw_text and lang in ("JP", "CN") and not re.search(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]", raw_text):
        family = "Montserrat"
        weight = "ExtraBold"
        base_1080 = 44.0

    # Honor FCPXML explicit per-title font weight (e.g. Regular / Medium / Light vs Heavy / Bold)
    if xml_font_weight:
        xw = str(xml_font_weight).strip().lower()
        if xw in ("regular", "normal", "light", "thin"):
            weight = "Regular"
        elif xw in ("medium", "semibold"):
            weight = "Medium"

    # Honor FCPXML per-title relative font size (45pt is the standard FCP 1080p baseline, e.g. 55pt title -> 1.22x!)
    xml_size_mul = 1.0
    if xml_font_size is not None:
        try:
            xfs = float(xml_font_size)
            if xfs >= 12.0:
                xml_size_mul = max(0.60, min(1.65, xfs / 45.0))
        except Exception:
            pass

    # Scale font size proportionally to target canvas
    if ratio == "16:9":
        scale_h = canvas_h / 1080.0
        base_size = base_1080 * scale_h * xml_size_mul
        # Safe width box: only narrow when another subtitle truly competes on the SAME vertical band
        if concurrent_box_pct is not None:
            max_box_w = canvas_w * concurrent_box_pct
        elif concurrent_count >= 2:
            # Caller did not supply sibling positions (fallback): gentle 56% cap
            max_box_w = canvas_w * 0.56
        else:
            is_side_custom = is_custom_pos and abs(fcp_x) > 150.0
            max_box_w = canvas_w * (0.48 if is_side_custom else 0.72)
    elif ratio == "3:4":
        # Benchmark 1500x2000 top-center title (~64-68px)
        base_size = base_1080 * (canvas_w / 1000.0) * 1.02 * xml_size_mul
        max_box_w = canvas_w * 0.84
    else:  # 9:16 (1080x1920)
        # Benchmark 1080x1920 top-center title (~48-52px)
        base_size = base_1080 * (canvas_w / 1000.0) * 1.06 * xml_size_mul
        max_box_w = canvas_w * 0.84

    # Column width override for multi-column horizontal distribution (e.g. 2-col / 3-col comparison titles)
    if override.get("free_max_w_pct"):
        try:
            col_pct = max(0.16, min(0.95, float(override["free_max_w_pct"])))
            max_box_w = min(max_box_w, canvas_w * col_pct)
        except Exception:
            pass

    user_scale = float(override.get("font_scale", 1.0))
    base_size *= user_scale

    if not raw_text:
        return {
            "text": "",
            "lines": [],
            "line_count": 0,
            "font_family": family,
            "font_weight": weight,
            "font_size": round(base_size, 1),
            "auto_scale_pct": 100,
            "x": canvas_w / 2.0,
            "y": canvas_h * 0.85,
            "align": "center",
            "anchor": "bottom-center",
            "risk_level": "error",
            "risk_reasons": ["缺少该语种字幕译文"],
        }

    # Check if user/translator explicitly put line breaks (and honor FCPXML mixed primary+secondary styles!)
    explicit_lines = [ln.strip() for ln in raw_text.splitlines() if ln.strip()]
    has_explicit_break = len(explicit_lines) >= 2

    chosen_lines = explicit_lines
    chosen_size = base_size
    auto_scale_pct = 100
    risk_reasons: List[str] = []
    line_styles: Optional[List[Dict[str, Any]]] = None

    def max_line_width(lines: List[str], sz: float) -> float:
        return max((measurer.width(ln, family, weight, sz) for ln in lines), default=0.0)

    # Handle FCPXML mixed primary (bold headline) + secondary (smaller Regular footnote) styles cleanly across all 7 languages!
    mixed_handled = False
    if xml_secondary_style and has_explicit_break:
        prim_txt, sec_txt = _split_primary_secondary_text(
            raw_text,
            int(xml_secondary_style.get("tail_line_count", 1)),
            xml_secondary_style.get("primary_line_count"),
        )
        if prim_txt and sec_txt:
            sec_ratio = float(xml_secondary_style.get("size_ratio", 0.88))
            sec_wt = str(xml_secondary_style.get("font_weight") or "Regular")
            prim_raw_lines = [ln.strip() for ln in prim_txt.splitlines() if ln.strip()]
            sec_raw_lines = [ln.strip() for ln in sec_txt.splitlines() if ln.strip()]
            # 1. Try keeping primary explicit lines intact with at most gentle shrink (100% -> 95% -> 90%)
            for pct in (100, 95, 90):
                sz = base_size * (pct / 100.0)
                if max_line_width(prim_raw_lines, sz) <= max_box_w:
                    chosen_size = sz
                    auto_scale_pct = pct
                    break
            else:
                # 2. Wrap overflowing primary lines starting at 100% so wrapped lines aren't needlessly crushed to 78%
                for pct in (100, 95, 90, 85, 80, 78):
                    sz = base_size * (pct / 100.0)
                    cand_prim: List[str] = []
                    for ln in prim_raw_lines:
                        if measurer.width(ln, family, weight, sz) > max_box_w:
                            cand_prim.extend(_wrap_semantic_n_lines(ln, lang, max_box_w, family, weight, sz, measurer))
                        else:
                            cand_prim.append(ln)
                    if max_line_width(cand_prim, sz) <= max_box_w or pct == 78:
                        chosen_size = sz
                        auto_scale_pct = pct
                        break
            sec_sz = max(14.0, round(chosen_size * sec_ratio, 1))
            final_prim: List[str] = []
            for ln in prim_raw_lines:
                if measurer.width(ln, family, weight, chosen_size) > max_box_w:
                    final_prim.extend(_wrap_semantic_n_lines(ln, lang, max_box_w, family, weight, chosen_size, measurer))
                else:
                    final_prim.append(ln)
            final_sec: List[str] = []
            for ln in sec_raw_lines:
                if measurer.width(ln, family, sec_wt, sec_sz) > max_box_w:
                    final_sec.extend(_wrap_semantic_n_lines(ln, lang, max_box_w, family, sec_wt, sec_sz, measurer))
                else:
                    final_sec.append(ln)
            chosen_lines = final_prim + final_sec
            line_styles = (
                [{"text": ln, "font_size": round(chosen_size, 1), "font_weight": weight} for ln in final_prim]
                + [{"text": ln, "font_size": sec_sz, "font_weight": sec_wt} for ln in final_sec]
            )
            mixed_handled = True

    # Pre-batch candidate widths at base_size to keep native CoreText calls ultra-fast
    if mixed_handled:
        pass
    elif has_explicit_break:
        # 1. Try keeping exact explicit lines intact with at most gentle shrink (100% -> 95% -> 90%)
        for pct in (100, 95, 90):
            sz = base_size * (pct / 100.0)
            if max_line_width(explicit_lines, sz) <= max_box_w:
                chosen_size = sz
                auto_scale_pct = pct
                break
        else:
            # 2. An explicit line overflows even at 90%: wrap the overflowing line(s) at the LARGEST
            #    fitting scale (starting from 100%!) instead of forcing 78% before wrapping!
            for pct in (100, 95, 90, 85, 80, 78):
                sz = base_size * (pct / 100.0)
                wrapped = []
                for ln in explicit_lines:
                    if measurer.width(ln, family, weight, sz) > max_box_w:
                        wrapped.extend(_wrap_semantic_n_lines(ln, lang, max_box_w, family, weight, sz, measurer))
                    else:
                        wrapped.append(ln)
                if max_line_width(wrapped, sz) <= max_box_w or pct == 78:
                    chosen_lines = wrapped
                    chosen_size = sz
                    auto_scale_pct = pct
                    break
    else:
        single = explicit_lines[0]
        w_single = measurer.width(single, family, weight, base_size)

        # In vertical modes, prefer clean 2-line balanced display if width > 78% of max box
        prefer_two = (ratio in ("3:4", "9:16") and w_single > max_box_w * 0.82)

        if w_single <= max_box_w and not prefer_two:
            chosen_lines = [single]
            chosen_size = base_size
            auto_scale_pct = 100
        else:
            # Generate semantic balanced 2-line candidates
            cands = _candidate_splits_cjk(single, lang) if lang in ("CN", "JP") else _candidate_splits_western(single, lang)
            # Batch measure all candidate fragments at reference size 100.0 once
            batch_q = []
            for l1, l2, _ in cands:
                batch_q.append((l1, family, weight, 100.0))
                batch_q.append((l2, family, weight, 100.0))
            measurer.batch_measure(batch_q)

            best_split: Optional[Tuple[str, str]] = None
            best_pct = 100

            for pct in (100, 95, 90, 85, 80, 78):
                sz_ratio = pct / 100.0
                best_score = 1e9
                cand_hit = None
                for l1, l2, bonus in cands:
                    w1 = measurer.width(l1, family, weight, base_size) * sz_ratio
                    w2 = measurer.width(l2, family, weight, base_size) * sz_ratio
                    if max(w1, w2) <= max_box_w:
                        # Prefer balanced widths + strong semantic punctuation / conjunction breaks
                        imbalance = abs(w1 - w2) / max(max_box_w, 1.0) * 100.0
                        score = imbalance - bonus
                        if score < best_score:
                            best_score = score
                            cand_hit = (l1, l2)
                if cand_hit is not None:
                    best_split = cand_hit
                    best_pct = pct
                    break

            if best_split is not None:
                chosen_lines = [best_split[0], best_split[1]]
                chosen_size = base_size * (best_pct / 100.0)
                auto_scale_pct = best_pct
            else:
                # Fallback: floor at 78% and wrap semantically into 3+ balanced lines
                chosen_size = base_size * 0.78
                auto_scale_pct = 78
                chosen_lines = _wrap_semantic_n_lines(single, lang, max_box_w, family, weight, chosen_size, measurer)

    # Layer 4: Coordinate mapping, right-align fix, free positioning, & safe-zone snapping
    dx_pct = float(override.get("offset_x_pct", 0.0))
    dy_pct = float(override.get("offset_y_pct", 0.0))
    snap = (override.get("snap_preset") or "").strip()
    explicit_align = (override.get("align") or "").strip().lower()
    if explicit_align not in ("left", "center", "right"):
        explicit_align = ""
    has_free_pos = (override.get("free_x") is not None) and (override.get("free_y") is not None)
    manual_moved = has_free_pos or abs(dx_pct) > 1e-6 or abs(dy_pct) > 1e-6

    # Safe box margins matching UI safe-guides (16:9: 6% X / 8% bottom / 6% top; 3:4: 8% X / 7% Y; 9:16: 6-14% X / 8% top)
    safe_left = canvas_w * (0.06 if ratio != "3:4" else 0.08)
    safe_right = canvas_w * (0.94 if ratio == "16:9" else (0.92 if ratio == "3:4" else 0.86))
    safe_top = canvas_h * (0.06 if ratio == "16:9" else (0.07 if ratio == "3:4" else 0.08))
    safe_bottom = canvas_h * (0.92 if ratio != "9:16" else 0.80)

    if has_free_pos:
        # Direct click-to-place or multi-column distributed/aligned positioning (unrestricted by safe-zone bounce!)
        fx = float(override.get("free_x", 0.5))
        fy = float(override.get("free_y", 0.5))
        x = fx * canvas_w + dx_pct * canvas_w
        y = fy * canvas_h + dy_pct * canvas_h
        out_align = explicit_align or "center"
        f_anchor = (override.get("free_anchor") or "").strip().lower()
        if f_anchor in ("bottom-left", "bottom-center", "bottom-right", "middle-left", "center", "middle-right", "top-left", "top-center", "top-right"):
            anchor = f_anchor
        elif out_align == "left":
            anchor = "middle-left"
        elif out_align == "right":
            anchor = "middle-right"
        else:
            anchor = "center"
    elif snap:
        # One-click snap strictly aligned to the safe frame!
        snap_map = {
            "bottom-left":   (safe_left, safe_bottom, "left", "bottom-left"),
            "bottom-right":  (safe_right, safe_bottom, "right", "bottom-right"),
            "bottom-center": (canvas_w / 2.0, safe_bottom, "center", "bottom-center"),
            "middle-left":   (safe_left, canvas_h / 2.0, "left", "middle-left"),
            "center":        (canvas_w / 2.0, canvas_h / 2.0, "center", "center"),
            "middle-center": (canvas_w / 2.0, canvas_h / 2.0, "center", "center"),
            "middle-right":  (safe_right, canvas_h / 2.0, "right", "middle-right"),
            "top-center":    (canvas_w / 2.0, safe_top, "center", "top-center"),
            "top-left":      (safe_left, safe_top, "left", "top-left"),
            "top-right":     (safe_right, safe_top, "right", "top-right"),
        }
        bx, by, out_align, anchor = snap_map.get(snap, (safe_left, safe_bottom, "left", "bottom-left"))
        if explicit_align:
            out_align = explicit_align
        x = bx + dx_pct * canvas_w
        y = by + dy_pct * canvas_h
    elif ratio == "16:9":
        k = canvas_h / 1080.0
        # Map FCP 1920x1080 center-origin coordinates to top-left canvas pixel coordinates
        raw_x = (canvas_w / 2.0) + fcp_x * k
        raw_y = (canvas_h / 2.0) - fcp_y * k
        x = raw_x + dx_pct * canvas_w
        y = raw_y + dy_pct * canvas_h
        out_align = explicit_align or align

        # Auto-infer right alignment if subtitle sits on the far right side of the frame (e.g. right split-screen)
        is_bottom_band = fcp_y <= -300.0
        if out_align == "right":
            anchor = "bottom-right" if is_bottom_band else "middle-right"
            if is_bottom_band:
                y = min(safe_bottom, (canvas_h / 2.0) - (-440.0) * k) + dy_pct * canvas_h
            # Ensure right edge stays within safe_right
            x = min(safe_right, x) if dx_pct == 0.0 else x
        elif out_align == "center":
            anchor = "bottom-center" if is_bottom_band else "center"
            if is_bottom_band:
                y = min(safe_bottom, (canvas_h / 2.0) - (-440.0) * k) + dy_pct * canvas_h
        else:
            # Left aligned — guard against FCP right-half titles whose alignment param wasn't explicitly set to right
            if (not explicit_align) and fcp_x > 260.0 and concurrent_count >= 2:
                anchor = "bottom-center" if is_bottom_band else "center"
                out_align = "center"
            elif is_custom_pos:
                anchor = "middle-left"
            else:
                anchor = "bottom-left"
                if is_bottom_band:
                    y = min(safe_bottom, (canvas_h / 2.0) - (-440.0) * k) + dy_pct * canvas_h
            if dx_pct == 0.0:
                x = max(safe_left, x)
    elif native_vertical:
        # Native vertical FCPXML: Apple Motion/FCP normalizes frame height to 1080 units (center origin).
        k = canvas_h / 1080.0
        raw_x = (canvas_w / 2.0) + fcp_x * k
        raw_y = (canvas_h / 2.0) - fcp_y * k
        out_align = explicit_align or align
        is_bottom_band = fcp_y <= -260.0
        is_top_band = fcp_y >= 260.0
        if out_align == "right":
            anchor = "bottom-right" if is_bottom_band else ("top-right" if is_top_band else "middle-right")
        elif out_align == "center":
            anchor = "bottom-center" if is_bottom_band else ("top-center" if is_top_band else "center")
        else:
            anchor = "bottom-left" if is_bottom_band else ("top-left" if is_top_band else "middle-left")
        x = min(safe_right, max(safe_left, raw_x)) + dx_pct * canvas_w
        y = min(safe_bottom, max(safe_top, raw_y)) + dy_pct * canvas_h
    elif ratio == "3:4":
        x = (canvas_w / 2.0) + dx_pct * canvas_w
        base_y = 0.082
        if concurrent_count >= 2 and concurrent_slot > 0:
            base_y = 0.545 if shot_mode == "lr_to_tb" else (0.082 + 0.125 * concurrent_slot)
        y = canvas_h * base_y + dy_pct * canvas_h
        anchor = "top-center"
        out_align = explicit_align or "center"
    else:  # 9:16 (1080x1920)
        x = (canvas_w / 2.0) + dx_pct * canvas_w
        base_y = 0.090
        if concurrent_count >= 2 and concurrent_slot > 0:
            base_y = 0.545 if shot_mode == "lr_to_tb" else (0.090 + 0.115 * concurrent_slot)
        y = canvas_h * base_y + dy_pct * canvas_h
        anchor = "top-center"
        out_align = explicit_align or "center"

    # Risk Radar Classification
    risk_level = "safe"
    if len(chosen_lines) >= 3:
        risk_level = "error"
        risk_reasons.append(f"文本过长已折为 {len(chosen_lines)} 行，建议手动换行或精简文案")
    if auto_scale_pct <= 85:
        if risk_level != "error":
            risk_level = "warn"
        risk_reasons.append(f"字号已自动微缩至 {auto_scale_pct}%")
    if ratio == "16:9" and is_custom_pos and abs(fcp_x) > 150.0:
        if risk_level == "safe":
            risk_level = "warn"
        risk_reasons.append("非底部自定义位置（侧边避让镜头），建议预览确认不遮挡产品")

    out_dict = {
        "text": "\n".join(chosen_lines),
        "lines": chosen_lines,
        "line_count": len(chosen_lines),
        "font_family": family,
        "font_weight": weight,
        "font_size": round(chosen_size, 1),
        "auto_scale_pct": auto_scale_pct,
        "x": round(x, 1),
        "y": round(y, 1),
        "align": out_align,
        "anchor": anchor,
        "risk_level": risk_level,
        "risk_reasons": risk_reasons,
    }
    if line_styles:
        out_dict["line_styles"] = line_styles
    if manual_moved:
        # User explicitly positioned/offset this subtitle: relax safe-zone bounce to 1% edge-only guard!
        out_dict["safe_margin_x"] = round(canvas_w * 0.01, 1)
        out_dict["safe_margin_y"] = round(canvas_h * 0.01, 1)
    return out_dict


def analyze_project_risks(
    subtitles: List[Dict[str, Any]],
    fonts: Dict[str, Dict[str, Any]],
    measurer: Optional[TextMeasurer] = None,
) -> Dict[str, Any]:
    """Run ultra-fast risk radar across all 7 languages via ONE single pre-warmed CoreText batch."""
    measurer = measurer or TextMeasurer()
    langs = ["CN", "US", "DE", "JP", "ES", "IT", "FR"]

    # Single-shot pre-warm: gather every string + candidate 2-line split at reference size 100.0
    # so the entire 7-language analysis invokes `text-renderer` at most ONCE (~40ms total)!
    prewarm_set = set()
    for sub in subtitles:
        if not sub.get("enabled", True):
            continue
        for lg in langs:
            ov = sub.get("overrides", {}).get(lg, {})
            raw = ((ov.get("text") if ov.get("text") is not None else sub["texts"].get(lg, "")) or "").strip()
            if not raw:
                continue
            fcfg = fonts.get(lg, fonts.get("US", {}))
            fam = fcfg.get("family", "Montserrat")
            wt = fcfg.get("weight", "ExtraBold")
            lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
            for ln in lines:
                prewarm_set.add((ln, fam, wt, 100.0))
            if len(lines) == 1:
                cands = _candidate_splits_cjk(lines[0], lg) if lg in ("CN", "JP") else _candidate_splits_western(lines[0], lg)
                for l1, l2, _ in cands:
                    prewarm_set.add((l1, fam, wt, 100.0))
                    prewarm_set.add((l2, fam, wt, 100.0))
    if prewarm_set:
        measurer.batch_measure(list(prewarm_set))

    per_lang_counts: Dict[str, Dict[str, int]] = {lg: {"safe": 0, "warn": 0, "error": 0} for lg in langs}
    matrix: Dict[str, Dict[str, Any]] = {}

    for sub in subtitles:
        sid = sub["id"]
        matrix[sid] = {}
        is_enabled = sub.get("enabled", True)
        for lg in langs:
            if not is_enabled:
                per_lang_counts[lg]["safe"] += 1
                matrix[sid][lg] = {
                    "wrapped_text": sub["texts"].get(lg, ""),
                    "line_count": 0,
                    "auto_scale_pct": 100,
                    "risk_level": "safe",
                    "risk_reasons": [],
                }
                continue
            ov = sub.get("overrides", {}).get(lg, {})
            fcfg = fonts.get(lg, fonts.get("US", {}))
            # Check primary 16:9 4K layout
            lay_16 = compute_subtitle_layout(
                text=sub["texts"].get(lg, ""),
                lang=lg,
                canvas_w=3840,
                canvas_h=2160,
                ratio="16:9",
                fcp_x=sub["fcp_x"],
                fcp_y=sub["fcp_y"],
                align=sub["align"],
                is_custom_pos=sub.get("is_custom_pos", False),
                font_cfg=fcfg,
                measurer=measurer,
                override=ov,
                concurrent_count=int(sub.get("concurrent_count", 1)),
                concurrent_slot=int(sub.get("concurrent_slot", 0)),
                xml_font_size=sub.get("font_size"),
                xml_font_weight=sub.get("font_weight"),
                xml_secondary_style=sub.get("xml_secondary_style"),
                concurrent_box_pct=compute_same_band_box_pct(sub, subtitles, lg),
            )
            # Also check vertical risk for CN (3:4) and US (3:4 & 9:16)
            worst_level = lay_16["risk_level"]
            reasons = list(lay_16["risk_reasons"])
            if sub.get("match_warning") and lg == "CN":
                if worst_level == "safe":
                    worst_level = "warn"
                reasons.append(sub["match_warning"])

            if lg in ("CN", "US"):
                lay_34 = compute_subtitle_layout(
                    text=sub["texts"].get(lg, ""),
                    lang=lg,
                    canvas_w=1500,
                    canvas_h=2000,
                    ratio="3:4",
                    fcp_x=sub["fcp_x"],
                    fcp_y=sub["fcp_y"],
                    align=sub["align"],
                    is_custom_pos=False,
                    font_cfg=fcfg,
                    measurer=measurer,
                    override=ov,
                )
                if lay_34["risk_level"] == "error":
                    worst_level = "error"
                    reasons.append("3:4 竖屏超 2 行")
                elif lay_34["risk_level"] == "warn" and worst_level == "safe":
                    worst_level = "warn"
                    reasons.append(f"3:4 竖屏字号微缩至 {lay_34['auto_scale_pct']}%")

            per_lang_counts[lg][worst_level] += 1
            matrix[sid][lg] = {
                "wrapped_text": lay_16["text"],
                "line_count": lay_16["line_count"],
                "auto_scale_pct": lay_16["auto_scale_pct"],
                "risk_level": worst_level,
                "risk_reasons": reasons,
            }

    total_errors = sum(v["error"] for v in per_lang_counts.values())
    total_warns = sum(v["warn"] for v in per_lang_counts.values())
    return {
        "layout_engine_ver": 2,
        "summary": {
            "errors": total_errors,
            "warnings": total_warns,
            "per_lang": per_lang_counts,
        },
        "matrix": matrix,
    }
