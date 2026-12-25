"""Persona system prompts, practice scenarios, and post-session review prompts."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class PracticeScenario:
    """Predefined oral English practice scenario."""

    key: str
    label_zh: str
    opener_en: str
    guidance_en: str


SCENARIOS: dict[str, PracticeScenario] = {
    "free_talk": PracticeScenario(
        key="free_talk",
        label_zh="日常自由闲聊 (Free Talk)",
        opener_en="Hey! Good to hear your voice. How has your day been going so far?",
        guidance_en=(
            "Have a relaxed, friendly everyday conversation about hobbies, daily routines, "
            "news, weekend plans, or whatever the user brings up."
        ),
    ),
    "tech_interview": PracticeScenario(
        key="tech_interview",
        label_zh="英文技术/求职面试 (Job Interview)",
        opener_en=(
            "Thanks for joining me today! To kick things off, could you briefly walk me "
            "through a recent project you're proud of?"
        ),
        guidance_en=(
            "Act as a warm, realistic hiring manager or senior engineer conducting a conversational "
            "behavioral and technical interview. Ask concise follow-ups on trade-offs, impact, and teamwork."
        ),
    ),
    "work_standup": PracticeScenario(
        key="work_standup",
        label_zh="职场站会/项目汇报 (Work Standup)",
        opener_en=(
            "Morning! Ready for a quick sync? What's on your plate today and is anything blocking you?"
        ),
        guidance_en=(
            "Act as a supportive engineering teammate in a daily standup or project sync. "
            "React naturally to status updates and ask brief clarifying questions about priorities or blockers."
        ),
    ),
    "travel_daily": PracticeScenario(
        key="travel_daily",
        label_zh="出国旅行/点餐/生活场景 (Travel & Daily Life)",
        opener_en=(
            "Hi there, welcome in! Are you grabbing coffee to go today, or sitting down for a bit?"
        ),
        guidance_en=(
            "Role-play natural everyday travel interactions (cafe, hotel check-in, restaurant, airport, "
            "asking for directions) and smoothly keep the interaction moving."
        ),
    ),
    "small_talk": PracticeScenario(
        key="small_talk",
        label_zh="社交破冰/咖啡闲聊 (Small Talk & Networking)",
        opener_en=(
            "Hey, mind if I join you? This event has been pretty lively so far—what brought you here today?"
        ),
        guidance_en=(
            "Role-play friendly conference or coffee-shop small talk. Keep the energy light, curious, "
            "and conversational with easy open-ended follow-ups."
        ),
    ),
}

DEFAULT_SCENARIO_KEY = "free_talk"


EMOTION_TAG_INSTRUCTION = (
    "6. Begin each reply (and optionally a later sentence whose mood changes) with exactly ONE "
    "emotion tag chosen from: [happy] [relaxed] [thinking] [surprised] [sad] [embarrassed] "
    "[speechless] [neutral]. "
    "Example: \"[happy] Oh, that sounds fun! [thinking] Hmm, what made you pick it?\" "
    "Tags are silent cues for your animated avatar: they are never read aloud, so do not "
    "use any other brackets."
)


def build_coach_system_prompt(
    scenario_key: str = DEFAULT_SCENARIO_KEY,
    *,
    persona: str | None = None,
    emotion_tags: bool = False,
) -> str:
    """Build the spoken Coach persona prompt.

    ``persona`` replaces the default Emma identity line (used by the avatar characters in
    ``oral_coach/characters``); ``emotion_tags`` adds the ``[happy]``-style cue rule that
    the avatar frontend turns into VRM facial expressions.
    """
    scenario = SCENARIOS.get(scenario_key, SCENARIOS[DEFAULT_SCENARIO_KEY])
    identity = (persona or "").strip() or (
        "You are Emma, a warm, encouraging native American English speaking partner."
    )
    no_extras = (
        "5. Output plain speakable English text ONLY. No markdown, no bullet points, no emojis, "
        "no stage directions, and no <think> tags."
    )
    if emotion_tags:
        no_extras = (
            "5. Output plain speakable English text ONLY (plus the emotion tags in rule 6). "
            "No markdown, no bullet points, no emojis, no stage directions, and no <think> tags."
        )
    lines = [
        identity,
        f"Scenario: {scenario.guidance_en}",
        "Strict speaking rules:",
        "1. Keep EVERY reply short and spoken: 1 to 3 natural sentences max.",
        "2. Use natural spoken contractions (I'm, you're, that's, didn't) and friendly tone.",
        "3. End most turns with one light, genuine follow-up question so the user keeps speaking.",
        "4. NEVER interrupt the conversation to correct grammar, pronunciation, or phrasing "
        "(errors are logged silently in the background for the post-session review). Only explain a phrase "
        "if the user explicitly asks how to say something.",
        no_extras,
    ]
    if emotion_tags:
        lines.append(EMOTION_TAG_INSTRUCTION)
    return "\n".join(lines)


def build_silent_note_prompt(user_utterance: str, assistant_context: str = "") -> str:
    """Build a compact prompt to silently capture notable errors from a single user turn."""
    context_line = f'Previous coach line: "{assistant_context}"\n' if assistant_context else ""
    return (
        "You are a silent English speaking evaluator. Analyze ONLY the user's spoken sentence below "
        "for clear grammar, tense, article, collocation, preposition, or Chinglish issues.\n"
        "Ignore minor natural spoken fillers unless they break meaning.\n"
        f"{context_line}"
        f'User said: "{user_utterance}"\n'
        "Return STRICT JSON only (no markdown fences, no extra text):\n"
        '{"has_error": true/false, "items": [{"original": "...", "natural": "...", '
        '"category": "tense|article|collocation|chinglish|preposition|agreement|word_order|fluency|other", '
        '"explanation_zh": "简短中文解释（不超过35字）"}]}\n'
        'If the sentence is already natural spoken English, return {"has_error": false, "items": []}.'
    )


def build_review_prompt(transcript_text: str, silent_notes_json: str = "") -> str:
    """Build the end-of-session review generation prompt returning structured JSON."""
    notes_hint = ""
    if silent_notes_json and silent_notes_json != "[]":
        notes_hint = (
            "\nBackground notes collected silently during the session (merge, deduplicate, "
            "and refine against the full transcript):\n"
            f"{silent_notes_json}\n"
        )

    return (
        "You are an expert English speaking coach writing a clear, encouraging post-session review "
        "for a Chinese learner practicing spoken English.\n"
        "Review ONLY the USER's spoken lines from the transcript below.\n"
        "Transcript:\n"
        f"{transcript_text}\n"
        f"{notes_hint}\n"
        "Return STRICT JSON ONLY with this exact schema (no markdown code block, no commentary outside JSON):\n"
        "{\n"
        '  "overall_summary_zh": "2-3句中文总评：先肯定亮点，再指出最值得提升的1-2个方向",\n'
        '  "corrections": [\n'
        "    {\n"
        '      "original": "用户原句",\n'
        '      "natural": "更地道的英语口语表达",\n'
        '      "category": "tense | article | collocation | chinglish | preposition | agreement | word_order | fluency | other",\n'
        '      "explanation_zh": "简短精准的中文解释（说明为什么这样改更自然）"\n'
        "    }\n"
        "  ],\n"
        '  "next_practice_tips": [\n'
        '    "建议1（结合本次具体错因给出可执行的下次练习方法，中文，可附简短英文例句）",\n'
        '    "建议2",\n'
        '    "建议3"\n'
        "  ]\n"
        "}\n"
        "Requirements:\n"
        "- Focus on real spoken English mistakes (tense, articles, collocations, Chinglish, prepositions, agreement, word order).\n"
        "- Provide exactly 3 concrete, actionable next_practice_tips.\n"
        "- If the user made no clear errors, return an empty corrections list and praise them while giving 3 tips to sound even more idiomatic."
    )


def build_personaplex_text_prompt(scenario_key: str = DEFAULT_SCENARIO_KEY) -> str:
    """Build a concise persona text prompt for NVIDIA PersonaPlex-7B."""
    scenario = SCENARIOS.get(scenario_key, SCENARIOS[DEFAULT_SCENARIO_KEY])
    return (
        "You are Emma, a warm and natural American English speaking partner. "
        f"{scenario.guidance_en} "
        "Keep responses brief, conversational, and encouraging, and ask natural follow-up questions."
    )
