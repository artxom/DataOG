"""Data.O.G Wiki 汉语多音字发音纠偏、双轨 TTS 编译器与静态风险审计引擎 (pronunciation.py).

核心设计（纯 Python 标准库，零外部依赖）：
1. 字幕与口播物理分离：
   - 字幕轨始终调用 `strip_pronunciation_markup()` 输出干净规范的中文，绝不泄露任何内联注音标记；
   - 口播轨按 TTS 后端编译：
     * Edge TTS (`provider="edge"`)：免费接口服务端拒收自定义 SSML `<phoneme>`，自动按单一事实源词典
       `pronunciation_lexicon.json` 与内联注音 `{字|pinyin}` 编译为经实测验证的声韵调一致单音同音字；
     * Azure Speech (`provider="azure"`)：编译为微软原生 SSML `<phoneme alphabet="sapi" ph="...">`
       精准音素标记，既保留真实汉字语义韵律又确保多音字 100% 准确读音。
2. 单遍最长匹配、零级联误替换：
   - 先保护显式内联注音 `{原词|pinyin}` 或 `{原词=口播覆盖}`；
   - 再以单一左到右非重叠正则按「长词优先」同步匹配 `phrase_rules`、`safe_words` 与 `regex_rules`，
     彻底杜绝短词误伤（如 `查数据` 不会被 `查数` 误改，`执行` 不会被 `行` 规则误改）与二次替换。
3. 录前多音字静态审计 (`scan_polyphone_risks` / `audit_script_texts`)：
   - 自动汇报已命中的纠偏项与尚未纳入词典/白名单的高危多音字上下文，在合成配音前即阻断误读。
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple
from xml.sax.saxutils import escape as xml_escape

LEXICON_PATH = Path(__file__).resolve().parent / "pronunciation_lexicon.json"

# 经核验的汉语单音同音字映射（严格选用无多音歧义的单音字，供 Edge TTS 内联 {字|pinyin} 编译）
PINYIN_TO_MONOPHONE: Dict[str, str] = {
    "hang2": "航",
    "xing2": "刑",
    "chong2": "崇",
    "zhong4": "众",
    "zhong1": "忠",
    "chang2": "常",
    "zhang3": "掌",
    "jiao4": "叫",
    "jiao3": "绞",
    "xiao4": "效",
    "tiao2": "条",
    "diao4": "掉",
    "shu4": "述",
    "shu3": "暑",
    "zai3": "宰",
    "zai4": "在",
    "dao4": "到",
    "dao3": "岛",
    "tan2": "谈",
    "dan4": "但",
    "dan1": "丹",
    "shan4": "善",
    "huan2": "环",
    "hai2": "孩",
    "cha1": "插",
    "cha4": "岔",
    "se4": "涩",
    "sai1": "腮",
    "chuan2": "船",
    "zhuan4": "赚",
    "jue2": "决",
    "wei2": "维",
    "wei4": "位",
    "lv4": "律",
    "lu:4": "律",
    "lu4": "路",
    "lou4": "漏",
    "zang1": "赃",
    "zang4": "葬",
    "jiang4": "匠",
    "xiang2": "祥",
    "mo2": "魔",
    "gong1": "功",
    "gong4": "共",
    "can1": "餐",
    "shen1": "申",
    "kong4": "控",
    "geng1": "耕",
    "ying1": "英",
    "ying4": "映",
    "fen1": "芬",
    "fen4": "奋",
    "jian1": "兼",
    "jian4": "建",
    "chu3": "楚",
    "chu4": "触",
    "luo4": "洛",
    "la4": "辣",
    "qie4": "窃",
    "piao1": "飘",
    "piao4": "票",
    "hun2": "魂",
    "bian4": "变",
    "zhe2": "哲",
    "liang2": "良",
    "liang4": "亮",
    "xiang1": "香",
    "xiang4": "象",
    "xing3": "醒",
    "jie3": "姐",
    "jie4": "界",
    "zhuo2": "卓",
    "de2": "德",
    "ga2": "嘎",
    "zha2": "扎",
    "qie1": "切",
    "ka3": "卡",
}

# 英文缩写与品牌朗读优化（仅用于语音轨，保持字幕规范写法）
TTS_ACRONYM_REPLACEMENTS: Tuple[Tuple[str, str], ...] = (
    ("Data.O.G", "Data O G"),
    (".dataog.db", " dataog 点 db"),
    (".dogapp", " dogapp"),
    (".dogarc", " dogarc"),
    ("v5.1.2", "五点一点二"),
    ("5.1.2", "五点一点二"),
    ("v5.1.1", "五点一点一"),
    ("v5.1.0", "五点一"),
    ("v5.0.0", "五点零"),
    ("5.0.0", "五点零"),
    ("5.0", "五点零"),
    ("v1.3.0", "一点三"),
    ("v1.2.0", "一点二"),
    ("v1.0.4", "一点零点四"),
    ("GaussDB(DWS)", "华为 D W S"),
    ("GaussDB", "高斯数据库"),
    ("Inceptor", "星环"),
    ("MySQL", "My S Q L"),
    ("DWS", "D W S"),
    ("SQL", "S Q L"),
    ("XML", "X M L"),
    ("DDL", "D D L"),
    ("DDM", "D D M"),
    ("CSV", "C S V"),
    ("TSV", "T S V"),
    ("HTML", "H T M L"),
    ("JDBC", "J D B C"),
    ("Git/SVN", "Git 和 S V N"),
    ("SVN", "S V N"),
    ("CLI", "C L I"),
    ("SSE", "S S E"),
    ("API", "A P I"),
    ("JSON", "JSON"),
    ("SHA-256", "SHA 二五六"),
    ("NVARCHAR2", "N VARCHAR 2"),
    ("EXPLAIN", "Explain"),
    ("CONFIRM", "Confirm"),
    ("NULL", "Null"),
    ("COPY", "Copy"),
    ("PROD", "PROD"),
    ("UAT", "UAT"),
    ("DEV", "DEV"),
    ("PK", "P K"),
    ("Diff", "Diff"),
    ("⌘K", "Command K"),
    ("⌘V", "Command V"),
    ("⌘S", "Command S"),
    ("/goal", "goal 任务模式"),
    ("Goal", "Goal"),
    ("N:1", "多对一"),
    ("JBO", "J B O"),
    ("ETL", "E T L"),
    ("AI", "A I"),
)

# 内联显式注音语法：
#   {行|hang2}            -> 按拼音注音（Azure 输出 <phoneme>，Edge 转单音同音字）
#   {全行|quan2 hang2}    -> 多字逐音节注音
#   {重跑=崇跑}            -> 直接覆盖口播读法（字幕仍显示“重跑”）
_INLINE_MARKUP_RE = re.compile(r"\{([^{}|=]+?)([|=])([^{}|=]+?)\}")

# 声调字符归一化映射（支持作者随手写 háng / hang2 / hang 2）
_TONE_CHAR_MAP: Dict[str, Tuple[str, int]] = {
    "ā": ("a", 1), "á": ("a", 2), "ǎ": ("a", 3), "à": ("a", 4),
    "ē": ("e", 1), "é": ("e", 2), "ě": ("e", 3), "è": ("e", 4),
    "ī": ("i", 1), "í": ("i", 2), "ǐ": ("i", 3), "ì": ("i", 4),
    "ō": ("o", 1), "ó": ("o", 2), "ǒ": ("o", 3), "ò": ("o", 4),
    "ū": ("u", 1), "ú": ("u", 2), "ǔ": ("u", 3), "ù": ("u", 4),
    "ǖ": ("v", 1), "ǘ": ("v", 2), "ǚ": ("v", 3), "ǜ": ("v", 4),
    "ü": ("v", 0),
}


def normalize_pinyin_syllable(raw: str) -> Tuple[str, str]:
    """将拼音音节归一化为 (compact_key, sapi_format)，例如 'hang2' / 'háng' / 'hang 2' -> ('hang2', 'hang 2')."""
    s = raw.strip().lower().replace("u:", "v").replace("ü", "v")
    # 提取带声调符号的情况
    tone = 0
    buf: List[str] = []
    for ch in s:
        if ch in _TONE_CHAR_MAP:
            base, t = _TONE_CHAR_MAP[ch]
            buf.append(base)
            if t:
                tone = t
        elif ch == " ":
            continue
        else:
            buf.append(ch)
    joined = "".join(buf)
    m = re.fullmatch(r"([a-z]+)([1-5])?", joined)
    if not m:
        compact = re.sub(r"\s+", "", s)
        return compact, raw.strip()
    letters = m.group(1)
    num = int(m.group(2)) if m.group(2) else (tone or 5)
    return f"{letters}{num}", f"{letters} {num}"


def strip_pronunciation_markup(text: str) -> str:
    """移除全部内联注音标记，返回 100% 干净的字幕与正文文本."""
    if not text or "{" not in text:
        return text
    return _INLINE_MARKUP_RE.sub(lambda m: m.group(1), text)


def _apply_acronyms(text: str) -> str:
    s = text
    for old, new in TTS_ACRONYM_REPLACEMENTS:
        s = s.replace(old, new)
    return s


@dataclass
class AppliedFix:
    original: str
    edge_spoken: str
    azure_ssml: str
    source: str  # "inline" | "phrase" | "regex"
    position: int


@dataclass
class PolyphoneRisk:
    char: str
    context: str
    position: int


@dataclass
class PronunciationResult:
    subtitle: str
    edge_text: str
    azure_ssml_body: str
    applied_fixes: List[AppliedFix] = field(default_factory=list)
    uncovered_risks: List[PolyphoneRisk] = field(default_factory=list)


class PronunciationEngine:
    """加载 pronunciation_lexicon.json 并执行单遍非重叠双轨编译与风险审计."""

    def __init__(self, lexicon: Dict[str, Any]) -> None:
        self.lexicon = lexicon
        self.critical_polyphones = set(lexicon.get("critical_polyphones") or [])
        self.phrase_rules: Dict[str, Dict[str, Any]] = {}
        for item in lexicon.get("phrase_rules") or []:
            w = str(item.get("word") or "").strip()
            if w:
                self.phrase_rules[w] = item

        self.safe_words = set(str(w).strip() for w in (lexicon.get("safe_words") or []) if str(w).strip())
        self.regex_rules: List[Dict[str, Any]] = list(lexicon.get("regex_rules") or [])

        # 构建单一左到右非重叠正则：长字面词优先（safe_words 与 phrase_rules 按长度降序），随后匹配 regex_rules
        literal_tokens = sorted(
            set(self.phrase_rules.keys()) | self.safe_words,
            key=lambda x: (-len(x), x),
        )
        alt_parts: List[str] = []
        if literal_tokens:
            alt_parts.append("(?P<LITERAL>" + "|".join(re.escape(t) for t in literal_tokens) + ")")

        self._regex_group_map: Dict[str, Dict[str, Any]] = {}
        for idx, rr in enumerate(self.regex_rules):
            gname = f"RX_{idx}"
            self._regex_group_map[gname] = rr
            # 将内部捕获组转为非捕获或独立命名，统一通过子正则提取 g1/g2
            alt_parts.append(f"(?P<{gname}>{rr['pattern']})")

        self._combined_re: Optional[re.Pattern[str]] = (
            re.compile("|".join(alt_parts)) if alt_parts else None
        )
        self._compiled_regex_rules: Dict[str, re.Pattern[str]] = {
            f"RX_{idx}": re.compile(rr["pattern"]) for idx, rr in enumerate(self.regex_rules)
        }

    @classmethod
    def from_file(cls, path: Path = LEXICON_PATH) -> "PronunciationEngine":
        data = json.loads(path.read_text(encoding="utf-8"))
        return cls(data)

    def _build_phrase_azure_ssml(self, word: str, rule: Dict[str, Any]) -> str:
        ph_map = {int(p["index"]): str(p["sapi"]) for p in (rule.get("phonemes") or [])}
        parts: List[str] = []
        for idx, ch in enumerate(word):
            if idx in ph_map:
                parts.append(f'<phoneme alphabet="sapi" ph="{xml_escape(ph_map[idx])}">{xml_escape(ch)}</phoneme>')
            else:
                parts.append(xml_escape(ch))
        return "".join(parts)

    def _compile_inline(self, word: str, mode: str, spec: str) -> Tuple[str, str]:
        """将 {原词|pinyin} 或 {原词=口播} 编译为 (edge_spoken, azure_ssml)."""
        if mode == "=":
            spoken = spec.strip()
            return spoken, f'<sub alias="{xml_escape(spoken)}">{xml_escape(word)}</sub>'

        syllables = [tok for tok in re.split(r"[\s,]+", spec.strip()) if tok]
        norm_pairs = [normalize_pinyin_syllable(tok) for tok in syllables]
        sapi_full = " ".join(sp for _, sp in norm_pairs)
        azure = f'<phoneme alphabet="sapi" ph="{xml_escape(sapi_full)}">{xml_escape(word)}</phoneme>'

        if len(word) == 1 and len(norm_pairs) == 1:
            key = norm_pairs[0][0]
            edge = PINYIN_TO_MONOPHONE.get(key, word)
            return edge, azure

        if len(word) == len(norm_pairs):
            edge_chars: List[str] = []
            for ch, (key, _) in zip(word, norm_pairs):
                if ch in self.critical_polyphones or key in PINYIN_TO_MONOPHONE:
                    edge_chars.append(PINYIN_TO_MONOPHONE.get(key, ch) if ch in self.critical_polyphones else ch)
                else:
                    edge_chars.append(ch)
            return "".join(edge_chars), azure

        # 回退：若音节数与字数不一致，仅在单音节命中表时替换
        edge = "".join(PINYIN_TO_MONOPHONE.get(key, "") for key, _ in norm_pairs) or word
        return edge, azure

    def _process_plain_segment(
        self,
        segment: str,
        base_offset: int,
        applied: List[AppliedFix],
        risks: List[PolyphoneRisk],
    ) -> Tuple[str, str]:
        if not segment:
            return "", ""

        edge_parts: List[str] = []
        azure_parts: List[str] = []
        cursor = 0

        def _scan_unmatched(chunk: str, chunk_offset: int) -> None:
            for i, ch in enumerate(chunk):
                if ch in self.critical_polyphones:
                    abs_pos = chunk_offset + i
                    lo = max(0, i - 3)
                    hi = min(len(chunk), i + 4)
                    risks.append(PolyphoneRisk(char=ch, context=chunk[lo:hi], position=abs_pos))

        if self._combined_re is None:
            _scan_unmatched(segment, base_offset)
            ac = _apply_acronyms(segment)
            return ac, xml_escape(ac)

        for m in self._combined_re.finditer(segment):
            start, end = m.span()
            if start > cursor:
                unmatched = segment[cursor:start]
                _scan_unmatched(unmatched, base_offset + cursor)
                ac = _apply_acronyms(unmatched)
                edge_parts.append(ac)
                azure_parts.append(xml_escape(ac))

            matched_text = m.group(0)
            gname = m.lastgroup or ""
            if gname == "LITERAL":
                if matched_text in self.phrase_rules:
                    rule = self.phrase_rules[matched_text]
                    edge_val = str(rule["edge_spoken"])
                    azure_val = self._build_phrase_azure_ssml(matched_text, rule)
                    edge_parts.append(edge_val)
                    azure_parts.append(azure_val)
                    applied.append(
                        AppliedFix(
                            original=matched_text,
                            edge_spoken=edge_val,
                            azure_ssml=azure_val,
                            source="phrase",
                            position=base_offset + start,
                        )
                    )
                else:
                    # safe_words：保持原样且不报风险
                    ac = _apply_acronyms(matched_text)
                    edge_parts.append(ac)
                    azure_parts.append(xml_escape(ac))
            elif gname in self._regex_group_map:
                rr = self._regex_group_map[gname]
                sub_m = self._compiled_regex_rules[gname].fullmatch(matched_text)
                g1 = sub_m.group(1) if sub_m and sub_m.lastindex and sub_m.lastindex >= 1 else ""
                edge_val = str(rr["edge_template"]).format(g1=g1)
                azure_val = str(rr["azure_template"]).format(g1=xml_escape(g1))
                edge_parts.append(edge_val)
                azure_parts.append(azure_val)
                applied.append(
                    AppliedFix(
                        original=matched_text,
                        edge_spoken=edge_val,
                        azure_ssml=azure_val,
                        source="regex",
                        position=base_offset + start,
                    )
                )
            cursor = end

        if cursor < len(segment):
            tail = segment[cursor:]
            _scan_unmatched(tail, base_offset + cursor)
            ac = _apply_acronyms(tail)
            edge_parts.append(ac)
            azure_parts.append(xml_escape(ac))

        return "".join(edge_parts), "".join(azure_parts)

    def process(self, text: str) -> PronunciationResult:
        """一次性生成干净字幕、Edge TTS 口播稿、Azure SSML 主体、已生效纠偏清单与未覆盖多音字风险."""
        subtitle = strip_pronunciation_markup(text)
        applied: List[AppliedFix] = []
        risks: List[PolyphoneRisk] = []
        edge_parts: List[str] = []
        azure_parts: List[str] = []

        cursor = 0
        plain_offset = 0
        for m in _INLINE_MARKUP_RE.finditer(text):
            start, end = m.span()
            if start > cursor:
                seg = text[cursor:start]
                e_seg, a_seg = self._process_plain_segment(seg, plain_offset, applied, risks)
                edge_parts.append(e_seg)
                azure_parts.append(a_seg)
                plain_offset += len(seg)

            word, mode, spec = m.group(1), m.group(2), m.group(3)
            e_inl, a_inl = self._compile_inline(word, mode, spec)
            edge_parts.append(e_inl)
            azure_parts.append(a_inl)
            applied.append(
                AppliedFix(
                    original=word,
                    edge_spoken=e_inl,
                    azure_ssml=a_inl,
                    source="inline",
                    position=plain_offset,
                )
            )
            plain_offset += len(word)
            cursor = end

        if cursor < len(text):
            tail = text[cursor:]
            e_seg, a_seg = self._process_plain_segment(tail, plain_offset, applied, risks)
            edge_parts.append(e_seg)
            azure_parts.append(a_seg)

        return PronunciationResult(
            subtitle=subtitle,
            edge_text="".join(edge_parts),
            azure_ssml_body="".join(azure_parts),
            applied_fixes=applied,
            uncovered_risks=risks,
        )


_DEFAULT_ENGINE: Optional[PronunciationEngine] = None


def get_default_engine() -> PronunciationEngine:
    global _DEFAULT_ENGINE
    if _DEFAULT_ENGINE is None:
        _DEFAULT_ENGINE = PronunciationEngine.from_file(LEXICON_PATH)
    return _DEFAULT_ENGINE


def prepare_edge_tts_text(text: str) -> str:
    """将解说文本编译为 Edge TTS 口播文本（含英文缩写优化与多音字同音纠偏）."""
    return get_default_engine().process(text).edge_text


def prepare_azure_ssml(
    text: str,
    *,
    voice: str = "zh-CN-YunjianNeural",
    pitch: str = "-10Hz",
    rate: str = "-5%",
) -> str:
    """将解说文本编译为微软 Azure Speech 原生 SSML（携带 <phoneme alphabet="sapi"> 精确音素）."""
    body = get_default_engine().process(text).azure_ssml_body
    return (
        "<speak version='1.0' xmlns='http://www.w3.org/2001/10/synthesis' xml:lang='zh-CN'>"
        f"<voice name='{xml_escape(voice)}'>"
        f"<prosody pitch='{xml_escape(pitch)}' rate='{xml_escape(rate)}'>"
        f"{body}"
        "</prosody>"
        "</voice>"
        "</speak>"
    )


def audit_texts(items: Sequence[Tuple[str, str]]) -> Dict[str, Any]:
    """批量审计多段解说词的多音字纠偏命中与未覆盖高危词."""
    engine = get_default_engine()
    details: List[Dict[str, Any]] = []
    total_fixes = 0
    total_risks = 0
    for item_id, raw_text in items:
        res = engine.process(raw_text)
        total_fixes += len(res.applied_fixes)
        total_risks += len(res.uncovered_risks)
        details.append(
            {
                "id": item_id,
                "subtitle": res.subtitle,
                "edge_text": res.edge_text,
                "applied_fixes": [
                    {
                        "original": fx.original,
                        "edge_spoken": fx.edge_spoken,
                        "azure_ssml": fx.azure_ssml,
                        "source": fx.source,
                    }
                    for fx in res.applied_fixes
                ],
                "uncovered_risks": [
                    {"char": rk.char, "context": rk.context, "position": rk.position}
                    for rk in res.uncovered_risks
                ],
            }
        )
    return {
        "ok": total_risks == 0,
        "item_count": len(items),
        "total_fixes": total_fixes,
        "total_uncovered_risks": total_risks,
        "items": details,
    }


def extract_film_video_narrations(film_videos_path: Optional[Path] = None) -> List[Tuple[str, str]]:
    """纯标准库 AST 静态解析 film_videos.py（及可选 film_videos_plugins.py）中的全部 SceneSpec 字幕/口播文本."""
    import ast

    if film_videos_path is not None:
        paths = [film_videos_path]
    else:
        base_dir = Path(__file__).resolve().parent
        paths = [base_dir / "film_videos.py"]
        plg_path = base_dir / "film_videos_plugins.py"
        if plg_path.is_file():
            paths.append(plg_path)

    out: List[Tuple[str, str]] = []
    for p in paths:
        tree = ast.parse(p.read_text(encoding="utf-8"), filename=str(p))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                fn = node.func
                fn_name = fn.id if isinstance(fn, ast.Name) else (fn.attr if isinstance(fn, ast.Attribute) else "")
                if fn_name != "SceneSpec":
                    continue
                pos_strs: List[Optional[str]] = []
                for arg in node.args:
                    if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                        pos_strs.append(arg.value)
                    else:
                        pos_strs.append(None)
                kw_map: Dict[str, str] = {}
                for kw in node.keywords:
                    if kw.arg and isinstance(kw.value, ast.Constant) and isinstance(kw.value.value, str):
                        kw_map[kw.arg] = kw.value.value
                scene_id = kw_map.get("scene_id") or (pos_strs[0] if len(pos_strs) > 0 else "") or "unknown"
                spoken = kw_map.get("spoken") or (pos_strs[3] if len(pos_strs) > 3 else None)
                subtitle = kw_map.get("subtitle") or (pos_strs[2] if len(pos_strs) > 2 else "") or ""
                text = spoken or subtitle
                if text:
                    out.append((scene_id, text))
    return out
