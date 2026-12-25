#!/usr/bin/env python3
"""
Audiobook Studio - Qwen3-TTS 1.7B CustomVoice Adapter.
======================================================
Implements BaseTTSModelAdapter around the real capabilities of
Qwen/Qwen3-TTS-12Hz-1.7B-CustomVoice (verified on RTX 4050 6 GB VRAM):

- Default mode: local in-process CUDA inference (single model load per run).
- Exact 9 built-in speakers (ryan, aiden, serena, vivian, uncle_fu, ono_anna,
  sohee, eric, dylan).
- Exact 10 languages + auto (NO Hindi).
- Natural-language `instruct` style control (NOT zero-shot reference cloning).
- Alexandria-inspired length-grouped sub-batching (`synthesize_batch`) with
  automatic OOM fallback to batch_size=1.
- Fail-closed: NEVER returns fake/simulated 440 Hz sine tones on failure.
"""

from __future__ import annotations

import asyncio
import inspect
import io
import json
import os
import re
import threading
import time
import urllib.error
import urllib.request
import wave
import zlib
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

import numpy as np

from audiobook_factory.logger import logger
from audiobook_factory.tts.contracts import CanonicalTTSRequest, SynthesizedAudioChunk
from audiobook_factory.tts.providers.base import BaseTTSModelAdapter

DEFAULT_QWEN_MODEL = "Qwen/Qwen3-TTS-12Hz-1.7B-CustomVoice"
DEFAULT_QWEN_VOICE = "ryan"
DEFAULT_NARRATOR_INSTRUCT = (
    "Intimate close-mic human storyteller with relaxed conversational warmth, steady clear phrasing, "
    "subtle emotional nuance, and crisp podcast-style diction. Clean speech only, no sighs, no extra vocal noises."
)

# Tuned Qwen3-TTS sampling defaults (more consistent than HF hard defaults temp=0.9 / top_p=1.0).
DEFAULT_NARRATOR_SAMPLING: Dict[str, Any] = {
    "do_sample": True,
    "temperature": 0.60,
    "top_p": 0.88,
    "top_k": 40,
    "repetition_penalty": 1.08,
    "subtalker_dosample": True,
    "subtalker_temperature": 0.65,
    "subtalker_top_p": 0.90,
}

DEFAULT_DIALOGUE_SAMPLING: Dict[str, Any] = {
    "do_sample": True,
    "temperature": 0.70,
    "top_p": 0.90,
    "top_k": 45,
    "repetition_penalty": 1.07,
    "subtalker_dosample": True,
    "subtalker_temperature": 0.70,
    "subtalker_top_p": 0.90,
}

# Physical-noise adjectives/verbs that frequently trigger broken preambles/artifacts on Qwen3-TTS.
# Negative clauses like "no sighs" / "no laughing noises" are preserved.
_NOISE_TRIGGER_PATTERNS: Tuple[Tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(?<!no\s)(?<!without\s)\b(?:breathy|breathless(?:ly)?|panting|heaving)\b", re.IGNORECASE), "soft"),
    (re.compile(r"(?<!no\s)(?<!without\s)\b(?:chuckling|chuckles?|giggling|giggles?|laughing|laughs?|laugh)\b", re.IGNORECASE), "amused"),
    (re.compile(r"(?<!no\s)(?<!without\s)\b(?:sighing|sighs?|sigh|gasping|gasps?|gasp|sobbing|sobs?|sob|weeping|snorting|snorts?|choking|coughing|sneezing)\b", re.IGNORECASE), ""),
    (re.compile(r"(?<!no\s)(?<!without\s)\b(?:growling|growls?|snarling|snarls?|hissing|hisses?)\b", re.IGNORECASE), "firm"),
    (re.compile(r"(?<!no\s)(?<!without\s)\b(?:shaky|trembling|quivering|stammering|stuttering)\b", re.IGNORECASE), "uneasy"),
)


