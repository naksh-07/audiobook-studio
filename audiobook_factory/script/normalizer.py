#!/usr/bin/env python3
"""
Audiobook Factory - Script Engine: Speech Normalizer & Narrator Script Builder.
Handles symbol expansion, abbreviations, Devanagari normalization, and basic narration chunking.
"""

from __future__ import annotations
import re
from typing import List, Dict, Any


def normalize_speech_text(text: str, is_hindi: bool = False) -> str:
    """Normalize symbols, abbreviations, and numbers for natural TTS reading."""
    if not text:
        return ""

    text = text.strip()

    # Restrict % to numbers only (e.g. 50% -> 50 प्रतिशत / 50 percent)
    # Standalone % (corrupted dashes/colons from legacy fonts) are converted to em-dash
    if is_hindi:
        text = re.sub(r"(\d+)\s*%", r"\1 प्रतिशत", text)
        text = re.sub(r"(?<!\d)%(?!\d)", " — ", text)
    else:
        text = re.sub(r"(\d+)\s*%", r"\1 percent", text)
        text = re.sub(r"(?<!\d)%(?!\d)", " — ", text)

    # Strip markdown headers if present at line start
    text = re.sub(r"(?m)^#{1,6}\s+", "", text)
    # Replace # with number only when associated with numeric identifiers (e.g. #1, # 42)
    num_word = " number " if not is_hindi else " नंबर "
    text = re.sub(r"#\s*(\d+)", rf"{num_word}\1", text)
    text = text.replace("#", "")

    # Currency numbers in natural spoken order: $50 -> 50 dollars, $10.50 -> 10 dollars and 50 cents
    if is_hindi:
        text = re.sub(r"\$\s*(\d+)\.(\d{2})\b", r"\1 डॉलर और \2 सेंट", text)
        text = re.sub(r"₹\s*(\d+)\.(\d{2})\b", r"\1 रुपये और \2 पैसे", text)
        text = re.sub(r"€\s*(\d+)\.(\d{2})\b", r"\1 यूरो और \2 सेंट", text)
        text = re.sub(r"£\s*(\d+)\.(\d{2})\b", r"\1 पाउंड और \2 पेंस", text)
        text = re.sub(r"\$\s*(\d+(?:,\d+)*)", r"\1 डॉलर", text)
        text = re.sub(r"₹\s*(\d+(?:,\d+)*)", r"\1 रुपये", text)
        text = re.sub(r"€\s*(\d+(?:,\d+)*)", r"\1 यूरो", text)
        text = re.sub(r"£\s*(\d+(?:,\d+)*)", r"\1 पाउंड", text)
    else:
        def _fmt_money(m: re.Match, major_s: str, major_p: str, minor_s: str, minor_p: str) -> str:
            whole_raw, cents_raw = m.group(1), m.group(2)
            whole_n = int(whole_raw.replace(",", ""))
            cents_n = int(cents_raw)
            maj = major_s if whole_n == 1 else major_p
            if cents_n == 0:
                return f"{whole_raw} {maj}"
            min_u = minor_s if cents_n == 1 else minor_p
            return f"{whole_raw} {maj} and {cents_n} {min_u}"

        # Magnitude currency phrases first: "$1.5 million" -> "1.5 million dollars"
        text = re.sub(
            r"\$\s*(\d+(?:,\d+)*(?:\.\d+)?)\s+(thousand|million|billion|trillion)\b",
            r"\1 \2 dollars",
            text,
            flags=re.IGNORECASE,
        )
        text = re.sub(
            r"€\s*(\d+(?:,\d+)*(?:\.\d+)?)\s+(thousand|million|billion|trillion)\b",
            r"\1 \2 euros",
            text,
            flags=re.IGNORECASE,
        )
        text = re.sub(
            r"£\s*(\d+(?:,\d+)*(?:\.\d+)?)\s+(thousand|million|billion|trillion)\b",
            r"\1 \2 pounds",
            text,
            flags=re.IGNORECASE,
        )
        text = re.sub(r"\$\s*(\d+(?:,\d+)*)\.(\d{2})\b", lambda m: _fmt_money(m, "dollar", "dollars", "cent", "cents"), text)
        text = re.sub(r"€\s*(\d+(?:,\d+)*)\.(\d{2})\b", lambda m: _fmt_money(m, "euro", "euros", "cent", "cents"), text)
        text = re.sub(r"£\s*(\d+(?:,\d+)*)\.(\d{2})\b", lambda m: _fmt_money(m, "pound", "pounds", "penny", "pence"), text)
        text = re.sub(r"₹\s*(\d+(?:,\d+)*)\.(\d{2})\b", lambda m: _fmt_money(m, "rupee", "rupees", "paisa", "paise"), text)
        # Other decimals (e.g. "$10.5") keep decimal intact instead of "10 dollars.5"
        text = re.sub(r"\$\s*(\d+(?:,\d+)*\.\d+)\b", r"\1 dollars", text)
        text = re.sub(r"€\s*(\d+(?:,\d+)*\.\d+)\b", r"\1 euros", text)
        text = re.sub(r"£\s*(\d+(?:,\d+)*\.\d+)\b", r"\1 pounds", text)
        text = re.sub(r"₹\s*(\d+(?:,\d+)*\.\d+)\b", r"\1 rupees", text)
        text = re.sub(r"\$\s*(\d+(?:,\d+)*)", lambda m: f"{m.group(1)} {'dollar' if m.group(1) == '1' else 'dollars'}", text)
        text = re.sub(r"₹\s*(\d+(?:,\d+)*)", lambda m: f"{m.group(1)} {'rupee' if m.group(1) == '1' else 'rupees'}", text)
        text = re.sub(r"€\s*(\d+(?:,\d+)*)", lambda m: f"{m.group(1)} {'euro' if m.group(1) == '1' else 'euros'}", text)
        text = re.sub(r"£\s*(\d+(?:,\d+)*)", lambda m: f"{m.group(1)} {'pound' if m.group(1) == '1' else 'pounds'}", text)

    # Strip inline Markdown emphasis (*word*, **word**, `code`) without touching '* * *' scene breaks
    text = re.sub(r"\*\*([^\s*][^*]*?)\*\*", r"\1", text)
    text = re.sub(r"(?<!\*)\*([^\s*][^*]*?)\*(?!\*)", r"\1", text)
    text = re.sub(r"`([^`]+)`", r"\1", text)

    # Universal symbol replacements
    symbols = {
        "&": " and " if not is_hindi else " और ",
        "$": " dollars " if not is_hindi else " डॉलर ",
        "₹": " rupees " if not is_hindi else " रुपये ",
        "€": " euros " if not is_hindi else " यूरो ",
        "£": " pounds " if not is_hindi else " पाउंड ",
        "@": " at ",
        "+": " plus " if not is_hindi else " प्लस ",
        "=": " equals " if not is_hindi else " बराबर ",
    }
    for sym, word in symbols.items():
        text = text.replace(sym, word)

    if not is_hindi:
        # 12-hour clock times: "3:30 PM" -> "3 30 PM", "3:00 a.m." -> "3 AM"
        text = re.sub(
            r"\b(1[0-2]|0?[1-9]):([0-5]\d)\s*(a\.?m\.?|p\.?m\.?)\b",
            lambda m: (
                f"{int(m.group(1))} {'AM' if 'a' in m.group(3).lower() else 'PM'}"
                if m.group(2) == "00"
                else f"{int(m.group(1))} {('oh ' + m.group(2)[1]) if m.group(2).startswith('0') else m.group(2)} {'AM' if 'a' in m.group(3).lower() else 'PM'}"
            ),
            text,
            flags=re.IGNORECASE,
        )
        # Ordinals: 1st..99th (e.g. 24th -> twenty-fourth, 31st -> thirty-first)
        _ones_ord = (
            "", "first", "second", "third", "fourth", "fifth", "sixth", "seventh", "eighth", "ninth",
            "tenth", "eleventh", "twelfth", "thirteenth", "fourteenth", "fifteenth", "sixteenth",
            "seventeenth", "eighteenth", "nineteenth",
        )
        _tens_card = ("", "", "twenty", "thirty", "forty", "fifty", "sixty", "seventy", "eighty", "ninety")
        _tens_ord = ("", "", "twentieth", "thirtieth", "fortieth", "fiftieth", "sixtieth", "seventieth", "eightieth", "ninetieth")

        def _fmt_ord(m: re.Match) -> str:
            n = int(m.group(1))
            if 1 <= n <= 19:
                return _ones_ord[n]
            if 20 <= n <= 99:
                t, o = divmod(n, 10)
                return _tens_ord[t] if o == 0 else f"{_tens_card[t]}-{_ones_ord[o]}"
            return m.group(0)

        text = re.sub(r"\b(\d{1,2})(?:st|nd|rd|th)\b", _fmt_ord, text, flags=re.IGNORECASE)
        # Disambiguate "St. Jude" (Saint) vs "Elm St." (Street) before generic abbrevs
        text = re.sub(r"\bSt\.(?=\s+[A-Z])", "Saint", text)
        text = re.sub(r"\bSt\.(?=\s|$|[.,;!?])", "Street", text)
        # Common English honorifics and abbreviations
        abbrevs = {
            r"\bMr\.\s*": "Mister ",
            r"\bMrs\.\s*": "Missus ",
            r"\bMs\.\s*": "Miss ",
            r"\bDr\.\s*": "Doctor ",
            r"\bProf\.\s*": "Professor ",
            r"\bCapt\.\s*": "Captain ",
            r"\bLt\.\s*": "Lieutenant ",
            r"\bCol\.\s*": "Colonel ",
            r"\bSgt\.\s*": "Sergeant ",
            r"\bGen\.\s*": "General ",
            r"\bJr\.(?=\s|$|[.,;!?])": "Junior",
            r"\bSr\.(?=\s|$|[.,;!?])": "Senior",
            r"\bvs\.\s*": "versus ",
            r"\betc\.\s*": "et cetera ",
            r"\bi\.e\.\s*": "that is ",
            r"\be\.g\.\s*": "for example ",
        }
        for pat, repl in abbrevs.items():
            text = re.sub(pat, repl, text, flags=re.IGNORECASE)

    # Strip formatting artifacts
    text = re.sub(r"\s+", " ", text).strip()
    # Strip trailing commas left by dialogue tag stripping
    text = re.sub(r",\s*$", "।" if is_hindi else ".", text)
    return text


