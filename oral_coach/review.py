"""Post-session English review generation, error categorization, and Markdown rendering."""

from __future__ import annotations

import inspect
import json
import re
from collections import Counter, defaultdict
from datetime import datetime
from typing import Any, Callable

from oral_coach.paths import StoragePaths
from oral_coach.prompts import build_review_prompt, build_silent_note_prompt
from oral_coach.session import ErrorItem, PracticeSession, ReviewReport, save_review_markdown

# Canonical error category definitions: key -> Chinese display label.
ERROR_CATEGORIES: dict[str, str] = {
    "tense": "时态 (Tense)",
    "article": "冠词 (Article)",
    "collocation": "搭配与用词 (Collocation)",
    "chinglish": "中式表达 (Chinglish)",
    "preposition": "介词 (Preposition)",
    "agreement": "主谓一致与单复数 (Agreement)",
    "word_order": "语序与句式 (Word Order)",
    "fluency": "口语流畅度 (Fluency)",
    "other": "其他 (Other)",
}

_CATEGORY_ALIASES: dict[str, str] = {
    # Tense
    "tense": "tense",
    "tenses": "tense",
    "verb tense": "tense",
    "verb_tense": "tense",
    "past tense": "tense",
    "时态": "tense",
    # Article
    "article": "article",
    "articles": "article",
    "determiner": "article",
    "冠词": "article",
    # Collocation / word choice
    "collocation": "collocation",
    "collocations": "collocation",
    "word choice": "collocation",
    "word_choice": "collocation",
    "vocabulary": "collocation",
    "phrasing": "collocation",
    "idiom": "collocation",
    "搭配": "collocation",
    "固定搭配": "collocation",
    "用词": "collocation",
    "搭配与用词": "collocation",
    # Chinglish
    "chinglish": "chinglish",
    "chinese expression": "chinglish",
    "chinese_expression": "chinglish",
    "literal translation": "chinglish",
    "direct translation": "chinglish",
    "中式表达": "chinglish",
    "中式英语": "chinglish",
    "中式": "chinglish",
    # Preposition
    "preposition": "preposition",
    "prepositions": "preposition",
    "介词": "preposition",
    # Agreement & number
    "agreement": "agreement",
    "subject-verb agreement": "agreement",
    "subject_verb_agreement": "agreement",
    "plural": "agreement",
    "singular/plural": "agreement",
    "number": "agreement",
    "主谓一致": "agreement",
    "单复数": "agreement",
    "主谓一致与单复数": "agreement",
    # Word order & structure
    "word_order": "word_order",
    "word order": "word_order",
    "sentence structure": "word_order",
    "syntax": "word_order",
    "grammar": "word_order",
    "语序": "word_order",
    "句式": "word_order",
    "语序与句式": "word_order",
    # Fluency / pronunciation
    "fluency": "fluency",
    "pronunciation": "fluency",
    "filler": "fluency",
    "流畅度": "fluency",
    "口语流畅度": "fluency",
    "发音": "fluency",
    # Other
    "other": "other",
    "其他": "other",
}

_CATEGORY_PRACTICE_TIPS: dict[str, str] = {
    "tense": "针对时态错误：下次描述过去经历时，先在脑中锁定时间锚点（yesterday / last week），刻意放慢半秒把动词过去式（went / did / had）说完整。",
    "article": "针对冠词漏用/误用：练习可数名词单数时养成「冠词绑定名词」的习惯（如 a meeting / the project），每次说出口前顺带加上 a/an/the。",
    "collocation": "针对动词搭配与用词：把本次改写后的 2–3 个地道搭配（如 make a decision / catch up with）各自造 2 个与你日常工作相关的英文例句大声跟读。",
    "chinglish": "针对中式表达：避免逐字直译中文结构，多用英语高频动词短语（get / take / figure out / end up）替代生硬直译。",
    "preposition": "针对介词误用：将高频时间/地点/动词介词短语（on Monday / look forward to / depend on）整块记忆，而非单独记介词。",
    "agreement": "针对主谓一致与单复数：遇到第三人称单数（he/she/it + does/has）和复数名词时，刻意把句尾的 /s/ 或 /z/ 发清楚。",
    "word_order": "针对语序与句式：先说「主语 + 动词 + 核心意思」，再补时间、地点和原因，避免把长修饰语堆在句子开头。",
    "fluency": "针对口语流畅度：卡壳时用自然的英文缓冲词（Actually... / Let me think... / The thing is...）替代长时间停顿。",
    "other": "每天选 1 个熟悉话题做 2 分钟不中断自由表达，优先保证沟通顺畅，再在复盘中逐句打磨更地道的说法。",
}

