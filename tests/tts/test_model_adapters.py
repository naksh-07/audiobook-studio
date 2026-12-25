#!/usr/bin/env python3
"""
Unit tests for TTS Model Adapters and ModelAdapterRegistry.
Verifies BaseTTSModelAdapter contract, GeminiTTSAdapter configuration & payload invariants,
QwenTTSAdapter validation, and runtime registry lookups.
"""

from unittest.mock import patch, MagicMock
import pytest

from audiobook_factory.tts.contracts import CanonicalTTSRequest, DeliveryIntent
from audiobook_factory.tts.providers.base import BaseTTSModelAdapter
from audiobook_factory.tts.providers.gemini_adapter import GeminiTTSAdapter, GEMINI_PERMISSIVE_SAFETY
from audiobook_factory.tts.providers.qwen_adapter import QwenTTSAdapter
from audiobook_factory.tts.providers.registry import ModelAdapterRegistry, get_adapter_registry


def test_model_adapter_registry_resolution():
    registry = ModelAdapterRegistry()
    gemini_ad = GeminiTTSAdapter("gemini-3.8-flash")
    qwen_ad = QwenTTSAdapter("qwen3-tts")

    registry.register("gemini-3.8-flash", gemini_ad)
    registry.register("qwen3-tts", qwen_ad)

    # Exact match
    assert registry.get_adapter("gemini-3.8-flash") is gemini_ad
    assert registry.get_adapter("qwen3-tts") is qwen_ad

    # Prefix match
    assert registry.get_adapter("gemini-3.8-flash-preview") is gemini_ad
    assert registry.get_adapter("qwen3-tts-large") is qwen_ad

    # Fallback to default (qwen3-tts is now the primary default)
    assert registry.get_adapter("unknown-model-xyz") is qwen_ad


def test_gemini_adapter_metadata_and_validation():
    adapter = GeminiTTSAdapter("gemini-3.8-flash")
    meta = adapter.get_model_metadata()

    assert meta["model_name"] == "gemini-3.8-flash"
    assert meta["native_sample_rate"] == 24000
    assert "Puck" in meta["supported_voices"]
    assert meta["supports_speech_metadata"] is True

    # Validate permissive safety settings invariant
    for s in GEMINI_PERMISSIVE_SAFETY:
        assert s["threshold"] == "BLOCK_NONE"

    # Compatibility check
    req = CanonicalTTSRequest(
        segment_uid="seg_01",
        literary_text="नमस्ते",
        spoken_text="नमस्ते",
        voice_id="Puck",
        temperature=0.38,
    )
    compat, warnings = adapter.validate_request_compatibility(req)
    assert compat is True
    assert len(warnings) == 0


def test_qwen_adapter_metadata_and_fail_closed_validation():
    adapter = QwenTTSAdapter("qwen3-tts")
    meta = adapter.get_model_metadata()

    assert meta["model_name"] == "Qwen/Qwen3-TTS-12Hz-1.7B-CustomVoice"
    assert meta["supports_reference_audio"] is False
    assert meta["supports_speech_metadata"] is True
    assert "ryan" in meta["supported_voices"]

    req = CanonicalTTSRequest(
        segment_uid="seg_02",
        literary_text="यह एक परीक्षण है।",
        spoken_text="यह एक परीक्षण है।",
        voice_id="CustomVoice_01",
        language="hi-IN",
        delivery_intent=DeliveryIntent(emotion="whisper", delivery_style="whisper"),
    )

    compat, errors = adapter.validate_request_compatibility(req)
    assert compat is False
    assert any("speaker" in e.lower() for e in errors)
    assert any("hindi" in e.lower() for e in errors)

    with pytest.raises(ValueError):
        adapter.synthesize_chunk(req)
