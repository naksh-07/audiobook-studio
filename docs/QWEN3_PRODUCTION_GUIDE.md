# Qwen3-TTS Audiobook Production Guide

Practical operator reference for running **Audiobook Studio** end-to-end on consumer GPUs (verified on Windows 11 · RTX 4050 Laptop `6.00 GiB` VRAM · Python `3.11.16` · FFmpeg `8.0.1`).

---

## 1. Independent 5-Room Workflow

Each room reads the previous room's disk artifacts inside `audiobooks/projects/<slug>/` and can be re-run safely in isolation:

```powershell
# Room 1 — Extract (EPUB / PDF / TXT / MD -> extracted/chapter_XXX.md)
.venv\Scripts\audiobook-studio.exe extract book.epub

# Room 2 — Translate (ON HOLD: Qwen3-1.7B-CustomVoice does not support Hindi)
.venv\Scripts\audiobook-studio.exe translate <slug>

# Room 3 — Script (100% offline, zero LLM; solo default or dialogue/screenplay)
.venv\Scripts\audiobook-studio.exe script <slug> --mode solo --max-words 90
.venv\Scripts\audiobook-studio.exe script <slug> --mode dialogue --max-words 90

# Room 4 — Synthesize (local CUDA Qwen3-TTS, resume ON by default)
.venv\Scripts\audiobook-studio.exe synthesize <slug> --backend qwen3 --voice ryan --batch-size 2
.venv\Scripts\audiobook-studio.exe synthesize <slug> --backend qwen3 --voice ryan --cast-map cast.json --batch-size 2

# Room 5 — Master & Package (pure FFmpeg + NumPy, zero pedalboard/pyloudnorm)
.venv\Scripts\audiobook-studio.exe master <slug> --preset audible_warm
.venv\Scripts\audiobook-studio.exe package <slug>
```

> **Note:** Room 3 supports both American (`"..."`) and British (`'...'`) dialogue quotes, preserves nested quotes, normalizes spoken currency (`$50` → `"50 dollars"`), strips inline Markdown emphasis, and keeps Roman numeral headers (`I`, `II`, …) spoken as `"Section One."`, `"Section Two."`, etc. without mutating `literary_text`.

---

## 2. Qwen3-TTS-12Hz-1.7B-CustomVoice Speaker Reference

Verified from local `config.json` and the official HuggingFace model card:

| Speaker | Native Language | Dialect Flag | Measured F0 / Centroid* | Notes |
| :--- | :--- | :--- | :--- | :--- |
| **`ryan`** | **English** | `False` | `163.8 Hz` / `2798 Hz` | Best default English narrator (warm, rhythmic) |
| **`aiden`** | **English** | `False` | `144.1 Hz` / `4006 Hz` | Crisp, punchy English secondary lead |
| `uncle_fu` | Chinese | `False` | Older low male | Cross-lingual English works; ear-check accent |
| `eric` | Chinese | `sichuan_dialect` | `112.7 Hz` / `2554 Hz` | Deep bass, slowest cadence; ear-check accent |
| `dylan` | Chinese | `beijing_dialect` | `181.8 Hz` / `3126 Hz` | Youthful male; can rush short lines |
| `serena` | Chinese | `False` | `224.3 Hz` / `4410 Hz` | Bright gentle female; ear-check accent |
| `vivian` | Chinese | `False` | `203.4 Hz` / `3105 Hz` | Warmer slightly edgy female; ear-check accent |
| `ono_anna` | Japanese | `False` | — | Japanese-primary |
| `sohee` | Korean | `False` | — | Korean-primary |

*\*Measured on the same 12-word English audition sentence in `scratch/voice_audition/`.*

### Supported Languages (10 + `auto`)
`auto`, `chinese`, `english`, `french`, `german`, `italian`, `japanese`, `korean`, `portuguese`, `russian`, `spanish` (**Hindi is not supported — adapter fails closed**).

---

## 3. Prompting & QA Guardrails (Preventing Broken Vocal Noises)

Unlike cloud Gemini Flash TTS, `Qwen3-TTS-12Hz-1.7B-CustomVoice` does **not** reliably synthesize paralinguistic distress events (gasps, sneezes, sighs, laughs, choking). Passing physical-noise cues in `instruct` (e.g., `"sweating"`, `"hesitant"`, `"breathy"`, `"breathless"`, `"shaky"`, `"panting"`, `"laugh edging"`) can make the model hallucinate broken `"uh, uh"` preambles before speech.

### Verified Rules
1. Describe **vocal tone, pace, pitch, and attitude** only — never bodily noises.
2. Append `"Clean speech only, no sighs, no gasps, no extra vocal noises."` for sensitive emotional lines.
3. Rely on `check_qwen_chunk_acoustic_qa()` in `audiobook_factory/tts/qwen_runner.py`, which automatically retries at `batch_size=1` when it detects:
   - Empty / near-silent glitches (`peak < 400` or `rms < -52 dBFS`)
   - Runaway EOS babble loops
   - Short-line noise preambles (`3–7 words` exceeding `max(2.2s, words * 0.52s)`)
   - Rushed slurred delivery (`>= 10 words` faster than `4.6 wps`)

