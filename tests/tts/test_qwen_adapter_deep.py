#!/usr/bin/env python3
"""
Deep unit tests for Qwen3-TTS CustomVoice Adapter & standalone Qwen runner.
Covers real capabilities, VRAM char-budget sub-batching, OOM retry fallback,
strict HTTP error handling, auto-splitting oversized segments, and acoustic QA retry.
"""

from __future__ import annotations

import io
import json
import math
import struct
import wave
from pathlib import Path
from unittest.mock import MagicMock, patch

import numpy as np
import pytest

from audiobook_factory.tts.contracts import CanonicalTTSRequest, SynthesizedAudioChunk
from audiobook_factory.tts.providers.qwen_adapter import QwenTTSAdapter
from audiobook_factory.tts.qwen_runner import (
    check_qwen_chunk_acoustic_qa,
    split_text_for_qwen,
    synthesize_chapter_with_qwen,
)


def _good_wav(dur_sec: float = 0.5, sr: int = 24000) -> bytes:
    n = int(sr * dur_sec)
    samples = [int(8000 * math.sin(2 * math.pi * 220 * i / sr)) for i in range(n)]
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(struct.pack(f"<{n}h", *samples))
    return buf.getvalue()


def _good_pcm(dur_sec: float = 0.5, sr: int = 24000, amp: float = 0.25) -> np.ndarray:
    t = np.linspace(0, dur_sec, int(sr * dur_sec), endpoint=False)
    return (amp * np.sin(2 * np.pi * 220 * t)).astype(np.float32)


def test_qwen_adapter_validation_and_char_budget():
    adapter = QwenTTSAdapter("qwen3-tts")
    ok_req = CanonicalTTSRequest(
        segment_uid="seg_q1",
        literary_text="Hello world.",
        spoken_text="Hello world.",
        voice_id="ryan",
        language="english",
    )
    compat, errors = adapter.validate_request_compatibility(ok_req)
    assert compat is True
    assert errors == []

    bad_req = CanonicalTTSRequest(
        segment_uid="seg_q2",
        literary_text="word " * 400,
        spoken_text="word " * 400,
        voice_id="unknown_voice",
        language="hi-IN",
    )
    compat, errors = adapter.validate_request_compatibility(bad_req)
    assert compat is False
    assert any("speaker" in e.lower() for e in errors)
    assert any("hindi" in e.lower() for e in errors)
    assert any("6 GB VRAM" in e for e in errors)


def test_qwen_subbatch_respects_max_batch_chars_and_oom_retry():
    class _OOMOnceModel:
        def __init__(self):
            self.calls = []
            self.oom_fired = False

        def generate_custom_voice(self, text, language, speaker, instruct):
            self.calls.append(text)
            if isinstance(text, list) and not self.oom_fired:
                self.oom_fired = True
                raise RuntimeError("CUDA out of memory")
            if isinstance(text, list):
                return [_good_pcm(0.3) for _ in text], 24000
            return [_good_pcm(0.3)], 24000

    fake = _OOMOnceModel()
    adapter = QwenTTSAdapter(config={"max_batch_chars": 100}, model_loader=lambda: fake)
    reqs = [
        CanonicalTTSRequest(segment_uid="a", literary_text="x" * 40, spoken_text="x" * 40, voice_id="ryan", language="en"),
        CanonicalTTSRequest(segment_uid="b", literary_text="y" * 40, spoken_text="y" * 40, voice_id="serena", language="en"),
        CanonicalTTSRequest(segment_uid="c", literary_text="z" * 40, spoken_text="z" * 40, voice_id="aiden", language="en"),
    ]
    out = adapter.synthesize_batch(reqs, batch_size=3)
    assert [c.segment_uid for c in out] == ["a", "b", "c"]
    # First batched attempt (a+b, 80 chars <= 100) hit OOM -> retried a, b individually, then c alone
    assert isinstance(fake.calls[0], list)
    assert fake.calls[1] == "x" * 40
    assert fake.calls[2] == "y" * 40
    assert fake.calls[3] == "z" * 40


@patch("urllib.request.urlopen")
def test_qwen_http_mode_parses_wav_and_rejects_json_error(mock_urlopen):
    ok_resp = MagicMock()
    ok_resp.headers = {"Content-Type": "audio/wav"}
    ok_resp.read.return_value = _good_wav(0.5)
    mock_urlopen.return_value.__enter__.return_value = ok_resp

    adapter = QwenTTSAdapter("qwen3-tts", config={"endpoint_url": "http://127.0.0.1:8000/v1/audio/speech"})
    req = CanonicalTTSRequest(
        segment_uid="seg_http_01",
        literary_text="Testing HTTP WAV response.",
        spoken_text="Testing HTTP WAV response.",
        voice_id="ryan",
        language="english",
    )
    chunk = adapter.synthesize_chunk(req)
    assert chunk.duration_sec == pytest.approx(0.5, rel=1e-2)

    bad_resp = MagicMock()
    bad_resp.headers = {"Content-Type": "application/json"}
    bad_resp.read.return_value = b'{"error": "model busy"}\n' + b" " * 40
    mock_urlopen.return_value.__enter__.return_value = bad_resp
    with pytest.raises(RuntimeError, match="non-audio payload"):
        adapter.synthesize_chunk(req)


def test_qwen_split_text_and_acoustic_qa_retry(tmp_path: Path):
    long_text = " ".join(f"Sentence number {i} explains the lighthouse mechanism clearly." for i in range(25))
    parts = split_text_for_qwen(long_text, max_chars=250)
    assert len(parts) >= 4
    assert all(len(p) <= 250 for p in parts)
    assert " ".join(parts) == long_text

    # QA catches silent chunk
    silent = SynthesizedAudioChunk(
        segment_uid="s0", pcm_bytes=b"\x00\x00" * 12000, sample_rate=24000, duration_sec=0.5, provider_model="qwen3", voice_id="ryan"
    )
    ok, reason = check_qwen_chunk_acoustic_qa(silent, "Hello world.")
    assert ok is False and "silent" in reason

    # Runner retries once when first chunk is silent and succeeds on clean retry
    class _FlakyModel:
        def __init__(self):
            self.n = 0

        def generate_custom_voice(self, text, language, speaker, instruct):
            self.n += 1
            if self.n == 1:
                return [np.zeros(12000, dtype=np.float32)], 24000
            return [_good_pcm(0.5)], 24000

    script_file = tmp_path / "chapter_001_script.json"
    script_file.write_text(json.dumps([{"index": 1, "speaker": "Narrator", "text": "He paid $50 for the lantern."}]), encoding="utf-8")
    adapter = QwenTTSAdapter(model_loader=_FlakyModel)
    manifest = synthesize_chapter_with_qwen(
        script_file=script_file,
        chapter_num=1,
        output_dir=tmp_path / "audio_chunks",
        adapter=adapter,
        default_voice="ryan",
    )
    assert manifest["qa_retries"] == 1
    assert manifest["synthesized_now"] == 1
    assert (tmp_path / "audio_chunks" / "c001_s0001_ryan.wav").exists()
