# Audiobook Studio (Qwen3-TTS First · Modular Pure Vocals Engine)

Turn **EPUB / PDF / TXT / Markdown** books into broadcast-ready, chaptered **`.m4b` audiobooks** locally on your own GPU with **Qwen3-TTS-12Hz-1.7B-CustomVoice** and **FFmpeg EBU R128 mastering** — zero BGM/SFX clutter, zero forced LLM/casting steps, and every room runs independently.

---

## Architecture: 5 Independent File-Based Rooms

Each room reads the previous room's files under `audiobooks/projects/<slug>/` and can be run alone or re-run safely:

| Room | Command | Status | Output |
| :--- | :--- | :--- | :--- |
| **1. Extract** | `audiobook-cli extract book.epub` | Active | `extracted/chapter_XXX.md` |
| **2. Translate** | `audiobook-cli translate <slug>` | **ON HOLD** | Skipped for English → English (Qwen3 CustomVoice has no Hindi) |
| **3. Script** | `audiobook-cli script <slug> --mode solo\|dialogue\|screenplay` | Active (offline) | `scripts/chapter_XXX_script.json` |
| **4. Synthesize** | `audiobook-cli synthesize <slug> --backend qwen3` | Active (local CUDA) | `audio_chunks/cXXX_sYYYY_<voice>.wav` + manifest |
| **5. Master** | `audiobook-cli master <slug> --preset audible_warm\|clear_cast\|studio_clear\|warm\|clean\|podcast [--tempo 1.0]` | Active (FFmpeg + NumPy) | `mastered/chapter_XXX_mastered.wav` & `.m4a` + ledger |
| **5b. Package** | `audiobook-cli package <slug> [--cover cover.jpg]` | Active (FFmpeg) | `<slug>.m4b` |

*(Optional Gemini Cloud TTS remains isolated behind `--backend gemini_tts` and requires `.env` API keys.)*

---

## Quickstart (Windows + NVIDIA CUDA)

```powershell
# 1. Create unified Python 3.11 environment
uv venv --python 3.11 .venv
uv pip install --python .venv\Scripts\python.exe torch==2.14.1+cu126 torchaudio==2.11.0+cu126 --index-url https://download.pytorch.org/whl/cu126
uv pip install --python .venv\Scripts\python.exe -e ".[qwen,dev]"

# 2. Run each room independently
.venv\Scripts\audiobook-studio.exe extract my_book.epub
.venv\Scripts\audiobook-studio.exe script my_book --mode solo --max-words 90
.venv\Scripts\audiobook-studio.exe synthesize my_book --backend qwen3 --voice ryan --batch-size 2
.venv\Scripts\audiobook-studio.exe master my_book --preset audible_warm
.venv\Scripts\audiobook-studio.exe package my_book
```

### Multi-Voice Dialogue (Optional, Zero LLM)
```powershell
# Heuristic quote split + optional JSON mapping character -> Qwen3 speaker
.venv\Scripts\audiobook-studio.exe script my_book --mode dialogue
.venv\Scripts\audiobook-studio.exe synthesize my_book --backend qwen3 --voice ryan --cast-map cast.json
```
Example `cast.json`:
```json
{
  "Narrator": "ryan",
  "Elena": "serena",
  "Marcus": "aiden"
}
```

---

## Verified Qwen3-TTS-12Hz-1.7B-CustomVoice Capabilities

