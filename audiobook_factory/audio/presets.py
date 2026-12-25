#!/usr/bin/env python3
"""
Audiobook Studio - Room 5 Broadcast Vocal Mastering Presets.
============================================================
Pure FFmpeg + NumPy mastering chains (zero pedalboard/pyloudnorm dependency)
tailored specifically to polish raw neural TTS (Qwen3-TTS / Gemini TTS) into
warm, fatigue-free, Audible/EBU R128 broadcast audio.

Presets:
- clean:        Transparent normalization (-19.0 LUFS / -1.5 dBTP), minimal EQ.
- warm:         Warm Audible Studio (-19.0 LUFS / -1.5 dBTP), body warmth, mud cut,
                gentle presence + air, de-ess, smooth compression, -62 dBFS room tone.
- podcast:      Punchy Broadcast (-16.0 LUFS / -1.0 dBTP), tighter dynamics & presence.
- studio_clear: De-AI'd Podcast-Clear SM7B curve (-16.5 LUFS / -1.5 dBTP), cuts boxy
                280/520Hz & metallic 6.8kHz vocoder sheen, 3.6kHz clarity, silent booth.
- clear_cast:   Multi-Voice Non-Native English Clarity (-16.5 LUFS / -1.5 dBTP): tight
                RMS leveling, turn-aware pauses, subtle mono-safe cast panning, 2.2/4.1kHz
                articulation lift, 6.8kHz vocoder notch, tiny booth reflection glue,
                and -65 dBFS studio air (no digital black holes).
- audible_warm: Warm Human Audiobook (-17.5 LUFS / -1.5 dBTP, natural 1.0x speed):
                real chest warmth (145Hz), gentle diction lift (2.9kHz), AI harshness/fizz
                cuts (5.4/7.2kHz), subtle tube/tape preamp warmth (2nd/3rd harmonics),
                diffuse velvet micro-booth IR (zero comb-filter aecho), tight ±8.5dB
                voice leveling, mono-safe cast pan, and -64 dBFS warm studio air.
"""

from __future__ import annotations

import json
import math
import re
import subprocess
import wave
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import numpy as np

from audiobook_factory.audio_utils import DEFAULT_FFMPEG_TIMEOUT, get_ffmpeg
from audiobook_factory.logger import logger
from audiobook_factory.tts.dsp.editorial import (
    HannFadeProcessor,
    NetSilenceProcessor,
)


@dataclass(frozen=True)
class MasteringPreset:
    name: str
    description: str
    target_lufs: float
    true_peak_dbtp: float
    target_lra: float
    eq_and_dynamics: str
    room_tone_dbfs: Optional[float]  # None disables room tone bed
    head_pad_sec: float = 0.50
    tail_pad_sec: float = 1.50
    limiter_ceiling_db: float = -1.6
    max_chunk_gain_db: float = 4.5
    spatial_cast_pan: bool = False
    trim_excess_head_ms: Optional[int] = None
    min_tail_pad_ms: int = 20
    analog_warmth: float = 0.0        # 0.0 off; ~0.18 gentle tube/tape harmonic blend
    booth_reverb_wet: float = 0.0     # 0.0 off; ~0.032 smooth diffuse micro-booth IR (no aecho comb)
    narrator_max_chunk_gain_db: float = 3.5
    dialogue_max_chunk_gain_db: float = 5.0


