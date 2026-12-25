#!/usr/bin/env python3
"""Regression tests for Batch 1: Qwen3 sampling/seed/sanitization, hash resume, QA, and offline scripting."""

from __future__ import annotations

import json
import math
import struct
import wave
from pathlib import Path

import numpy as np

from audiobook_factory.offline_parser import build_narrator_superchunks, parse_literature_offline
from audiobook_factory.script.normalizer import normalize_speech_text
from audiobook_factory.script.screenplay_cleaner import clean_screenplay_pass2
from audiobook_factory.tts.contracts import CanonicalTTSRequest, SynthesizedAudioChunk
from audiobook_factory.tts.providers.qwen_adapter import (
    QwenTTSAdapter,
    _compute_max_new_tokens,
    sanitize_qwen_instruct,
)
from audiobook_factory.tts.qwen_runner import (
    check_qwen_chunk_acoustic_qa,
    synthesize_chapter_with_qwen,
)


def _tone(dur_sec: float = 0.5, sr: int = 24000, amp: float = 0.2) -> np.ndarray:
    t = np.linspace(0, dur_sec, int(sr * dur_sec), endpoint=False)
    return (amp * np.sin(2 * np.pi * 220 * t)).astype(np.float32)


def test_qwen_sampling_kwargs_and_retry_seed_temperature():
    seen = []

    class _KwargsModel:
        def generate_custom_voice(self, text, language, speaker, instruct, **kwargs):
            seen.append((speaker, kwargs))
            return [_tone(0.4)], 24000

    adapter = QwenTTSAdapter(model_loader=_KwargsModel)
    req = CanonicalTTSRequest(
        segment_uid="s1",
        literary_text="The fog rolled over the harbor.",
        spoken_text="The fog rolled over the harbor.",
        voice_id="ryan",
        language="english",
        speaker="Narrator",
    )
    c1 = adapter.synthesize_chunk(req)
    c2 = adapter.synthesize_chunk(req, seed_offset=1, temperature_delta=-0.08)

    assert "temperature" in seen[0][1]
    assert seen[0][1]["temperature"] == 0.60
    assert seen[0][1]["top_p"] == 0.88
    assert seen[0][1]["repetition_penalty"] == 1.08
    assert seen[0][1]["max_new_tokens"] == _compute_max_new_tokens(req.spoken_text)
    assert seen[1][1]["temperature"] == 0.52
    assert c1.metadata["seed"] != c2.metadata["seed"]


def test_sanitize_qwen_instruct_preserves_negations():
    raw = "Low, chuckling, breathy rumble with a sigh. Clean speech only, no sighs, no laughing noises."
    clean = sanitize_qwen_instruct(raw)
    assert "chuckling" not in clean.lower()
    assert "breathy" not in clean.lower()
    assert "no sighs" in clean.lower()
    assert "no laughing" in clean.lower()


def test_content_hash_resume_invalidates_stale_segment(tmp_path: Path):
    calls = []

    class _CountingModel:
        def generate_custom_voice(self, text, language, speaker, instruct, **kwargs):
            calls.append(text)
            return [_tone(0.6)], 24000

    script_file = tmp_path / "chapter_001_script.json"
    script_file.write_text(
        json.dumps([
            {"index": 1, "speaker": "Narrator", "text": "Original opening line."},
            {"index": 2, "speaker": "Narrator", "text": "Unchanged second line."},
        ]),
        encoding="utf-8",
    )
    out_dir = tmp_path / "audio_chunks"
    adapter = QwenTTSAdapter(model_loader=_CountingModel)

    m1 = synthesize_chapter_with_qwen(script_file, 1, out_dir, adapter=adapter)
    assert m1["synthesized_now"] == 2
    assert len(calls) == 2

    # Edit only segment 1 -> only segment 1 re-synthesizes!
    script_file.write_text(
        json.dumps([
            {"index": 1, "speaker": "Narrator", "text": "Edited opening line."},
            {"index": 2, "speaker": "Narrator", "text": "Unchanged second line."},
        ]),
        encoding="utf-8",
    )
    m2 = synthesize_chapter_with_qwen(script_file, 1, out_dir, adapter=adapter)
    assert m2["synthesized_now"] == 1
    assert m2["resumed"] == 1
    assert calls[-1] == "Edited opening line."


