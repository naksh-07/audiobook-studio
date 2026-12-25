#!/usr/bin/env python3
"""
Unit tests for the Qwen3-TTS first modular audiobook pipeline.
Runs fast on CPU with zero GPU / model downloads.
"""

from __future__ import annotations

import argparse
import json
import math
import struct
import wave
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pytest

from audiobook_factory.audio.presets import (
    MASTERING_PRESETS,
    get_mastering_preset,
    stitch_chapter_premaster,
)
from audiobook_factory.cli.commands.pipeline import cmd_script, cmd_translate
from audiobook_factory.tts.contracts import CanonicalTTSRequest, DeliveryIntent
from audiobook_factory.tts.providers.qwen_adapter import (
    QWEN3_SUPPORTED_LANGUAGES,
    QWEN3_SUPPORTED_SPEAKERS,
    QwenTTSAdapter,
    build_qwen_instruct,
    resolve_qwen_language,
    resolve_qwen_speaker,
)
from audiobook_factory.tts.qwen_runner import (
    build_voice_map,
    synthesize_chapter_with_qwen,
)


class _FakeQwenModel:
    """Minimal in-memory stand-in verifying single-load, sub-batching, and instruct propagation."""

    def __init__(self):
        self.calls = []

    def generate_custom_voice(self, text, language, speaker, instruct):
        self.calls.append((text, language, speaker, instruct))
        if isinstance(text, list):
            wavs = []
            for idx, item in enumerate(text):
                sr = 24000
                t = np.linspace(0, 0.25 + 0.05 * idx, int(sr * (0.25 + 0.05 * idx)), endpoint=False)
                wavs.append((0.2 * np.sin(2 * np.pi * (220 + 40 * idx) * t)).astype(np.float32))
            return wavs, 24000
        sr = 24000
        t = np.linspace(0, 0.3, int(sr * 0.3), endpoint=False)
        return [(0.2 * np.sin(2 * np.pi * 240 * t)).astype(np.float32)], 24000


def _write_test_wav(path: Path, dur_sec: float = 0.4, sr: int = 24000) -> Path:
    n = int(sr * dur_sec)
    samples = [int(6000 * math.sin(2 * math.pi * 220 * i / sr)) for i in range(n)]
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(struct.pack(f"<{n}h", *samples))
    return path


def test_qwen_capabilities_match_verified_customvoice():
    assert len(QWEN3_SUPPORTED_SPEAKERS) == 9
    assert "ryan" in QWEN3_SUPPORTED_SPEAKERS
    assert "serena" in QWEN3_SUPPORTED_SPEAKERS
    assert "english" in QWEN3_SUPPORTED_LANGUAGES
    assert "hindi" not in QWEN3_SUPPORTED_LANGUAGES

    adapter = QwenTTSAdapter(model_loader=_FakeQwenModel)
    meta = adapter.get_model_metadata()
    assert meta["supports_reference_audio"] is False
    assert meta["supports_speech_metadata"] is True
    assert meta["mode"] == "local"


def test_qwen_rejects_invalid_speaker_and_hindi():
    assert resolve_qwen_speaker("Ryan") == "ryan"
    with pytest.raises(ValueError, match="Unsupported Qwen3-TTS CustomVoice speaker"):
        resolve_qwen_speaker("aoede")

    assert resolve_qwen_language("en-US") == "English"
    with pytest.raises(ValueError, match="Hindi is not supported"):
        resolve_qwen_language("hi-IN")


def test_qwen_http_failure_raises_instead_of_fake_beep():
    adapter = QwenTTSAdapter(config={"mode": "http", "endpoint_url": "http://127.0.0.1:1/unreachable"})
    req = CanonicalTTSRequest(
        segment_uid="c001_s0001",
        literary_text="Hello world.",
        spoken_text="Hello world.",
        voice_id="ryan",
        language="english",
    )
    with pytest.raises(RuntimeError, match="unreachable"):
        adapter.synthesize_chunk(req)