MASTERING_PRESETS: Dict[str, MasteringPreset] = {
    "clean": MasteringPreset(
        name="clean",
        description="Transparent loudness normalization (-19 LUFS / -1.5 dBTP), minimal EQ.",
        target_lufs=-19.0,
        true_peak_dbtp=-1.5,
        target_lra=7.0,
        eq_and_dynamics="highpass=f=70",
        room_tone_dbfs=None,
        head_pad_sec=0.40,
        tail_pad_sec=1.20,
        limiter_ceiling_db=-1.6,
        min_tail_pad_ms=45,
    ),
    "warm": MasteringPreset(
        name="warm",
        description="Warm Audible Studio (-19 LUFS / -1.5 dBTP) with body warmth, de-ess, smooth compression & -62 dBFS room tone.",
        target_lufs=-19.0,
        true_peak_dbtp=-1.5,
        target_lra=7.0,
        eq_and_dynamics=(
            "highpass=f=75,"
            "equalizer=f=165:width_type=q:w=1.1:g=2.0,"
            "equalizer=f=320:width_type=q:w=1.4:g=-1.5,"
            "equalizer=f=3200:width_type=q:w=1.2:g=1.5,"
            "highshelf=f=9500:g=1.0,"
            "deesser=i=0.08:m=0.35:f=0.48:s=o,"
            "acompressor=threshold=-20dB:ratio=2.0:attack=22:release=160:makeup=1.5:knee=6"
        ),
        room_tone_dbfs=-62.0,
        head_pad_sec=0.60,
        tail_pad_sec=2.00,
        limiter_ceiling_db=-1.6,
        min_tail_pad_ms=45,
    ),
    "podcast": MasteringPreset(
        name="podcast",
        description="Punchy Broadcast (-16 LUFS / -1.0 dBTP) with presence boost & tighter dynamics.",
        target_lufs=-16.0,
        true_peak_dbtp=-1.0,
        target_lra=6.0,
        eq_and_dynamics=(
            "highpass=f=80,"
            "equalizer=f=150:width_type=q:w=1.1:g=1.5,"
            "equalizer=f=350:width_type=q:w=1.4:g=-1.8,"
            "equalizer=f=3500:width_type=q:w=1.2:g=2.5,"
            "deesser=i=0.10:m=0.40:f=0.50:s=o,"
            "acompressor=threshold=-18dB:ratio=2.6:attack=16:release=130:makeup=2.0:knee=5"
        ),
        room_tone_dbfs=-64.0,
        head_pad_sec=0.35,
        tail_pad_sec=1.00,
        limiter_ceiling_db=-1.1,
        min_tail_pad_ms=45,
    ),
    "studio_clear": MasteringPreset(
        name="studio_clear",
        description=(
            "De-AI'd Podcast-Clear SM7B curve (-16.5 LUFS / -1.5 dBTP): cuts boxy 280/520Hz & "
            "metallic 6.8kHz vocoder sheen, adds 3.6kHz consonant clarity, gentle 1.9:1 optical dynamics, near-silent booth."
        ),
        target_lufs=-16.5,
        true_peak_dbtp=-1.5,
        target_lra=6.5,
        eq_and_dynamics=(
            "highpass=f=85,"
            "equalizer=f=280:width_type=q:w=1.6:g=-2.2,"
            "equalizer=f=520:width_type=q:w=2.2:g=-1.2,"
            "equalizer=f=3600:width_type=q:w=1.05:g=2.4,"
            "equalizer=f=6800:width_type=q:w=2.2:g=-1.8,"
            "highshelf=f=11000:g=1.2,"
            "deesser=i=0.10:m=0.35:f=0.46:s=o,"
            "acompressor=threshold=-22dB:ratio=1.8:attack=26:release=170:makeup=1.0:knee=8"
        ),
        room_tone_dbfs=None,
        head_pad_sec=0.40,
        tail_pad_sec=1.40,
        limiter_ceiling_db=-1.6,
        min_tail_pad_ms=45,
    ),
    "clear_cast": MasteringPreset(
        name="clear_cast",
        description=(
            "Multi-Voice Clarity & Natural Dialogue Glue (-17.5 LUFS / -1.5 dBTP): non-native English "
            "2.2/4.1kHz articulation EQ, 6.8kHz vocoder notch, diffuse micro-booth IR glue (zero aecho comb), "
            "role-aware voice leveling, subtle stereo cast panning, and -65 dBFS post-comp studio air."
        ),
        target_lufs=-17.5,
        true_peak_dbtp=-1.5,
        target_lra=6.5,
        eq_and_dynamics=(
            "highpass=f=85,"
            "equalizer=f=270:width_type=q:w=1.5:g=-2.2,"
            "equalizer=f=500:width_type=q:w=2.0:g=-1.2,"
            "equalizer=f=2200:width_type=q:w=1.1:g=1.0,"
            "equalizer=f=4100:width_type=q:w=1.15:g=1.4,"
            "equalizer=f=6800:width_type=q:w=2.4:g=-2.0,"
            "highshelf=f=11000:g=0.7,"
            "deesser=i=0.12:m=0.38:f=0.47:s=o,"
            "acompressor=threshold=-21dB:ratio=1.65:attack=28:release=175:makeup=1.0:knee=8"
        ),
        room_tone_dbfs=-65.0,
        head_pad_sec=0.45,
        tail_pad_sec=1.50,
        limiter_ceiling_db=-1.6,
        max_chunk_gain_db=8.5,
        spatial_cast_pan=True,
        trim_excess_head_ms=30,
        min_tail_pad_ms=45,
        booth_reverb_wet=0.026,
        narrator_max_chunk_gain_db=3.5,
        dialogue_max_chunk_gain_db=5.0,
    ),
    "audible_warm": MasteringPreset(
        name="audible_warm",
        description=(
            "Warm Human Audiobook (-17.5 LUFS / -1.5 dBTP, natural 1.0x speed): chest warmth (145Hz), "
            "gentle clear diction (2.9kHz), de-AI edge cuts (5.4/7.2kHz), subtle tube/tape harmonic "
            "warmth, diffuse micro-booth IR (zero metallic comb filter), role-aware leveling & -64 dBFS post-comp air."
        ),
        target_lufs=-17.5,
        true_peak_dbtp=-1.5,
        target_lra=7.0,
        eq_and_dynamics=(
            "highpass=f=70,"
            "equalizer=f=145:width_type=q:w=1.0:g=1.6,"
            "equalizer=f=295:width_type=q:w=1.6:g=-1.3,"
            "equalizer=f=2900:width_type=q:w=1.1:g=1.2,"
            "equalizer=f=5400:width_type=q:w=2.0:g=-1.5,"
            "equalizer=f=7200:width_type=q:w=2.4:g=-1.8,"
            "highshelf=f=11000:g=0.7,"
            "deesser=i=0.10:m=0.35:f=0.47:s=o,"
            "acompressor=threshold=-21dB:ratio=1.55:attack=32:release=190:makeup=1.0:knee=8"
        ),
        room_tone_dbfs=-64.0,
        head_pad_sec=0.50,
        tail_pad_sec=1.60,
        limiter_ceiling_db=-1.6,
        max_chunk_gain_db=8.5,
        spatial_cast_pan=True,
        trim_excess_head_ms=30,
        min_tail_pad_ms=45,
        analog_warmth=0.18,
        booth_reverb_wet=0.032,
        narrator_max_chunk_gain_db=3.5,
        dialogue_max_chunk_gain_db=5.0,
    ),
}