_DEFAULT_FALLBACK_TIPS: list[str] = [
    "把本次复盘中最常出现的 2–3 个地道改写句大声朗读 3 遍，并换成自己的真实经历重新造句。",
    "下次对话尝试在每个回答后主动补充一个细节或例子（for example / actually...），把单句扩展到 2–3 句自然口语。",
    "每周安排 2 次 Coach 分段纠错 + 1 次 Duplex 全双工抢话训练，兼顾表达准确度与临场反应速度。",
]

_THINK_BLOCK_RE = re.compile(r"<think>.*?</think>", flags=re.DOTALL | re.IGNORECASE)
_CODE_FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)\s*```", flags=re.DOTALL | re.IGNORECASE)

TextGenerator = Callable[[str], str]


def strip_think_blocks(text: str) -> str:
    """Remove any <think>...</think> reasoning traces from LLM text."""
    cleaned = _THINK_BLOCK_RE.sub("", text or "")
    # Also strip unclosed trailing <think> block if truncated.
    if "<think>" in cleaned.lower():
        idx = cleaned.lower().find("<think>")
        cleaned = cleaned[:idx]
    return cleaned.strip()


def normalize_category(raw: str | None) -> str:
    """Map arbitrary Chinese/English category names to a canonical category key."""
    if not raw:
        return "other"
    cleaned = raw.strip().lower()
    if cleaned in _CATEGORY_ALIASES:
        return _CATEGORY_ALIASES[cleaned]

    # Strip parenthetical parts like "时态 (Tense)" or "Tense - past"
    base = re.split(r"[\(\)（）\-:/|]", cleaned)[0].strip()
    if base in _CATEGORY_ALIASES:
        return _CATEGORY_ALIASES[base]

    # Substring heuristic matching
    for alias, canonical in _CATEGORY_ALIASES.items():
        if alias in cleaned:
            return canonical
    return "other"


def category_label(category_key: str) -> str:
    """Return the bilingual Chinese+English label for a canonical category key."""
    canonical = normalize_category(category_key)
    return ERROR_CATEGORIES.get(canonical, ERROR_CATEGORIES["other"])


def extract_json_object(raw_text: str) -> dict[str, Any] | None:
    """Robustly extract the first JSON object from an LLM response."""
    cleaned = strip_think_blocks(raw_text)
    if not cleaned:
        return None

    # 1. Direct parse
    try:
        parsed = json.loads(cleaned)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass

    # 2. Markdown fenced block
    for match in _CODE_FENCE_RE.finditer(cleaned):
        candidate = match.group(1).strip()
        try:
            parsed = json.loads(candidate)
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            continue

    # 3. Balanced-brace slice from first '{' to last '}'
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start != -1 and end > start:
        snippet = cleaned[start : end + 1]
        try:
            parsed = json.loads(snippet)
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            # Try removing trailing commas before '}' or ']'
            repaired = re.sub(r",\s*([}\]])", r"\1", snippet)
            try:
                parsed = json.loads(repaired)
                if isinstance(parsed, dict):
                    return parsed
            except json.JSONDecodeError:
                pass

    # 4. Truncated output (max_tokens hit): close the open brackets after the last
    #    complete member.
    if start != -1:
        return repair_truncated_json(cleaned)
    return None


def _scan_json_cut_points(text: str) -> list[tuple[int, tuple[str, ...]]]:
    """Positions where ``text[:pos]`` ends after a complete value, with the open-bracket stack."""
    stack: list[str] = []
    cuts: list[tuple[int, tuple[str, ...]]] = []
    in_string = False
    escape = False
    for idx, ch in enumerate(text):
        if in_string:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_string = False
            continue
        if ch == '"':
            in_string = True
        elif ch in "{[":
            stack.append(ch)
        elif ch in "}]":
            if not stack:
                break
            stack.pop()
            cuts.append((idx + 1, tuple(stack)))
            if not stack:
                break
        elif ch == ",":
            # Everything before this comma is a complete member/element.
            cuts.append((idx, tuple(stack)))
    return cuts


def repair_truncated_json(raw_text: str, *, max_attempts: int = 80) -> dict[str, Any] | None:
    """Recover a dict from JSON cut off mid-way (e.g. the LLM hit ``max_tokens``).

    Walks back over cut points that end right after a complete member, closes the
    still-open brackets and returns the first prefix that parses. Partial trailing
    members are dropped; complete ones (summary, earlier corrections) are kept.
    """
    cleaned = strip_think_blocks(raw_text or "")
    start = cleaned.find("{")
    if start == -1:
        return None
    body = cleaned[start:]
    closers = {"{": "}", "[": "]"}
    for cut, stack in reversed(_scan_json_cut_points(body)[-max_attempts:]):
        candidate = body[:cut].rstrip().rstrip(",") + "".join(closers[c] for c in reversed(stack))
        candidate = re.sub(r",\s*([}\]])", r"\1", candidate)
        try:
            parsed = json.loads(candidate)
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict) and parsed:
            return parsed
    return None


_JSON_SUMMARY_RE = re.compile(r'"overall_summary_zh"\s*:\s*"((?:[^"\\]|\\.)*)"', re.S)


def looks_like_json_fragment(text: str) -> bool:
    """True for raw/partial JSON (or fenced JSON) that must never be shown as prose."""
    stripped = (text or "").strip()
    if not stripped:
        return False
    if stripped.startswith(("{", "[", "```")):
        return True
    return bool(re.search(r'"\w+"\s*:\s*[\[{"]', stripped))