def sanitize_qwen_instruct(instruct: Optional[str]) -> str:
    """Strips or softens physical-noise trigger words from any Qwen3-TTS style instruct."""
    text = (instruct or "").strip()
    if not text:
        return ""
    for pat, repl in _NOISE_TRIGGER_PATTERNS:
        text = pat.sub(repl, text)
    text = re.sub(r"\s*,\s*,+", ", ", text)
    text = re.sub(r"\s{2,}", " ", text)
    text = text.strip(" ,;")
    return text


def _compute_max_new_tokens(spoken_text: str) -> int:
    """
    Computes a safe codec-token ceiling proportional to spoken text length.
    Qwen3-TTS 12Hz codec emits ~12 tokens/sec; generous 2.2x headroom avoids
    truncating slow dramatic reads while capping runaway EOS loops.
    """
    chars = max(1, len((spoken_text or "").strip()))
    est = int((chars / 10.0) * 12.0 * 2.2) + 80
    return max(160, min(1536, est))


def _speaker_seed(speaker: str, seed_offset: int = 0) -> int:
    base = zlib.crc32((speaker or "ryan").strip().lower().encode("utf-8")) & 0x7FFFFFFF
    return (base + int(seed_offset) * 9973) & 0x7FFFFFFF

# Rich acting-oriented instruct cues tuned for Qwen3-TTS:
# Avoid physical-noise words ("breathy", "breathless", "shaky", "panting", "sweating") that
# trigger broken hallucinated "uh/ah/sneeze/choke" sounds before speech.
_EMOTION_INSTRUCT_MAP: Dict[str, str] = {
    "whispering": "quiet, hushed, soft intimate voice, clean speech with no extra noises",
    "urgent": "sharp, intense, urgent delivery with brisk energy and clear emphasis",
    "angry": "firm, heated, forceful voice with grit and tension, clean articulation",
    "tense": "guarded, focused, uneasy tone with restrained sharp edge",
    "curious": "inquisitive, engaged conversational tone with gentle upward inflection",
    "happy": "warm, bright, relaxed tone with friendly energy, no laughing noises",
    "sad": "soft, subdued, melancholic tone carrying quiet weight, no sighing noises",
    "excited": "animated, energized, vivid delivery with clear enthusiastic phrasing",
    "fearful": "tense, worried, cautious voice speaking carefully and unevenly, no gasps or stammering noises",
    "sarcastic": "dry, wry, amused tone laced with sharp understated irony",
}

# Verified verbatim from Qwen3-TTS-12Hz-1.7B-CustomVoice model.get_supported_speakers()
QWEN3_SUPPORTED_SPEAKERS: Tuple[str, ...] = (
    "aiden",
    "dylan",
    "eric",
    "ono_anna",
    "ryan",
    "serena",
    "sohee",
    "uncle_fu",
    "vivian",
)

# Verified verbatim from model.get_supported_languages()
QWEN3_SUPPORTED_LANGUAGES: Tuple[str, ...] = (
    "auto",
    "chinese",
    "english",
    "french",
    "german",
    "italian",
    "japanese",
    "korean",
    "portuguese",
    "russian",
    "spanish",
)

_LANG_CODE_MAP: Dict[str, str] = {
    "auto": "Auto",
    "en": "English",
    "en-us": "English",
    "en-gb": "English",
    "en-in": "English",
    "english": "English",
    "zh": "Chinese",
    "zh-cn": "Chinese",
    "zh-tw": "Chinese",
    "chinese": "Chinese",
    "fr": "French",
    "fr-fr": "French",
    "french": "French",
    "de": "German",
    "de-de": "German",
    "german": "German",
    "it": "Italian",
    "it-it": "Italian",
    "italian": "Italian",
    "ja": "Japanese",
    "ja-jp": "Japanese",
    "japanese": "Japanese",
    "ko": "Korean",
    "ko-kr": "Korean",
    "korean": "Korean",
    "pt": "Portuguese",
    "pt-br": "Portuguese",
    "pt-pt": "Portuguese",
    "portuguese": "Portuguese",
    "ru": "Russian",
    "ru-ru": "Russian",
    "russian": "Russian",
    "es": "Spanish",
    "es-es": "Spanish",
    "es-mx": "Spanish",
    "spanish": "Spanish",
}