def get_mastering_preset(name: str = "warm") -> MasteringPreset:
    key = (name or "warm").strip().lower()
    if key not in MASTERING_PRESETS:
        raise ValueError(
            f"Unknown mastering preset '{name}'. Valid presets: {', '.join(MASTERING_PRESETS)}"
        )
    return MASTERING_PRESETS[key]


def _read_wav_float32_mono(path: Path) -> Tuple[np.ndarray, int]:
    """Reads any WAV (including FFmpeg 24-bit WAVE_FORMAT_EXTENSIBLE 65534) natively into mono float32."""
    try:
        import soundfile as sf

        arr, sr = sf.read(str(path), dtype="float32", always_2d=True)
        mono = arr.mean(axis=1).astype(np.float32, copy=False)
        return mono, int(sr)
    except Exception:
        pass

    with wave.open(str(path), "rb") as wf:
        sr = wf.getframerate()
        ch = wf.getnchannels()
        sw = wf.getsampwidth()
        raw = wf.readframes(wf.getnframes())

    if sw == 2:
        arr = np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32768.0
    elif sw == 3:
        b = np.frombuffer(raw, dtype=np.uint8).reshape(-1, 3)
        pad = np.pad(b, ((0, 0), (1, 0)), mode="constant")
        arr = (pad.view("<i4").flatten() >> 8).astype(np.float32) / 8388608.0
    elif sw == 4:
        arr = np.frombuffer(raw, dtype=np.float32)
    else:
        raise ValueError(f"Unsupported sample width {sw} in {path}")

    if ch > 1:
        arr = arr.reshape(-1, ch).mean(axis=1)
    return arr.astype(np.float32, copy=False), sr


def _read_wav_pcm16_mono(path: Path) -> Tuple[bytes, int]:
    """Backward-compatible mono int16 PCM reader."""
    arr, sr = _read_wav_float32_mono(path)
    pcm16 = (np.clip(arr, -1.0, 1.0) * 32767.0).astype("<i2").tobytes()
    return pcm16, sr


def _float_to_pcm16_bytes(arr: np.ndarray) -> bytes:
    return (np.clip(arr, -1.0, 1.0) * 32767.0).astype("<i2").tobytes()


def _level_segment_rms_float32(
    arr: np.ndarray,
    target_rms_dbfs: float,
    max_gain_db: float = 4.5,
) -> np.ndarray:
    """Float32 bounded active-RMS leveling (zero intermediate int16 quantization)."""
    if arr.size < 200:
        return arr
    active = arr[np.abs(arr) > 10.0 ** (-45.0 / 20.0)]
    if active.size < 200:
        return arr
    cur_rms = float(np.sqrt(np.mean(active ** 2)))
    if cur_rms < 1e-5:
        return arr
    cur_db = 20.0 * math.log10(cur_rms)
    gain_db = max(-max_gain_db, min(max_gain_db, target_rms_dbfs - cur_db))
    peak = float(np.max(np.abs(arr)))
    if peak > 1e-5:
        headroom_db = -1.0 - (20.0 * math.log10(peak))
        gain_db = min(gain_db, headroom_db)
    if abs(gain_db) < 0.25:
        return arr
    gain = float(10.0 ** (gain_db / 20.0))
    return np.clip(arr * gain, -1.0, 1.0).astype(np.float32, copy=False)


