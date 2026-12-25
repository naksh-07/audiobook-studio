#!/usr/bin/env python3
"""
Audiobook Factory - Script Engine: Pass 2 Screenplay Editorial Cleaner.
Provides pronoun disambiguation, alias resolution, narration/dialogue separation,
and dramatic plan metadata attachment.
"""

from __future__ import annotations
import os
import re
from typing import List, Dict, Any, Optional, Tuple

from audiobook_factory.script.normalizer import normalize_speech_text
from audiobook_factory.sanitizer import sanitize_screenplay_segment


def clean_screenplay_pass2(
    raw_items: List[Dict[str, Any]],
    is_hindi: bool = False,
    character_roster: Optional[Dict[str, Any]] = None,
    memory_context: Optional[Any] = None,
    dramatic_plan: Optional[Any] = None,
) -> List[Dict[str, Any]]:
    """
    Pass 2 (Alexandria Pattern): Two-pass pronoun disambiguation, alias resolution,
    unknown speaker fallback, text normalization, continuous 1-based indexing,
    and dramatic metadata enrichment from DramaticPlan.
    """
    alias_map = {}
    gender_map = {}
    if character_roster and "characters" in character_roster:
        chars = character_roster["characters"]
        if isinstance(chars, dict):
            for canon_name, details in chars.items():
                c_clean = canon_name.strip()
                alias_map[c_clean.lower()] = c_clean
                alias_map[c_clean.lower().replace("_", " ")] = c_clean
                alias_map[c_clean.lower().replace(" ", "_")] = c_clean
                if isinstance(details, dict):
                    gender_map[c_clean] = details.get("gender", "neutral").lower()
                    for alias in details.get("aliases", []):
                        if isinstance(alias, str) and alias.strip():
                            a_clean = alias.strip()
                            alias_map[a_clean.lower()] = c_clean
                            alias_map[a_clean.lower().replace("_", " ")] = c_clean
                            alias_map[a_clean.lower().replace(" ", "_")] = c_clean
        elif isinstance(chars, list):
            for c in chars:
                if isinstance(c, dict):
                    c_name = c.get("hindi_name") if is_hindi and c.get("hindi_name") else c.get("english_name", "")
                    if c_name:
                        c_clean = c_name.strip()
                        alias_map[c_clean.lower()] = c_clean
                        alias_map[c_clean.lower().replace("_", " ")] = c_clean
                        alias_map[c_clean.lower().replace(" ", "_")] = c_clean
                        gender_map[c_clean] = c.get("gender", "neutral").lower()
                        eng = c.get("english_name", "")
                        if eng:
                            e_clean = eng.strip()
                            alias_map[e_clean.lower()] = c_clean
                            alias_map[e_clean.lower().replace("_", " ")] = c_clean
                        for alias in c.get("aliases", []):
                            if isinstance(alias, str) and alias.strip():
                                a_clean = alias.strip()
                                alias_map[a_clean.lower()] = c_clean
                                alias_map[a_clean.lower().replace("_", " ")] = c_clean

    last_male_character = "Narrator"
    last_female_character = "Narrator"
    last_active_character = "Narrator"

    MALE_PRONOUNS = {
        "he", "him", "his", "himself", "the man", "the boy", "the lad", "his voice",
        "उसने", "वह", "उसका", "आदमी", "लड़के ने", "युवक ने"
    }
    FEMALE_PRONOUNS = {
        "she", "her", "hers", "herself", "the woman", "the girl", "the lady", "her voice",
        "लड़की", "महिला", "उसने (महिला)", "स्त्री"
    }

    final_script = []
    for idx, item in enumerate(raw_items, 1):
        speaker = item.get("speaker", "Narrator").strip()
        speaker = speaker.strip(" \"':()[]")
        speaker_lower = speaker.lower()

        # Robust alias matching with article and punctuation normalization
        clean_key = speaker_lower.strip()
        stripped_key = re.sub(r"^(?:the|a|an|वह|उस)\s+", "", clean_key)

        if clean_key in alias_map:
            speaker = alias_map[clean_key]
        elif stripped_key in alias_map:
            speaker = alias_map[stripped_key]
        elif f"the {clean_key}" in alias_map:
            speaker = alias_map[f"the {clean_key}"]
        elif clean_key.replace("_", " ") in alias_map:
            speaker = alias_map[clean_key.replace("_", " ")]
        elif stripped_key.replace("_", " ") in alias_map:
            speaker = alias_map[stripped_key.replace("_", " ")]
        elif clean_key.replace(" ", "_") in alias_map:
            speaker = alias_map[clean_key.replace(" ", "_")]
        elif stripped_key.replace(" ", "_") in alias_map:
            speaker = alias_map[stripped_key.replace(" ", "_")]
        else:
            # Check parenthetical annotations e.g. "Hero (Warrior)" or "नायक (योद्धा)"
            m = re.search(r"\(([^)]+)\)", speaker)
            if m:
                inner = m.group(1).strip().lower()
                if inner in alias_map:
                    speaker = alias_map[inner]
                elif inner.replace("_", " ") in alias_map:
                    speaker = alias_map[inner.replace("_", " ")]
            if "(" in speaker and speaker.lower() not in alias_map:
                prefix = speaker.split("(")[0].strip().lower()
                if prefix in alias_map:
                    speaker = alias_map[prefix]
                elif prefix.replace("_", " ") in alias_map:
                    speaker = alias_map[prefix.replace("_", " ")]

            # Word-boundary moniker matching (prevents "Ann" from stealing "Hannah"'s lines).
            if speaker not in alias_map.values():
                spk_low = speaker.lower()
                for alias_k, canon_v in sorted(alias_map.items(), key=lambda kv: len(kv[0]), reverse=True):
                    if len(alias_k) >= 3 and re.search(rf"(?<!\w){re.escape(alias_k)}(?!\w)", spk_low):
                        speaker = canon_v
                        break

        speaker_lower = speaker.lower().strip()

        # Disambiguate pronouns if LLM attributed dialogue to a pronoun
        if item.get("type") == "dialogue":
            if speaker_lower in MALE_PRONOUNS:
                speaker = last_male_character if last_male_character != "Narrator" else last_active_character
            elif speaker_lower in FEMALE_PRONOUNS:
                speaker = last_female_character if last_female_character != "Narrator" else last_active_character
            # NOTE: Generic descriptors like 'stranger', 'voice', or 'someone' are NEVER
            # overwritten to last_active_character to prevent speaker line theft.

        # Dedicated action beat support: keep Foley speaker and action type intact
        is_action_beat = item.get("type") == "action" or speaker_lower == "foley"
        if is_action_beat:
            speaker = "Foley"
        elif not speaker or speaker_lower in ("narrator", "narration", "header", "chapter_header"):
            if item.get("type") == "dialogue":
                # Spoken dialogue must NEVER be attributed to Narrator (Audible Flow Standard)
                resolved = None
                if final_script:
                    prev_txt = final_script[-1].get("text", "")
                    for al_k, al_target in alias_map.items():
                        if len(al_k) >= 3 and al_k in prev_txt.lower():
                            resolved = al_target
                            break
                if not resolved:
                    prev_dialogue_speakers = [
                        s.get("speaker") for s in final_script
                        if s.get("type") == "dialogue" and s.get("speaker") not in ("Narrator", "Foley")
                    ]
                    if prev_dialogue_speakers:
                        last_spk = prev_dialogue_speakers[-1]
                        alt_speakers = [s for s in reversed(prev_dialogue_speakers) if s != last_spk]
                        if alt_speakers:
                            resolved = alt_speakers[0]
                        else:
                            resolved = last_spk
                if not resolved and last_active_character != "Narrator":
                    resolved = last_active_character
                speaker = resolved if resolved else "Narrator"
                if speaker == "Narrator" and last_active_character != "Narrator":
                    speaker = last_active_character
            else:
                speaker = "Narrator"

        # Update active cast trackers
        if speaker not in ("Narrator", "Foley"):
            last_active_character = speaker
            g = gender_map.get(speaker, "neutral")
            if g == "male":
                last_male_character = speaker
            elif g == "female":
                last_female_character = speaker

        sanitized_item = sanitize_screenplay_segment(item, is_hindi)
        if not sanitized_item:
            continue

        cleaned_text = normalize_speech_text(sanitized_item.get("text", ""), is_hindi)
        if not cleaned_text:
            continue

        # Double-Safety Invariant: Auto-split direct dialogue only in legacy drama mode, NEVER in Audible Flow Mode
        audible_flow = os.environ.get("AUDIBLE_FLOW_MODE", "true").lower() in ("true", "1", "yes")
        quote_matches = list(re.finditer(r'["“]([^"”]+)["”]', cleaned_text))
        if quote_matches and speaker == "Narrator" and not audible_flow:
            last_end = 0
            for qm in quote_matches:
                q_start, q_end = qm.span()
                pre_part = cleaned_text[last_end:q_start].strip()
                quote_val = qm.group(1).strip()
                post_snip = cleaned_text[q_end:q_end + 120]

                target_speaker = last_active_character if last_active_character != "Narrator" else "Narrator"
                for al, cn in alias_map.items():
                    if al in pre_part.lower() or al in post_snip.lower():
                        target_speaker = cn
                        break

                if pre_part:
                    final_script.append({
                        "index": len(final_script) + 1,
                        "type": "narration",
                        "speaker": "Narrator",
                        "text": pre_part,
                        "emotion": sanitized_item.get("emotion", "neutral"),
                        "pause_after_ms": 400,
                        "acoustic_env": sanitized_item.get("acoustic_env", "domestic_room"),
                    })

                final_script.append({
                    "index": len(final_script) + 1,
                    "type": "dialogue",
                    "speaker": target_speaker,
                    "text": quote_val,
                    "emotion": sanitized_item.get("emotion", "neutral"),
                    "pause_after_ms": 600,
                    "acting": sanitized_item.get("acting", {}),
                    "spatial": sanitized_item.get("spatial", {}),
                    "acoustic_env": sanitized_item.get("acoustic_env", "domestic_room"),
                })
                last_end = q_end

            remaining_txt = cleaned_text[last_end:].strip()
            tag_regexes = [
                r"^(?:,\s*)?(?:मिस्टर|मिसेज़|उसने|उन्होंने|वह)?[^।!?\.\n]+?(?:ने\s+(?:कहा|पूछा|बोला|लाड़ से कहा|हँसकर कहा)|said|replied|asked|muttered)[,\.\s।]*",
            ]
            for tr in tag_regexes:
                remaining_txt = re.sub(tr, "", remaining_txt, flags=re.IGNORECASE).strip()

            if remaining_txt:
                final_script.append({
                    "index": len(final_script) + 1,
                    "type": "narration",
                    "speaker": "Narrator",
                    "text": remaining_txt,
                    "emotion": sanitized_item.get("emotion", "neutral"),
                    "pause_after_ms": int(sanitized_item.get("pause_after_ms", 600)),
                    "acoustic_env": sanitized_item.get("acoustic_env", "domestic_room"),
                })
            continue

        seg_type = "action" if is_action_beat else sanitized_item.get("type", "narration")
        entry = {
            "index": len(final_script) + 1,
            "type": seg_type,
            "speaker": speaker,
            "text": cleaned_text,
            "emotion": sanitized_item.get("emotion", "neutral"),
            "pause_after_ms": int(sanitized_item.get("pause_after_ms", 600)),
        }
        for field in (
            "acting",
            "spatial",
            "acoustic_env",
            "sfx_cues",
            "music",
            "intensity_level",
            "pre_roll_breath_ms",
            "recommended_pronoun",
            "recommended_register",
            "memory_vocal_constraint",
            "scene_id",
            "scene_idx",
            "beat_id",
            "dramatic_function",
            "character_objective",
            "actioning",
            "subtext",
            "subtext_confidence",
            "surface_emotion",
            "underlying_emotion",
            "tension_before",
            "tension_after",
            "listener_knowledge_state",
            "performance_priority",
            "dramatic_provenance",
            "causal_trigger",
            "consequence",
            "relationship_shift",
            "leverage_holder",
            "dramatic_irony",
            "blocking_directive",
            "narrative_mode",
            "narrative_distance",
            "story_connection",
            "conversational_dynamic",
            "is_interruption",
            "hesitation_pause_ms",
            "silence_intent",
            "_para_idx",
        ):
            if field in sanitized_item:
                entry[field] = sanitized_item[field]

        # Automatic Narrative Mode & Turn Dynamic Detection
        if not entry.get("narrative_mode"):
            if seg_type == "narration":
                entry["narrative_mode"] = "narrator_exposition"
            elif seg_type == "dialogue":
                txt_check = cleaned_text.lower()
                _dev_b = r"(?:(?<=[^a-zA-Z\u0900-\u097F])|^)"
                _dev_be = r"(?=[^a-zA-Z\u0900-\u097F]|$)"
                _is_reported = (
                    re.search(r'\b(?:said that|told them that)\b', cleaned_text, re.IGNORECASE)
                    or re.search(
                        _dev_b + r"(?:बता रहा था कि|कहा कि)" + _dev_be,
                        cleaned_text,
                        re.UNICODE,
                    )
                )
                if "(मन में:" in cleaned_text or "binaural_whisper" in str(entry.get("acoustic_env", "")) or "[whispers] (" in cleaned_text:
                    entry["narrative_mode"] = "internal_monologue"
                elif _is_reported:
                    entry["narrative_mode"] = "reported_speech"
                else:
                    entry["narrative_mode"] = "direct_dialogue"

        if entry.get("type") == "dialogue":
            # Check for interruptions (trailing dashes)
            if cleaned_text.rstrip().endswith(("--", "—", "-")):
                entry["is_interruption"] = True
                if not entry.get("conversational_dynamic"):
                    entry["conversational_dynamic"] = "interruption"
            # Check for hesitation markers (ellipses)
            if "..." in cleaned_text or "…" in cleaned_text:
                if entry.get("hesitation_pause_ms") is None:
                    entry["hesitation_pause_ms"] = 350
                if not entry.get("conversational_dynamic"):
                    entry["conversational_dynamic"] = "hesitation"

        if memory_context is not None and hasattr(memory_context, "apply_performance_guidance_to_segment"):
            prev_dialogue_speaker = None
            for prev_seg in reversed(final_script):
                prev_sp = prev_seg.get("speaker", "Narrator")
                if prev_sp not in ("Narrator", "Foley", speaker):
                    prev_dialogue_speaker = prev_sp
                    break
            entry = memory_context.apply_performance_guidance_to_segment(
                entry,
                target_speaker=prev_dialogue_speaker,
            )

        final_script.append(entry)

    # Attach dramatic plan metadata if not already attached (Scene-Scoped Resolution)
    if dramatic_plan and getattr(dramatic_plan, "scenes", None):
        scene_by_id = {sc.scene_id: sc for sc in dramatic_plan.scenes}
        default_sc = dramatic_plan.scenes[0]

        # 1. Group segment indices strictly by their enclosing scene_id
        scene_segment_indices: Dict[str, List[int]] = {}
        curr_scene_id = default_sc.scene_id
        for s_idx, entry in enumerate(final_script):
            sc_id = entry.get("scene_id")
            if sc_id and sc_id in scene_by_id:
                curr_scene_id = sc_id
            else:
                entry["scene_id"] = curr_scene_id
            scene_segment_indices.setdefault(curr_scene_id, []).append(s_idx)

        # 2. For each scene, map its segments strictly to its own intra-scene beats
        for sc in dramatic_plan.scenes:
            indices = scene_segment_indices.get(sc.scene_id, [])
            if not indices or not sc.beats:
                continue

            num_sc_segs = len(indices)
            num_sc_bts = len(sc.beats)
            segs_per_beat = max(1, num_sc_segs // num_sc_bts)

            for pos_in_scene, s_idx in enumerate(indices):
                b_idx = min(pos_in_scene // segs_per_beat, num_sc_bts - 1)
                bt = sc.beats[b_idx]
                entry = final_script[s_idx]

                entry["scene_id"] = sc.scene_id
                if not entry.get("beat_id"):
                    entry["beat_id"] = bt.beat_id
                if not entry.get("dramatic_function"):
                    entry["dramatic_function"] = bt.dramatic_function
                if entry.get("speaker") not in ("Narrator", "Foley") and bt.objective:
                    if not entry.get("character_objective"):
                        entry["character_objective"] = bt.objective.immediate_goal
                    if not entry.get("actioning"):
                        entry["actioning"] = bt.objective.actioning
                if not entry.get("surface_emotion"):
                    entry["surface_emotion"] = entry.get("emotion") or bt.surface_emotion
                if not entry.get("underlying_emotion") and bt.underlying_emotion:
                    entry["underlying_emotion"] = bt.underlying_emotion
                if not entry.get("subtext") and bt.subtext:
                    entry["subtext"] = bt.subtext
                    entry["subtext_confidence"] = bt.subtext_confidence
                if entry.get("tension_before") is None:
                    entry["tension_before"] = bt.tension_before
                if entry.get("tension_after") is None:
                    entry["tension_after"] = bt.tension_after
                if not entry.get("listener_knowledge_state") and sc.listener_knowledge_state:
                    entry["listener_knowledge_state"] = sc.listener_knowledge_state
                if not entry.get("performance_priority") or entry.get("performance_priority") == "standard":
                    entry["performance_priority"] = bt.performance_priority

                # Attach refined dramatic capabilities
                if not entry.get("causal_trigger") and bt.causal_trigger:
                    entry["causal_trigger"] = bt.causal_trigger
                if not entry.get("consequence") and bt.consequence:
                    entry["consequence"] = bt.consequence
                if not entry.get("relationship_shift") and bt.relationship_shift:
                    entry["relationship_shift"] = bt.relationship_shift.description
                if not entry.get("leverage_holder") and bt.leverage_holder:
                    entry["leverage_holder"] = bt.leverage_holder
                if not entry.get("dramatic_irony") and bt.dramatic_irony:
                    entry["dramatic_irony"] = bt.dramatic_irony
                if not entry.get("blocking_directive") and bt.blocking:
                    entry["blocking_directive"] = bt.blocking.action_description
                if not entry.get("story_connection") and bt.story_connection:
                    entry["story_connection"] = bt.story_connection.description
                if not entry.get("conversational_dynamic") and bt.conversational_dynamic:
                    entry["conversational_dynamic"] = bt.conversational_dynamic.dynamic_type
                if not entry.get("silence_intent") and bt.silence_intent:
                    entry["silence_intent"] = bt.silence_intent.purpose
                if not entry.get("narrative_distance") and sc.narrative_distance:
                    entry["narrative_distance"] = sc.narrative_distance

    # Final Safety Pass: Absolute Prohibition of Narrator Spoken Dialogue (Audible Flow Standard)
    for i, seg in enumerate(final_script):
        if seg.get("type") == "dialogue" and str(seg.get("speaker", "Narrator")).strip().lower() in ("narrator", "narration", "foley", ""):
            prev_spk = None
            for p in reversed(final_script[:i]):
                if p.get("type") == "dialogue" and str(p.get("speaker", "")).strip().lower() not in ("narrator", "narration", "foley", ""):
                    prev_spk = p.get("speaker")
                    break
            next_spk = None
            for n in final_script[i + 1:]:
                if n.get("type") == "dialogue" and str(n.get("speaker", "")).strip().lower() not in ("narrator", "narration", "foley", ""):
                    next_spk = n.get("speaker")
                    break

            resolved = None
            if prev_spk and next_spk and prev_spk == next_spk:
                # Sandwiched turn: must be the interlocutor who spoke with prev_spk
                for p in reversed(final_script[:i]):
                    p_name = p.get("speaker")
                    if p.get("type") == "dialogue" and p_name not in ("Narrator", "Foley", prev_spk):
                        resolved = p_name
                        break
            elif prev_spk:
                # Alternating partner
                for p in reversed(final_script[:i]):
                    p_name = p.get("speaker")
                    if p.get("type") == "dialogue" and p_name not in ("Narrator", "Foley", prev_spk):
                        resolved = p_name
                        break
                if not resolved:
                    resolved = prev_spk
            elif next_spk:
                resolved = next_spk

            if resolved:
                seg["speaker"] = resolved

    # Deterministic Split-Quote Stitching (Audible Flow Standard)
    # Eliminates mid-sentence narrator stutter and unifies character speech turns.
    return stitch_split_dialogue_turns(final_script)


def stitch_split_dialogue_turns(segments: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """
    Deterministic Split-Quote Unifier (Audible Flow Standard):
    If segment[i] and segment[i+2] are both dialogue by the SAME character,
    and segment[i+1] is a short narration tag (< 35 words):
    Rejoins segment[i] and segment[i+2] into a single continuous dialogue turn,
    and positions segment[i+1] as a narrative lead-in BEFORE the dialogue.
    """
    if not segments or len(segments) < 3:
        return segments

    stitched: List[Dict[str, Any]] = []
    i = 0
    n = len(segments)

    while i < n:
        if (
            i + 2 < n
            and segments[i].get("type") == "dialogue"
            and segments[i + 2].get("type") == "dialogue"
            and segments[i].get("speaker") == segments[i + 2].get("speaker")
            and segments[i + 1].get("type") == "narration"
            and (
                segments[i].get("_para_idx") is None
                or segments[i].get("_para_idx") == segments[i + 2].get("_para_idx")
            )
        ):
            narr_text = segments[i + 1].get("text", "").strip()
            narr_words = len(narr_text.split())
            speech_verbs = (
                "said", "asked", "replied", "whispered", "muttered", "shouted", "yelled",
                "cried", "growled", "hissed", "murmured", "breathed", "snapped",
                "कहा", "बोला", "पूछा", "बोली", "फुसफुसाया", "फुसफुसाई", "चिल्लाया",
                "दहाड़ा", "बुदबुदाया", "जवाब दिया", "कहा उसने", "उसने कहा",
            )
            is_speech_tag = narr_words <= 12 and any(v in narr_text.lower() for v in speech_verbs)

            if is_speech_tag:
                d1 = segments[i].get("text", "").strip()
                d2 = segments[i + 2].get("text", "").strip().lstrip(",। ")
                # Preserve mid-sentence comma when second half continues in lowercase.
                if d2 and d2[0].islower() and d1.endswith("."):
                    d1 = d1[:-1] + ","

                # Format narrative lead-in
                narr_lead = narr_text
                if not narr_lead.endswith("—") and not narr_lead.endswith(":"):
                    narr_lead = narr_lead.rstrip(".,।:; ") + "—"

                # Add Narrator lead-in
                narr_item = dict(segments[i + 1])
                narr_item["text"] = narr_lead
                stitched.append(narr_item)

                # Add Unified Dialogue (preserving acting metadata and style)
                unified_item = dict(segments[i])
                unified_item["text"] = f"{d1} {d2}"
                acting1 = segments[i].get("acting", {})
                acting2 = segments[i + 2].get("acting", {})
                if acting2 and acting2 != acting1:
                    style1 = acting1.get("delivery_style", "")
                    style2 = acting2.get("delivery_style", "")
                    if style2 and style2 != style1:
                        unified_item["acting"] = dict(acting1)
                        unified_item["acting"]["delivery_style"] = f"{style1}; {style2}".strip("; ")
                stitched.append(unified_item)

                i += 3
                continue

        stitched.append(segments[i])
        i += 1

    # Re-index all segments sequentially and strip internal paragraph marker.
    for idx, seg in enumerate(stitched, 1):
        seg["index"] = idx
        seg.pop("_para_idx", None)

    return stitched
