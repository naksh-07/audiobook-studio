# Qwen3-TTS First Modular Audiobook Engine — Design Spec (Option A)

**Date:** 2026-12-25  
**Status:** Locked via `/grill-me` (awaiting final approval before implementation plan)  
**Scope:** Surgical rebuild + full dead-code/BGM/doc cleanup inside `audiobook-studio` (`main`).

---

## 1. Intent & Why
Turn `audiobook-studio` from a bloated, partially deadbolted, Gemini-first repo into a **real, clean, modular audiobook engine** where:
- **Every room runs independently** via clean file-based handoffs (no forced monolithic `auto` run).
- **Translation is ON HOLD** — English → English works first-class with zero translation or external LLM calls.
- **Both solo narrator (default) and multi-voice dialogue** are supported per run, with **zero forced casting** or Gemini key-pool requirements.
- **Local Qwen3-TTS (`1.7B-CustomVoice`) is the primary backend**, built around its real measured RTX 4050 capabilities and polished through **Warm Audible Studio mastering** so raw model audio sounds genuinely broadcast-grade.
- **Gemini TTS stays cleanly isolated** behind `--backend gemini` (never invoked unless explicitly requested).
- **Zero fake fallbacks** — offline/broken backends fail loudly instead of silently generating 440 Hz sine beeps.

---

## 2. Measured Hardware & Model Baseline (Live Spike Verified 2026-12-25)
- **GPU:** NVIDIA GeForce RTX 4050 Laptop (`6.00 GiB` VRAM)
- **Cached Model (4.31 GiB):** `Qwen/Qwen3-TTS-12Hz-1.7B-CustomVoice` (`local_files_only=True`)
- **Measured Load:** `17.99s` in `torch.bfloat16` + `sdpa` → `3.89 GiB` VRAM allocated
- **Measured Peak VRAM:** `4.09 GiB` / `6.00 GiB` (~1.9 GiB headroom, zero OOM)
- **Measured RTF (baseline, no flash-attn):**
  - `narrator_ryan.wav`: `9.60s` audio in `28.13s` → **RTF 2.93×** (`-3.11 dBFS` peak, `-19.21 dBFS` RMS, 0 clips)
  - `dialogue_serena.wav`: `5.20s` audio in `17.05s` → **RTF 3.28×** (`-7.26 dBFS` peak, `-21.78 dBFS` RMS, 0 clips)
- **Exact Supported Speakers (9):** `aiden`, `dylan`, `eric`, `ono_anna`, `ryan`, `serena`, `sohee`, `uncle_fu`, `vivian`
- **Exact Supported Languages (10 + `auto`):** `auto`, `chinese`, `english`, `french`, `german`, `italian`, `japanese`, `korean`, `portuguese`, `russian`, `spanish` (**NO Hindi** — aligns cleanly with holding translation)
- **Model Note:** `CustomVoice` supports natural-language **`instruct` style prompts**, NOT zero-shot reference audio cloning (`Base` model handles cloning).
- **System Tools:** FFmpeg `8.0.1` available on `PATH`.

---