# Round-robin ordering optimized for English audiobooks (narrator default is ryan).
ENGLISH_CAST_ROTATION: Tuple[str, ...] = (
    "ryan",
    "serena",
    "aiden",
    "vivian",
    "eric",
    "ono_anna",
    "dylan",
    "sohee",
    "uncle_fu",
)


def resolve_qwen_speaker(voice_id: Optional[str]) -> str:
    """Validates and normalizes a voice ID against Qwen3 CustomVoice's 9 built-in speakers."""
    candidate = (voice_id or DEFAULT_QWEN_VOICE).strip().lower()
    if candidate not in QWEN3_SUPPORTED_SPEAKERS:
        valid = ", ".join(QWEN3_SUPPORTED_SPEAKERS)
        raise ValueError(
            f"Unsupported Qwen3-TTS CustomVoice speaker '{voice_id}'. "
            f"Valid preset speakers: {valid}"
        )
    return candidate


def resolve_qwen_language(language: Optional[str]) -> str:
    """Normalizes language tag/name to Qwen3 API title-case format, failing closed on unsupported languages."""
    raw = (language or "english").strip()
    key = raw.lower().replace("_", "-")
    if key in _LANG_CODE_MAP:
        return _LANG_CODE_MAP[key]
    base = key.split("-", 1)[0]
    if base in _LANG_CODE_MAP:
        return _LANG_CODE_MAP[base]
    raise ValueError(
        f"Unsupported Qwen3-TTS CustomVoice language '{raw}'. "
        f"Supported: {', '.join(QWEN3_SUPPORTED_LANGUAGES)} (Hindi is not supported by this model)."
    )


def build_qwen_instruct(request: CanonicalTTSRequest, default_instruct: Optional[str] = None) -> str:
    """Builds a clean natural-language `instruct` style prompt from DeliveryIntent and metadata."""
    meta_instruct = request.metadata.get("instruct")
    if meta_instruct and str(meta_instruct).strip():
        return sanitize_qwen_instruct(str(meta_instruct))

    intent = request.delivery_intent
    if intent.raw_style_descriptor and intent.raw_style_descriptor.strip():
        return sanitize_qwen_instruct(intent.raw_style_descriptor)

    is_narrator = (request.speaker or "Narrator").strip().lower() in ("narrator", "narration", "")
    if is_narrator:
        return sanitize_qwen_instruct(default_instruct or DEFAULT_NARRATOR_INSTRUCT)

    parts: List[str] = []
    emotion = (intent.emotion or "").strip().lower()
    style = (intent.delivery_style or "").strip().lower()
    intensity = (intent.intensity or "").strip().lower()
    proximity = (intent.proximity or "").strip().lower()

    if proximity in ("intimate", "close_mic"):
        parts.append("close, soft")
    elif proximity == "distant":
        parts.append("projected from a slight distance")

    if intensity in ("low", "subdued"):
        parts.append("quiet, restrained")
    elif intensity in ("high", "explosive"):
        parts.append("intense, energetic")

    if emotion and emotion not in ("neutral", "none"):
        parts.append(_EMOTION_INSTRUCT_MAP.get(emotion, f"{emotion} tone"))
    if style and style not in ("standard", "neutral", "none", "narration", "dialogue"):
        parts.append(style)

    if not parts:
        return sanitize_qwen_instruct(
            default_instruct or "Natural, expressive close-mic conversational English speech with genuine human inflection."
        )
    return sanitize_qwen_instruct(", ".join(parts).capitalize() + ".")


