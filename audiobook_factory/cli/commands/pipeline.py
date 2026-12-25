from __future__ import annotations
import os
import re
import json
import time
from pathlib import Path
from typing import Optional, List

from audiobook_factory.cli.context import get_projects_dir, get_workspace_dir
from audiobook_factory.extractor import process_book_file
from audiobook_factory.translator import translate_book_project
from audiobook_factory.script_builder import generate_project_scripts
from audiobook_factory.tts_dispatcher import TTSDispatcher
from audiobook_factory.mastering import concatenate_and_master_chapter
from audiobook_factory.orchestrator import PipelineOrchestrator
from audiobook_factory.guard_shield import get_circuit_breaker

def cmd_extract(args):
    input_file = Path(args.file)
    force_gate = getattr(args, "force_gate", False)
    meta = process_book_file(input_file, get_projects_dir(), force_gate=force_gate)
    print(f"\n[OK] Project created: '{meta['book_id']}' at {get_projects_dir() / meta['book_id']}")


def cmd_research(args):
    """Run Room 1: Pre-Production Studio & Novel Researcher."""
    b_path = Path(args.book)
    project_dir = b_path if (b_path.exists() and b_path.is_dir()) else (get_projects_dir() / args.book)
    if not project_dir.exists():
        raise FileNotFoundError(f"Project directory not found: {project_dir}")

    force = getattr(args, "force", False)
    model = getattr(args, "model", None)
    from audiobook_factory.preproduction import run_preproduction

    print(f"[*] Running Room 1 Pre-Production Studio for '{project_dir.name}'...", flush=True)
    res = run_preproduction(project_dir=project_dir, force=force, model=model)
    print(f"\n[OK] Pre-Production master state established for '{args.book}':")
    print(f"     Status          : {res.get('status')}")
    print(f"     Characters Count: {res.get('characters_count', 'N/A')}")
    print(f"     Locations Count : {res.get('locations_count', 'N/A')}")
    print(f"     Book Bible      : {res.get('book_bible')}")
    print(f"     Cast Lock       : {res.get('cast_lock')}")
    print(f"     Vocal Spaces    : {res.get('vocal_spaces')}")
    print(f"     Playbook        : {res.get('production_playbook')}")





def _parse_chapters_arg(args) -> Optional[List[int]]:
    """Helper to parse --chapter and --chapters CLI arguments into a sorted list of chapter ints."""
    if getattr(args, "chapter", None) is not None:
        return [args.chapter]
    ch_str = getattr(args, "chapters", None)
    if not ch_str:
        return None
    result = []
    for part in str(ch_str).split(","):
        part = part.strip()
        if "-" in part:
            try:
                s, e = part.split("-", 1)
                result.extend(range(int(s.strip()), int(e.strip()) + 1))
            except ValueError:
                pass
        elif part.isdigit():
            result.append(int(part))
    return sorted(list(set(result))) if result else None


def cmd_translate(args):
    """Room 2 (Translation Collective) is intentionally ON HOLD for the Qwen3-first English release."""
    print("[ON HOLD] Translation layer (Room 2) is currently paused.")
    print("          Qwen3-TTS-12Hz-1.7B-CustomVoice does not support Hindi.")
    print("          For English -> English audiobooks, skip 'translate' and run:")
    print(f"            audiobook-cli script {args.book} --mode solo")
    return 0


def _resolve_project_dir(book_arg: str) -> Path:
    b_path = Path(book_arg)
    if b_path.exists() and b_path.is_dir():
        return b_path.resolve()
    return (get_projects_dir() / book_arg).resolve()


def _select_chapter_files(directory: Path, pattern: str, target_chapters: Optional[List[int]]) -> List[Path]:
    raw_files = sorted(directory.glob(pattern))
    by_ch: dict[int, Path] = {}
    for f in raw_files:
        m = re.search(r"chapter_(\d+)", f.stem, re.IGNORECASE)
        if not m:
            continue
        ch_num = int(m.group(1))
        if ch_num not in by_ch or "_hi" in f.stem:
            by_ch[ch_num] = f
    if target_chapters:
        return [by_ch[k] for k in sorted(by_ch) if k in target_chapters]
    return [by_ch[k] for k in sorted(by_ch)]