def test_qwen_single_load_and_length_grouped_order_preserved():
    load_count = 0
    fake_model = _FakeQwenModel()

    def _loader():
        nonlocal load_count
        load_count += 1
        return fake_model

    adapter = QwenTTSAdapter(model_loader=_loader)
    reqs = [
        CanonicalTTSRequest(segment_uid="s1", literary_text="A very long sentence " * 4, spoken_text="A very long sentence " * 4, voice_id="ryan", language="en"),
        CanonicalTTSRequest(segment_uid="s2", literary_text="Hi.", spoken_text="Hi.", voice_id="serena", language="en"),
        CanonicalTTSRequest(segment_uid="s3", literary_text="Short line here.", spoken_text="Short line here.", voice_id="aiden", language="en"),
    ]
    out = adapter.synthesize_batch(reqs, batch_size=2)
    assert load_count == 1
    assert [c.segment_uid for c in out] == ["s1", "s2", "s3"]
    assert [c.voice_id for c in out] == ["ryan", "serena", "aiden"]
    # Shortest two (s2, s3) should be grouped into first sub-batch call
    assert isinstance(fake_model.calls[0][0], list)
    assert fake_model.calls[0][0] == ["Hi.", "Short line here."]


def test_qwen_runner_resume_and_cast_map(tmp_path: Path):
    script_file = tmp_path / "chapter_001_script.json"
    script_file.write_text(
        json.dumps([
            {"index": 1, "speaker": "Narrator", "text": "Rain fell on the cobblestones."},
            {"index": 2, "speaker": "Alice", "text": "Did you hear that?"},
        ]),
        encoding="utf-8",
    )
    out_dir = tmp_path / "audio_chunks"
    fake_model = _FakeQwenModel()
    adapter = QwenTTSAdapter(model_loader=lambda: fake_model)

    m1 = synthesize_chapter_with_qwen(
        script_file=script_file,
        chapter_num=1,
        output_dir=out_dir,
        adapter=adapter,
        default_voice="ryan",
        cast_map={"Alice": "serena"},
        batch_size=2,
        resume=True,
    )
    assert m1["synthesized_now"] == 2
    assert m1["resumed"] == 0
    assert m1["voice_map"]["alice"] == "serena"

    # Second run resumes both existing WAVs with zero model calls.
    calls_before = len(fake_model.calls)
    m2 = synthesize_chapter_with_qwen(
        script_file=script_file,
        chapter_num=1,
        output_dir=out_dir,
        adapter=adapter,
        default_voice="ryan",
        cast_map={"Alice": "serena"},
        batch_size=2,
        resume=True,
    )
    assert m2["synthesized_now"] == 0
    assert m2["resumed"] == 2
    assert len(fake_model.calls) == calls_before


def test_build_instruct_for_narrator_and_dialogue():
    narr = CanonicalTTSRequest(segment_uid="1", literary_text="x", spoken_text="x", voice_id="ryan", language="en", speaker="Narrator")
    narr_inst = build_qwen_instruct(narr).lower()
    assert "human storyteller" in narr_inst and "podcast" in narr_inst

    dia = CanonicalTTSRequest(
        segment_uid="2",
        literary_text="Stop!",
        spoken_text="Stop!",
        voice_id="serena",
        language="en",
        speaker="Elena",
        delivery_intent=DeliveryIntent(emotion="urgent", intensity="high"),
    )
    inst = build_qwen_instruct(dia).lower()
    assert "urgent" in inst and "intense" in inst


def test_build_voice_map_solo_and_rotation():
    segs = [
        {"speaker": "Narrator"},
        {"speaker": "Alice"},
        {"speaker": "Bob"},
    ]
    assert build_voice_map(segs, default_voice="ryan", force_solo=True) == {"__solo__": "ryan"}
    mv = build_voice_map(segs, default_voice="ryan")
    assert mv["narrator"] == "ryan"
    assert mv["alice"] != "ryan"
    assert mv["bob"] != mv["alice"]


def test_translate_is_on_hold_and_exits_cleanly(capsys):
    rc = cmd_translate(argparse.Namespace(book="demo"))
    assert rc == 0
    assert "ON HOLD" in capsys.readouterr().out


def test_offline_script_solo_and_dialogue_no_llm(tmp_path: Path):
    proj = tmp_path / "demo_book"
    ext = proj / "extracted"
    ext.mkdir(parents=True)
    (ext / "chapter_001.md").write_text(
        "# Chapter 1\n\nRain tapped against the glass. \"Who is there?\" Elena whispered.\n\nNobody answered from the hallway.",
        encoding="utf-8",
    )

    cmd_script(argparse.Namespace(book=str(proj), mode="solo", max_words=60, overwrite=True, adapter="audiobook", flow=True, hindi=False, chapter=1, chapters=None))
    solo_file = proj / "scripts" / "chapter_001_script.json"
    assert solo_file.exists()
    solo_data = json.loads(solo_file.read_text(encoding="utf-8"))
    assert all(s["speaker"] == "Narrator" for s in solo_data)

    cmd_script(argparse.Namespace(book=str(proj), mode="dialogue", max_words=60, overwrite=True, adapter="audiobook", flow=True, hindi=False, chapter=1, chapters=None))
    dia_data = json.loads(solo_file.read_text(encoding="utf-8"))
    assert len(dia_data) >= 2


