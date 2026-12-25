#!/usr/bin/env python3
"""
Regression tests for Room 3 offline scripting polish:
1. mode='solo' is honored directly (no fallthrough into dialogue splitting).
2. English dialogue mode infers speakers from speech tags & action beats without a roster.
3. Short narration/action beats around quotes are NEVER silently dropped.
4. English emotion cues (whispering, urgent, happy, sad, tense) are detected.
5. Stale 'cinematic' style descriptor is purged from solo narrator superchunks.
"""

from __future__ import annotations

from pathlib import Path

from audiobook_factory.offline_parser import parse_literature_offline


def test_solo_mode_never_splits_quotes_into_dialogue():
    text = '# Chapter 1\n\nJulian stopped. "Did you hear that?" Elena whispered.'
    segs = parse_literature_offline(text, is_hindi=False, mode="solo", max_chunk_words=90)
    assert all(s["speaker"] == "Narrator" for s in segs)
    assert all(s["type"] in ("narration", "chapter_header") for s in segs)
    assert "cinematic" not in segs[0]["style"].lower()


def test_english_dialogue_infers_speakers_without_roster():
    text = (
        "# Chapter 2\n\n"
        '"Wait here," Elena whispered.\n\n'
        'Marcus stepped forward. "Why?" he asked.\n\n'
        'Elena frowned. "Because it is not safe."\n\n'
        '"Fine," said Marcus.'
    )
    segs = parse_literature_offline(text, is_hindi=False, mode="dialogue")
    dia = [(s["speaker"], s["text"], s["emotion"]) for s in segs if s["type"] == "dialogue"]
    assert dia[0][0] == "Elena"
    assert dia[0][2] == "whispering"
    assert dia[1][0] == "Marcus"
    assert dia[1][2] == "curious"
    assert dia[2][0] == "Elena"
    assert dia[3][0] == "Marcus"


def test_english_dialogue_preserves_short_action_beats():
    text = 'Marcus stepped forward. "Wait," Elena whispered. "Fine," said Marcus.'
    segs = parse_literature_offline(text, is_hindi=False, mode="dialogue")
    joined = " ".join(s["text"] for s in segs)
    assert "Marcus stepped forward." in joined
    # Audible Flow cleaner moves trailing speech tag into an em-dash lead-in.
    assert "Elena whispered" in joined
    assert "said Marcus" in joined


def test_english_dialogue_on_the_glass_lantern_if_present():
    sample = Path("audiobooks/projects/the_glass_lantern/extracted/chapter_001.md")
    if not sample.exists():
        return
    segs = parse_literature_offline(sample.read_text(encoding="utf-8"), is_hindi=False, mode="dialogue")
    dia_speakers = [s["speaker"] for s in segs if s["type"] == "dialogue"]
    # Exact speaker sequence in The Glass Lantern: Elena -> Julian -> Elena
    assert dia_speakers == ["Elena", "Julian", "Elena"]


def test_normalizer_currency_and_markdown_emphasis():
    from audiobook_factory.script.normalizer import normalize_speech_text

    assert normalize_speech_text("He paid $50 and ₹500.") == "He paid 50 dollars and 500 rupees."
    assert normalize_speech_text("Price: $10.50 & €20.") == "Price: 10 dollars and 50 cents and 20 euros."
    assert normalize_speech_text("He felt *completely* alone in the **dark** tower.") == (
        "He felt completely alone in the dark tower."
    )
    assert normalize_speech_text("Run `status` now.") == "Run status now."


def test_split_quote_keeps_lowercase_comma_continuity():
    segs = parse_literature_offline(
        '"I cannot stay," Elena said, "the tide is already rising."',
        is_hindi=False,
        mode="dialogue",
    )
    dia = [s for s in segs if s["type"] == "dialogue"]
    assert len(dia) == 1
    assert dia[0]["speaker"] == "Elena"
    assert "I cannot stay, the tide is already rising." == dia[0]["text"]
    assert all("_para_idx" not in s for s in segs)


def test_untagged_alternation_and_no_cross_para_stitch():
    text = (
        '"Are you ready?" Alice asked.\n\n'
        '"No," Bob replied.\n\n'
        '"Too late."\n\n'
        '"Fine, let us go."'
    )
    segs = parse_literature_offline(text, is_hindi=False, mode="dialogue")
    dia = [(s["speaker"], s["text"]) for s in segs if s["type"] == "dialogue"]
    assert dia == [
        ("Alice", "Are you ready?"),
        ("Bob", "No."),
        ("Alice", "Too late."),
        ("Bob", "Fine, let us go."),
    ]


def test_multi_paragraph_quote_merged_cleanly():
    text = '"First paragraph of a long speech.\n\nSecond paragraph of the same speech," Elena explained.'
    segs = parse_literature_offline(text, is_hindi=False, mode="dialogue")
    dia = [s for s in segs if s["type"] == "dialogue"]
    assert len(dia) == 1
    assert dia[0]["speaker"] == "Elena"
    assert "First paragraph" in dia[0]["text"] and "Second paragraph" in dia[0]["text"]


def test_screenplay_mode_handles_titles_hyphens_and_urls():
    text = (
        "NARRATOR: The clock struck twelve.\n"
        "Dr. Vance: Check the pressure—now!\n"
        "Elena-Marie: Wait: look at the gauge.\n"
        "http://example.com is not a speaker."
    )
    segs = parse_literature_offline(text, is_hindi=False, mode="screenplay")
    assert (segs[0]["type"], segs[0]["speaker"]) == ("narration", "Narrator")
    assert (segs[1]["type"], segs[1]["speaker"]) == ("dialogue", "Dr. Vance")
    assert (segs[2]["type"], segs[2]["speaker"]) == ("dialogue", "Elena-Marie")
    assert (segs[3]["type"], segs[3]["speaker"]) == ("narration", "Narrator")
    assert "http://example.com" in segs[3]["text"]


def test_solo_mode_marks_chapter_header_type():
    segs = parse_literature_offline("# Chapter 1\n\nRain fell outside.", is_hindi=False, mode="solo", max_chunk_words=40)
    assert segs[0]["type"] == "chapter_header"
    assert segs[1]["type"] == "narration"


def test_british_single_quotes_and_nested_double_quotes():
    text = (
        "'He won't get out, I'm telling you,' the guard said. 'That's the end of 'im.'\n\n"
        "'Three Jackdaws. And you can drop the \"sir\". Does anything keep you here?'"
    )
    segs = parse_literature_offline(text, is_hindi=False, mode="dialogue")
    dia = [s["text"] for s in segs if s["type"] == "dialogue"]
    assert any("won't" in d and "I'm" in d for d in dia)
    assert any("'im" in d for d in dia)
    assert any('drop the "sir"' in d for d in dia)