def _parse_chapter_num(path: Path) -> int:
    m = re.search(r"chapter_(\d+)", path.stem, re.IGNORECASE)
    return int(m.group(1)) if m else 1


def _strip_markdown_heading_prefix(text: str) -> str:
    return text.strip()


def cmd_script(args):
    """Room 3: 100% offline scripting (solo narrator default, heuristic dialogue, or screenplay)."""
    project_dir = _resolve_project_dir(args.book)
    if not project_dir.exists():
        raise FileNotFoundError(f"Project directory not found: {project_dir}")

    chapters = _parse_chapters_arg(args)
    if getattr(args, "flow", True) and not getattr(args, "no_flow", False):
        os.environ["AUDIBLE_FLOW_MODE"] = "true"
        os.environ["AUDIBLE_CLEAN_DSP"] = "true"
        os.environ["AUDIBLE_ROOM_TONE"] = "true"
    elif getattr(args, "no_flow", False):
        os.environ["AUDIBLE_FLOW_MODE"] = "false"

    adapter_mode = getattr(args, "adapter", "audiobook")
    if adapter_mode == "podcast":
        from audiobook_factory.podcast import generate_project_podcasts

        use_hindi = getattr(args, "hindi", False)
        pod_dir = generate_project_podcasts(
            project_dir,
            use_hindi=use_hindi,
            overwrite=getattr(args, "overwrite", False),
            chapters=chapters,
        )
        print(f"\n[OK] Podcast episodes ready at: {pod_dir}")
        return

    # Determine offline mode (zero forced LLM / zero forced book_bible.json)
    raw_mode = getattr(args, "mode", None)
    if not raw_mode:
        if getattr(args, "dramatized", False) or getattr(args, "cast_mode", "solo") == "ensemble":
            raw_mode = "dialogue"
        else:
            raw_mode = "solo"
    mode_map = {"solo": "narrator", "narrator": "narrator", "dialogue": "dialogue", "screenplay": "screenplay"}
    parser_mode = mode_map.get(raw_mode.lower(), "narrator")
    max_words = int(getattr(args, "max_words", 90) or 90)
    use_hindi = bool(getattr(args, "hindi", False))
    overwrite = bool(getattr(args, "overwrite", False))

    extracted_dir = project_dir / "extracted"
    if not extracted_dir.exists():
        raise FileNotFoundError(f"Extracted chapters missing at {extracted_dir}. Run 'extract' first.")

    src_files = _select_chapter_files(extracted_dir, "chapter_*.md", chapters)
    if not src_files:
        raise FileNotFoundError(f"No chapter markdown files found in {extracted_dir}")

    scripts_dir = project_dir / "scripts"
    scripts_dir.mkdir(parents=True, exist_ok=True)

    # Optional roster only if user explicitly has one; never required.
    character_roster = None
    roster_file = project_dir / "character_roster.json"
    if roster_file.exists():
        try:
            with open(roster_file, "r", encoding="utf-8") as rf:
                character_roster = json.load(rf)
        except Exception:
            character_roster = None

    from audiobook_factory.offline_parser import parse_literature_offline

    written = 0
    for src_file in src_files:
        ch_num = _parse_chapter_num(src_file)
        out_file = scripts_dir / f"chapter_{ch_num:03d}_script.json"
        if out_file.exists() and not overwrite:
            try:
                existing = json.loads(out_file.read_text(encoding="utf-8"))
                has_dia = any(s.get("type") == "dialogue" for s in existing) if isinstance(existing, list) else False
                if (raw_mode == "solo" and has_dia) or (raw_mode == "dialogue" and not has_dia):
                    print(f"  [!] Warning: {out_file.name} appears to use a different mode than '--mode {raw_mode}'. Use --overwrite to regenerate.")
            except Exception:
                pass
            print(f"  [=] Skipping existing {out_file.name} (use --overwrite to regenerate)")
            continue
        text = src_file.read_text(encoding="utf-8")
        segments = parse_literature_offline(
            literature_text=text,
            is_hindi=use_hindi,
            mode=parser_mode,
            max_chunk_words=max_words,
            character_roster=character_roster,
        )
        # Re-index cleanly 1..N for deterministic resume IDs.
        for idx, seg in enumerate(segments, start=1):
            seg["index"] = idx
        with open(out_file, "w", encoding="utf-8") as wf:
            json.dump(segments, wf, ensure_ascii=False, indent=2)
        print(f"  [+] Wrote {out_file.name} ({len(segments)} segments, mode={raw_mode})")
        written += 1

    print(f"\n[OK] Scripts ready at: {scripts_dir} ({written} generated, mode={raw_mode.upper()}, offline=True)")