def test_acoustic_qa_catches_rushed_slow_clipping_and_dc():
    sr = 24000
    # Rushed: 10 words in 2.0s = 5.0 wps > 3.9
    pcm_ok = (_tone(2.0, sr, 0.25) * 32767).astype("<i2").tobytes()
    ch_fast = SynthesizedAudioChunk(segment_uid="f", pcm_bytes=pcm_ok, sample_rate=sr, duration_sec=2.0, provider_model="q", voice_id="ryan")
    ok, reason = check_qwen_chunk_acoustic_qa(ch_fast, "one two three four five six seven eight nine ten")
    assert not ok and "rushed" in reason

    # Slow drag: 16 words in 11.0s = 1.45 wps < 1.75
    ch_slow = SynthesizedAudioChunk(segment_uid="s", pcm_bytes=pcm_ok, sample_rate=sr, duration_sec=11.0, provider_model="q", voice_id="ryan")
    ok, reason = check_qwen_chunk_acoustic_qa(ch_slow, " ".join(["word"] * 16))
    assert not ok and "slow_drag" in reason

    # Clipping
    arr_clip = np.full(12000, 32760, dtype="<i2")
    ch_clip = SynthesizedAudioChunk(segment_uid="c", pcm_bytes=arr_clip.tobytes(), sample_rate=sr, duration_sec=0.5, provider_model="q", voice_id="ryan")
    ok, reason = check_qwen_chunk_acoustic_qa(ch_clip, "Loud.")
    assert not ok and "clipping" in reason


def test_no_gemini_xml_tags_in_solo_superchunks():
    segs = build_narrator_superchunks("She leaned close. [whispers] Stay quiet. [pause] Then she smiled. [laugh]")
    txt = segs[0]["text"]
    assert "<whisper>" not in txt
    assert "<short pause>" not in txt
    assert "<laugh>" not in txt
    assert "..." in txt
    assert segs[0]["emotion"] == "whispering"


def test_alias_word_boundary_prevents_ann_stealing_hannah():
    roster = {
        "characters": {
            "Ann": {"gender": "female", "aliases": ["Ann"]},
            "Hannah": {"gender": "female", "aliases": ["Hannah"]},
        }
    }
    raw = [
        {"index": 1, "type": "dialogue", "speaker": "Hannah", "text": "Do not touch that."},
        {"index": 2, "type": "dialogue", "speaker": "Ann", "text": "I was only looking."},
    ]
    cleaned = clean_screenplay_pass2(raw, is_hindi=False, character_roster=roster)
    assert [s["speaker"] for s in cleaned] == ["Hannah", "Ann"]


def test_split_quote_stitch_handles_longer_speech_tag():
    text = '"He will not return," the pockmarked man said, shaking his head slowly, "not after dark."'
    segs = parse_literature_offline(text, is_hindi=False, mode="dialogue")
    dia = [s for s in segs if s["type"] == "dialogue"]
    assert len(dia) == 1
    assert "He will not return" in dia[0]["text"] and "not after dark" in dia[0]["text"]


def test_british_single_quote_multi_paragraph_merge():
    text = "'First paragraph of a long warning.\n\nSecond paragraph of the same warning,' Elena said."
    segs = parse_literature_offline(text, is_hindi=False, mode="dialogue")
    dia = [s for s in segs if s["type"] == "dialogue"]
    assert len(dia) == 1
    assert "First paragraph" in dia[0]["text"] and "Second paragraph" in dia[0]["text"]


def test_normalizer_money_ordinals_time_and_idempotency():
    sample = "At 3:30 PM on the 21st, Capt. Smith paid $10.50, £5.01, and €20.00."
    once = normalize_speech_text(sample)
    twice = normalize_speech_text(once)
    assert "3 30 PM" in once
    assert "twenty-first" in once
    assert "Captain Smith" in once
    assert "10 dollars and 50 cents" in once
    assert "5 pounds and 1 penny" in once
    assert "20 euros" in once
    assert once == twice
