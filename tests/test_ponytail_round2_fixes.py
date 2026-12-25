#!/usr/bin/env python3
"""Regression tests for ponytail round-2 bug fixes across Rooms 1, 3, 4, 5."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import numpy as np
import pytest

from audiobook_factory.audio.encoder import ChapterDeliveryEncoder
from audiobook_factory.extraction.parsers.epub import EPUBStructuralHTMLParser
from audiobook_factory.extraction.parsers.pdf.forensic_engine import ForensicPDFEngine
from audiobook_factory.gates.album import audit_gate6b_loudness_continuity
from audiobook_factory.script.normalizer import normalize_speech_text
from audiobook_factory.tts.contracts import CanonicalTTSRequest, SynthesizedAudioChunk
from audiobook_factory.tts.providers.qwen_adapter import QwenTTSAdapter
from audiobook_factory.tts.qwen_runner import (
    build_voice_map,
    check_qwen_chunk_acoustic_qa,
    split_text_for_qwen,
    synthesize_chapter_with_qwen,
)


def _tone(dur_sec: float = 0.5, sr: int = 24000, amp: float = 0.2) -> np.ndarray:
    t = np.linspace(0, dur_sec, int(sr * dur_sec), endpoint=False)
    return (amp * np.sin(2 * np.pi * 220 * t)).astype(np.float32)


def test_cross_chapter_voice_map_persists_without_swapping(tmp_path: Path):
    vm_path = tmp_path / "qwen_voice_map.json"
    ch1_script = tmp_path / "c1.json"
    ch2_script = tmp_path / "c2.json"
    ch1_script.write_text(json.dumps([
        {"index": 1, "speaker": "Narrator", "text": "One."},
        {"index": 2, "speaker": "Elena", "text": "Hello."},
        {"index": 3, "speaker": "Marcus", "text": "Hi."},
    ]), encoding="utf-8")
    ch2_script.write_text(json.dumps([
        {"index": 1, "speaker": "Narrator", "text": "Two."},
        {"index": 2, "speaker": "Marcus", "text": "Back."},
        {"index": 3, "speaker": "Elena", "text": "Indeed."},
    ]), encoding="utf-8")

    class _MockModel:
        def generate_custom_voice(self, text, language, speaker, instruct, **kwargs):
            return ([_tone(0.4) for _ in text] if isinstance(text, list) else [_tone(0.4)]), 24000

    adapter = QwenTTSAdapter(model_loader=_MockModel)
    m1 = synthesize_chapter_with_qwen(ch1_script, 1, tmp_path / "chunks", adapter=adapter, voice_map_path=vm_path)
    m2 = synthesize_chapter_with_qwen(ch2_script, 2, tmp_path / "chunks", adapter=adapter, voice_map_path=vm_path)
    assert m1["voice_map"]["elena"] == m2["voice_map"]["elena"]
    assert m1["voice_map"]["marcus"] == m2["voice_map"]["marcus"]
    assert m1["voice_map"]["elena"] != m1["voice_map"]["marcus"]


def test_batch_never_mixes_narrator_and_dialogue():
    batches = []

    class _CaptureModel:
        def generate_custom_voice(self, text, language, speaker, instruct, **kwargs):
            batches.append((text if isinstance(text, list) else [text], kwargs.get("temperature")))
            return ([_tone(0.3) for _ in text] if isinstance(text, list) else [_tone(0.3)]), 24000

    adapter = QwenTTSAdapter(model_loader=_CaptureModel)
    reqs = [
        CanonicalTTSRequest(segment_uid="n1", literary_text="A" * 20, spoken_text="A" * 20, voice_id="ryan", language="en", speaker="Narrator"),
        CanonicalTTSRequest(segment_uid="d1", literary_text="B" * 21, spoken_text="B" * 21, voice_id="serena", language="en", speaker="Elena"),
    ]
    adapter.synthesize_batch(reqs, batch_size=2)
    assert len(batches) == 2
    assert batches[0][1] == 0.60
    assert batches[1][1] == 0.70


def test_partial_chapter_crash_still_flushes_manifest(tmp_path: Path):
    script = tmp_path / "ch1.json"
    script.write_text(json.dumps([
        {"index": 1, "speaker": "Narrator", "text": "Good opening line."},
        {"index": 2, "speaker": "Narrator", "text": "Fails here."},
    ]), encoding="utf-8")
    out_dir = tmp_path / "chunks"

    class _FailSecond:
        def __init__(self):
            self.n = 0

        def generate_custom_voice(self, text, language, speaker, instruct, **kwargs):
            self.n += 1
            if self.n == 1:
                return [_tone(0.5)], 24000
            return [np.zeros(12000, dtype=np.float32)], 24000

    adapter = QwenTTSAdapter(model_loader=_FailSecond)
    with pytest.raises(RuntimeError, match="failed acoustic QA"):
        synthesize_chapter_with_qwen(script, 1, out_dir, adapter=adapter, batch_size=1)

    manifest = json.loads((out_dir / "c001_synthesis_manifest.json").read_text(encoding="utf-8"))
    assert manifest["segments"][1]["status"] == "COMPLETED"
    assert manifest["segments"][1]["segment_hash"]
    assert manifest["segments"][0]["status"] == "MISSING"


def test_qa_allows_dramatic_ellipsis_and_split_handles_huge_token():
    pcm = (_tone(2.3, 24000, 0.2) * 32767).astype("<i2").tobytes()
    chunk = SynthesizedAudioChunk(segment_uid="e1", pcm_bytes=pcm, sample_rate=24000, duration_sec=2.3, provider_model="q", voice_id="ryan")
    ok, reason = check_qwen_chunk_acoustic_qa(chunk, "Wait... no... stop now.")
    assert ok is True, reason

    parts = split_text_for_qwen("a" * 700, max_chars=600)
    assert [len(p) for p in parts] == [600, 100]


def test_normalizer_magnitude_money_ordinals_and_street():
    assert normalize_speech_text("It cost $1.5 million.") == "It cost 1.5 million dollars."
    assert normalize_speech_text("He paid $10.5 for lunch.") == "He paid 10.5 dollars for lunch."
    assert normalize_speech_text("A 24th-century ship on the 31st.") == "A twenty-fourth-century ship on the thirty-first."
    assert normalize_speech_text("She walked down Elm St. to St. Jude.") == "She walked down Elm Street to Saint Jude."


def test_epub_div_split_and_anchor_reset():
    parser = EPUBStructuralHTMLParser("book.epub", "ch1.xhtml")
    parser.feed('<div><p id="p1">First paragraph.</p><div>Second paragraph.</div><p>Third paragraph.</p></div>')
    blocks = parser.finalize()
    texts = [b.normalized_text for b in blocks]
    assert texts == ["First paragraph.", "Second paragraph.", "Third paragraph."]
    assert blocks[0].provenance.html_id == "p1"
    assert blocks[1].provenance.html_id is None
    assert blocks[2].provenance.html_id is None


def test_encoder_raises_on_missing_source(tmp_path: Path):
    enc = ChapterDeliveryEncoder()
    with pytest.raises(FileNotFoundError):
        enc.encode_chapter_m4a(tmp_path / "does_not_exist.wav", tmp_path / "out.m4a")


def test_pdf_engine_does_not_enable_gemini_vision_by_default(tmp_path: Path):
    pdf_path = tmp_path / "dummy.pdf"
    pdf_path.write_bytes(b"%PDF-1.4\n")
    engine = ForensicPDFEngine(pdf_path)
    assert engine.escalation_engine is None


def test_gate6b_flags_mixed_presets(tmp_path: Path):
    ch1 = tmp_path / "chapter_001_mastered.m4a"
    ch2 = tmp_path / "chapter_002_mastered.m4a"
    ch1.write_bytes(b"0" * 2000)
    ch2.write_bytes(b"0" * 2000)
    (tmp_path / "chapter_001_mastering_ledger.json").write_text(
        json.dumps({"preset": "audible_warm", "target_lufs": -17.5, "output_lufs": -17.5, "output_true_peak_dbtp": -1.8, "target_true_peak_dbtp": -1.5}),
        encoding="utf-8",
    )
    (tmp_path / "chapter_002_mastering_ledger.json").write_text(
        json.dumps({"preset": "clear_cast", "target_lufs": -17.5, "output_lufs": -17.5, "output_true_peak_dbtp": -1.8, "target_true_peak_dbtp": -1.5}),
        encoding="utf-8",
    )
    res = audit_gate6b_loudness_continuity([ch1, ch2], target_lufs=None)
    assert not res.passed
    assert any("Mixed mastering presets" in e for e in res.errors)


def test_tts_constants_reuses_audio_utils_without_opening_key_pool():
    code = (
        "import sys; "
        "import audiobook_factory.tts.constants as c; "
        "import audiobook_factory.audio_utils as u; "
        "assert c.get_ffmpeg is u.get_ffmpeg; "
        "assert c.get_ffprobe is u.get_ffprobe; "
        "assert 'global_key_pool' not in c.__dict__"
    )
    pr = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert pr.returncode == 0, pr.stderr