def build_narrator_script(chapter_text: str, is_hindi: bool = False) -> List[Dict[str, Any]]:
    """
    Standard Audiobook Mode: Groups text into optimal speech chunks (200 - 500 words).
    Maintains dramatic pauses at paragraph boundaries and scene breaks.
    """
    paragraphs = chapter_text.split("\n\n")
    script = []
    chunk_index = 1

    current_chunk = []
    current_words = 0

    for p in paragraphs:
        p = p.strip()
        if not p:
            continue

        # Skip chapter headers like "# Chapter 1"
        if p.startswith("#"):
            header_text = p.lstrip("#").strip()
            script.append({
                "index": chunk_index,
                "type": "chapter_header",
                "speaker": "Narrator",
                "text": normalize_speech_text(header_text, is_hindi),
                "emotion": "neutral",
                "pause_after_ms": 1200,
            })
            chunk_index += 1
            continue

        # Scene breaks
        if p in ("---", "* * *", "***", "— — —"):
            if current_chunk:
                script.append({
                    "index": chunk_index,
                    "type": "narration",
                    "speaker": "Narrator",
                    "text": normalize_speech_text("\n\n".join(current_chunk), is_hindi),
                    "emotion": "neutral",
                    "pause_after_ms": 800,
                })
                chunk_index += 1
                current_chunk = []
                current_words = 0
            continue

        words = len(p.split())

        # If adding this paragraph exceeds ~350 words, flush the chunk
        if current_words + words > 350 and current_chunk:
            script.append({
                "index": chunk_index,
                "type": "narration",
                "speaker": "Narrator",
                "text": normalize_speech_text("\n\n".join(current_chunk), is_hindi),
                "emotion": "neutral",
                "pause_after_ms": 600,
            })
            chunk_index += 1
            current_chunk = [p]
            current_words = words
        else:
            current_chunk.append(p)
            current_words += words

    if current_chunk:
        script.append({
            "index": chunk_index,
            "type": "narration",
            "speaker": "Narrator",
            "text": normalize_speech_text("\n\n".join(current_chunk), is_hindi),
            "emotion": "neutral",
            "pause_after_ms": 1000,
        })

    return script
