#!/usr/bin/env python3
"""
Audiobook Studio - Standalone Qwen3-TTS Chapter Synthesis Runner.
=================================================================
Runs Room 4 synthesis completely decoupled from ModelGateway, KeyLeaseManager,
book_bible.json, and cast_lock.json.

Guarantees:
- Loads Qwen3-TTS-12Hz-1.7B-CustomVoice ONCE per run (even across chapters).
- Auto-splits oversized segments (> 600 chars) on sentence/clause boundaries.
- Normalizes spoken_text (currencies, emphasis, honorifics) while preserving literary_text.
- Supports solo mode (single voice) and multi-voice mode (optional cast_map JSON
  or deterministic rotation across Qwen's 9 preset speakers).
- Alexandria-inspired length-grouped sub-batching with per-segment checkpointing.
- Fast (<2ms) acoustic QA check with 1 automatic single-segment retry before saving.
- Resume ON by default (skips valid existing WAVs unless overwrite=True).
"""

from __future__ import annotations

import json
import math
import re
import time
import wave
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import numpy as np

from audiobook_factory.logger import logger
from audiobook_factory.script.normalizer import normalize_speech_text
from audiobook_factory.tts.contracts import (
    CanonicalTTSRequest,
    DeliveryIntent,
    SynthesizedAudioChunk,
    TTSPipelineMode,
)
from audiobook_factory.tts.providers.qwen_adapter import (
    DEFAULT_NARRATOR_INSTRUCT,
    DEFAULT_QWEN_VOICE,
    ENGLISH_CAST_ROTATION,
    QwenTTSAdapter,
    resolve_qwen_language,
    resolve_qwen_speaker,
)

MAX_QWEN_SEGMENT_CHARS = 600

_ROMAN_SECTION_WORDS: Dict[str, str] = {
    "I": "One", "II": "Two", "III": "Three", "IV": "Four", "V": "Five",
    "VI": "Six", "VII": "Seven", "VIII": "Eight", "IX": "Nine", "X": "Ten",
    "XI": "Eleven", "XII": "Twelve", "XIII": "Thirteen", "XIV": "Fourteen", "XV": "Fifteen",
    "XVI": "Sixteen", "XVII": "Seventeen", "XVIII": "Eighteen", "XIX": "Nineteen", "XX": "Twenty",
}


def expand_spoken_header(text: str, seg_type: str = "") -> str:
    """Converts bare Roman numeral headers (e.g. 'I', 'II') to 'Section One', 'Section Two' for speech."""
    clean = (text or "").strip()
    if not clean:
        return clean
    if seg_type == "chapter_header" or re.fullmatch(r"[IVX]{1,4}\.?", clean):
        key = clean.rstrip(".").upper()
        if key in _ROMAN_SECTION_WORDS:
            return f"Section {_ROMAN_SECTION_WORDS[key]}."
    return clean


def _slugify_speaker(name: str) -> str:
    clean = re.sub(r"[^a-z0-9]+", "_", (name or "narrator").strip().lower()).strip("_")
    return clean or "narrator"


def _is_valid_wav(path: Path) -> bool:
    if not path.exists() or path.stat().st_size < 100:
        return False
    try:
        with wave.open(str(path), "rb") as wf:
            return wf.getnframes() > 0 and wf.getframerate() > 0
    except Exception:
        return False


def _write_pcm16_wav(path: Path, pcm_bytes: bytes, sample_rate: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".wav.tmp")
    with wave.open(str(tmp), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm_bytes)
    tmp.replace(path)


def split_text_for_qwen(text: str, max_chars: int = MAX_QWEN_SEGMENT_CHARS) -> List[str]:
    """Splits oversized text on sentence -> clause -> word boundaries without dropping words."""
    clean = (text or "").strip()
    if not clean:
        return []
    if len(clean) <= max_chars:
        return [clean]

    def _pack(units: List[str], sep: str = " ") -> List[str]:
        packed: List[str] = []
        buf = ""
        for u in units:
            u = u.strip()
            if not u:
                continue
            cand = f"{buf}{sep}{u}".strip() if buf else u
            if len(cand) <= max_chars:
                buf = cand
            else:
                if buf:
                    packed.append(buf)
                buf = u
        if buf:
            packed.append(buf)
        return packed

    # Tier 1: sentences
    sentences = re.split(r"(?<=[.!?।॥])\s+", clean)
    result: List[str] = []
    for chunk in _pack(sentences):
        if len(chunk) <= max_chars:
            result.append(chunk)
            continue
        # Tier 2: clauses
        clauses = re.split(r"(?<=[,;—–:])\s+", chunk)
        for sub in _pack(clauses):
            if len(sub) <= max_chars:
                result.append(sub)
            else:
                # Tier 3: hard word wrap (zero mid-word cuts)
                result.extend(_pack(sub.split()))
    return result