def cmd_podcast(args):
    """Generate or produce 2-Host conversational narrative podcast episodes."""
    project_dir = get_projects_dir() / args.book
    os.environ["CURRENT_PROJECT_DIR"] = str(project_dir.resolve())
    chapters = _parse_chapters_arg(args)

    use_hindi = getattr(args, "hindi", False) or not getattr(args, "english", False)
    overwrite = getattr(args, "overwrite", False)

    if getattr(args, "produce", False):
        from audiobook_factory.podcast.orchestrator import PodcastOrchestrator
        orchestrator = PodcastOrchestrator()
        target_chapters = chapters or ([args.chapter] if getattr(args, "chapter", None) is not None else [1])
        print(f"[*] Producing 2-Host Podcast episodes for '{args.book}' ({len(target_chapters)} chapters)...")
        results = []
        for ch in target_chapters:
            res = orchestrator.produce_podcast_episode(
                project_dir=project_dir,
                chapter_num=ch,
                use_hindi=use_hindi,
                target_lufs=getattr(args, "target_lufs", -16.0),
                workers=getattr(args, "workers", 3),
                overwrite=overwrite,
            )
            results.append(res)
            print(f"[OK] Produced Episode for Chapter {ch}: {res['master_file']} ({res['duration_min']} min, {res['total_turns']} turns)")
        print(f"\n[OK] All {len(results)} podcast episodes produced successfully!")
    else:
        from audiobook_factory.podcast import generate_project_podcasts
        pod_dir = generate_project_podcasts(
            project_dir,
            use_hindi=use_hindi,
            overwrite=overwrite,
            chapters=chapters,
        )
        print(f"\n[OK] 2-Host Podcast episodes generated successfully at: {pod_dir}")




