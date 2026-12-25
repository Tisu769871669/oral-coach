"""Unit tests for review generation (with fake LLM output), JSON parsing, and error categorization."""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

from oral_coach.paths import resolve_storage_paths
from oral_coach.review import (
    ReviewGenerator,
    categorize_errors,
    category_label,
    extract_json_object,
    normalize_category,
    parse_silent_notes,
)
from oral_coach.session import ErrorItem, PracticeSession


def _sample_session() -> PracticeSession:
    session = PracticeSession(
        mode="coach",
        scenario_key="free_talk",
        scenario_label="日常自由闲聊 (Free Talk)",
        started_at=datetime(2026, 12, 10, 14, 0, 0),
        gpu_summary="NVIDIA L4 (24.0 GB, L4)",
        model_summary="LLM=Qwen/Qwen3-14B-GGUF/Qwen3-14B-Q4_K_M.gguf",
    )
    session.add_turn("assistant", "Hey! How has your day been going so far?", timestamp=datetime(2026, 12, 10, 14, 0, 5))
    session.add_turn("user", "Yesterday I go to a coffee shop and drink very delicious coffee.", timestamp=datetime(2026, 12, 10, 14, 0, 20))
    session.add_turn("assistant", "Sounds lovely! What kind of coffee did you get?", timestamp=datetime(2026, 12, 10, 14, 0, 25))
    session.add_turn("user", "I ordered latte and I very like it.", timestamp=datetime(2026, 12, 10, 14, 0, 40))
    return session


def test_normalize_category_handles_chinese_english_and_mixed() -> None:
    assert normalize_category("tense") == "tense"
    assert normalize_category("Past Tense") == "tense"
    assert normalize_category("时态 (Tense)") == "tense"
    assert normalize_category("articles") == "article"
    assert normalize_category("冠词") == "article"
    assert normalize_category("搭配") == "collocation"
    assert normalize_category("word choice") == "collocation"
    assert normalize_category("中式表达") == "chinglish"
    assert normalize_category("Chinese expression") == "chinglish"
    assert normalize_category("介词") == "preposition"
    assert normalize_category("plural") == "agreement"
    assert normalize_category("语序") == "word_order"
    assert normalize_category("something_unrecognized") == "other"
    assert "时态" in category_label("tense")


def test_extract_json_handles_think_tags_markdown_fences_and_trailing_commas() -> None:
    messy = (
        "<think>Let me carefully analyze the user's mistakes...</think>\n"
        "Here is your JSON:\n"
        "```json\n"
        '{"overall_summary_zh": "表现不错！", "corrections": [{"original": "I very like it", "natural": "I really like it", "category": "chinglish", "explanation_zh": "英语不说 very like",},],}\n'
        "```\n"
        "Hope that helps!"
    )
    parsed = extract_json_object(messy)
    assert parsed is not None
    assert parsed["overall_summary_zh"] == "表现不错！"
    assert len(parsed["corrections"]) == 1
    assert parsed["corrections"][0]["category"] == "chinglish"