def test_mastering_presets_and_stitcher(tmp_path: Path):
    import wave

    assert set(MASTERING_PRESETS.keys()) == {"clean", "warm", "podcast", "studio_clear", "clear_cast", "audible_warm"}
    assert get_mastering_preset("audible_warm").target_lufs == -17.5
    assert get_mastering_preset("audible_warm").analog_warmth > 0.0
    assert get_mastering_preset("audible_warm").booth_reverb_wet > 0.0
    assert get_mastering_preset("studio_clear").target_lufs == -16.5
    assert get_mastering_preset("clear_cast").target_lufs == -17.5
    assert "aecho" not in get_mastering_preset("clear_cast").eq_and_dynamics
    assert get_mastering_preset("clear_cast").booth_reverb_wet > 0.0
    assert get_mastering_preset("clear_cast").spatial_cast_pan is True
    assert get_mastering_preset("clear_cast").max_chunk_gain_db == 8.5
    assert get_mastering_preset("clear_cast").room_tone_dbfs == -65.0
    assert get_mastering_preset("warm").target_lufs == -19.0
    assert get_mastering_preset("podcast").target_lufs == -16.0
    with pytest.raises(ValueError, match="Unknown mastering preset"):
        get_mastering_preset("cinematic_bgm")

    w1 = _write_test_wav(tmp_path / "c001_s0001_ryan.wav", 0.35)
    w2 = _write_test_wav(tmp_path / "c001_s0002_aiden.wav", 0.35)
    pre, dur = stitch_chapter_premaster(
        [w1, w2],
        tmp_path / "premaster.wav",
        pauses_after_ms=[350, 350],
        head_pad_sec=0.2,
        tail_pad_sec=0.3,
        room_tone_dbfs=-62.0,
    )
    assert pre.exists() and pre.stat().st_size > 1000
    assert dur > 1.0

    # Multi-voice clear_cast stitching emits stereo WAV with subtle pan + turn-aware pauses.
    pre_st, dur_st = stitch_chapter_premaster(
        [w1, w2],
        tmp_path / "premaster_stereo.wav",
        pauses_after_ms=[150, 150],
        head_pad_sec=0.1,
        tail_pad_sec=0.1,
        room_tone_dbfs=-65.0,
        max_chunk_gain_db=8.5,
        speakers=["Borch", "Geralt"],
        spatial_cast_pan=True,
        trim_excess_head_ms=30,
        min_tail_pad_ms=45,
    )
    with wave.open(str(pre_st), "rb") as wf:
        assert wf.getnchannels() == 2
    assert dur_st > 0.9


def test_expand_roman_header_and_inter_chunk_rms_leveling():
    from audiobook_factory.audio.presets import _level_segment_rms_bounded
    from audiobook_factory.tts.qwen_runner import expand_spoken_header

    assert expand_spoken_header("I", "chapter_header") == "Section One."
    assert expand_spoken_header("III", "chapter_header") == "Section Three."
    assert expand_spoken_header("Chapter 1", "chapter_header") == "Chapter 1"

    sr = 24000
    t = np.linspace(0, 0.4, int(sr * 0.4), endpoint=False)
    quiet = (np.clip(0.05 * np.sin(2 * np.pi * 220 * t), -1, 1) * 32767).astype("<i2").tobytes()
    loud = (np.clip(0.25 * np.sin(2 * np.pi * 220 * t), -1, 1) * 32767).astype("<i2").tobytes()

    def _rms_db(pcm: bytes) -> float:
        a = np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32768.0
        return 20.0 * math.log10(float(np.sqrt(np.mean(a ** 2))))

    target = (_rms_db(quiet) + _rms_db(loud)) / 2.0
    q_lvl = _level_segment_rms_bounded(quiet, target, max_gain_db=4.5)
    l_lvl = _level_segment_rms_bounded(loud, target, max_gain_db=4.5)
    # Spread drops from ~14 dB down to ~5 dB (clamped cleanly at +/-4.5 dB).
    assert abs(_rms_db(q_lvl) - _rms_db(l_lvl)) < abs(_rms_db(quiet) - _rms_db(loud)) - 7.0