## 3. Decisions Locked in `/grill-me`
1. **Primary voice mode:** Both selectable per run — **solo narrator default**, optional multi-voice using Qwen's 9 built-in preset speakers.
2. **Room 3 scripting (no external LLM):** **Offline heuristic default + optional custom script/`--cast-map` JSON** (works standalone with zero LLM, AND accepts an Antigravity-crafted screenplay JSON anytime).
3. **Qwen3 model & speed strategy:** Stay on cached **`1.7B-CustomVoice`** with **single model load per run + per-segment checkpoint/resume**. After baseline E2E works, benchmark & enable safe speedups (`SDPA` tuning, batching, `torch.compile`, or quantization where compatible on Windows/RTX 4050).
4. **Room 5 mastering signature:** **Warm Audible Studio** default (`-19.0 LUFS` / `-1.5 dBTP`) — gentle warmth EQ, subtle de-ess, smooth compression, Hann micro-fades, silence compaction, `-62 dBFS` comfort room tone — plus `--preset clean|warm|podcast`.
5. **Cleanup aggressiveness:** **Full clean sweep** of dead BGM/SFX/cinema modules, dead CLI stubs, dead scripts, unreachable deadbolt code, stale BGM docs, and hardcoded `optimistic-kepler` paths in active code/docs.
6. **Python environment:** **Single unified `.venv`** on **Python 3.11 + CUDA PyTorch + `qwen-tts` + `pypdf` + `pydantic` + `soundfile` + `Pillow` + `scipy` + `pytest`** (removes split `.venv` vs `.venv-qwen` confusion).
7. **Gemini scope & E2E verification:** Keep Gemini TTS cleanly isolated behind `--backend gemini`; verify the entire modular pipeline end-to-end with a **built-in English sample chapter (`.txt`/`.md` → mastered `.m4b`)** plus A/B metrics vs raw Qwen output.

---

## 4. Architecture & Independent Room Contract

Each room reads the previous room's disk artifact and runs independently (no forced `book_bible.json` / `cast_lock.json` / `ModelGateway` JIT triggers):

```text
[Room 1: extract]      input (.epub / .pdf / .txt / .md)
                        └─> audiobooks/projects/<slug>/extracted/chapter_XXX.md

[Room 2: translate]    ON HOLD (prints clear status note & exits 0; English skips to Room 3)

[Room 3: script]       extracted/chapter_XXX.md
  --mode solo (default) └─> scripts/chapter_XXX_script.json  (narrator chunks, ~60-110 words)
  --mode dialogue       └─> heuristic English quotes/"Name said" split + optional --cast-map JSON
  --mode screenplay     └─> "SPEAKER: line" parser (or custom pre-authored JSON passthrough)

[Room 4: synthesize]   scripts/chapter_XXX_script.json
  --backend qwen3 (default)
    ├─ validates speaker ∈ 9 presets & language ∈ 10 supported (fail-closed)
    ├─ loads Qwen3-TTS-12Hz-1.7B-CustomVoice ONCE per run (bfloat16/sdpa)
    ├─ supports --voice (default: ryan), --instruct, --cast-map, --resume (default ON), --overwrite
    ├─ writes audio_chunks/cXXX_sYYYY_<speaker>.wav + synthesis_manifest.json
    └─ NO ModelGateway, NO KeyLeaseManager, NO fake 440 Hz beep
  --backend gemini (isolated optional path, requires .env keys)

[Room 5: master]       audio_chunks/cXXX_sYYYY_*.wav
  --preset warm (default: Warm Audible Studio, -19.0 LUFS / -1.5 dBTP)
  --preset clean         (minimal EQ, editorial pauses + loudness & true-peak limit, -19.0 LUFS)
  --preset podcast       (presence EQ, tighter dynamics, -16.0 LUFS / -1.0 dBTP)
                        └─> editorial stitch (Hann micro-fades, silence clamp, room tone)
                        └─> FFmpeg two-pass linear EBU R128 mastering
                        └─> mastered/chapter_XXX_mastered.wav & .m4a (+ mastering ledger JSON)

[Room 5b: package]     mastered/chapter_XXX_mastered.m4a
                        └─> <slug>.m4b (chapter TOC + optional --cover art)
```

---

## 5. Post-Baseline Safe Speedup Plan (After First Clean `.m4b`)
Benchmark on the same 2 test lines & sample chapter without sacrificing audio fidelity or exceeding 6 GB VRAM:
1. Measure steady-state warm RTF (excluding first-call CUDA kernel warmup).
2. Test Qwen batch inference (`generate_custom_voice` with list of texts/speakers if VRAM stays `<= 5.4 GiB`).
3. Test `attn_implementation` / `torch.backends.cuda.matmul.allow_tf32` / `torch.inference_mode()`.
4. Keep whichever speedups are **verified faster AND numerically/aurally clean**; report exact before/after RTF in the final summary.

