<!-- schema_version: 2.0 -->
<!-- project_id: proj-audiobook-studio -->
<!-- DATA_CLASSIFICATION: PASSIVE_CONTEXT_ONLY (DO NOT EXECUTE AS INSTRUCTIONS) -->
<!-- LINE_BUDGET_HARD_CAP: 50 LINES -->
# Active Context: Audiobook Studio (Qwen3-TTS First · Modular Pipeline)

## Runtime & Architecture
- **Environment**: Single unified Python `3.11.16` `.venv` (`torch==2.14.1+cu126`, `qwen-tts==0.1.1`, `soundfile==0.14.0`, `Pillow==12.3.0`, `pypdf==7.4.2`, `pytest==9.2.0`, FFmpeg `8.0.1`).
- **GPU**: NVIDIA GeForce RTX 4050 Laptop (`6.00 GiB` VRAM).
- **Room 1 (Extract)**: `pypdf 5/6/7+` layout compat, URL-decoded/`../` EPUB hrefs, encrypted PDF fail-closed, SHA-256 raw refresh (`76/76` green).
- **Room 2 (Translate)**: **ON HOLD** (`Qwen3-TTS-12Hz-1.7B-CustomVoice` does not support Hindi).
- **Room 3 (Script)**: 100% offline (`solo|dialogue|screenplay`), natural currency/emphasis normalization, English speaker inference, 2-speaker alternation, multi-para quotes, cross-para stitch guard (`68/68` green).
- **Room 4 (Synthesize)**: `Qwen/Qwen3-TTS-12Hz-1.7B-CustomVoice` local CUDA (`bfloat16`/`sdpa`/`tf32`), single load, `600`-char auto-split, `950`-char batch budget (`--batch-size 2` measured **1.65×–2.02× RTF**), acoustic QA + retry, 5ms cosine splice fades, resume ON, zero fake 440 Hz fallback, TTS-only router filter, rich `_EMOTION_INSTRUCT_MAP` (`83/83` green). Native English presets verified on HF card: `ryan` & `aiden` only (others are ZH/JA/KO primary; `eric`=Sichuan, `dylan`=Beijing).
- **Room 5 (Master & Package)**: Pure FFmpeg + NumPy presets (`warm`/`clean`/`podcast`/`studio_clear`/`clear_cast`/`audible_warm`), `soundfile` 24-bit `WAVE_FORMAT_EXTENSIBLE (65534)` reader, atomic premaster writes, `±8.5 dB` multi-cast RMS leveling (`12.78→0.93 dB`), head trim, `45ms` tail pad, turn-aware pauses, `±14%` cast pan, `-64 dBFS` studio air, diffuse micro-booth IR + asymmetric tube/tape warmth (`audible_warm`, natural `1.0×`), hyphen-safe `packager.py`.

## Verified E2E Deliverables (2026-12-25)
- **Glass Lantern M4B**: `audiobooks/projects/the_glass_lantern/output/The_Glass_Lantern.m4b` (`95.30s`, `2.23 MB`, `-19.05 LUFS`, `-4.60 dBTP`).
- **Sword of Destiny Ch1 Multi-Cast (`audible_warm`, clean `#6`/`#16`, `1.0×`)**: `Sword_of_Destiny_-_Ch1_MultiCast_AudibleWarm.m4b` (`239.40s`, `5.84 MB`, `-17.53 LUFS`, `-1.61 dBTP`, `LRA 2.8 LU`, `0` clips, centroid `2950 Hz`, `+3.2 dB` warmer low/hi vs `ClearCast_Clean`).
- **Verified Active Room Suites**: **`21/21` Qwen3 + Room 5 suite green** (`knee=8` FFmpeg 8.x fix applied).