Real catch verified on *Sword of Destiny* Ch 1 Segment `#6` (`uncle_fu`, `"Let's wait a little longer,"`):
- Attempt 1: `3.12s` → flagged `possible_noise_preamble_3.12s_for_5w` (had literal `"uh, uh"` preamble)
- Attempt 2: **`1.76s`** → completely clean speech

---

## 4. Room 5 Mastering Presets Comparison

All presets live in `audiobook_factory/audio/presets.py` and run two-pass linear EBU R128 + True-Peak limiting via FFmpeg 8.x (`acompressor` knee clamped to `[1–8]`).

| Preset | Target LUFS / dBTP | Room Tone | Voice Leveling | Spatial Pan | Special DSP | Best Use |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| **`audible_warm`** | `-17.5 / -1.5` | `-64 dBFS` | `±8.5 dB` | `±14%` (cast) | `+1.6 dB @ 145 Hz`, `+1.2 dB @ 2.9 kHz`, `-1.5/-1.8 dB @ 5.4/7.2 kHz`, asymmetric `tanh` preamp warmth (`0.18`), diffuse low-passed micro-booth IR (`3.2%`, zero `aecho` comb) | **Best overall human warmth & multi-voice audiobook feel (`1.0×` natural speed)** |
| **`clear_cast`** | `-16.5 / -1.5` | `-65 dBFS` | `±8.5 dB` | `±14%` (cast) | `+1.6 dB @ 2.2 kHz`, `+2.4 dB @ 4.1 kHz`, `-2.2 dB @ 6.8 kHz`, head trim `>55→30ms`, `45ms` tail pad, turn-aware pauses | Maximum consonant clarity for non-native English listeners |
| `studio_clear` | `-16.5 / -1.5` | `None` | `±4.5 dB` | Off | SM7B-style curve (`-2.2 @ 280`, `+2.4 @ 3.6k`, `-1.8 @ 6.8k`) | Dry podcast clarity (silent booth) |
| `warm` (CLI default) | `-19.0 / -1.5` | `-62 dBFS` | `±4.5 dB` | Off | Classic solo warmth (`+2.0 @ 165 Hz`) | Solo narrator baseline |
| `clean` | `-19.0 / -1.5` | `None` | `±4.5 dB` | Off | HPF `70 Hz` + transparent norm | Archival / minimal coloring |
| `podcast` | `-16.0 / -1.0` | `-64 dBFS` | `±4.5 dB` | Off | Punchy `3.0:1` broadcast dynamics | Tight loud podcast style |

### Multi-Voice Transition Glue Results (*Sword of Destiny* Ch 1 · 33 Chunks)
- Raw inter-voice active-RMS spread: **`12.78 dB`** → **`0.93 dB`**
- Worst turn jump (Line 18 `dylan` → Line 19 `aiden` in `340ms`): **`10.45 dB`** → **`0.59 dB`**
- `AudibleWarm` spectral warmth vs `ClearCast_Clean`: centroid **`3143 Hz → 2950 Hz`**, low/high ratio **`+22.8 dB → +26.0 dB` (`+3.2 dB` warmer body)**
- Final M4B: `239.40s`, `5.84 MB`, **`-17.53 LUFS`**, **`-1.61 dBTP`**, `LRA 2.8 LU`, `0` clips

> **Tip:** Optional `--tempo 0.95` exists on `master`, though `1.0×` natural speed is recommended so prosody never feels stretched.

---

## 5. Generation-Time & Next-Step Roadmap

1. **Sampling Knobs (Already Supported by `qwen_tts`):**
   `Qwen3TTSModel.generate_custom_voice()` accepts `do_sample`, `top_k`, `top_p`, `temperature`, `repetition_penalty`, `subtalker_dosample`, and `subtalker_temperature` (currently using package defaults). Exposing optional sampling overrides in `QwenTTSAdapter` can tune prosody liveliness.
2. **Full Native-English Multi-Cast (`VoiceDesign → Base` Clone Lock):**
   Because `CustomVoice` only ships 2 native-English speakers (`ryan`, `aiden`), the recommended community architecture for large English casts is:
   1. Load **`Qwen/Qwen3-TTS-12Hz-1.7B-VoiceDesign`** once per book to generate one clean `6–10s` native-English reference WAV + exact `ref_text` per character.
   2. Unload `VoiceDesign` and load **`Qwen/Qwen3-TTS-12Hz-1.7B-Base`**.
   3. Call `create_voice_clone_prompt(ref_audio, ref_text, x_vector_only_mode=False)` once per character and synthesize all lines with `generate_voice_clone()` (zero voice drift, sequential single-model loading fits `6 GB` VRAM).
   *Trade-off:* `Base` cloning follows the reference clip's tone rather than per-line `instruct` strings (virtually eliminating hallucinated vocal noises).

---

## 6. Verified Benchmarks (RTX 4050 Laptop · 6 GB VRAM)

- **Model Load (`bfloat16` + `sdpa` + `tf32`, `local_files_only=True`):** `~17–21s`
- **Recommended Batching:** `--batch-size 2` (`max_batch_chars=950`) → **`1.65×–2.02× RTF`**, peak VRAM **`4.0–4.15 GiB`**
- **Test Verification:** `290+` room unit tests green across Extraction, Offline Scripting, Qwen3 Adapter/Runner, and Room 5 DSP/Mastering.