- **9 preset speakers:** `aiden` (**native EN**), `ryan` (**native EN**), `dylan` (ZH Beijing), `eric` (ZH Sichuan), `uncle_fu` (ZH), `serena` (ZH), `vivian` (ZH), `ono_anna` (JA), `sohee` (KO). *(For >2 pure native-English character voices, see the `VoiceDesign → Base` roadmap in [docs/QWEN3_PRODUCTION_GUIDE.md](docs/QWEN3_PRODUCTION_GUIDE.md).)*
- **10 languages + `auto`:** `auto`, `chinese`, `english`, `french`, `german`, `italian`, `japanese`, `korean`, `portuguese`, `russian`, `spanish` (**no Hindi**)
- **Style control & hallucination guardrails:** natural-language `instruct` prompts (`--instruct "..."`) tuned to vocal tone only (avoid physical-noise cues like `breathy`, `shaky`, `panting`, `sweating` that can trigger broken `"uh/ah"` noises before speech).
- **Acoustic QA auto-retry:** catches near-silence, runaway duration, short-line noise preambles (`possible_noise_preamble`), and rushed speech (`>4.6 wps`), retrying at `batch_size=1`.
- **Resume safety:** already-rendered valid WAV segments are skipped automatically (`--overwrite` to re-render).
- **Sub-batching:** Alexandria-inspired length-grouped sub-batching (`--batch-size N`, `max_batch_chars=950`) with automatic OOM fallback to `batch_size=1`.
- **Fail-closed:** invalid voices/languages or unreachable HTTP endpoints raise immediately (no fake 440 Hz sine fallback).

### Measured Baseline (RTX 4050 Laptop · 6 GB VRAM)
- Model load: `~17–21s` (`torch.bfloat16` + `sdpa` + `tf32`, `local_files_only=True`)
- Peak VRAM (`batch_size=2`): **`4.0–4.15 GiB` / `6.00 GiB`**
- Real multi-voice chapter speed (*Sword of Destiny* Ch 1 opening, `33` segments, `243.6s` audio): **`1.65× RTF`** (`0` retries, `0` OOM)
- Raw WAV output: 24 kHz mono, 0 clipped samples

---

## Room 5 Mastering Presets (Pure FFmpeg + NumPy)

- **`audible_warm` (recommended for multi-voice audiobooks, `-17.5 LUFS` / `-1.5 dBTP`, natural `1.0×`):** chest warmth (`+1.6 dB` @ 145 Hz), gentle diction (`+1.2 dB` @ 2.9 kHz), AI-edge cuts (`-1.5 dB` @ 5.4 kHz, `-1.8 dB` @ 7.2 kHz), asymmetric tube/tape harmonic warmth, diffuse low-passed micro-booth IR (zero comb-filter `aecho`), `±8.5 dB` voice leveling, head trim, `45ms` tail pad, turn-aware pauses, `±14%` mono-safe cast pan, `-64 dBFS` studio air.
- **`clear_cast` (`-16.5 LUFS` / `-1.5 dBTP`):** crisp non-native English articulation (`2.2/4.1 kHz` lift), `6.8 kHz` vocoder notch, `±8.5 dB` voice leveling, turn-aware pauses, `±14%` mono-safe cast pan, `-65 dBFS` studio air.
- **`studio_clear` (`-16.5 LUFS` / `-1.5 dBTP`):** SM7B-style de-AI'd podcast clarity, silent booth (`room_tone_dbfs=None`).
- **`warm` (CLI default — Warm Audible Studio, `-19.0 LUFS` / `-1.5 dBTP`):** classic solo warmth (`+2.0 dB` @ 165 Hz), `-62 dBFS` room tone.
- **`clean` (`-19.0 LUFS` / `-1.5 dBTP`):** minimal EQ + transparent normalization.
- **`podcast` (`-16.0 LUFS` / `-1.0 dBTP`):** presence boost + tighter `3.0:1` broadcast dynamics.
- Optional **`--tempo 0.75–1.25`** (pitch-preserving `atempo`, default `1.0`).

Full production handbook: [docs/QWEN3_PRODUCTION_GUIDE.md](docs/QWEN3_PRODUCTION_GUIDE.md)

---

## Running Tests

```powershell
.venv\Scripts\python.exe -m pytest tests\test_qwen3_modular_pipeline.py tests\tts\test_qwen_adapter_deep.py tests\audio\test_audio_dsp.py tests\audio\test_mastering_unification.py -v
```

## License
MIT
