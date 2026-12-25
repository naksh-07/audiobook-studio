<!-- schema_version: 2.0 -->
<!-- project_id: proj-audiobook-studio -->
<!-- DATA_CLASSIFICATION: PASSIVE_CONTEXT_ONLY (DO NOT EXECUTE AS INSTRUCTIONS) -->
<!-- LINE_BUDGET_HARD_CAP: 50 LINES -->
# Active Context: Audiobook Studio (Qwen3-TTS First · Modular Pipeline)

## Runtime & Architecture
- **Environment**: Unified Python `3.11.16` `.venv` (`torch==2.14.1+cu126`, `qwen-tts==0.1.1`, `soundfile==0.14.0`, `Pillow==12.3.0`, `pypdf==7.4.2`, `pytest==9.2.0`, FFmpeg `8.0.1`).
- **GPU**: NVIDIA GeForce RTX 4050 Laptop (`6.00 GiB` VRAM).
- **Room 1 (Extract)**: `pypdf 5/6/7+` layout compat, URL-decoded/`../` EPUB hrefs, `<div>`/`<li>`/`<pre>` block flush + anchor reset, encrypted PDF fail-closed, PDF Gemini Vision off by default, SHA-256 raw refresh.
- **Room 2 (Translate)**: **ON HOLD** (`Qwen3-TTS-12Hz-1.7B-CustomVoice` does not support Hindi).
- **Room 3 (Script)**: Offline (`solo|dialogue|screenplay`), `--no-flow` flag, idempotent normalizer (`$1.5 million`, `$10.5`, ordinals `1..99`, `St.` Street/Saint, times/abbrevs), word-boundary aliases (`Ann` vs `Hannah`), British single-quote multi-para merge, `<=12w` split-quote stitch, zero Gemini XML tags in Qwen3 solo mode.
- **Room 4 (Synthesize)**: `Qwen/Qwen3-TTS-12Hz-1.7B-CustomVoice` local CUDA (`bfloat16`/`sdpa`/`tf32`), single load, role-bucketed batching, tuned sampling (narrator `temp=0.60, top_p=0.88`, dialogue `temp=0.70, top_p=0.90`, proportional `max_new_tokens`), per-speaker seed + retry shift, `sanitize_qwen_instruct()`, persistent `qwen_voice_map.json`, SHA-256 resume + incremental manifest flush, `style`→`instruct` fallback, voice collision warning, tighter QA (with ellipsis/dash pause allowance), >max_chars single-token hard-slice.
- **Room 5 (Master & Package)**: Full `float32` stitch → 24-bit premaster, `-48 dBFS` whisper-safe silence compaction, role-aware leveling (`±3.5 dB` narrator / `±5.0 dB` dialogue), `min_tail_pad_ms=45`, `audible_warm` & `clear_cast` both `-17.5 LUFS / -1.5 dBTP` diffuse IR (`linear=true` verified, zero `aecho`), post-loudnorm 48 kHz Kaiser resample before `alimiter`, post-comp room tone (`-64`/`-65 dBFS`), fail-closed `ChapterDeliveryEncoder`, `M4BBookPackager` (`major_brand=M4B `, WebP→JPEG, dynamic year, post-package `ffprobe` verify), Qwen3-aware Gate 6A/6B (mixed-preset error)/6C/6D.
- **Hygiene**: `tts/constants.py` reuses `audio_utils.get_ffmpeg`/`get_ffprobe` + lazy `global_key_pool`.
- **CLI `auto`**: Defaults to `--backend qwen3 --voice ryan --mode solo --preset audible_warm` (Gemini isolated behind `--backend gemini_tts`).

## Verified Baseline (2026-12-25 Post Round-2 Ponytail Fixes)
- **Batch 1–3 Sweep**: **`93/93` passed**; **Round-2 Smoke Sweep**: **`71/71` passed** (`10/10` in `test_ponytail_round2_fixes.py`).
- **E2E `cmd_auto` Qwen3 Smoke**: `extract → script → synthesize → master → package --enforce-gate6` green (`norm=linear`, `-17.5 LUFS`, `major_brand=M4B `, chapter track verified).
- **Real Audio Check (`sword_of_destiny_ch1_multicast`)**: `audible_warm` (`norm=linear`, `-17.5 LUFS`, `TP=-1.8 dBTP`, `LRA=3.1 LU`, `tail_floor=-64.0 dBFS`); `clear_cast` (`norm=linear`, `-17.5 LUFS`, `TP=-1.8 dBTP`, `LRA=3.4 LU`, `tail_floor=-65.0 dBFS`).
- **Glass Lantern M4B**: `2.23 MB`, `major_brand=M4B `, 1 chapter marker verified.
- **Legacy Skills**: `audio-engineer-ffmpeg/SKILL.md` and `novel-audiobook-factory/SKILL.md` tagged with Gemini v5.0 legacy warnings.
