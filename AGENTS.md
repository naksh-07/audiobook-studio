# Local Agent Guidelines & Context

- **Canonical Project ID**: proj-audiobook-studio
- **Plugin Name**: audiobook-studio
- **Runtime**: Unified Python 3.11 `.venv` with CUDA PyTorch, `qwen-tts`, `soundfile`, `Pillow`, `pypdf`, `scipy`, `pytest`, and FFmpeg 8.x.

## Active Architecture (Qwen3-TTS First, Modular 5-Room Pipeline)
Each room reads the previous room's disk artifact under `audiobooks/projects/<slug>/` and runs **independently**:

1. **Room 1 — Extract** (`audiobook-cli extract <file>`): EPUB / PDF / TXT / MD → `extracted/chapter_XXX.md`.
2. **Room 2 — Translate** (`audiobook-cli translate <book>`): **ON HOLD** (`Qwen3-TTS-12Hz-1.7B-CustomVoice` does not support Hindi; English skips directly to Room 3).
3. **Room 3 — Script** (`audiobook-cli script <book> --mode solo|dialogue|screenplay`): 100% offline, zero LLM / zero forced `book_bible.json` / `cast_lock.json`. Solo narrator is the default (`--max-words 90`).
4. **Room 4 — Synthesize** (`audiobook-cli synthesize <book> --backend qwen3|gemini_tts`):
   - **Default (`qwen3`)**: Local in-process `Qwen/Qwen3-TTS-12Hz-1.7B-CustomVoice` (`bfloat16` + `sdpa` + `tf32`), loaded **once per run**, length-grouped sub-batching (`--batch-size`), per-segment resume/checkpoint ON by default (`--overwrite` to redo), optional `--cast-map` JSON.
   - Verified presets (9): `aiden` (native EN), `ryan` (native EN), `dylan` (ZH Beijing), `eric` (ZH Sichuan), `ono_anna` (JA), `serena` (ZH), `sohee` (KO), `uncle_fu` (ZH), `vivian` (ZH).
   - Verified languages (10 + `auto`): English, Chinese, German, French, Spanish, Italian, Portuguese, Japanese, Korean, Russian (no Hindi).
   - Acoustic QA + Instruct hygiene: clean vocal-tone instructs only (no physical-noise triggers); auto-retry on noise preambles & rushed speech (`>4.6 wps`).
   - Fail-closed: zero fake/simulated 440 Hz fallback audio.
   - **Optional (`gemini_tts`)**: Isolated behind `--backend gemini_tts` (requires `.env` keys).
5. **Room 5 — Master & Package** (`audiobook-cli master <book> --preset audible_warm|clear_cast|studio_clear|warm|clean|podcast [--tempo 1.0]` & `audiobook-cli package <book>`):
   - Pure FFmpeg + NumPy mastering chains (zero `pedalboard`/`pyloudnorm` requirement; FFmpeg 8.x `acompressor` knee `[1–8]`).
   - `audible_warm` (recommended multi-voice): `-17.5 LUFS / -1.5 dBTP`, `1.0×` natural speed, chest warmth (`145 Hz`), AI-edge cuts (`5.4/7.2 kHz`), asymmetric `tanh` preamp warmth, diffuse low-passed micro-booth IR (no `aecho` comb), `±8.5 dB` voice leveling, head trim, `45ms` tail pad, turn-aware pauses, `±14%` mono-safe cast pan, `-64 dBFS` studio air.
   - `clear_cast`: `-16.5 LUFS / -1.5 dBTP`, non-native English articulation EQ (`2.2/4.1 kHz`), `±8.5 dB` leveling, cast pan, `-65 dBFS` air.
   - `studio_clear`: `-16.5 LUFS / -1.5 dBTP`, SM7B podcast curve, silent booth.
   - `warm` (CLI default): Warm Audible Studio (`-19.0 LUFS` / `-1.5 dBTP`), `-62 dBFS` comfort room tone.
   - `clean`: Transparent `-19.0 LUFS` / `-1.5 dBTP` normalization.
   - `podcast`: Punchy `-16.0 LUFS` / `-1.0 dBTP` broadcast curve.
   - Single-pass 192 kbps AAC-LC `.m4a` chapters → chaptered `.m4b` container.

## Architectural Invariants
- **Pure Vocals-Only**: No BGM, SFX, Foley, or sound-bank scraping.
- **Universal Novel-Agnostic**: Zero hardcoded novel titles, lore, or character rosters in core code.
- **Fail-Closed Reality**: Never return fake sine-wave audio or silently swallow backend errors.
- **Environment**: Windows 11, RTX 4050 Laptop (6 GB VRAM).
- **Active Memory**: `.agents/memory/activeContext.md` (`<= 50` lines).