def cmd_synthesize(args):
    """Room 4: Synthesize chapter scripts via local Qwen3-TTS (default) or optional Gemini TTS."""
    project_dir = _resolve_project_dir(args.book)
    scripts_dir = project_dir / "scripts"
    if not scripts_dir.exists():
        raise FileNotFoundError(f"Scripts directory missing at {scripts_dir}. Run 'script' command first.")

    target_chs = _parse_chapters_arg(args)
    script_files = _select_chapter_files(scripts_dir, "chapter_*_script.json", target_chs)
    if not script_files:
        raise FileNotFoundError(f"No script files found in {scripts_dir}")

    backend = (getattr(args, "backend", "qwen3") or "qwen3").lower()
    if backend in ("qwen3", "qwen3-tts", "qwen"):
        from audiobook_factory.tts.providers.qwen_adapter import (
            DEFAULT_NARRATOR_INSTRUCT,
            DEFAULT_QWEN_VOICE,
            QwenTTSAdapter,
        )
        from audiobook_factory.tts.qwen_runner import (
            load_cast_map,
            synthesize_chapter_with_qwen,
        )

        audio_dir = project_dir / "audio_chunks"
        audio_dir.mkdir(parents=True, exist_ok=True)
        cast_map = load_cast_map(Path(args.cast_map)) if getattr(args, "cast_map", None) else None
        voice = getattr(args, "voice", None) or DEFAULT_QWEN_VOICE
        language = getattr(args, "language", "english") or "english"
        instruct = getattr(args, "instruct", None) or DEFAULT_NARRATOR_INSTRUCT
        batch_size = max(1, int(getattr(args, "batch_size", 1) or 1))
        overwrite = bool(getattr(args, "overwrite", False))
        resume = not overwrite and bool(getattr(args, "resume", True))
        force_solo = bool(getattr(args, "solo", False))

        adapter = QwenTTSAdapter(config={"default_instruct": instruct})
        try:
            for sf in script_files:
                ch_num = _parse_chapter_num(sf)
                manifest = synthesize_chapter_with_qwen(
                    script_file=sf,
                    chapter_num=ch_num,
                    output_dir=audio_dir,
                    adapter=adapter,
                    default_voice=voice,
                    language=language,
                    instruct=instruct,
                    cast_map=cast_map,
                    force_solo=force_solo,
                    batch_size=batch_size,
                    resume=resume,
                    overwrite=overwrite,
                    voice_map_path=project_dir / "qwen_voice_map.json",
                )
                print(
                    f"  [+] Chapter {ch_num}: {manifest['synthesized_now']} rendered, "
                    f"{manifest['resumed']} resumed, {manifest['generated_audio_sec']}s audio "
                    f"(RTF {manifest['rtf']}x)"
                )
        finally:
            adapter.unload()

        print(f"\n[OK] Qwen3-TTS synthesis complete for {len(script_files)} chapter(s) -> {audio_dir}")
        return

    # Optional isolated Gemini TTS backend (requires .env keys)
    dispatcher = TTSDispatcher(
        project_dir=project_dir,
        default_backend=backend,
        default_voice=getattr(args, "voice", "Aoede") or "Aoede",
    )
    use_multicast = os.environ.get("USE_LEGACY_TTS_DISPATCHER", "false").lower() not in ("true", "1", "yes")
    if use_multicast:
        from audiobook_factory.tts.facades.multi_cast_client import MultiCastStudioClient

        client = MultiCastStudioClient()
        mastered_dir = project_dir / "mastered"
        mastered_dir.mkdir(parents=True, exist_ok=True)
        cast_lock = project_dir / "casting" / "cast_lock.json"
        if not cast_lock.exists():
            cast_lock = project_dir / "book_bible.json"
        for sf in script_files:
            ch_num = _parse_chapter_num(sf)
            with open(sf, "r", encoding="utf-8") as f:
                s_data = json.load(f)
            client.produce_screenplay(
                segments=s_data,
                chapter_num=ch_num,
                output_dir=mastered_dir,
                default_narrator_voice=getattr(args, "voice", "Aoede") or "Aoede",
                cast_lock_file=cast_lock if cast_lock.exists() else None,
                enable_dialogue_rallies=True,
            )
    else:
        for sf in script_files:
            ch_num = _parse_chapter_num(sf)
            dispatcher.synthesize_chapter_script(sf, ch_num)

    print(f"\n[OK] Gemini TTS synthesis complete for {len(script_files)} chapter(s)!")