def estimate_review_max_tokens(user_turns: int, silent_notes: int) -> int:
    """Output budget for the end-of-session review JSON (each correction ~120-180 tokens)."""
    estimate = 900 + 180 * max(0, silent_notes) + 60 * max(0, user_turns)
    return int(min(4096, max(2048, estimate)))


def parse_silent_notes(raw_llm_output: str, *, turn_index: int | None = None) -> list[ErrorItem]:
    """Parse background silent-note JSON into normalized ErrorItem records."""
    data = extract_json_object(raw_llm_output)
    if not data:
        return []
    raw_items = data.get("items") or data.get("corrections") or []
    if not isinstance(raw_items, list):
        return []
    return _coerce_error_items(raw_items, turn_index=turn_index)


def _coerce_error_items(
    raw_items: list[Any],
    *,
    turn_index: int | None = None,
) -> list[ErrorItem]:
    items: list[ErrorItem] = []
    for entry in raw_items:
        if not isinstance(entry, dict):
            continue
        original = str(entry.get("original") or entry.get("sentence") or "").strip()
        natural = str(
            entry.get("natural")
            or entry.get("correction")
            or entry.get("better")
            or entry.get("idiomatic")
            or ""
        ).strip()
        explanation = str(
            entry.get("explanation_zh")
            or entry.get("explanation")
            or entry.get("reason")
            or "改写后更符合英语母语者的自然口语习惯。"
        ).strip()
        if not original or not natural:
            continue
        if original.lower() == natural.lower():
            continue
        category = normalize_category(str(entry.get("category") or entry.get("type") or "other"))
        items.append(
            ErrorItem(
                original=original,
                natural=natural,
                category=category,
                explanation_zh=explanation,
                turn_index=turn_index,
            )
        )
    return items


def deduplicate_corrections(items: list[ErrorItem]) -> list[ErrorItem]:
    """Deduplicate error items by normalized (original, natural), preserving order."""
    seen: set[tuple[str, str]] = set()
    unique: list[ErrorItem] = []
    for item in items:
        key = (
            " ".join(item.original.lower().split()),
            " ".join(item.natural.lower().split()),
        )
        if key in seen:
            continue
        seen.add(key)
        unique.append(
            ErrorItem(
                original=item.original,
                natural=item.natural,
                category=normalize_category(item.category),
                explanation_zh=item.explanation_zh,
                turn_index=item.turn_index,
            )
        )
    return unique


def categorize_errors(items: list[ErrorItem]) -> dict[str, list[ErrorItem]]:
    """Group error items by canonical category key, ordered by descending frequency."""
    grouped: dict[str, list[ErrorItem]] = defaultdict(list)
    for item in items:
        grouped[normalize_category(item.category)].append(item)
    return dict(sorted(grouped.items(), key=lambda kv: (-len(kv[1]), kv[0])))


def ensure_three_tips(
    raw_tips: list[str] | None,
    category_counts: dict[str, int],
) -> list[str]:
    """Guarantee exactly 3 actionable Chinese practice tips."""
    tips: list[str] = []
    seen: set[str] = set()
    for tip in raw_tips or []:
        cleaned = str(tip).strip().lstrip("-•*0123456789.、) ").strip()
        if cleaned and cleaned not in seen:
            tips.append(cleaned)
            seen.add(cleaned)
        if len(tips) == 3:
            return tips

    # Fill remaining slots based on top error categories from this session.
    for cat, _count in sorted(category_counts.items(), key=lambda kv: (-kv[1], kv[0])):
        candidate = _CATEGORY_PRACTICE_TIPS.get(cat)
        if candidate and candidate not in seen:
            tips.append(candidate)
            seen.add(candidate)
        if len(tips) == 3:
            return tips

    for fallback in _DEFAULT_FALLBACK_TIPS:
        if fallback not in seen:
            tips.append(fallback)
            seen.add(fallback)
        if len(tips) == 3:
            return tips
    return tips[:3]