def check_qwen_chunk_acoustic_qa(chunk: SynthesizedAudioChunk, spoken_text: str) -> Tuple[bool, str]:
    """
    Fast (<2ms) acoustic sanity gate tailored for neural TTS output:
    catches empty buffers, near-silent glitches, and runaway EOS babble loops.
    """
    pcm = chunk.pcm_bytes
    if not pcm or len(pcm) < 200:
        return False, "empty_or_tiny_audio"
    arr = np.frombuffer(pcm, dtype="<i2").astype(np.float32)
    peak = float(np.max(np.abs(arr)))
    if peak < 400.0:
        return False, f"near_silent_peak_{peak:.0f}"
    rms = float(np.sqrt(np.mean(arr ** 2)))
    rms_dbfs = 20.0 * math.log10(max(rms / 32768.0, 1e-6))
    if rms_dbfs < -52.0:
        return False, f"low_rms_{rms_dbfs:.1f}dbfs"

    words = max(1, len((spoken_text or "").split()))
    dur = float(chunk.duration_sec)
    if dur < 0.08:
        return False, f"too_short_{dur:.2f}s"
    if words >= 4 and dur > max(8.0, words * 1.4):
        return False, f"runaway_duration_{dur:.1f}s_for_{words}w"
    # Catch hallucinated leading "uh/ah/sneeze/sigh" preambles on short utterances (e.g. 5 words in 3.1s).
    if 3 <= words <= 7 and dur > max(2.2, words * 0.52):
        return False, f"possible_noise_preamble_{dur:.2f}s_for_{words}w"
    # Catch rushed slur / skipped-word generations on longer lines.
    if words >= 10 and (words / dur) > 4.6:
        return False, f"rushed_speech_{words/dur:.2f}wps"
    return True, "ok"


def build_voice_map(
    segments: Sequence[Dict[str, Any]],
    default_voice: str = DEFAULT_QWEN_VOICE,
    cast_map: Optional[Dict[str, str]] = None,
    force_solo: bool = False,
) -> Dict[str, str]:
    """
    Resolves character/speaker names to valid Qwen3 preset speakers.
    - force_solo=True: every segment uses `default_voice`.
    - cast_map: explicit user mapping {"Character": "serena", ...}.
    - Remaining speakers rotate deterministically across the 9 Qwen presets.
    """
    narrator_voice = resolve_qwen_speaker(default_voice)
    if force_solo:
        return {"__solo__": narrator_voice}

    explicit: Dict[str, str] = {}
    if cast_map:
        for k, v in cast_map.items():
            explicit[k.strip().lower()] = resolve_qwen_speaker(v)

    resolved: Dict[str, str] = {}
    used_rotation = [v for v in ENGLISH_CAST_ROTATION if v != narrator_voice]
    rot_idx = 0

    for seg in segments:
        spk = str(seg.get("speaker") or "Narrator").strip()
        key = spk.lower()
        if key in resolved:
            continue
        if key in explicit:
            resolved[key] = explicit[key]
        elif key in ("narrator", "narration", ""):
            resolved[key] = narrator_voice
        else:
            resolved[key] = used_rotation[rot_idx % len(used_rotation)]
            rot_idx += 1

    return resolved


def load_cast_map(cast_map_path: Optional[Path]) -> Optional[Dict[str, str]]:
    if not cast_map_path:
        return None
    p = Path(cast_map_path)
    if not p.exists():
        raise FileNotFoundError(f"Cast map JSON not found: {p}")
    with open(p, "r", encoding="utf-8") as f:
        data = json.load(f)
    if not isinstance(data, dict):
        raise ValueError(f"Cast map JSON must be an object mapping speaker -> Qwen voice: {p}")
    return {str(k): str(v) for k, v in data.items()}