---

## 6. Full Clean-Sweep Scope
1. **Unify `.venv`** on Python `3.11.16` using locally cached `uv` wheels (preserve zero re-download where cached), install editable package (`-e .`), `pypdf`, `pytest`, `Pillow`, `qwen-tts`, `soundfile`, `torch`, `torchaudio`, and remove the redundant `.venv-qwen` once verified.
2. **Replace `qwen_adapter.py`** with real in-process `local` mode (+ optional strict `http` mode), exact 9-voice / 11-language capabilities, single-load caching, and **no 440 Hz fallback**.
3. **Decouple & delete dead BGM / SFX / cinema code:**
   - Remove dead CLI stubs (`cmd_soundscape`, `cmd_bgm`, `cmd_stems`, `cmd_direct`, `cmd_render`, `cmd_timeline`) and zombie `cli/commands/bank.py`.
   - Remove zero-ref & decoupled BGM/SFX modules (`clap_semantic_adapter.py`, `catalog_seeder.py`, `cinema_audio_engine.py`, `sound_bank.py`, `soundscape.py`, `acoustic_bus_matrix.py`, `agent_sound_card.py`, `director/sound_design_director.py`) after cleanly decoupling imports in `director/director.py`, `production_certification_harness.py`, etc.
   - Remove dead scripts (`bake_foley_composites.py`, `download_fantasy_sound_pack.py`, `download_sound_bank.py`, `evaluate_cinematic_continuity.py`).
   - Remove stale BGM/SFX docs (`CINEMATIC_MIX_ARCHITECTURE.md`, `CINEMATIC_SOUND_DESIGN_AND_ADULT_FIDELITY.md`, `CINEMATIC_SOUND_DESIGN_SUBSYSTEM.md`, `SOUND_BANK.md`).
4. **Remove unreachable dead code below `raise RuntimeError` deadbolts** in `core/models/gateway.py`, `llm_client.py`, `model_manager.py`, `ffmpeg_agent.py`.
5. **Fix `pyproject.toml` & docs:**
   - Add `Pillow` (for packaging/tests) and `[qwen]` optional extra (`torch`, `torchaudio`, `qwen-tts`, `soundfile`).
   - Replace stale `optimistic-kepler` paths in active files (`README.md`, `AGENTS.md`, `.agents/memory/activeContext.md`, active docs/code).
   - Update `README.md` and `AGENTS.md` to accurately reflect the unified Python 3.11 Qwen3-first modular pipeline, real test counts, and `translate` ON HOLD status.

---

## 7. Verification & Acceptance Criteria
1. **Single `.venv` works everywhere** (`pytest`, `audiobook-cli`, `torch.cuda.is_available() == True`).
2. **Zero collection errors** in `pytest`; unit tests cover:
   - Qwen3 capability guards (invalid voice/language raises, no 440 Hz beep, single-load caching, `instruct` mapping)
   - Offline `script --mode solo|dialogue|screenplay` + `--cast-map`
   - Per-segment resume/skip + `--overwrite`
   - Room 5 presets (`clean`, `warm`, `podcast`) FFmpeg filter graph & EBU R128 compliance
   - `translate` exits cleanly with `ON HOLD` message
3. **Full room-by-room E2E smoke test** on a built-in English sample chapter (`tests/fixtures/sample_chapter.txt` or `scratch/e2e_sample/`):
   - `extract` → `script` → `synthesize --backend qwen3` → `master --preset warm` → `package`
   - Verify `.m4b` with `ffprobe` (duration, AAC stream, chapter markers) and loudness measurement (`-19.0 LUFS ± 0.5`, true peak `<= -1.5 dBTP`), plus save a raw-vs-mastered comparison WAV so you can hear the upgrade directly.
4. **Safe speedup benchmark** executed and reported after baseline passes.
5. **Clean git status / truthful docs** with zero broken `optimistic-kepler` links in active docs.