def render_review_markdown(
    *,
    session: PracticeSession,
    created_at: datetime,
    overall_summary_zh: str,
    corrections: list[ErrorItem],
    category_counts: dict[str, int],
    next_practice_tips: list[str],
) -> str:
    """Render a complete, clean Chinese+English Markdown review report."""
    mode_label = "Coach 分段式纠错" if session.mode == "coach" else "Duplex 全双工反应训练"
    lines: list[str] = [
        f"# 英语口语练习复盘报告 ({created_at.strftime('%Y-%m-%d %H:%M:%S')})",
        "",
        "## 会话信息",
        f"- **练习模式**: {mode_label}",
        f"- **练习场景**: {session.scenario_label}",
        f"- **发言统计**: 用户共发言 {session.user_turn_count()} 轮（约 {session.user_word_count()} 词），总对话 {len(session.turns)} 轮",
    ]
    if session.gpu_summary:
        lines.append(f"- **运行硬件**: {session.gpu_summary}")
    if session.model_summary:
        lines.append(f"- **使用模型**: {session.model_summary}")

    lines.extend(
        [
            "",
            "## 总体评价",
            overall_summary_zh.strip() or "本次开口练习完成得很棒，整体沟通流畅，以下为你整理了可进一步打磨的地道表达。",
            "",
            "## 一、完整对话转写 (Full Transcript)",
        ]
    )
    if session.turns:
        for turn in session.turns:
            lines.append(f"- {turn.format_line()}")
    else:
        lines.append("_（本次会话暂无转写文本）_")

    lines.extend(["", "## 二、逐条错句与地道改写 (Corrections)"])
    if corrections:
        for idx, item in enumerate(corrections, start=1):
            lines.extend(
                [
                    f"### {idx}. [{category_label(item.category)}]",
                    f"- **原句**: {item.original}",
                    f"- **更地道说法**: {item.natural}",
                    f"- **简短中文解释**: {item.explanation_zh}",
                    "",
                ]
            )
    else:
        lines.extend(
            [
                "本次对话未发现明显语法或搭配错误，表达自然清晰！可以重点尝试下面更地道的进阶口语练习建议。",
                "",
            ]
        )

    lines.extend(["## 三、常犯错误归类 (Error Pattern Summary)"])
    if category_counts:
        grouped = categorize_errors(corrections)
        lines.extend(
            [
                "| 错误类别 | 出现次数 | 代表性改写 |",
                "| :--- | :---: | :--- |",
            ]
        )
        for cat_key, count in sorted(category_counts.items(), key=lambda kv: (-kv[1], kv[0])):
            sample = grouped.get(cat_key, [])
            example_str = (
                f"`{sample[0].original}` → `{sample[0].natural}`" if sample else "—"
            )
            lines.append(f"| {category_label(cat_key)} | {count} | {example_str} |")
        lines.append("")
    else:
        lines.extend(["本次会话无归类错误记录。", ""])

    lines.extend(["## 四、下次练习的 3 个建议 (Next Practice Plan)"])
    for idx, tip in enumerate(next_practice_tips[:3], start=1):
        lines.append(f"{idx}. {tip}")
    lines.append("")

    return "\n".join(lines)