def test_review_generator_full_markdown_with_fake_llm_and_dedup(tmp_path: Path) -> None:
    session = _sample_session()
    # Add a background silent note (one overlaps LLM output, one is unique).
    session.add_silent_note(
        ErrorItem(
            original="I ordered latte and I very like it.",
            natural="I ordered a latte, and I really liked it.",
            category="中式表达",
            explanation_zh="不要直译「很喜欢」为 very like，且 latte 是可数名词需加冠词 a。",
        )
    )
    session.add_silent_note(
        ErrorItem(
            original="drink very delicious coffee",
            natural="had some really good coffee",
            category="搭配",
            explanation_zh="口语中喝咖啡更常用 have coffee 而不是 drink coffee。",
        )
    )

    fake_payload = {
        "overall_summary_zh": "你能自然接住话题并补充细节，主要注意过去时态、冠词以及避免直译 very like。",
        "corrections": [
            {
                "original": "Yesterday I go to a coffee shop and drink very delicious coffee.",
                "natural": "Yesterday I went to a coffee shop and had some really good coffee.",
                "category": "tense",
                "explanation_zh": "出现 Yesterday 需用一般过去时 went 和 had。",
            },
            {
                "original": "I ordered latte and I very like it.",
                "natural": "I ordered a latte, and I really liked it.",
                "category": "chinglish",
                "explanation_zh": "英文不用 very like，改用 really like/liked，并在 latte 前补冠词 a。",
            },
            {
                "original": "I ordered latte",
                "natural": "I ordered a latte",
                "category": "article",
                "explanation_zh": "点一杯拿铁时单数可数名词前需加不定冠词 a。",
            },
        ],
        "next_practice_tips": [
            "讲昨天的事情时，刻意把 go/have/get 的过去式 went/had/got 说清楚。",
            "表达「非常喜欢」统一用 really like / love，彻底戒掉 very like。",
            "点餐或提到单数物品时，把 a/an 和名词连成一整块说出（a latte, a coffee shop）。",
        ],
    }

    gen = ReviewGenerator(lambda _prompt: json.dumps(fake_payload, ensure_ascii=False))
    paths = resolve_storage_paths(root_override=tmp_path / "oral-coach", create=True)
    report = gen.generate(
        session,
        paths=paths,
        created_at=datetime(2026, 12, 10, 14, 15, 0),
        save=True,
    )

    # Deduplicated: 3 from LLM + 1 unique from silent notes = 4 total
    assert len(report.corrections) == 4
    assert report.category_counts == {"tense": 1, "chinglish": 1, "article": 1, "collocation": 1}
    assert len(report.next_practice_tips) == 3

    # Verify Markdown contains every required section and content
    md = report.markdown
    assert "## 一、完整对话转写" in md
    assert "Yesterday I go to a coffee shop" in md
    assert "## 二、逐条错句与地道改写" in md
    assert "Yesterday I went to a coffee shop" in md
    assert "## 三、常犯错误归类" in md
    assert "时态 (Tense)" in md
    assert "冠词 (Article)" in md
    assert "中式表达 (Chinglish)" in md
    assert "搭配与用词 (Collocation)" in md
    assert "## 四、下次练习的 3 个建议" in md

    # Saved cleanly to disk
    assert report.saved_path is not None
    assert report.saved_path.exists()
    assert report.saved_path.name == "2026-12-10_14-15-00_coach.md"
    assert report.saved_path.read_text(encoding="utf-8") == md


def test_review_generator_graceful_fallback_on_non_json_llm_output() -> None:
    session = _sample_session()
    session.add_silent_note(
        ErrorItem(
            original="Yesterday I go to a coffee shop",
            natural="Yesterday I went to a coffee shop",
            category="tense",
            explanation_zh="过去时间用过去式 went。",
        )
    )
    gen = ReviewGenerator(lambda _prompt: "Overall you did great, just watch past tense!")
    report = gen.generate(session, save=False)

    assert len(report.corrections) == 1
    assert report.category_counts == {"tense": 1}
    assert len(report.next_practice_tips) == 3
    assert "时态" in report.next_practice_tips[0]


def test_categorize_errors_orders_by_descending_frequency() -> None:
    items = [
        ErrorItem("a", "b", "article", "e1"),
        ErrorItem("c", "d", "tense", "e2"),
        ErrorItem("e", "f", "时态", "e3"),
        ErrorItem("g", "h", "tense", "e4"),
        ErrorItem("i", "j", "中式表达", "e5"),
        ErrorItem("k", "l", "chinglish", "e6"),
    ]
    grouped = categorize_errors(items)
    keys = list(grouped.keys())
    assert keys[0] == "tense"
    assert len(grouped["tense"]) == 3
    assert keys[1] == "chinglish"
    assert len(grouped["chinglish"]) == 2
    assert keys[2] == "article"
    assert len(grouped["article"]) == 1


def test_parse_silent_notes_ignores_identical_or_empty_items() -> None:
    raw = json.dumps(
        {
            "has_error": True,
            "items": [
                {"original": "Same sentence", "natural": "same sentence", "category": "tense", "explanation_zh": "无变化"},
                {"original": "I am agree", "natural": "I agree", "category": "中式英语", "explanation_zh": "agree 是动词，不加 am"},
            ],
        }
    )
    notes = parse_silent_notes(raw, turn_index=3)
    assert len(notes) == 1
    assert notes[0].category == "chinglish"
    assert notes[0].turn_index == 3