def cmd_master(args):
    """Room 5: Stitch segments & apply broadcast FFmpeg mastering preset (clean | warm | podcast | studio_clear | clear_cast)."""
    project_dir = _resolve_project_dir(args.book)
    audio_dir = project_dir / "audio_chunks"
    mastered_dir = project_dir / "mastered"
    mastered_dir.mkdir(parents=True, exist_ok=True)
    scripts_dir = project_dir / "scripts"

    target_chs = _parse_chapters_arg(args)
    script_files = (
        _select_chapter_files(scripts_dir, "chapter_*_script.json", target_chs)
        if scripts_dir.exists()
        else []
    )
    if not script_files:
        # Discover chapters purely from audio_chunks if scripts were skipped/moved.
        found_chs = sorted(
            {
                int(m.group(1))
                for p in audio_dir.glob("c*_s*.wav")
                if (m := re.search(r"^c(\d+)_s\d+", p.name))
            }
        )
        if target_chs:
            found_chs = [c for c in found_chs if c in target_chs]
        if not found_chs:
            raise FileNotFoundError(f"No audio chunks found in {audio_dir}. Run 'synthesize' first.")
        chapter_specs = [(c, f"chapter_{c:03d}", None) for c in found_chs]
    else:
        chapter_specs = [
            (_parse_chapter_num(sf), sf.stem.replace("_script", ""), sf)
            for sf in script_files
        ]

    from audiobook_factory.audio.encoder import ChapterDeliveryEncoder
    from audiobook_factory.audio.presets import (
        get_mastering_preset,
        master_wav_with_preset,
        stitch_chapter_premaster,
    )

    preset_name = getattr(args, "preset", "warm") or "warm"
    preset = get_mastering_preset(preset_name)
    target_lufs = getattr(args, "target_lufs", None)
    true_peak = getattr(args, "true_peak", None)
    tempo = getattr(args, "tempo", None)
    encoder = ChapterDeliveryEncoder()

    for ch_num, chap_stem, sf in chapter_specs:
        # Prefer synthesis manifest ordering/paths so stale WAVs from previous voices never leak in.
        manifest_file = audio_dir / f"c{ch_num:03d}_synthesis_manifest.json"
        segments: List[Path] = []
        pauses: Optional[List[int]] = None
        speakers: Optional[List[str]] = None
        manifest_ok = False
        if manifest_file.exists():
            try:
                m_data = json.loads(manifest_file.read_text(encoding="utf-8"))
                m_segs = m_data.get("segments", [])
                cand_paths = [Path(s["audio_path"]) for s in m_segs if s.get("audio_path") and Path(s["audio_path"]).exists()]
                if cand_paths and len(cand_paths) == len(m_segs):
                    segments = cand_paths
                    pauses = [int(s.get("pause_after_ms", 420)) for s in m_segs]
                    speakers = [str(s.get("speaker") or "Narrator") for s in m_segs]
                    manifest_ok = True
                else:
                    print(
                        f"  [!] Warning: {manifest_file.name} references {len(m_segs)} segment(s) "
                        f"but only {len(cand_paths)} exist on disk. Using safe default pauses (no script misalignment)."
                    )
            except Exception as e:
                print(f"  [!] Warning: Could not parse {manifest_file.name} ({e}); falling back to WAV scan.")
                segments = []
                pauses = None
                speakers = None

        if not segments:
            raw_segments = sorted(audio_dir.glob(f"c{ch_num:03d}_s*.wav"))
            if not raw_segments:
                print(f"[!] Warning: No audio segments found for chapter {ch_num}, skipping.")
                continue

            # Deduplicate multiple takes per segment index (keep latest modified).
            seg_dict: dict[int, Path] = {}
            for p in raw_segments:
                m_s = re.search(r"_s(\d{4})_", p.name)
                if m_s:
                    s_idx = int(m_s.group(1))
                    if s_idx not in seg_dict or p.stat().st_mtime > seg_dict[s_idx].stat().st_mtime:
                        seg_dict[s_idx] = p
            segments = [seg_dict[k] for k in sorted(seg_dict)] if seg_dict else raw_segments

        if pauses is None and not manifest_ok and sf and sf.exists():
            try:
                script_data = json.loads(sf.read_text(encoding="utf-8"))
                if len(script_data) == len(segments):
                    pauses = [int(s.get("pause_after_ms", 420)) for s in script_data]
                    speakers = [str(s.get("speaker") or "Narrator") for s in script_data]
                else:
                    print(
                        f"  [!] Warning: Script has {len(script_data)} segments vs {len(segments)} WAVs; "
                        f"using uniform 420ms pauses instead of misaligned script pauses."
                    )
            except Exception:
                pauses = None

        premaster_wav = mastered_dir / f"{chap_stem}_premaster.wav"
        master_wav = mastered_dir / f"{chap_stem}_mastered.wav"
        master_m4a = mastered_dir / f"{chap_stem}_mastered.m4a"
        ledger_json = mastered_dir / f"{chap_stem}_mastering_ledger.json"

        _, premaster_dur = stitch_chapter_premaster(
            segment_paths=segments,
            output_wav=premaster_wav,
            pauses_after_ms=pauses,
            head_pad_sec=preset.head_pad_sec,
            tail_pad_sec=preset.tail_pad_sec,
            room_tone_dbfs=preset.room_tone_dbfs,
            compact_internal_silences=True,
            max_chunk_gain_db=preset.max_chunk_gain_db,
            narrator_max_chunk_gain_db=preset.narrator_max_chunk_gain_db,
            dialogue_max_chunk_gain_db=preset.dialogue_max_chunk_gain_db,
            speakers=speakers,
            spatial_cast_pan=preset.spatial_cast_pan,
            trim_excess_head_ms=preset.trim_excess_head_ms,
            min_tail_pad_ms=preset.min_tail_pad_ms,
            analog_warmth=preset.analog_warmth,
            booth_reverb_wet=preset.booth_reverb_wet,
            embed_room_tone=False,
        )
        stats = master_wav_with_preset(
            input_wav=premaster_wav,
            output_wav=master_wav,
            preset_name=preset.name,
            target_lufs=target_lufs,
            true_peak_dbtp=true_peak,
            tempo=tempo,
            room_tone_dbfs=preset.room_tone_dbfs,
        )
        encoder.encode_chapter_m4a(
            input_wav=master_wav,
            output_m4a=master_m4a,
            target_bitrate="192k",
            max_true_peak_dbtp=float(true_peak if true_peak is not None else preset.true_peak_dbtp),
        )
        ledger = {
            "chapter_num": ch_num,
            "preset": preset.name,
            "segments_count": len(segments),
            "duration_sec": premaster_dur,
            "premaster_wav": str(premaster_wav),
            "master_wav": str(master_wav),
            "master_m4a": str(master_m4a),
            **stats,
        }
        ledger_json.write_text(json.dumps(ledger, ensure_ascii=False, indent=2), encoding="utf-8")
        print(
            f"  [+] Chapter {ch_num} mastered ({preset.name}): {master_m4a.name} | "
            f"{premaster_dur:.2f}s | {stats['output_lufs']} LUFS | TP {stats['output_true_peak_dbtp']} dBTP"
        )

    print(f"\n[OK] All chapters mastered ({preset.name}) at: {mastered_dir}")