def float_audio_to_pcm16(audio: np.ndarray) -> bytes:
    """Converts float waveform [-1, 1] (or int16) numpy array to mono 16-bit little-endian PCM bytes."""
    arr = np.asarray(audio)
    if arr.ndim > 1:
        arr = arr.mean(axis=0 if arr.shape[0] <= arr.shape[1] else 1)
    if arr.dtype == np.int16:
        return arr.tobytes()
    arr = np.nan_to_num(arr.astype(np.float32), nan=0.0, posinf=1.0, neginf=-1.0)
    clipped = np.clip(arr, -1.0, 1.0)
    return (clipped * 32767.0).astype("<i2").tobytes()


class QwenTTSAdapter(BaseTTSModelAdapter):
    """
    Production adapter for Qwen/Qwen3-TTS-12Hz-1.7B-CustomVoice.

    Modes:
    - mode="local" (default): in-process PyTorch CUDA/CPU inference, model loaded once.
    - mode="http": explicit remote/local OpenAI-compatible server endpoint (no mock fallback).
    """

    def __init__(
        self,
        model_name: Optional[str] = None,
        config: Optional[Dict[str, Any]] = None,
        model_loader: Optional[Callable[[], Any]] = None,
    ):
        cfg = dict(config or {})
        resolved_model = model_name or os.environ.get("QWEN_TTS_MODEL") or DEFAULT_QWEN_MODEL
        # Map short alias used in registry/CLI to the real HuggingFace model ID
        if resolved_model.strip().lower() in ("qwen3", "qwen3-tts", "qwen3-customvoice"):
            resolved_model = DEFAULT_QWEN_MODEL
        super().__init__(model_name=resolved_model, config=cfg)

        explicit_endpoint = cfg.get("endpoint_url") or os.environ.get("QWEN_TTS_ENDPOINT")
        self.mode: str = cfg.get("mode") or ("http" if explicit_endpoint else "local")
        self.endpoint_url: Optional[str] = explicit_endpoint
        self.api_key: str = cfg.get("api_key") or os.environ.get("QWEN_TTS_API_KEY", "")
        self.local_files_only: bool = bool(
            cfg.get("local_files_only", os.environ.get("QWEN_LOCAL_ONLY", "true").lower() in ("true", "1", "yes"))
        )
        self.attn_implementation: str = cfg.get("attn_implementation", os.environ.get("QWEN_ATTN_IMPL", "sdpa"))
        self.default_instruct: str = cfg.get("default_instruct", DEFAULT_NARRATOR_INSTRUCT)
        self.timeout_sec: float = float(cfg.get("timeout_sec", 120.0))
        self.enable_deterministic_seed: bool = bool(cfg.get("enable_deterministic_seed", True))
        self.narrator_sampling: Dict[str, Any] = dict(DEFAULT_NARRATOR_SAMPLING)
        self.dialogue_sampling: Dict[str, Any] = dict(DEFAULT_DIALOGUE_SAMPLING)
        env_temp = os.environ.get("QWEN_TEMPERATURE")
        if cfg.get("temperature") is not None or env_temp:
            t_val = float(cfg.get("temperature") if cfg.get("temperature") is not None else env_temp)
            self.narrator_sampling["temperature"] = t_val
            self.dialogue_sampling["temperature"] = min(0.90, t_val + 0.08)
        for k in ("top_p", "top_k", "repetition_penalty", "subtalker_temperature", "subtalker_top_p"):
            if cfg.get(k) is not None:
                self.narrator_sampling[k] = cfg[k]
                self.dialogue_sampling[k] = cfg[k]

        self._model_loader = model_loader
        self._model: Any = None
        self._model_lock = threading.Lock()
        self._device: Optional[str] = None
        self._load_time_sec: Optional[float] = None
        self._accepts_gen_kwargs: Optional[bool] = None

    def get_sampling_profile(self, is_narrator: bool = True, temperature_delta: float = 0.0) -> Dict[str, Any]:
        """Returns tuned Qwen3 generation sampling kwargs for narrator or dialogue."""
        base = dict(self.narrator_sampling if is_narrator else self.dialogue_sampling)
        t_cur = float(base.get("temperature", 0.60)) + float(temperature_delta)
        base["temperature"] = round(max(0.30, min(0.90, t_cur)), 3)
        st_cur = float(base.get("subtalker_temperature", 0.65)) + float(temperature_delta) * 0.5
        base["subtalker_temperature"] = round(max(0.30, min(0.90, st_cur)), 3)
        return base

    def _model_supports_kwargs(self, model: Any) -> bool:
        if self._accepts_gen_kwargs is not None:
            return self._accepts_gen_kwargs
        try:
            sig = inspect.signature(model.generate_custom_voice)
            supports = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
        except Exception:
            supports = False
        self._accepts_gen_kwargs = supports
        return supports

    def get_model_metadata(self) -> Dict[str, Any]:
        return {
            "model_name": self.model_name,
            "provider": "alibaba/qwen",
            "mode": self.mode,
            "native_sample_rate": 24000,
            "supports_reference_audio": False,
            "supports_speech_metadata": True,
            "max_recommended_chars": 650,
            "temperature_bounds": (0.30, 0.90),
            "supported_voices": list(QWEN3_SUPPORTED_SPEAKERS),
            "supported_languages": list(QWEN3_SUPPORTED_LANGUAGES),
        }

    def validate_request_compatibility(self, request: CanonicalTTSRequest) -> Tuple[bool, List[str]]:
        """Fail-closed validation against real CustomVoice capabilities."""
        errors: List[str] = []
        if not (request.spoken_text or "").strip():
            errors.append("Spoken text is empty.")
        try:
            resolve_qwen_speaker(request.voice_id)
        except ValueError as e:
            errors.append(str(e))
        try:
            resolve_qwen_language(request.language)
        except ValueError as e:
            errors.append(str(e))
        if len(request.spoken_text or "") > 1500:
            errors.append(
                f"Chunk length ({len(request.spoken_text)} chars) exceeds safe 6 GB VRAM limit (recommended <= 650 chars)."
            )
        return (len(errors) == 0), errors

    def _ensure_model_loaded(self) -> Any:
        """Lazily loads Qwen3-TTS once per adapter instance."""
        if self._model is not None:
            return self._model

        with self._model_lock:
            if self._model is not None:
                return self._model

            t0 = time.time()
            if self._model_loader is not None:
                self._model = self._model_loader()
                self._load_time_sec = time.time() - t0
                return self._model

            import torch
            from qwen_tts import Qwen3TTSModel

            use_cuda = torch.cuda.is_available()
            device = self.config.get("device") or ("cuda:0" if use_cuda else "cpu")
            self._device = device

            if use_cuda:
                # Safe Ampere/Ada TF32 matmul speedup with no perceptible audio loss.
                torch.backends.cuda.matmul.allow_tf32 = True
                torch.backends.cudnn.allow_tf32 = True
                dtype = torch.bfloat16 if torch.cuda.is_bf16_supported() else torch.float16
            else:
                dtype = torch.float32

            logger.info(
                f"[*] Loading Qwen3-TTS '{self.model_name}' on {device} "
                f"(dtype={dtype}, attn={self.attn_implementation}, local_only={self.local_files_only})..."
            )
            load_kwargs: Dict[str, Any] = {
                "device_map": device,
                "attn_implementation": self.attn_implementation,
                "local_files_only": self.local_files_only,
            }
            try:
                self._model = Qwen3TTSModel.from_pretrained(self.model_name, dtype=dtype, **load_kwargs)
            except TypeError:
                self._model = Qwen3TTSModel.from_pretrained(self.model_name, torch_dtype=dtype, **load_kwargs)

            self._load_time_sec = time.time() - t0
            logger.info(f"[+] Qwen3-TTS loaded in {self._load_time_sec:.2f}s.")
            return self._model

    def unload(self) -> None:
        """Releases the loaded model and clears CUDA allocator cache."""
        with self._model_lock:
            self._model = None
        try:
            import torch

            if torch.cuda.is_available():
                torch.cuda.empty_cache()
        except Exception:
            pass

    def synthesize_chunk(
        self,
        request: CanonicalTTSRequest,
        seed_offset: int = 0,
        temperature_delta: float = 0.0,
    ) -> SynthesizedAudioChunk:
        """Synthesizes a single CanonicalTTSRequest (fail-closed, zero mock audio)."""
        ok, errors = self.validate_request_compatibility(request)
        if not ok:
            raise ValueError("; ".join(errors))

        if self.mode == "http":
            return self._synthesize_http(request)

        return self.synthesize_batch(
            [request],
            batch_size=1,
            seed_offset=seed_offset,
            temperature_delta=temperature_delta,
        )[0]

    def synthesize_batch(
        self,
        requests: Sequence[CanonicalTTSRequest],
        batch_size: int = 1,
        on_chunk_done: Optional[Callable[[int, SynthesizedAudioChunk], None]] = None,
        seed_offset: int = 0,
        temperature_delta: float = 0.0,
    ) -> List[SynthesizedAudioChunk]:
        """
        Synthesizes multiple requests with a single model load and Alexandria-style
        length-grouped sub-batching. Preserves original request order in the output list.
        Automatically retries at batch_size=1 if a sub-batch triggers CUDA OOM.
        """
        if not requests:
            return []

        for req in requests:
            ok, errors = self.validate_request_compatibility(req)
            if not ok:
                raise ValueError(f"Request '{req.segment_uid}' invalid: {'; '.join(errors)}")

        if self.mode == "http":
            results: List[SynthesizedAudioChunk] = []
            for idx, req in enumerate(requests):
                chunk = self._synthesize_http(req)
                if on_chunk_done:
                    on_chunk_done(idx, chunk)
                results.append(chunk)
            return results

        model = self._ensure_model_loaded()
        eff_batch = max(1, int(batch_size))

        # Bucket by role (narrator vs dialogue) before length grouping so narrator
        # never inherits dialogue temperature/top_p in a mixed sub-batch.
        max_batch_chars = int(self.config.get("max_batch_chars", 950))
        def _is_narr_req(r: CanonicalTTSRequest) -> bool:
            return (r.speaker or "Narrator").strip().lower() in ("narrator", "narration", "")

        indexed = sorted(
            enumerate(requests),
            key=lambda pair: (0 if _is_narr_req(pair[1]) else 1, len(pair[1].spoken_text)),
        )
        sub_batches: List[List[Tuple[int, CanonicalTTSRequest]]] = []
        cur_sub: List[Tuple[int, CanonicalTTSRequest]] = []
        cur_chars = 0
        cur_is_narr: Optional[bool] = None
        for item in indexed:
            item_chars = len(item[1].spoken_text)
            item_is_narr = _is_narr_req(item[1])
            if cur_sub and (
                item_is_narr != cur_is_narr
                or len(cur_sub) >= eff_batch
                or (cur_chars + item_chars > max_batch_chars)
            ):
                sub_batches.append(cur_sub)
                cur_sub = [item]
                cur_chars = item_chars
                cur_is_narr = item_is_narr
            else:
                cur_sub.append(item)
                cur_chars += item_chars
                cur_is_narr = item_is_narr
        if cur_sub:
            sub_batches.append(cur_sub)

        results_map: Dict[int, SynthesizedAudioChunk] = {}

        import torch

        for sub in sub_batches:
            try:
                sub_chunks = self._run_local_subbatch(
                    model,
                    [r for _, r in sub],
                    torch,
                    seed_offset=seed_offset,
                    temperature_delta=temperature_delta,
                )
            except RuntimeError as e:
                if "out of memory" in str(e).lower() and len(sub) > 1:
                    logger.warning(
                        f"[!] CUDA OOM on sub-batch of {len(sub)} segments — retrying one-by-one."
                    )
                    if torch.cuda.is_available():
                        torch.cuda.empty_cache()
                    sub_chunks = []
                    for _, single_req in sub:
                        sub_chunks.extend(
                            self._run_local_subbatch(
                                model,
                                [single_req],
                                torch,
                                seed_offset=seed_offset,
                                temperature_delta=temperature_delta,
                            )
                        )
                else:
                    raise

            for (orig_idx, _), chunk in zip(sub, sub_chunks):
                results_map[orig_idx] = chunk
                if on_chunk_done:
                    on_chunk_done(orig_idx, chunk)

        return [results_map[i] for i in range(len(requests))]

    def _run_local_subbatch(
        self,
        model: Any,
        sub_reqs: List[CanonicalTTSRequest],
        torch_mod: Any,
        seed_offset: int = 0,
        temperature_delta: float = 0.0,
    ) -> List[SynthesizedAudioChunk]:
        texts = [r.spoken_text.strip() for r in sub_reqs]
        speakers = [resolve_qwen_speaker(r.voice_id) for r in sub_reqs]
        languages = [resolve_qwen_language(r.language) for r in sub_reqs]
        instructs = [build_qwen_instruct(r, self.default_instruct) for r in sub_reqs]
        all_narrator = all(
            (r.speaker or "Narrator").strip().lower() in ("narrator", "narration", "")
            for r in sub_reqs
        )
        gen_kwargs = self.get_sampling_profile(
            is_narrator=all_narrator,
            temperature_delta=temperature_delta,
        )
        gen_kwargs["max_new_tokens"] = max(_compute_max_new_tokens(t) for t in texts)
        eff_seed: Optional[int] = None
        if self.enable_deterministic_seed:
            eff_seed = _speaker_seed(speakers[0], seed_offset=seed_offset)
            try:
                torch_mod.manual_seed(eff_seed)
                if hasattr(torch_mod, "cuda") and torch_mod.cuda.is_available():
                    torch_mod.cuda.manual_seed_all(eff_seed)
            except Exception:
                eff_seed = None

        try:
            if hasattr(torch_mod, "cuda") and torch_mod.cuda.is_available():
                torch_mod.cuda.reset_peak_memory_stats()
        except Exception:
            pass

        pass_kwargs = gen_kwargs if self._model_supports_kwargs(model) else {}
        t0 = time.time()
        with torch_mod.inference_mode():
            if len(sub_reqs) == 1:
                wavs, sr = model.generate_custom_voice(
                    text=texts[0],
                    language=languages[0],
                    speaker=speakers[0],
                    instruct=instructs[0],
                    **pass_kwargs,
                )
            else:
                wavs, sr = model.generate_custom_voice(
                    text=texts,
                    language=languages,
                    speaker=speakers,
                    instruct=instructs,
                    **pass_kwargs,
                )
        elapsed = time.time() - t0
        peak_vram_gib: Optional[float] = None
        try:
            if hasattr(torch_mod, "cuda") and torch_mod.cuda.is_available():
                peak_vram_gib = round(torch_mod.cuda.max_memory_allocated() / (1024 ** 3), 2)
                if peak_vram_gib >= 5.2:
                    torch_mod.cuda.empty_cache()
        except Exception:
            peak_vram_gib = None

        wav_list = list(wavs) if isinstance(wavs, (list, tuple)) else [wavs]
        if len(wav_list) != len(sub_reqs):
            raise RuntimeError(
                f"Qwen3-TTS returned {len(wav_list)} waveforms for {len(sub_reqs)} requests."
            )

        out: List[SynthesizedAudioChunk] = []
        sr_int = int(sr)
        for req, spk, lang, inst, wav in zip(sub_reqs, speakers, languages, instructs, wav_list):
            pcm_bytes = float_audio_to_pcm16(wav)
            dur_sec = (len(pcm_bytes) / 2.0) / float(sr_int) if sr_int > 0 else 0.0
            out.append(
                SynthesizedAudioChunk(
                    segment_uid=req.segment_uid,
                    pcm_bytes=pcm_bytes,
                    sample_rate=sr_int,
                    num_channels=1,
                    duration_sec=round(dur_sec, 4),
                    provider_model=self.model_name,
                    voice_id=spk,
                    metadata={
                        "mode": "local",
                        "language": lang,
                        "instruct": inst,
                        "seed": eff_seed,
                        "temperature": gen_kwargs.get("temperature"),
                        "max_new_tokens": gen_kwargs.get("max_new_tokens"),
                        "batch_size": len(sub_reqs),
                        "batch_elapsed_sec": round(elapsed, 3),
                        "peak_vram_gib": peak_vram_gib,
                    },
                )
            )
        return out

    def _synthesize_http(self, request: CanonicalTTSRequest) -> SynthesizedAudioChunk:
        """Strict HTTP endpoint synthesis (raises on any error; zero fake audio)."""
        if not self.endpoint_url:
            raise RuntimeError("QwenTTSAdapter mode='http' requires endpoint_url / QWEN_TTS_ENDPOINT.")

        spk = resolve_qwen_speaker(request.voice_id)
        lang = resolve_qwen_language(request.language)
        instruct = build_qwen_instruct(request, self.default_instruct)

        payload: Dict[str, Any] = {
            "model": self.model_name,
            "input": request.spoken_text,
            "voice": spk,
            "response_format": "wav",
            "language": lang,
            "instructions": instruct,
        }
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"

        req_obj = urllib.request.Request(
            self.endpoint_url,
            data=json.dumps(payload).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        try:
            with urllib.request.urlopen(req_obj, timeout=self.timeout_sec) as response:
                content_type = str(response.headers.get("Content-Type", "")).lower() if getattr(response, "headers", None) else ""
                raw_audio = response.read()
        except urllib.error.URLError as e:
            raise RuntimeError(f"Qwen3-TTS HTTP endpoint unreachable ({self.endpoint_url}): {e}") from e

        if not raw_audio or len(raw_audio) < 44:
            raise RuntimeError(f"Qwen3-TTS HTTP endpoint returned empty/truncated audio ({len(raw_audio)} bytes).")
        if "json" in content_type or "html" in content_type or raw_audio[:1] in (b"{", b"<"):
            preview = raw_audio[:200].decode("utf-8", errors="ignore")
            raise RuntimeError(f"Qwen3-TTS HTTP endpoint returned non-audio payload ({content_type}): {preview}")

        pcm_bytes, dur_sec, sr = self._extract_pcm(raw_audio, default_sr=request.sample_rate)
        return SynthesizedAudioChunk(
            segment_uid=request.segment_uid,
            pcm_bytes=pcm_bytes,
            sample_rate=sr,
            num_channels=1,
            duration_sec=dur_sec,
            provider_model=self.model_name,
            voice_id=spk,
            metadata={"mode": "http", "language": lang, "instruct": instruct},
        )

    async def synthesize_chunk_async(self, request: CanonicalTTSRequest) -> SynthesizedAudioChunk:
        return await asyncio.to_thread(self.synthesize_chunk, request)

    @staticmethod
    def _extract_pcm(raw_data: bytes, default_sr: int = 24000) -> Tuple[bytes, float, int]:
        """Extracts 16-bit PCM bytes, duration, and sample rate from WAV or raw PCM bytes."""
        if raw_data.startswith(b"RIFF"):
            with io.BytesIO(raw_data) as wav_io:
                with wave.open(wav_io, "rb") as wf:
                    frames = wf.getnframes()
                    rate = wf.getframerate()
                    pcm_bytes = wf.readframes(frames)
                    dur_sec = frames / float(rate) if rate > 0 else 0.0
                    return pcm_bytes, dur_sec, rate

        dur_sec = len(raw_data) / float(default_sr * 2) if default_sr > 0 else 0.0
        return raw_data, dur_sec, default_sr