class ReviewGenerator:
    """Generates and persists structured Markdown reviews using an injected LLM callable."""

    def __init__(self, generate_text: TextGenerator | None = None) -> None:
        self._generate_text = generate_text

    def _call_generate(self, prompt: str, *, max_tokens: int) -> str:
        """Call the injected generator, passing ``max_tokens`` when it accepts it."""
        assert self._generate_text is not None
        try:
            params = inspect.signature(self._generate_text).parameters
        except (TypeError, ValueError):
            params = {}
        accepts = "max_tokens" in params or any(
            p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()
        )
        if accepts:
            return self._generate_text(prompt, max_tokens=max_tokens)  # type: ignore[call-arg]
        return self._generate_text(prompt)

    def analyze_turn_silently(
        self,
        user_utterance: str,
        *,
        assistant_context: str = "",
        turn_index: int | None = None,
    ) -> list[ErrorItem]:
        """Run a silent single-turn check without interrupting live dialogue."""
        if not self._generate_text or not user_utterance.strip():
            return []
        prompt = build_silent_note_prompt(user_utterance, assistant_context=assistant_context)
        try:
            raw = self._generate_text(prompt)
        except Exception:
            return []
        return parse_silent_notes(raw, turn_index=turn_index)

    def generate(
        self,
        session: PracticeSession,
        *,
        paths: StoragePaths | None = None,
        created_at: datetime | None = None,
        save: bool = True,
    ) -> ReviewReport:
        """Generate a full ReviewReport from the session transcript and silent notes."""
        now = created_at or datetime.now()
        user_turns = [t for t in session.turns if t.role == "user" and t.text.strip()]

        overall_summary_zh = ""
        llm_corrections: list[ErrorItem] = []
        raw_tips: list[str] = []

        if user_turns and self._generate_text is not None:
            transcript_text = session.format_plain_transcript()
            notes_payload = json.dumps(
                [
                    {
                        "original": n.original,
                        "natural": n.natural,
                        "category": normalize_category(n.category),
                        "explanation_zh": n.explanation_zh,
                    }
                    for n in session.silent_notes
                ],
                ensure_ascii=False,
            )
            prompt = build_review_prompt(transcript_text, silent_notes_json=notes_payload)
            budget = estimate_review_max_tokens(len(user_turns), len(session.silent_notes))
            raw_output = self._call_generate(prompt, max_tokens=budget)
            parsed = extract_json_object(raw_output)
            if parsed is not None:
                overall_summary_zh = str(
                    parsed.get("overall_summary_zh") or parsed.get("summary") or ""
                ).strip()
                raw_corrs = parsed.get("corrections") or parsed.get("errors") or []
                if isinstance(raw_corrs, list):
                    llm_corrections = _coerce_error_items(raw_corrs)
                parsed_tips = parsed.get("next_practice_tips") or parsed.get("tips") or []
                if isinstance(parsed_tips, list):
                    raw_tips = [str(t) for t in parsed_tips]
            else:
                # Graceful fallback if LLM returned plain prose instead of JSON. Never paste
                # raw/broken JSON into the report: salvage the summary string or use the
                # standard fallback text below.
                cleaned_prose = strip_think_blocks(raw_output)
                if looks_like_json_fragment(cleaned_prose):
                    match = _JSON_SUMMARY_RE.search(cleaned_prose)
                    overall_summary_zh = ""
                    if match:
                        try:
                            overall_summary_zh = json.loads(f'"{match.group(1)}"')
                        except json.JSONDecodeError:
                            overall_summary_zh = ""
                else:
                    overall_summary_zh = cleaned_prose[:400] if cleaned_prose else ""
            if looks_like_json_fragment(overall_summary_zh):
                overall_summary_zh = ""

        merged_corrections = deduplicate_corrections(llm_corrections + list(session.silent_notes))
        counts = dict(Counter(normalize_category(c.category) for c in merged_corrections))
        tips = ensure_three_tips(raw_tips, counts)

        if not overall_summary_zh:
            if not user_turns:
                overall_summary_zh = "本次会话尚未录到有效英文发言，建议点击麦克风完成至少 2–3 轮对话后再生成复盘。"
            elif merged_corrections:
                top_cat = max(counts.items(), key=lambda kv: kv[1])[0]
                overall_summary_zh = (
                    f"本次你共开口表达了 {len(user_turns)} 轮，沟通意愿很棒！"
                    f"后台共整理出 {len(merged_corrections)} 处可优化表达，重点集中在「{category_label(top_cat)}」。"
                )
            else:
                overall_summary_zh = (
                    f"本次共完成 {len(user_turns)} 轮英语对话，表达清晰自然，未发现明显语法错误，继续保持！"
                )

        markdown = render_review_markdown(
            session=session,
            created_at=now,
            overall_summary_zh=overall_summary_zh,
            corrections=merged_corrections,
            category_counts=counts,
            next_practice_tips=tips,
        )

        report = ReviewReport(
            session_id=session.session_id,
            mode=session.mode,
            scenario_label=session.scenario_label,
            created_at=now,
            gpu_summary=session.gpu_summary,
            model_summary=session.model_summary,
            turns=list(session.turns),
            overall_summary_zh=overall_summary_zh,
            corrections=merged_corrections,
            category_counts=counts,
            next_practice_tips=tips,
            markdown=markdown,
        )

        if save and paths is not None:
            save_review_markdown(report, paths, timestamp=now)
        return report