def _apply_hann_fades_float32(
    arr: np.ndarray,
    sample_rate: int,
    fade_in_ms: float = 12.0,
    fade_out_ms: float = 18.0,
) -> np.ndarray:
    if arr.size < 50:
        return arr
    out = arr.astype(np.float32, copy=True)
    in_len = min(int(sample_rate * (fade_in_ms / 1000.0)), out.size // 2)
    out_len = min(int(sample_rate * (fade_out_ms / 1000.0)), out.size // 2)
    if in_len > 0:
        t_in = np.arange(in_len, dtype=np.float32) / float(in_len)
        out[:in_len] *= 0.5 * (1.0 - np.cos(np.pi * t_in))
    if out_len > 0:
        t_out = np.arange(out_len, dtype=np.float32) / float(out_len)
        out[-out_len:] *= 0.5 * (1.0 + np.cos(np.pi * t_out))
    return out


def _apply_constant_power_pan_float32(arr: np.ndarray, pan: float) -> np.ndarray:
    """Converts mono float32 array to (N, 2) stereo float32 using constant-power pan [-1, +1]."""
    p = max(-1.0, min(1.0, float(pan)))
    angle = (p + 1.0) * (math.pi / 4.0)
    scale = math.sqrt(2.0)
    left = np.clip(arr * (math.cos(angle) * scale), -1.0, 1.0)
    right = np.clip(arr * (math.sin(angle) * scale), -1.0, 1.0)
    return np.column_stack((left, right)).astype(np.float32, copy=False)


def _generate_room_tone_float32(length: int, room_tone_dbfs: float, seed: int = 42) -> np.ndarray:
    rng = np.random.default_rng(seed)
    white = rng.standard_normal(length).astype(np.float32)
    alpha = 0.08
    try:
        from scipy.signal import lfilter

        tone = lfilter([alpha], [1.0, -(1.0 - alpha)], white).astype(np.float32)
    except Exception:
        tone = white
    rms = float(np.sqrt(np.mean(tone ** 2))) or 1.0
    target_rms = 10.0 ** (room_tone_dbfs / 20.0)
    return (tone * (target_rms / rms)).astype(np.float32, copy=False)


def _write_wav_24bit(output_wav: Path, arr: np.ndarray, sample_rate: int, num_channels: int) -> None:
    """Atomically writes float32 audio (shape N or N×C) as 24-bit PCM WAV (16-bit wave fallback)."""
    output_wav = Path(output_wav).resolve()
    output_wav.parent.mkdir(parents=True, exist_ok=True)
    tmp_wav = output_wav.with_suffix(".wav.tmp")
    clipped = np.clip(arr, -1.0, 1.0)
    try:
        import soundfile as sf

        data_2d = clipped.reshape(-1, num_channels) if num_channels > 1 and clipped.ndim == 1 else clipped
        sf.write(str(tmp_wav), data_2d, sample_rate, subtype="PCM_24", format="WAV")
    except Exception:
        pcm = (clipped * 32767.0).astype("<i2").tobytes()
        with wave.open(str(tmp_wav), "wb") as wf:
            wf.setnchannels(num_channels)
            wf.setsampwidth(2)
            wf.setframerate(sample_rate)
            wf.writeframes(pcm)
    tmp_wav.replace(output_wav)


def _level_segment_rms_bounded(
    pcm_bytes: bytes,
    target_rms_dbfs: float,
    max_gain_db: float = 4.5,
) -> bytes:
    """
    Gently levels an individual chunk toward target_rms_dbfs (clamped to +/- max_gain_db
    and peak-safe at -1.0 dBFS) to eliminate jarring volume jumps between TTS chunks.
    """
    if not pcm_bytes:
        return pcm_bytes
    arr = np.frombuffer(pcm_bytes, dtype="<i2").astype(np.float32) / 32768.0
    # Compute active-sample RMS above -45 dBFS so trailing pauses don't skew chunk loudness.
    active = arr[np.abs(arr) > 10.0 ** (-45.0 / 20.0)]
    if active.size < 200:
        return pcm_bytes
    cur_rms = float(np.sqrt(np.mean(active ** 2)))
    if cur_rms < 1e-5:
        return pcm_bytes
    cur_db = 20.0 * math.log10(cur_rms)
    gain_db = max(-max_gain_db, min(max_gain_db, target_rms_dbfs - cur_db))
    peak = float(np.max(np.abs(arr)))
    if peak > 1e-5:
        headroom_db = -1.0 - (20.0 * math.log10(peak))
        gain_db = min(gain_db, headroom_db)
    if abs(gain_db) < 0.25:
        return pcm_bytes
    gain = 10.0 ** (gain_db / 20.0)
    return (np.clip(arr * gain, -1.0, 1.0) * 32767.0).astype("<i2").tobytes()


def _trim_excess_head_silence(pcm_bytes: bytes, sample_rate: int, keep_head_ms: int = 30, trigger_ms: int = 55) -> bytes:
    """Trims bloated leading digital silence down to keep_head_ms without clipping consonant onset."""
    if not pcm_bytes:
        return pcm_bytes
    head_ms = NetSilenceProcessor.measure_head_margin_ms(pcm_bytes, sample_rate=sample_rate)
    if head_ms <= trigger_ms:
        return pcm_bytes
    trim_samples = int(sample_rate * ((head_ms - keep_head_ms) / 1000.0))
    trim_bytes = trim_samples * 2
    if trim_bytes <= 0 or trim_bytes >= len(pcm_bytes) - 400:
        return pcm_bytes
    return pcm_bytes[trim_bytes:]


def _build_cast_pan_map(speakers: Optional[Sequence[str]], max_pan: float = 0.14) -> Dict[str, float]:
    """
    Assigns subtle, mono-compatible stereo pan offsets (-max_pan..+max_pan) to non-narrator
    speakers so multi-voice dialogue separates cleanly on headphones without feeling gimmicky.
    """
    if not speakers:
        return {}
    offsets = (max_pan * 0.85, -max_pan * 0.72, max_pan, -max_pan, max_pan * 0.55, -max_pan * 0.55)
    pan_map: Dict[str, float] = {}
    idx = 0
    for spk in speakers:
        key = (spk or "narrator").strip().lower()
        if key in pan_map:
            continue
        if key in ("narrator", "narration", ""):
            pan_map[key] = 0.0
        else:
            pan_map[key] = offsets[idx % len(offsets)]
            idx += 1
    return pan_map


def _apply_constant_power_pan(pcm_bytes: bytes, pan: float) -> bytes:
    """Converts mono int16 PCM bytes to interleaved stereo int16 PCM using constant-power pan [-1, +1]."""
    arr = np.frombuffer(pcm_bytes, dtype="<i2").astype(np.float32) / 32768.0
    p = max(-1.0, min(1.0, float(pan)))
    angle = (p + 1.0) * (math.pi / 4.0)
    left = arr * math.cos(angle) * math.sqrt(2.0)
    right = arr * math.sin(angle) * math.sqrt(2.0)
    stereo = np.empty(arr.size * 2, dtype=np.float32)
    stereo[0::2] = np.clip(left, -1.0, 1.0)
    stereo[1::2] = np.clip(right, -1.0, 1.0)
    return (stereo * 32767.0).astype("<i2").tobytes()


def _apply_analog_warmth(arr: np.ndarray, mix: float = 0.18, drive: float = 1.4, bias: float = 0.045) -> np.ndarray:
    """
    Applies subtle asymmetric tube/tape-style soft saturation (2nd & 3rd harmonics)
    to round off sterile neural-vocoder edges without audible distortion.
    """
    if mix <= 0.0:
        return arr
    dry = arr.astype(np.float32, copy=False)
    dc = math.tanh(drive * bias)
    norm = math.tanh(drive * (1.0 + bias)) - dc
    if norm <= 1e-6:
        return dry
    wet = (np.tanh(drive * (dry + bias)) - dc) / norm
    # Remove any tiny DC shift introduced by the asymmetric even-harmonic bias.
    wet = wet - float(np.mean(wet))
    return np.clip((1.0 - mix) * dry + mix * wet, -1.0, 1.0)


def _apply_diffuse_booth_ir(
    arr: np.ndarray,
    sample_rate: int,
    num_channels: int,
    wet: float = 0.032,
    rt60_sec: float = 0.095,
) -> np.ndarray:
    """
    Convolves speech with a short, warm, low-passed diffuse vocal-booth impulse response
    (replacing metallic discrete-delay comb filters like `aecho`).
    """
    if wet <= 0.0 or arr.size == 0:
        return arr
    from scipy.signal import fftconvolve, lfilter

    ir_len = max(64, int(sample_rate * rt60_sec))
    t = np.arange(ir_len, dtype=np.float32) / float(sample_rate)
    # Smooth exponential decay (-60 dB at rt60_sec) with a tiny 2ms pre-delay fade-in.
    env = np.exp(-6.9078 * t / max(rt60_sec, 0.02))
    fade_in = min(ir_len, max(8, int(sample_rate * 0.002)))
    env[:fade_in] *= np.linspace(0.0, 1.0, fade_in, dtype=np.float32)

    # Low-pass the IR (~3.2 kHz warmth cutoff) so room glue adds body, never splash/hiss.
    cutoff_hz = 3200.0
    alpha = min(0.95, max(0.05, 1.0 - math.exp(-2.0 * math.pi * cutoff_hz / float(sample_rate))))

    def _make_ir(seed: int) -> np.ndarray:
        rng = np.random.default_rng(seed)
        noise = rng.standard_normal(ir_len).astype(np.float32)
        ir = lfilter([alpha], [1.0, -(1.0 - alpha)], noise * env).astype(np.float32)
        ir_energy = float(np.sqrt(np.sum(ir ** 2))) + 1e-8
        return ir / ir_energy

    if num_channels == 2:
        st = arr.reshape(-1, 2)
        left_wet = fftconvolve(st[:, 0], _make_ir(101), mode="full")[: st.shape[0]]
        right_wet = fftconvolve(st[:, 1], _make_ir(202), mode="full")[: st.shape[0]]
        out = np.empty_like(st)
        out[:, 0] = (1.0 - wet) * st[:, 0] + wet * left_wet
        out[:, 1] = (1.0 - wet) * st[:, 1] + wet * right_wet
        return np.clip(out.reshape(-1), -1.0, 1.0)

    mono_wet = fftconvolve(arr, _make_ir(101), mode="full")[: arr.shape[0]]
    return np.clip((1.0 - wet) * arr + wet * mono_wet, -1.0, 1.0)


def stitch_chapter_premaster(
    segment_paths: Sequence[Path],
    output_wav: Path,
    pauses_after_ms: Optional[Sequence[int]] = None,
    head_pad_sec: float = 0.60,
    tail_pad_sec: float = 2.00,
    room_tone_dbfs: Optional[float] = -62.0,
    compact_internal_silences: bool = True,
    level_inter_chunk_rms: bool = True,
    max_chunk_gain_db: float = 4.5,
    speakers: Optional[Sequence[str]] = None,
    spatial_cast_pan: bool = False,
    trim_excess_head_ms: Optional[int] = None,
    min_tail_pad_ms: int = 45,
    analog_warmth: float = 0.0,
    booth_reverb_wet: float = 0.0,
    narrator_max_chunk_gain_db: Optional[float] = None,
    dialogue_max_chunk_gain_db: Optional[float] = None,
    embed_room_tone: bool = True,
) -> Tuple[Path, float]:
    """
    Stitches raw mono WAV segments in full float32 precision into a 24-bit pre-master WAV using:
    - Optional excess leading-silence trimming (>55ms -> 30ms)
    - Intra-chunk dead-air compaction (>480ms -> 320ms, -48 dBFS whisper-safe floor)
    - Role-aware bounded inter-chunk active-RMS leveling (preserves natural whisper/shout LRA)
    - Turn-aware minimum pause floor across speaker transitions
    - Consonant-safe tail protection (>=45ms) + Hann micro-fades (12ms in / 18ms out)
    - Optional subtle mono-compatible stereo speaker panning (when >1 speaker)
    - Optional analog warmth + diffuse micro-booth IR
    - Optional shaped comfort room tone floor (set embed_room_tone=False to inject post-compression)
    """
    if not segment_paths:
        raise ValueError("Cannot stitch empty segment list.")

    raw_items: List[Tuple[np.ndarray, int]] = []
    target_sr: Optional[int] = None
    active_rms_dbs: List[float] = []

    for seg_path in segment_paths:
        arr, sr = _read_wav_float32_mono(Path(seg_path))
        if target_sr is None:
            target_sr = sr
        elif sr != target_sr:
            raise ValueError(
                f"Sample rate mismatch in {seg_path}: expected {target_sr} Hz, got {sr} Hz."
            )
        pcm_probe = _float_to_pcm16_bytes(arr)
        if trim_excess_head_ms is not None:
            head_ms = NetSilenceProcessor.measure_head_margin_ms(pcm_probe, sample_rate=sr)
            if head_ms > 55:
                trim_samples = int(sr * ((head_ms - trim_excess_head_ms) / 1000.0))
                if 0 < trim_samples < arr.size - 200:
                    arr = arr[trim_samples:]
                    pcm_probe = _float_to_pcm16_bytes(arr)
        if compact_internal_silences:
            compacted = NetSilenceProcessor.compress_intra_chunk_silences(
                pcm_probe, sample_rate=sr, max_silence_ms=480, target_silence_ms=320, silence_threshold_db=-48.0
            )
            if len(compacted) != len(pcm_probe):
                arr = np.frombuffer(compacted, dtype="<i2").astype(np.float32) / 32768.0
        active = arr[np.abs(arr) > 10.0 ** (-45.0 / 20.0)]
        if active.size >= 200:
            active_rms_dbs.append(20.0 * math.log10(max(float(np.sqrt(np.mean(active ** 2))), 1e-5)))
        raw_items.append((arr, sr))

    target_chunk_rms_db: Optional[float] = (
        float(np.median(active_rms_dbs))
        if (level_inter_chunk_rms and len(active_rms_dbs) >= 2)
        else None
    )

    pan_map = _build_cast_pan_map(speakers) if (spatial_cast_pan and speakers) else {}
    use_stereo = len(pan_map) > 1
    num_channels = 2 if use_stereo else 1

    blocks: List[np.ndarray] = []
    prev_tail_ms = 0.0

    def _zeros(num_samples: int) -> np.ndarray:
        return np.zeros((num_samples, 2), dtype=np.float32) if use_stereo else np.zeros(num_samples, dtype=np.float32)

    for idx, (arr, sr) in enumerate(raw_items):
        cur_spk_raw = (speakers[idx] or "narrator").strip().lower() if speakers and idx < len(speakers) else "narrator"
        is_narr = cur_spk_raw in ("narrator", "narration", "")
        if target_chunk_rms_db is not None:
            eff_max_gain = (
                narrator_max_chunk_gain_db
                if (is_narr and narrator_max_chunk_gain_db is not None)
                else (
                    dialogue_max_chunk_gain_db
                    if (not is_narr and dialogue_max_chunk_gain_db is not None)
                    else max_chunk_gain_db
                )
            )
            arr = _level_segment_rms_float32(arr, target_rms_dbfs=target_chunk_rms_db, max_gain_db=eff_max_gain)

        pcm_probe = _float_to_pcm16_bytes(arr)
        head_ms = NetSilenceProcessor.measure_head_margin_ms(pcm_probe, sample_rate=sr)
        tail_ms = NetSilenceProcessor.measure_tail_decay_ms(pcm_probe, sample_rate=sr)
        if idx == 0:
            if head_pad_sec > 0:
                blocks.append(_zeros(int(sr * head_pad_sec)))
        else:
            desired_pause_ms = (
                int(pauses_after_ms[idx - 1])
                if pauses_after_ms and idx - 1 < len(pauses_after_ms)
                else 420
            )
            # Turn-aware conversational pause floors prevent speaker-switch collisions.
            if speakers and idx < len(speakers):
                prev_spk = (speakers[idx - 1] or "narrator").strip().lower()
                if prev_spk != cur_spk_raw:
                    if prev_spk in ("narrator", "narration") or cur_spk_raw in ("narrator", "narration"):
                        desired_pause_ms = max(desired_pause_ms, 260)
                    else:
                        desired_pause_ms = max(desired_pause_ms, 400)
            net_ms = NetSilenceProcessor.calculate_net_silence_ms(
                target_pause_ms=desired_pause_ms,
                tail_decay_ms=prev_tail_ms,
                head_margin_ms=head_ms,
                min_injected_ms=130,
            )
            blocks.append(_zeros(int(sr * (net_ms / 1000.0))))

        # Protect crisp final consonants when a TTS chunk ends tightly so 18ms fade-out never clips decay.
        if tail_ms < min_tail_pad_ms:
            pad_ms = max(45, min_tail_pad_ms)
            arr = np.concatenate((arr, np.zeros(int(sr * (pad_ms / 1000.0)), dtype=np.float32)))
            tail_ms += pad_ms

        faded = _apply_hann_fades_float32(arr, sample_rate=sr)
        if use_stereo:
            faded = _apply_constant_power_pan_float32(faded, pan_map.get(cur_spk_raw, 0.0))
        blocks.append(faded)
        prev_tail_ms = tail_ms

    assert target_sr is not None
    if tail_pad_sec > 0:
        blocks.append(_zeros(int(target_sr * tail_pad_sec)))

    full_arr = np.concatenate(blocks, axis=0) if blocks else _zeros(0)

    # Optional analog tube/tape warmth + diffuse micro-booth IR in float32.
    if analog_warmth > 0.0 or booth_reverb_wet > 0.0:
        flat = full_arr.reshape(-1)
        if analog_warmth > 0.0:
            flat = _apply_analog_warmth(flat, mix=analog_warmth)
        if booth_reverb_wet > 0.0:
            try:
                flat = _apply_diffuse_booth_ir(flat, sample_rate=target_sr, num_channels=num_channels, wet=booth_reverb_wet)
            except Exception as e:
                logger.warning(f"[!] Diffuse booth IR skipped: {e}")
        full_arr = flat.reshape(full_arr.shape)

    # Optional pre-master comfort room tone (disabled when cmd_master injects post-compression).
    if embed_room_tone and room_tone_dbfs is not None:
        flat = full_arr.reshape(-1)
        tone = _generate_room_tone_float32(flat.size, room_tone_dbfs=room_tone_dbfs)
        full_arr = np.clip(flat + tone, -1.0, 1.0).reshape(full_arr.shape)

    _write_wav_24bit(output_wav, full_arr, sample_rate=target_sr, num_channels=num_channels)
    num_frames = int(full_arr.shape[0])
    dur_sec = num_frames / float(target_sr)
    return Path(output_wav).resolve(), round(dur_sec, 3)


def _extract_loudnorm_json(stderr_text: str) -> Dict[str, Any]:
    match = re.search(r"\{[\s\S]*?\"input_i\"[\s\S]*?\}", stderr_text)
    if not match:
        return {}
    try:
        return json.loads(match.group(0))
    except json.JSONDecodeError:
        return {}


def measure_loudness_ebur128(audio_file: Path, ffmpeg_bin: Optional[str] = None) -> Dict[str, Optional[float]]:
    """Measures integrated LUFS, True Peak dBTP, and LRA using FFmpeg ebur128."""
    ffmpeg = ffmpeg_bin or get_ffmpeg()
    cmd = [
        ffmpeg, "-y",
        "-i", str(audio_file),
        "-af", "ebur128=peak=true",
        "-f", "null", "-",
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, errors="ignore", timeout=DEFAULT_FFMPEG_TIMEOUT)
    err = proc.stderr or ""
    i_m = re.search(r"Integrated loudness:\s+I:\s+([-\d.]+)\s+LUFS", err)
    lra_m = re.search(r"Loudness range:\s+LRA:\s+([-\d.]+)\s+LU", err)
    tp_m = re.search(r"True peak:\s+Peak:\s+([-\d.]+)\s+dBFS", err)
    if i_m:
        return {
            "integrated_lufs": float(i_m.group(1)),
            "true_peak_dbtp": float(tp_m.group(1)) if tp_m else None,
            "lra": float(lra_m.group(1)) if lra_m else None,
        }
    return {"integrated_lufs": None, "true_peak_dbtp": None, "lra": None}


def _apply_post_master_room_tone(wav_path: Path, room_tone_dbfs: float) -> None:
    """Mixes warm studio air AFTER compression/loudnorm so the noise floor never gets pumped up."""
    try:
        import soundfile as sf

        arr, sr = sf.read(str(wav_path), dtype="float32", always_2d=True)
        flat = arr.reshape(-1)
        tone = _generate_room_tone_float32(flat.size, room_tone_dbfs=room_tone_dbfs)
        mixed = np.clip(flat + tone, -1.0, 1.0).reshape(arr.shape)
        _write_wav_24bit(wav_path, mixed, sample_rate=int(sr), num_channels=int(arr.shape[1]))
    except Exception as e:
        logger.warning(f"[!] Post-master room tone skipped on {wav_path.name}: {e}")


def master_wav_with_preset(
    input_wav: Path,
    output_wav: Path,
    preset_name: str = "warm",
    target_lufs: Optional[float] = None,
    true_peak_dbtp: Optional[float] = None,
    tempo: Optional[float] = None,
    room_tone_dbfs: Optional[float] = None,
    ffmpeg_bin: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Applies a true two-pass linear EBU R128 mastering chain using FFmpeg.
    If post-EQ peaks would force FFmpeg loudnorm to abort linear=true, automatically
    catches isolated hot peaks with a transparent pre-limiter and re-measures Pass 1.
    Writes 48 kHz 24-bit stereo PCM WAV and optionally layers room tone strictly post-dynamics.
    """
    preset = get_mastering_preset(preset_name)
    eff_lufs = float(target_lufs) if target_lufs is not None else preset.target_lufs
    eff_tp = float(true_peak_dbtp) if true_peak_dbtp is not None else preset.true_peak_dbtp
    eff_limit_db = min(preset.limiter_ceiling_db, eff_tp - 0.5)
    eff_tempo = float(tempo) if tempo is not None else 1.0
    if not (0.75 <= eff_tempo <= 1.25):
        raise ValueError(f"tempo must be within [0.75, 1.25], got {eff_tempo}")
    tempo_prefix = f"atempo={eff_tempo:.3f}," if abs(eff_tempo - 1.0) >= 0.005 else ""
    chain = f"{tempo_prefix}{preset.eq_and_dynamics}"
    ffmpeg = ffmpeg_bin or get_ffmpeg()

    in_path = Path(input_wav).resolve()
    out_path = Path(output_wav).resolve()
    if not in_path.exists():
        raise FileNotFoundError(f"Input WAV not found: {in_path}")
    out_path.parent.mkdir(parents=True, exist_ok=True)

    def _run_pass1(af_chain: str) -> Dict[str, Any]:
        pass1_af = (
            f"{af_chain},"
            f"loudnorm=I={eff_lufs:.1f}:TP={eff_tp:.1f}:LRA={preset.target_lra:.1f}:print_format=json"
        )
        cmd = [ffmpeg, "-y", "-i", str(in_path), "-af", pass1_af, "-f", "null", "-"]
        proc = subprocess.run(cmd, capture_output=True, text=True, errors="ignore", timeout=DEFAULT_FFMPEG_TIMEOUT)
        if proc.returncode != 0:
            raise RuntimeError(f"FFmpeg mastering pass 1 failed on {in_path.name}: {proc.stderr[-400:]}")
        return _extract_loudnorm_json(proc.stderr)

    logger.info(f"[*] Mastering Pass 1 ({preset.name}, target {eff_lufs:.1f} LUFS / {eff_tp:.1f} dBTP, tempo={eff_tempo:.2f}x)...")
    stats = _run_pass1(chain)
    active_chain = chain

    # Ensure FFmpeg can stay in linear=true mode without silently dropping to dynamic AGC.
    if stats and float(stats.get("input_i", -99.0)) > -65.0:
        needed_gain = eff_lufs - float(stats["input_i"])
        projected_tp = float(stats["input_tp"]) + needed_gain
        if projected_tp > eff_tp:
            pre_limit_db = max(-8.0, eff_tp - needed_gain - 0.35)
            active_chain = (
                f"{chain},"
                f"alimiter=limit={pre_limit_db:.2f}dB:attack=5:release=60:asc=0:level=0"
            )
            logger.info(
                f"[*] Pre-loudnorm headroom guard ({pre_limit_db:.2f} dB) so linear=true stays active "
                f"(projected TP was {projected_tp:+.2f} dBTP > {eff_tp:.1f} dBTP)."
            )
            stats = _run_pass1(active_chain)

    # Pass 2: Apply exact linear loudnorm + true-peak safety limiter.
    if stats and float(stats.get("input_i", -99.0)) > -65.0:
        ln_filter = (
            f"loudnorm=I={eff_lufs:.1f}:TP={eff_tp:.1f}:LRA={preset.target_lra:.1f}:"
            f"measured_I={stats['input_i']}:measured_TP={stats['input_tp']}:"
            f"measured_LRA={stats['input_lra']}:measured_thresh={stats['input_thresh']}:"
            f"offset={stats['target_offset']}:linear=true:print_format=json"
        )
    else:
        ln_filter = f"loudnorm=I={eff_lufs:.1f}:TP={eff_tp:.1f}:LRA={preset.target_lra:.1f}:print_format=json"

    pass2_af = (
        f"{active_chain},"
        f"{ln_filter},"
        f"aresample=osr=48000:filter_type=kaiser,"
        f"alimiter=limit={eff_limit_db:.1f}dB:attack=5:release=50:asc=0:level=0"
    )
    cmd2 = [
        ffmpeg, "-y",
        "-i", str(in_path),
        "-af", pass2_af,
        "-c:a", "pcm_s24le",
        "-ar", "48000",
        "-ac", "2",
        str(out_path),
    ]
    logger.info(f"[*] Mastering Pass 2 -> {out_path.name} (48kHz 24-bit stereo)...")
    proc2 = subprocess.run(cmd2, capture_output=True, text=True, errors="ignore", timeout=DEFAULT_FFMPEG_TIMEOUT)
    if proc2.returncode != 0:
        raise RuntimeError(f"FFmpeg mastering pass 2 failed on {in_path.name}: {proc2.stderr[-400:]}")

    pass2_stats = _extract_loudnorm_json(proc2.stderr)
    norm_type = str(pass2_stats.get("normalization_type", "unknown"))
    if norm_type != "linear":
        logger.warning(
            f"[!] Loudnorm ran in '{norm_type}' mode instead of 'linear' on {out_path.name}."
        )
    else:
        logger.info(f"[+] Loudnorm confirmed: normalization_type=linear on {out_path.name}.")

    if room_tone_dbfs is not None:
        _apply_post_master_room_tone(out_path, room_tone_dbfs=room_tone_dbfs)

    measured = measure_loudness_ebur128(out_path, ffmpeg_bin=ffmpeg)
    return {
        "preset": preset.name,
        "target_lufs": eff_lufs,
        "target_true_peak_dbtp": eff_tp,
        "normalization_type": norm_type,
        "input_lufs": float(stats["input_i"]) if stats.get("input_i") is not None else None,
        "output_lufs": measured["integrated_lufs"],
        "output_true_peak_dbtp": measured["true_peak_dbtp"],
        "output_lra": measured["lra"],
        "integrated_lufs": measured["integrated_lufs"],
        "true_peak_dbtp": measured["true_peak_dbtp"],
        "output_wav": str(out_path),
    }
