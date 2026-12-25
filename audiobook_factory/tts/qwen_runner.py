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

import hashlib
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
    build_qwen_instruct,
    resolve_qwen_language,
    resolve_qwen_speaker,
    sanitize_qwen_instruct,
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
                # Tier 3: hard word wrap, slicing only an unbroken token > max_chars.
                wrapped: List[str] = []
                for tok in sub.split():
                    if len(tok) > max_chars:
                        wrapped.extend(tok[i : i + max_chars] for i in range(0, len(tok), max_chars))
                    else:
                        wrapped.append(tok)
                result.extend(_pack(wrapped))
    return result


def _compute_segment_hash(
    spoken_text: str,
    voice_id: str,
    language: str,
    instruct: str,
    sampling_profile: Dict[str, Any],
) -> str:
    payload = json.dumps(
        {
            "t": spoken_text,
            "v": voice_id,
            "l": language,
            "i": instruct,
            "s": sampling_profile,
        },
        sort_keys=True,
        ensure_ascii=False,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def check_qwen_chunk_acoustic_qa(chunk: SynthesizedAudioChunk, spoken_text: str) -> Tuple[bool, str]:
    """
    Fast (<2ms) acoustic sanity gate tailored for neural TTS output:
    catches empty buffers, near-silent glitches, clipping, DC offset,
    rushed speech, slow drags, and runaway EOS babble loops.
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

    clip_count = int(np.sum(np.abs(arr) >= 32700.0))
    if clip_count >= max(10, int(0.002 * arr.size)):
        return False, f"clipping_{clip_count}_samples"

    dc_offset = abs(float(np.mean(arr)) / 32768.0)
    if dc_offset > 0.03:
        return False, f"dc_offset_{dc_offset:.3f}"

    words = max(1, len((spoken_text or "").split()))
    dur = float(chunk.duration_sec)
    if dur < 0.08:
        return False, f"too_short_{dur:.2f}s"
    if words >= 4 and dur > max(8.0, words * 1.4):
        return False, f"runaway_duration_{dur:.1f}s_for_{words}w"
    # Catch hallucinated leading "uh/ah/sneeze/sigh" preambles on short utterances (e.g. 5 words in 3.1s).
    # Allow extra time when the line contains intentional dramatic pauses (ellipses, dashes, multiple stops).
    if 3 <= words <= 7:
        pause_marks = len(re.findall(r"\.\.\.|…|—|--", spoken_text or "")) + max(
            0, len(re.findall(r"[.!?](?:\s|$)", spoken_text or "")) - 1
        )
        max_short_dur = max(2.2, words * 0.52) + pause_marks * 0.35
        if dur > max_short_dur:
            return False, f"possible_noise_preamble_{dur:.2f}s_for_{words}w"
    # Catch rushed slur / skipped-word generations.
    if words >= 8 and (words / dur) > 3.9:
        return False, f"rushed_speech_{words/dur:.2f}wps"
    # Catch abnormally slow dragged deliveries on medium/long lines.
    if words >= 15 and (words / dur) < 1.75:
        return False, f"slow_drag_{words/dur:.2f}wps"
    return True, "ok"


def build_voice_map(
    segments: Sequence[Dict[str, Any]],
    default_voice: str = DEFAULT_QWEN_VOICE,
    cast_map: Optional[Dict[str, str]] = None,
    force_solo: bool = False,
    existing_map: Optional[Dict[str, str]] = None,
) -> Dict[str, str]:
    """
    Resolves character/speaker names to valid Qwen3 preset speakers.
    - force_solo=True: every segment uses `default_voice`.
    - cast_map: explicit user mapping {"Character": "serena", ...}.
    - existing_map: previously assigned project-level voices (prevents cross-chapter swaps).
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
    persisted: Dict[str, str] = {}
    if existing_map:
        for k, v in existing_map.items():
            kl = k.strip().lower()
            if kl != "__solo__":
                try:
                    persisted[kl] = resolve_qwen_speaker(v)
                except ValueError:
                    pass
    used_rotation = [v for v in ENGLISH_CAST_ROTATION if v != narrator_voice]
    used_set = {v for k, v in persisted.items() if k not in ("narrator", "narration", "")}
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
        elif key in persisted:
            resolved[key] = persisted[key]
        else:
            # Prefer unused preset voices first before cycling.
            chosen = None
            for offset in range(len(used_rotation)):
                cand = used_rotation[(rot_idx + offset) % len(used_rotation)]
                if cand not in used_set:
                    chosen = cand
                    rot_idx = (rot_idx + offset + 1) % len(used_rotation)
                    break
            if chosen is None:
                chosen = used_rotation[rot_idx % len(used_rotation)]
                rot_idx += 1
            resolved[key] = chosen
            used_set.add(chosen)

    # Warn if explicit cast_map collides characters with narrator or each other.
    by_voice: Dict[str, List[str]] = {}
    for spk_key, v_id in resolved.items():
        if spk_key in ("narration", ""):
            continue
        by_voice.setdefault(v_id, []).append(spk_key)
    for v_id, spk_list in by_voice.items():
        if len(spk_list) > 1:
            logger.warning(
                f"  [!] Voice collision warning: speakers {spk_list} all map to Qwen3 voice '{v_id}'."
            )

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
    voice_map_path: Optional[Path] = None,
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

    existing_map: Optional[Dict[str, str]] = None
    if voice_map_path and Path(voice_map_path).exists() and not force_solo:
        try:
            loaded = json.loads(Path(voice_map_path).read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                existing_map = {str(k): str(v) for k, v in loaded.items()}
        except Exception:
            existing_map = None

    voice_map = build_voice_map(
        raw_segments,
        default_voice=eff_voice,
        cast_map=cast_map,
        force_solo=force_solo,
        existing_map=existing_map,
    )
    if voice_map_path and not force_solo:
        merged_map = dict(existing_map or {})
        merged_map.update(voice_map)
        vm_path = Path(voice_map_path)
        vm_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_vm = vm_path.with_suffix(".json.tmp")
        tmp_vm.write_text(json.dumps(merged_map, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp_vm.replace(vm_path)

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
            seg_raw_instruct = seg.get("instruct") or seg.get("style")
            if seg_raw_instruct:
                seg_raw_instruct = sanitize_qwen_instruct(str(seg_raw_instruct))
            expanded_units.append({
                "index": unit_seq,
                "source_index": int(seg.get("index", idx)),
                "speaker": str(seg.get("speaker") or "Narrator").strip(),
                "literary_text": sub_lit,
                "spoken_text": normalize_speech_text(spoken_src, is_hindi=False) or spoken_src,
                "emotion": str(seg.get("emotion") or "neutral"),
                "delivery_style": str(seg.get("delivery_style") or seg_type),
                "intensity": str(seg.get("intensity") or "medium"),
                "instruct": seg_raw_instruct or None,
                "pause_after_ms": base_pause if is_last_sub else 240,
            })

    # Load previous manifest entries for content-addressed resume validation.
    manifest_path = out_dir / f"c{chapter_num:03d}_synthesis_manifest.json"
    prev_entries_by_idx: Dict[int, Dict[str, Any]] = {}
    if resume and not overwrite and manifest_path.exists():
        try:
            prev_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            for pe in prev_manifest.get("segments", []):
                if isinstance(pe, dict) and pe.get("index") is not None:
                    prev_entries_by_idx[int(pe["index"])] = pe
        except Exception:
            prev_entries_by_idx = {}

    pending_reqs: List[CanonicalTTSRequest] = []
    pending_paths: List[Path] = []
    manifest_segments: List[Dict[str, Any]] = []
    skipped_count = 0

    for unit in expanded_units:
        seg_index = unit["index"]
        speaker = unit["speaker"]
        is_narr = speaker.lower() in ("narrator", "narration", "")
        voice_id = (
            voice_map["__solo__"]
            if force_solo
            else voice_map.get(speaker.lower(), eff_voice)
        )
        wav_path = out_dir / f"c{chapter_num:03d}_s{seg_index:04d}_{_slugify_speaker(voice_id)}.wav"
        seg_instruct = unit["instruct"] or (instruct if is_narr else None)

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
        eff_instruct = build_qwen_instruct(req, tts_adapter.default_instruct)
        sampling_prof = tts_adapter.get_sampling_profile(is_narrator=is_narr)
        seg_hash = _compute_segment_hash(
            spoken_text=unit["spoken_text"],
            voice_id=voice_id,
            language=eff_lang,
            instruct=eff_instruct,
            sampling_profile=sampling_prof,
        )

        entry: Dict[str, Any] = {
            "index": seg_index,
            "source_index": unit["source_index"],
            "speaker": speaker,
            "voice_id": voice_id,
            "pause_after_ms": unit["pause_after_ms"],
            "audio_path": str(wav_path),
            "text_chars": len(unit["spoken_text"]),
            "segment_hash": seg_hash,
        }
        manifest_segments.append(entry)

        can_resume = False
        if resume and not overwrite and _is_valid_wav(wav_path):
            prev_e = prev_entries_by_idx.get(seg_index)
            if prev_e and prev_e.get("segment_hash"):
                can_resume = prev_e.get("segment_hash") == seg_hash
                if not can_resume:
                    logger.info(
                        f"  [~] Content changed for {wav_path.name} (hash mismatch) — re-synthesizing."
                    )
            elif prev_e:
                # Legacy manifest without hash: resume only if voice & char length match.
                can_resume = (
                    prev_e.get("voice_id") == voice_id
                    and int(prev_e.get("text_chars", -1)) == len(unit["spoken_text"])
                )
            else:
                # Pre-existing WAV with no manifest record.
                can_resume = True

        if can_resume:
            skipped_count += 1
            entry["status"] = "RESUMED"
            continue

        pending_reqs.append(req)
        pending_paths.append(wav_path)

    total_audio_sec = 0.0
    qa_retries = 0
    gen_start = time.time()

    def _flush_manifest() -> Dict[str, Any]:
        gen_elapsed = time.time() - gen_start
        rtf_val = (gen_elapsed / total_audio_sec) if total_audio_sec > 0 else 0.0
        for entry in manifest_segments:
            if entry.get("status") != "RESUMED":
                entry["status"] = "COMPLETED" if _is_valid_wav(Path(entry["audio_path"])) else "MISSING"
        m_obj = {
            "schema_version": 2,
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
            "rtf": round(rtf_val, 2),
            "segments": manifest_segments,
        }
        tmp_mp = manifest_path.with_suffix(".json.tmp")
        with open(tmp_mp, "w", encoding="utf-8") as f:
            json.dump(m_obj, f, ensure_ascii=False, indent=2)
        tmp_mp.replace(manifest_path)
        return m_obj

    saved_since_flush = 0

    def _save_with_qa(pos: int, chunk: SynthesizedAudioChunk) -> None:
        nonlocal total_audio_sec, qa_retries, saved_since_flush
        req = pending_reqs[pos]
        target_wav = pending_paths[pos]
        ok, reason = check_qwen_chunk_acoustic_qa(chunk, req.spoken_text)
        if not ok and enable_qa_retry:
            logger.warning(
                f"  [!] QA retry for {target_wav.name} (reason: {reason}) at batch_size=1, seed_offset=1, temp-0.08..."
            )
            qa_retries += 1
            chunk = tts_adapter.synthesize_chunk(req, seed_offset=1, temperature_delta=-0.08)
            ok, reason = check_qwen_chunk_acoustic_qa(chunk, req.spoken_text)
        if not ok and enable_qa_retry:
            bad_path = target_wav.with_suffix(".failed.wav")
            _write_pcm16_wav(bad_path, chunk.pcm_bytes, chunk.sample_rate)
            raise RuntimeError(
                f"Segment '{req.segment_uid}' failed acoustic QA after retry ({reason}). Saved diagnostic: {bad_path}"
            )

        _write_pcm16_wav(target_wav, chunk.pcm_bytes, chunk.sample_rate)
        total_audio_sec += chunk.duration_sec
        saved_since_flush += 1
        if saved_since_flush >= 5:
            _flush_manifest()
            saved_since_flush = 0
        logger.info(
            f"  [+] Saved {target_wav.name} ({chunk.duration_sec:.2f}s, voice={chunk.voice_id})"
        )

    try:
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
    finally:
        # Always persist hashes for any WAVs rendered before an interruption or QA abort.
        manifest = _flush_manifest()

    if own_adapter:
        tts_adapter.unload()

    return manifest
