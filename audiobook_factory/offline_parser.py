#!/usr/bin/env python3
"""
Audiobook Factory - Offline Screenplay & Super-Chunking Engine.
Provides 100% offline rule-based dialogue/narration parsing and narrator super-chunking
without external LLM calls.
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional, Tuple

from audiobook_factory.script_builder import (
    build_narrator_script,
    clean_screenplay_pass2,
    normalize_speech_text,
)

# English speech verbs for heuristic speaker & emotion detection (novel-agnostic).
_ENG_SPEECH_VERBS = (
    r"said|asked|replied|answered|whispered|murmured|muttered|shouted|yelled|"
    r"screamed|cried|called|snapped|barked|growled|sighed|laughed|chuckled|"
    r"breathed|hissed|demanded|urged|warned|added|continued|observed|noted|"
    r"exclaimed|stammered|pleaded|begged|admitted|agreed|insisted|countered|"
    r"interrupted|finished|began|spoke|told|explained|remarked|commented|"
    r"reported|concluded|declared|announced|promised|suggested|wondered|mused|"
    r"groaned|gasped|recalled|remembered|repeated"
)
_ENG_STOP_SPEAKERS = {
    "i", "we", "you", "he", "she", "it", "they", "them", "him", "her",
    "the", "a", "an", "and", "but", "or", "so", "then", "now", "here", "there",
    "this", "that", "these", "those", "someone", "somebody", "anyone", "nobody",
    "everyone", "voice", "voices", "man", "woman", "boy", "girl", "child",
    "his", "hers", "their", "our", "my", "your", "just", "only", "still", "never",
    "always", "again", "already", "finally", "slowly", "softly", "quietly",
    "suddenly", "quickly", "gently", "firmly", "coldly", "warmly", "sharply",
    "when", "while", "after", "before", "from", "with", "into", "onto", "for",
    "yes", "no", "well", "oh", "ah", "however", "meanwhile", "instead", "outside",
    "inside", "down", "up", "chapter", "part", "book", "scene", "act",
    "monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday",
    "january", "february", "march", "april", "may", "june", "july", "august",
    "september", "october", "november", "december",
    "tears", "silence", "wind", "rain", "god", "nothing", "everything", "something",
    "anything", "everyone", "everybody", "morning", "evening", "night", "today",
    "tomorrow", "yesterday", "never", "please", "sorry", "thanks", "thank",
}

_ENG_TAG_AFTER_RE = re.compile(
    rf"\b((?:(?:Mr|Mrs|Ms|Dr|Prof|Sir|Lord|Lady|Captain|Detective)\.?\s+)?[A-Z][a-zA-Z'-]+(?:\s+[A-Z][a-zA-Z'-]+)?)\s+(?:{_ENG_SPEECH_VERBS})\b"
)
_ENG_TAG_INV_RE = re.compile(
    rf"\b(?:{_ENG_SPEECH_VERBS})\s+((?:(?:Mr|Mrs|Ms|Dr|Prof|Sir|Lord|Lady|Captain|Detective)\.?\s+)?[A-Z][a-zA-Z'-]+(?:\s+[A-Z][a-zA-Z'-]+)?)\b"
)
_ENG_ACTION_SUBJ_RE = re.compile(
    r"(?:^|[.!?]\s+)([A-Z][a-zA-Z'-]+)\s+(?:[a-z]+ed|did|was|were|had|shook|nodded|turned|smiled|frowned|stepped|paused|stared|looked|glanced|leaned|sat|stood|rose|sighed|laughed|took|put|set|held|opened|closed|dropped|pulled|pushed|raised|lowered|crossed|descended|climbed|walked|ran|froze|waited|hesitated|kept|heard|saw|felt|spoke|began|went|came|knew|thought|left)\b"
)

_ENG_EMOTION_CUES: Tuple[Tuple[Tuple[str, ...], str], ...] = (
    (("whisper", "hush", "softly", "quietly", "murmur", "breath"), "whispering"),
    (("shout", "yell", "scream", "roar", "bellow", "bark"), "urgent"),
    (("laugh", "chuckl", "grin", "smil", "amused"), "happy"),
    (("sigh", "sob", "weep", "cried", "mourn", "sadly", "soft"), "sad"),
    (("snap", "hiss", "growl", "mutter", "coldly", "sharply", "frown", "angr"), "tense"),
)


def _infer_english_speaker(
    prev_text: str,
    next_text: str,
    active_characters: List[str],
    recent_dialogue_speakers: List[str],
) -> str:
    """
    Heuristically detects an English speaker from surrounding speech tags & action beats:
    1. Explicit speech tag after quote ("...", Elena said / "...", said Marcus)
    2. Explicit speech tag before quote (Elena said, "...")
    3. Action beat subject in the preceding sentence (Julian did not look up... "...")
    4. Known character name appearing in preceding sentence
    5. Trailing action/name mention only if nothing precedes
    6. Most recent active dialogue speaker
    """
    context_after = next_text[:90].strip()
    context_before = prev_text[-140:].strip()

    def _clean_candidate(raw: str) -> Optional[str]:
        cand = raw.strip(" ,.;:!?\"'—–-")
        if not cand or len(cand) < 2:
            return None
        first_word = cand.split()[0].lower().rstrip(".")
        if first_word in _ENG_STOP_SPEAKERS:
            return None
        return cand

    # 1. Explicit trailing speech tag: `"...", Elena said` or `"...", said Marcus`
    for pattern in (_ENG_TAG_AFTER_RE, _ENG_TAG_INV_RE):
        m = pattern.match(context_after) or pattern.search(context_after[:45])
        if m:
            cand = _clean_candidate(m.group(1))
            if cand:
                return cand

    # 2. Explicit leading speech tag: `Elena said, "..."` or `said Marcus, "..."`
    for pattern in (_ENG_TAG_AFTER_RE, _ENG_TAG_INV_RE):
        matches = list(pattern.finditer(context_before))
        for m in reversed(matches):
            cand = _clean_candidate(m.group(1))
            if cand:
                return cand

    # 3. Leading action beat subject: `Julian did not look up. He set his pen down. "..."`
    beat_matches = list(_ENG_ACTION_SUBJ_RE.finditer(context_before))
    for m in reversed(beat_matches):
        cand = _clean_candidate(m.group(1))
        if cand:
            return cand

    # 4. Known character name mentioned in preceding text (right-most wins)
    best_prev: Optional[Tuple[int, str]] = None
    for ac in active_characters:
        if not ac or ac in ("Narrator", "Foley"):
            continue
        for m in re.finditer(rf"\b{re.escape(ac)}\b", context_before, re.IGNORECASE):
            if best_prev is None or m.start() >= best_prev[0]:
                best_prev = (m.start(), ac)
    if best_prev:
        return best_prev[1]

    # 5. Fallback: known character name in trailing context (only when no preceding clue)
    for ac in sorted(active_characters, key=len, reverse=True):
        if ac and ac not in ("Narrator", "Foley") and re.search(rf"\b{re.escape(ac)}\b", context_after, re.IGNORECASE):
            return ac

    # 6. Pronoun / untagged continuation: alternate between recent 2 speakers when available.
    if len(recent_dialogue_speakers) >= 2 and recent_dialogue_speakers[-1] != recent_dialogue_speakers[-2]:
        return recent_dialogue_speakers[-2]
    if recent_dialogue_speakers:
        return recent_dialogue_speakers[-1]
    return "Narrator"


_ENG_QUOTE_DOUBLE_RE = re.compile(r'["“]([^"”]+)["”]')
# Matches British single-quoted dialogue ('...') while ignoring intra-word apostrophes (won't, butcher's)
# and short leading elisions ('im, 'em, 'tis, 'twas).
_ENG_QUOTE_SINGLE_RE = re.compile(
    r"(?:(?<=^)|(?<=[\s(\[—–\-]))'(?!im\b|em\b|tis\b|twas\b|n\b|d\b|s\b|re\b|ve\b|ll\b|m\b)([^'\n]+(?:['’](?:[a-zA-Z]|im\b|em\b|s\b|t\b|d\b|re\b|ve\b|ll\b|m\b)[^'\n]*)*)'(?=$|[\s.,!?;:)\—–\]\"”])",
    re.UNICODE,
)


def _split_english_quote_parts(paragraph: str) -> Optional[List[str]]:
    """
    Splits a paragraph into alternating [narration, quote, narration, quote, ...] parts.
    Detects whether a paragraph uses double quotes ("..." / “...”) OR British single quotes ('...'),
    preventing nested double quotes inside British dialogue (e.g. 'drop the "sir"') from
    shattering the outer single-quoted line.
    """
    p = paragraph.strip()
    starts_single = p.startswith(("'", "‘")) and not p.startswith(('"', "“"))
    double_matches = list(_ENG_QUOTE_DOUBLE_RE.finditer(p))
    single_matches = [
        m for m in _ENG_QUOTE_SINGLE_RE.finditer(p) if re.search(r"[A-Za-z]", m.group(1))
    ]

    # Prefer single-quote parsing when paragraph starts with a single quote or has far more
    # single-quoted speech than double-quoted spans (classic UK/Orbit/Gollancz typography).
    use_single = False
    if single_matches:
        if not double_matches or starts_single:
            use_single = True
        else:
            double_chars = sum(len(m.group(1)) for m in double_matches)
            single_chars = sum(len(m.group(1)) for m in single_matches)
            if single_chars > double_chars * 1.5:
                use_single = True

    if use_single:
        parts: List[str] = []
        pos = 0
        for m in single_matches:
            parts.append(p[pos : m.start()])
            parts.append(m.group(1))
            pos = m.end()
        parts.append(p[pos:])
        return parts

    if double_matches:
        return _ENG_QUOTE_DOUBLE_RE.split(p)
    return None


def _infer_english_emotion(dialogue_text: str, context_tag: str) -> str:
    ctx_low = context_tag.lower()
    for keys, emotion in _ENG_EMOTION_CUES:
        if any(k in ctx_low for k in keys):
            return emotion
    if "?" in dialogue_text:
        return "curious"
    if "!" in dialogue_text:
        return "excited"
    return "neutral"


def build_narrator_superchunks(
    text: str,
    is_hindi: bool = False,
    max_words: int = 550,
) -> List[Dict[str, Any]]:
    """
    Consolidates novel chapters into clean speech blocks voiced by Narrator.
    Respects max_words per chunk while preserving paragraph & sentence boundaries.
    """
    clean_text = text.strip()
    if not clean_text:
        return []

    hindi_dialogue_dash = re.compile(
        r"([^।?!.\n]{1,35}?(?:ने\s*(?:कहा|पूछा|जवाब\s*दिया|बोला|बोली)|कहता\s*है|कहती\s*है|कहता|कहती|पूछता|पूछती|बोला|बोली|कहा\s*था|कहा|जवाब\s*दिया|जवाब\s*देती|कह\s*देती\s*थी|हंसते\s*हुए\s*कहता|हंसते\s*हुए\s*कहा|हंसकर\s*कहा))\s*[-—:]\s*",
        re.DOTALL,
    )

    raw_paragraphs = clean_text.split("\n\n")
    paragraphs = []

    for p in raw_paragraphs:
        p_strip = p.strip()
        if not p_strip:
            continue
        if len(p_strip.split()) <= max_words:
            paragraphs.append(p_strip)
        else:
            sentence_delims = r"([।?!.\n])\s*"
            parts = re.split(sentence_delims, p_strip)
            temp_p = ""
            for i in range(0, len(parts) - 1, 2):
                sent = parts[i] + parts[i + 1]
                if len((temp_p + " " + sent).split()) > max_words and temp_p:
                    paragraphs.append(temp_p.strip())
                    temp_p = sent
                else:
                    temp_p = (temp_p + " " + sent).strip()
            if len(parts) % 2 == 1 and parts[-1].strip():
                temp_p = (temp_p + " " + parts[-1]).strip()
            if temp_p:
                paragraphs.append(temp_p)

    chunks = []
    curr_paras = []
    curr_words = 0

    for p in paragraphs:
        if p.startswith("#"):
            if curr_paras:
                chunks.append(("\n\n".join(curr_paras), 800, "narration"))
                curr_paras = []
                curr_words = 0
            chunks.append((p.lstrip("#").strip(), 1200, "chapter_header"))
            continue

        if p in ("---", "* * *", "***", "— — —", "___"):
            if curr_paras:
                chunks.append(("\n\n".join(curr_paras), 1200, "narration"))
                curr_paras = []
                curr_words = 0
            continue

        if is_hindi or any("\u0900" <= ch <= "\u097f" for ch in p):
            p_formatted = hindi_dialogue_dash.sub(r'\1, "... ', p)
        else:
            p_formatted = p

        words_in_p = len(p_formatted.split())
        if curr_words + words_in_p > max_words and curr_paras:
            chunks.append(("\n\n".join(curr_paras), 800, "narration"))
            curr_paras = [p_formatted]
            curr_words = words_in_p
        else:
            curr_paras.append(p_formatted)
            curr_words += words_in_p

    if curr_paras:
        chunks.append(("\n\n".join(curr_paras), 1000, "narration"))

    segments = []
    for idx, (chunk_text, pause_ms, seg_type) in enumerate(chunks, 1):
        cleaned = normalize_speech_text(chunk_text, is_hindi=is_hindi)
        # Do NOT emit Gemini XML tags (<whisper>, <short pause>) — Qwen3-TTS reads them aloud.
        emotion = "neutral"
        if re.search(r"\[(?:whispers|whispering)\]", cleaned, flags=re.IGNORECASE):
            emotion = "whispering"
        elif re.search(r"\[(?:laugh|chuckle)\]", cleaned, flags=re.IGNORECASE):
            emotion = "happy"
        cleaned = re.sub(r"\[(?:pause|silence)\]", " ... ", cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(r"\[(?:whispers|whispering|sighs|sigh|gasp|gasps|laugh|chuckle)\]", "", cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(r"\s{2,}", " ", cleaned).strip()

        segments.append({
            "index": idx,
            "type": seg_type,
            "speaker": "Narrator",
            "text": cleaned,
            "emotion": emotion,
            "style": "calm, warm, measured audiobook narrator with clear diction and natural pacing",
            "pause_after_ms": pause_ms,
        })

    return segments


def parse_literature_offline(
    literature_text: str,
    is_hindi: bool = False,
    mode: str = "narrator",
    max_chunk_words: int = 550,
    character_roster: Optional[Dict[str, Any]] = None,
) -> List[Dict[str, Any]]:
    """
    100% OFFLINE Screenplay Generator.
    Converts raw novel prose or script text into standard Screenplay JSON segments
    without making any external LLM/API calls. Zero keys, zero rate limits, sub-second speed.
    """
    clean_text = literature_text.strip()
    if not clean_text:
        return []

    mode = (mode or "narrator").lower()

    if mode in ("solo", "narrator", "superchunk", "auto"):
        return build_narrator_superchunks(clean_text, is_hindi=is_hindi, max_words=max_chunk_words)

    if mode == "screenplay":
        raw_items = []
        lines = clean_text.splitlines()
        # Allow dots in titles ('Dr. Vance:') & hyphens inside names ('Elena-Marie:');
        # require colon/en-dash/em-dash (or spaced hyphen ' - ') and skip URLs.
        script_pattern = re.compile(
            r"^([A-Za-z0-9_.\u0900-\u097F][A-Za-z0-9_.\-\u0900-\u097F\s]{1,28}?)(?:[:–—]|\s+-\s+)\s*(.+)$"
        )
        _url_schemes = {"http", "https", "ftp", "mailto", "file"}
        for line in lines:
            line_str = line.strip()
            if not line_str:
                continue
            m = script_pattern.match(line_str)
            if m and m.group(1).strip().lower() not in _url_schemes and not m.group(2).strip().startswith("//"):
                spk = m.group(1).strip()
                dia = m.group(2).strip()
                spk_lower = spk.lower()
                if spk_lower in ("narrator", "narration", "विवरण", "सूत्रधार"):
                    raw_items.append({
                        "index": len(raw_items) + 1,
                        "type": "narration",
                        "speaker": "Narrator",
                        "text": dia,
                        "emotion": "neutral",
                        "pause_after_ms": 600,
                    })
                else:
                    raw_items.append({
                        "index": len(raw_items) + 1,
                        "type": "dialogue",
                        "speaker": spk,
                        "text": dia,
                        "emotion": "neutral",
                        "pause_after_ms": 450,
                    })
            else:
                raw_items.append({
                    "index": len(raw_items) + 1,
                    "type": "narration",
                    "speaker": "Narrator",
                    "text": line_str,
                    "emotion": "neutral",
                    "pause_after_ms": 700,
                })
        return clean_screenplay_pass2(raw_items, is_hindi=is_hindi, character_roster=character_roster)

    # mode == 'dialogue'
    hindi_cue_pattern = re.compile(
        r"(?:^|[।?!.\n])\s*([^।?!.\n]{0,35}?(?:ने\s*(?:कहा|पूछा|जवाब\s*दिया|बोला|बोली)|कहता\s*है|कहती\s*है|कहता|कहती|पूछता|पूछती|बोला|बोली|कहा\s*था|कहा|जवाब\s*दिया|जवाब\s*देती|कह\s*देती\s*थी|हंसते\s*हुए\s*कहता|हंसते\s*हुए\s*कहा|हंसकर\s*कहा)\s*[-—:])\s*",
        re.DOTALL,
    )
    eng_quote_pat = re.compile(r'["“]([^"”]+)["”]')

    active_characters: List[str] = []
    if character_roster and "characters" in character_roster:
        chars = character_roster["characters"]
        if isinstance(chars, dict):
            active_characters = list(chars.keys())
        elif isinstance(chars, list):
            active_characters = [c.get("english_name", "") for c in chars if isinstance(c, dict)]

    raw_paragraphs = [p.strip() for p in clean_text.split("\n\n") if p.strip()]
    # Merge consecutive multi-paragraph quotes where paragraph N opens a double or British single quote without closing it.
    def _has_unclosed_quote(para: str) -> Optional[str]:
        if para.startswith(('"', "“")):
            if len(re.findall(r'["“”]', para)) % 2 == 1 and not para.endswith(('"', "”")):
                return "double"
        if para.startswith(("'", "‘")) and not para.startswith(('"', "“")):
            edges = re.findall(
                r"(?:^|[\s(\[—–\-])'(?!im\b|em\b|tis\b|twas\b|n\b|d\b|s\b|re\b|ve\b|ll\b|m\b)|‘|['’](?=$|[\s.,!?;:)\—–\]])",
                para,
            )
            if len(edges) % 2 == 1 and not re.search(r"['’]$", para):
                return "single"
        return None

    paragraphs: List[str] = []
    pi = 0
    while pi < len(raw_paragraphs):
        cur_p = raw_paragraphs[pi]
        q_kind = _has_unclosed_quote(cur_p)
        while (
            q_kind is not None
            and pi + 1 < len(raw_paragraphs)
            and not raw_paragraphs[pi + 1].startswith(("#", "---", "***"))
        ):
            nxt = raw_paragraphs[pi + 1]
            has_close = bool(re.search(r'["”]', nxt)) if q_kind == "double" else bool(re.search(r"['’]", nxt))
            if not has_close:
                break
            pi += 1
            cur_p = f"{cur_p} {nxt}"
            q_kind = _has_unclosed_quote(cur_p)
        paragraphs.append(cur_p)
        pi += 1

    raw_items: List[Dict[str, Any]] = []
    recent_dialogue_speakers: List[str] = []

    for para_idx, p_clean in enumerate(paragraphs):
        if p_clean.startswith("#"):
            raw_items.append({
                "index": len(raw_items) + 1,
                "type": "chapter_header",
                "speaker": "Narrator",
                "text": p_clean.lstrip("#").strip(),
                "emotion": "neutral",
                "pause_after_ms": 1200,
            })
            continue

        if p_clean in ("---", "* * *", "***", "— — —", "___"):
            if raw_items:
                raw_items[-1]["pause_after_ms"] = max(raw_items[-1].get("pause_after_ms", 600), 1200)
            continue

        h_matches = (
            list(hindi_cue_pattern.finditer(p_clean))
            if (is_hindi or any("\u0900" <= ch <= "\u097f" for ch in p_clean))
            else []
        )

        if h_matches:
            first_start = h_matches[0].start()
            if first_start > 0:
                lead_narr = p_clean[:first_start].strip()
                if len(lead_narr.split()) > 2:
                    raw_items.append({
                        "index": len(raw_items) + 1,
                        "type": "narration",
                        "speaker": "Narrator",
                        "text": lead_narr,
                        "emotion": "neutral",
                        "pause_after_ms": 500,
                    })

            for i, m in enumerate(h_matches):
                cue_text = m.group(1).strip()
                body_start = m.end()
                body_end = h_matches[i + 1].start() if i + 1 < len(h_matches) else len(p_clean)
                dia_text = p_clean[body_start:body_end].strip()
                if not dia_text:
                    continue

                detected_spk = "Narrator"
                if any(w in cue_text for w in ("मैंने", "मैं", "कहती", "बोली", "देती")):
                    detected_spk = "Protagonist"
                elif any(w in cue_text for w in ("वह", "उसने")):
                    detected_spk = recent_dialogue_speakers[-1] if recent_dialogue_speakers else "He"
                else:
                    words = [w.strip("-—: ।?!,.`'\"") for w in cue_text.split()]
                    stop_words = {
                        "इस", "पर", "तो", "जैसे", "अक्सर", "मुझसे", "ने", "भी", "हंसते", "हुए",
                        "कहता", "कहती", "पूछता", "पूछती", "बोला", "बोली", "कहा", "था", "थी", "है",
                        "जवाब", "दिया", "देती", "देता", "कर", "हंसकर",
                    }
                    clean_words = [w for w in words if w and w not in stop_words]
                    if clean_words:
                        detected_spk = clean_words[-1]
                    else:
                        detected_spk = recent_dialogue_speakers[-1] if recent_dialogue_speakers else "Narrator"

                if detected_spk not in ("Narrator", "Foley") and detected_spk not in active_characters:
                    active_characters.append(detected_spk)

                if detected_spk != "Narrator":
                    if not recent_dialogue_speakers or recent_dialogue_speakers[-1] != detected_spk:
                        recent_dialogue_speakers.append(detected_spk)
                    if len(recent_dialogue_speakers) > 4:
                        recent_dialogue_speakers = recent_dialogue_speakers[-4:]

                emo = "neutral"
                if "?" in dia_text or "क्या" in dia_text or "क्यों" in dia_text:
                    emo = "curious"
                elif "!" in dia_text:
                    emo = "excited"
                elif "हंस" in cue_text:
                    emo = "happy"
                elif "फुसफुसा" in cue_text:
                    emo = "whispering"

                raw_items.append({
                    "index": len(raw_items) + 1,
                    "type": "dialogue",
                    "speaker": detected_spk,
                    "text": dia_text,
                    "emotion": emo,
                    "pause_after_ms": 450,
                })
            continue

        # Prefer double quotes; also support British single-quoted dialogue ('...') novels.
        parts = _split_english_quote_parts(p_clean)
        if parts:
            for p_idx, part in enumerate(parts):
                part_strip = part.strip()
                if not part_strip:
                    continue
                if p_idx % 2 == 1:
                    prev_part = parts[p_idx - 1] if p_idx > 0 else ""
                    next_part = parts[p_idx + 1] if p_idx + 1 < len(parts) else ""
                    context_tag = f"{prev_part[-90:]} {next_part[:90]}".strip()

                    spk = _infer_english_speaker(
                        prev_text=prev_part,
                        next_text=next_part,
                        active_characters=active_characters,
                        recent_dialogue_speakers=recent_dialogue_speakers,
                    )
                    if spk not in ("Narrator", "Foley"):
                        if spk not in active_characters:
                            active_characters.append(spk)
                        if not recent_dialogue_speakers or recent_dialogue_speakers[-1] != spk:
                            recent_dialogue_speakers.append(spk)
                        if len(recent_dialogue_speakers) > 4:
                            recent_dialogue_speakers = recent_dialogue_speakers[-4:]

                    emo = _infer_english_emotion(part_strip, context_tag)
                    raw_items.append({
                        "index": len(raw_items) + 1,
                        "type": "dialogue",
                        "speaker": spk,
                        "text": part_strip,
                        "emotion": emo,
                        "pause_after_ms": 420,
                        "_para_idx": para_idx,
                    })
                else:
                    # Preserve all prose/action beats/speech tags (never silently drop short lines).
                    if re.search(r"[A-Za-z0-9\u0900-\u097F]", part_strip):
                        raw_items.append({
                            "index": len(raw_items) + 1,
                            "type": "narration",
                            "speaker": "Narrator",
                            "text": part_strip,
                            "emotion": "neutral",
                            "pause_after_ms": 450,
                            "_para_idx": para_idx,
                        })
            continue

        w_count = len(p_clean.split())
        if w_count > max_chunk_words or len(p_clean) > 580:
            sub_chunks = build_narrator_superchunks(p_clean, is_hindi=is_hindi, max_words=max_chunk_words)
            raw_items.extend(sub_chunks)
        else:
            raw_items.append({
                "index": len(raw_items) + 1,
                "type": "narration",
                "speaker": "Narrator",
                "text": p_clean,
                "emotion": "neutral",
                "pause_after_ms": 600,
            })

    return clean_screenplay_pass2(raw_items, is_hindi=is_hindi, character_roster=character_roster)