def cmd_produce(args):
    """Single-command chapter or full-book production (Vocals-Only Audible Standard)."""
    if getattr(args, "flow", True) and not getattr(args, "no_flow", False):
        os.environ["AUDIBLE_FLOW_MODE"] = "true"
        os.environ["AUDIBLE_CLEAN_DSP"] = "true"
        os.environ["AUDIBLE_ROOM_TONE"] = "true"
    elif getattr(args, "no_flow", False):
        os.environ["AUDIBLE_FLOW_MODE"] = "false"
    if getattr(args, "clean_dsp", False):
        os.environ["AUDIBLE_CLEAN_DSP"] = "true"

    project_dir = get_projects_dir() / args.book
    orchestrator = PipelineOrchestrator(get_projects_dir())

    if args.chapter:
        print(f"[*] Producing Vocals Master Chapter {args.chapter} for '{args.book}'...")
        res = orchestrator.produce_chapter(
            project_dir=project_dir,
            chapter_num=args.chapter,
            voice=args.voice,
            workers=args.workers,
        )
        print(f"\n[OK] Chapter {args.chapter} produced successfully!")
        print(f"     Master File : {res['master_file']}")
        print(f"     Ledger File : {res['ledger_file']}")
        print(f"     Duration    : {res['duration_min']} minutes ({res['total_segments']} segments)")
    elif args.all:
        scripts_dir = project_dir / "scripts"
        raw_scripts = sorted(scripts_dir.glob("chapter_*_script.json"))
        scripts_by_ch: dict[int, Path] = {}
        for sf in raw_scripts:
            m = re.search(r"chapter_(\d+)", sf.stem)
            ch_num = int(m.group(1)) if m else 1
            if ch_num not in scripts_by_ch or "_hi_script" in sf.stem:
                scripts_by_ch[ch_num] = sf
        scripts = [scripts_by_ch[k] for k in sorted(scripts_by_ch.keys())]
        print(f"[*] Producing all {len(scripts)} chapters for '{args.book}' (Vocals-Only)...")
        for s_file in scripts:
            m = re.search(r"chapter_(\d+)", s_file.stem, re.IGNORECASE)
            ch_num = int(m.group(1)) if m else 1
            orchestrator.produce_chapter(
                project_dir=project_dir,
                chapter_num=ch_num,
                voice=args.voice,
                workers=args.workers,
            )
        print(f"\n[OK] All {len(scripts)} chapters produced successfully!")
    else:
        print("[!] Please specify --chapter <num> or --all.")