def synthesize_chapter_with_qwen(
    script_file: Path,
    chapter_num: int,
    output_dir: Path,
    adapter: Optional[QwenTTSAdapter] = None,
    default_voice: str = DEFAULT_QWEN_VOICE,
    language: str = "english",
    instruct: Optional[str] = None,
    cast_map: Optional[Dict[str, str]] = None,
    force_solo: bool = False,
    batch_size: int = 1,
    resume: bool = True,
    overwrite: bool = False,
    max_segment_chars: int = MAX_QWEN_SEGMENT_CHARS,
    enable_qa_retry: bool = True,
) -> Dict[str, Any]:
    """Synthesizes a single chapter script JSON into audio_chunks/*.wav with resume & QA retry."""
    script_path = Path(script_file).resolve()
    if not script_path.exists():
        raise FileNotFoundError(f"Script file not found: {script_path}")

    with open(script_path, "r", encoding="utf-8") as f:
        raw_segments = json.load(f)
    if not isinstance(raw_segments, list) or not raw_segments:
        raise ValueError(f"Script file must contain a non-empty JSON list: {script_path}")

    eff_lang = resolve_qwen_language(language)
    eff_voice = resolve_qwen_speaker(default_voice)
    voice_map = build_voice_map(
        raw_segments,
        default_voice=eff_voice,
        cast_map=cast_map,
        force_solo=force_solo,
    )

    out_dir = Path(output_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    own_adapter = adapter is None
    tts_adapter = adapter or QwenTTSAdapter(
        config={"default_instruct": instruct or DEFAULT_NARRATOR_INSTRUCT}
    )

    # Expand any oversized segments (> max_segment_chars) into safe sub-chunks for 6 GB VRAM.
    expanded_units: List[Dict[str, Any]] = []
    unit_seq = 0
    for idx, seg in enumerate(raw_segments, start=1):
        lit_text = str(seg.get("text") or "").strip()
        if not lit_text:
            continue
        sub_texts = split_text_for_qwen(lit_text, max_chars=max_segment_chars)
        base_pause = int(seg.get("pause_after_ms", 420))
        for s_pos, sub_lit in enumerate(sub_texts):
            unit_seq += 1
            is_last_sub = s_pos == len(sub_texts) - 1
            seg_type = str(seg.get("type") or "narration")
            spoken_src = expand_spoken_header(sub_lit, seg_type=seg_type)
            expanded_units.append({
                "index": unit_seq,
                "source_index": int(seg.get("index", idx)),
                "speaker": str(seg.get("speaker") or "Narrator").strip(),
                "literary_text": sub_lit,
                "spoken_text": normalize_speech_text(spoken_src, is_hindi=False) or spoken_src,
                "emotion": str(seg.get("emotion") or "neutral"),
                "delivery_style": str(seg.get("delivery_style") or seg_type),
                "intensity": str(seg.get("intensity") or "medium"),
                "instruct": seg.get("instruct"),
                "pause_after_ms": base_pause if is_last_sub else 240,
            })

    pending_reqs: List[CanonicalTTSRequest] = []
    pending_paths: List[Path] = []
    manifest_segments: List[Dict[str, Any]] = []
    skipped_count = 0

    for unit in expanded_units:
        seg_index = unit["index"]
        speaker = unit["speaker"]
        voice_id = (
            voice_map["__solo__"]
            if force_solo
            else voice_map.get(speaker.lower(), eff_voice)
        )
        wav_path = out_dir / f"c{chapter_num:03d}_s{seg_index:04d}_{_slugify_speaker(voice_id)}.wav"
        seg_instruct = unit["instruct"] or (instruct if speaker.lower() in ("narrator", "narration", "") else None)

        entry: Dict[str, Any] = {
            "index": seg_index,
            "source_index": unit["source_index"],
            "speaker": speaker,
            "voice_id": voice_id,
            "pause_after_ms": unit["pause_after_ms"],
            "audio_path": str(wav_path),
            "text_chars": len(unit["spoken_text"]),
        }
        manifest_segments.append(entry)

        if resume and not overwrite and _is_valid_wav(wav_path):
            skipped_count += 1
            entry["status"] = "RESUMED"
            continue

        req = CanonicalTTSRequest(
            segment_uid=f"c{chapter_num:03d}_s{seg_index:04d}",
            literary_text=unit["literary_text"],
            spoken_text=unit["spoken_text"],
            voice_id=voice_id,
            language=eff_lang,
            speaker=speaker,
            delivery_intent=DeliveryIntent(
                emotion=unit["emotion"],
                delivery_style=unit["delivery_style"],
                intensity=unit["intensity"],
                raw_style_descriptor=seg_instruct,
            ),
            pipeline_mode=TTSPipelineMode.LONG_FORM if force_solo else TTSPipelineMode.MULTI_CAST,
            chapter_num=chapter_num,
            suggested_pause_after_ms=unit["pause_after_ms"],
        )
        pending_reqs.append(req)
        pending_paths.append(wav_path)

    total_audio_sec = 0.0
    qa_retries = 0
    gen_start = time.time()

    def _save_with_qa(pos: int, chunk: SynthesizedAudioChunk) -> None:
        nonlocal total_audio_sec, qa_retries
        req = pending_reqs[pos]
        target_wav = pending_paths[pos]
        ok, reason = check_qwen_chunk_acoustic_qa(chunk, req.spoken_text)
        if not ok and enable_qa_retry:
            logger.warning(
                f"  [!] QA retry for {target_wav.name} (reason: {reason}) at batch_size=1..."
            )
            qa_retries += 1
            chunk = tts_adapter.synthesize_chunk(req)
            ok, reason = check_qwen_chunk_acoustic_qa(chunk, req.spoken_text)
        if not ok and enable_qa_retry:
            bad_path = target_wav.with_suffix(".failed.wav")
            _write_pcm16_wav(bad_path, chunk.pcm_bytes, chunk.sample_rate)
            raise RuntimeError(
                f"Segment '{req.segment_uid}' failed acoustic QA after retry ({reason}). Saved diagnostic: {bad_path}"
            )

        _write_pcm16_wav(target_wav, chunk.pcm_bytes, chunk.sample_rate)
        total_audio_sec += chunk.duration_sec
        logger.info(
            f"  [+] Saved {target_wav.name} ({chunk.duration_sec:.2f}s, voice={chunk.voice_id})"
        )

    if pending_reqs:
        logger.info(
            f"[*] Chapter {chapter_num}: synthesizing {len(pending_reqs)}/{len(manifest_segments)} "
            f"segments via Qwen3-TTS (batch_size={batch_size}, resumed={skipped_count})..."
        )
        tts_adapter.synthesize_batch(
            pending_reqs,
            batch_size=batch_size,
            on_chunk_done=_save_with_qa,
        )
    else:
        logger.info(
            f"[*] Chapter {chapter_num}: all {len(manifest_segments)} segments already rendered (resumed)."
        )

    gen_elapsed = time.time() - gen_start
    rtf = (gen_elapsed / total_audio_sec) if total_audio_sec > 0 else 0.0

    for entry in manifest_segments:
        if entry.get("status") != "RESUMED":
            entry["status"] = "COMPLETED" if _is_valid_wav(Path(entry["audio_path"])) else "MISSING"

    manifest = {
        "chapter_num": chapter_num,
        "backend": "qwen3",
        "model": tts_adapter.model_name,
        "language": eff_lang,
        "default_voice": eff_voice,
        "force_solo": force_solo,
        "voice_map": voice_map,
        "batch_size": batch_size,
        "total_segments": len(manifest_segments),
        "synthesized_now": len(pending_reqs),
        "resumed": skipped_count,
        "qa_retries": qa_retries,
        "generated_audio_sec": round(total_audio_sec, 2),
        "elapsed_sec": round(gen_elapsed, 2),
        "rtf": round(rtf, 2),
        "segments": manifest_segments,
    }
    manifest_path = out_dir / f"c{chapter_num:03d}_synthesis_manifest.json"
    with open(manifest_path, "w", encoding="utf-8") as f:
        json.dump(manifest, f, ensure_ascii=False, indent=2)

    if own_adapter:
        tts_adapter.unload()

    return manifest