def cmd_auto(args):
    """End-to-end 1-command autonomous pipeline (Qwen3-TTS default; Gemini optional)."""
    input_file = Path(args.file)
    cover = Path(args.cover) if args.cover else None
    workers = getattr(args, "workers", 3)
    force_gate = getattr(args, "force_gate", False)
    chapters = _parse_chapters_arg(args)

    if getattr(args, "flow", True) and not getattr(args, "no_flow", False):
        os.environ["AUDIBLE_FLOW_MODE"] = "true"
        os.environ["AUDIBLE_CLEAN_DSP"] = "true"
        os.environ["AUDIBLE_ROOM_TONE"] = "true"
    elif getattr(args, "no_flow", False):
        os.environ["AUDIBLE_FLOW_MODE"] = "false"

    backend = (getattr(args, "backend", "qwen3") or "qwen3").lower()
    if backend in ("qwen3", "qwen3-tts", "qwen"):
        if getattr(args, "hindi", False):
            raise ValueError(
                "Room 2 Hindi translation is ON HOLD for Qwen3-TTS (Hindi unsupported). "
                "Omit --hindi for English Qwen3-TTS, or pass --backend gemini_tts --hindi."
            )
        from types import SimpleNamespace
        from audiobook_factory.packaging import package_project

        meta = process_book_file(input_file, get_projects_dir(), force_gate=force_gate)
        project_dir = get_projects_dir() / meta["book_id"]

        raw_mode = getattr(args, "mode", None) or "solo"
        if getattr(args, "dramatized", False) or getattr(args, "cast_mode", "solo") == "ensemble":
            raw_mode = "dialogue"

        script_args = SimpleNamespace(
            book=str(project_dir),
            mode=raw_mode,
            max_words=int(getattr(args, "max_words", 90) or 90),
            hindi=False,
            dramatized=(raw_mode == "dialogue"),
            adapter="audiobook",
            flow=getattr(args, "flow", True),
            no_flow=getattr(args, "no_flow", False),
            cast_mode="solo" if raw_mode == "solo" else "ensemble",
            chapter=getattr(args, "chapter", None),
            chapters=getattr(args, "chapters", None),
            overwrite=bool(getattr(args, "overwrite", False)),
            model=None,
        )
        cmd_script(script_args)

        synth_args = SimpleNamespace(
            book=str(project_dir),
            chapter=getattr(args, "chapter", None),
            chapters=getattr(args, "chapters", None),
            backend="qwen3",
            voice=getattr(args, "voice", "ryan") or "ryan",
            language=getattr(args, "language", "english") or "english",
            instruct=getattr(args, "instruct", None),
            cast_map=getattr(args, "cast_map", None),
            solo=(raw_mode == "solo"),
            batch_size=int(getattr(args, "batch_size", 1) or 1),
            overwrite=bool(getattr(args, "overwrite", False)),
            resume=not bool(getattr(args, "overwrite", False)),
        )
        cmd_synthesize(synth_args)

        master_args = SimpleNamespace(
            book=str(project_dir),
            chapter=getattr(args, "chapter", None),
            chapters=getattr(args, "chapters", None),
            preset=getattr(args, "preset", "audible_warm") or "audible_warm",
            target_lufs=None,
            true_peak=None,
            tempo=getattr(args, "tempo", None),
        )
        cmd_master(master_args)

        res = package_project(
            project_dir=project_dir,
            format_mode=getattr(args, "format", "audiobook"),
            cover_image=cover,
            enforce_gate6=bool(getattr(args, "enforce_gate6", False)),
        )
        print(f"\n[DONE] Qwen3-TTS Auto Pipeline complete for '{meta['book_id']}':")
        for k, v in res.get("artifacts", {}).items():
            print(f"  - {k}: {v}")
        return

    cast_mode = getattr(args, "cast_mode", "ensemble")
    dramatized = (cast_mode != "solo") if hasattr(args, "cast_mode") else args.dramatized

    orchestrator = PipelineOrchestrator(get_projects_dir())
    format_mode = getattr(args, "format", "audiobook")
    orchestrator.run_autonomous_pipeline(
        input_file=input_file,
        hindi=args.hindi,
        dramatized=dramatized,
        voice=args.voice,
        cover_image=cover,
        workers=workers,
        force_gate=force_gate,
        chapters=chapters,
        format_mode=format_mode,
    )


