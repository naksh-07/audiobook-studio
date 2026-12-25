#!/usr/bin/env python3
"""
Audiobook Studio - Pillar 1: Forensic Structural EPUB Parser.
Extracts clean, structured canonical representations and metadata from EPUB 2 & 3 archives.
Features:
- Single-pass OPF and spine traversal (zero duplicate reading).
- DOM-aware structural block parsing with block-level provenance.
- NCX & EPUB 3 Nav landmark navigation with HTML anchor precision.
- Conservative semantic classification (defaults to 'paragraph' / 'unknown').
- Preserves dialogue typography and paragraph boundaries.
- 100% backward-compatible extract_epub() API.
"""

from __future__ import annotations
import html
import os
import posixpath
import re
import urllib.parse
import zipfile
import xml.etree.ElementTree as ET
from html.parser import HTMLParser
from pathlib import Path
from typing import List, Dict, Any, Tuple, Optional

from audiobook_factory.extraction.contracts import (
    CanonicalBook,
    CanonicalChapter,
    CanonicalBlock,
    SourceProvenance,
    ExtractionQualityReport,
    BlockType,
)
from audiobook_factory.extraction.normalizer import clean_book_text, normalize_block_text


class EPUBStructuralHTMLParser(HTMLParser):
    """
    Parses XHTML document fragments into structured CanonicalBlocks with source provenance.
    Preserves headings, blockquotes, scene breaks, and paragraphs without flattening.
    """

    def __init__(self, source_file: str, spine_item: str, base_reading_order: int = 0):
        super().__init__()
        self.source_file = source_file
        self.spine_item = spine_item
        self.base_reading_order = base_reading_order
        self.blocks: List[CanonicalBlock] = []

        # Parser state
        self.current_tag: Optional[str] = None
        self.current_attrs: Dict[str, str] = {}
        self.current_pieces: List[str] = []
        self.current_anchor: Optional[str] = None
        self.ignore_depth = 0
        self.ignore_tags = {"script", "style", "head", "title", "meta", "link", "aside"}
        self.block_index = 0

    def handle_starttag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]):
        attr_dict = {k.lower(): (v or "") for k, v in attrs}
        if tag in self.ignore_tags:
            self.ignore_depth += 1
            return

        if self.ignore_depth > 0:
            return

        anchor = attr_dict.get("id") or attr_dict.get("name")
        if anchor:
            self.current_anchor = anchor

        if tag in ("h1", "h2", "h3", "h4", "h5", "h6", "p", "blockquote", "div", "li", "pre", "hr", "table", "math"):
            self._flush_current_block()
            self.current_tag = tag
            self.current_attrs = attr_dict
            if tag == "hr":
                self._emit_block(
                    block_type="scene_break",
                    raw_text="* * *",
                    normalized_text="* * *",
                    tag="hr",
                    attrs=attr_dict,
                )
                self.current_tag = None
        elif tag == "br":
            self.current_pieces.append("\n")

    def handle_endtag(self, tag: str):
        if tag in self.ignore_tags:
            self.ignore_depth = max(0, self.ignore_depth - 1)
            return

        if self.ignore_depth > 0:
            return

        if tag in ("h1", "h2", "h3", "h4", "h5", "h6", "p", "blockquote", "div", "li", "pre", "table", "math"):
            self._flush_current_block()
            self.current_tag = None
            self.current_attrs = {}

    def handle_data(self, data: str):
        if self.ignore_depth == 0:
            self.current_pieces.append(data)

    def _flush_current_block(self):
        if not self.current_pieces:
            return

        raw_content = "".join(self.current_pieces)
        self.current_pieces = []
        raw_stripped = raw_content.strip()
        if not raw_stripped:
            return

        tag = self.current_tag or "p"
        attrs = self.current_attrs

        # Conservative semantic classification
        block_type: BlockType = "paragraph"
        level = 1
        if tag in ("h1", "h2", "h3", "h4", "h5", "h6"):
            block_type = "heading"
            level = int(tag[1])
        elif tag == "blockquote":
            block_type = "quote"
        elif tag == "table":
            block_type = "table"
        elif tag in ("math", "equation"):
            block_type = "equation"
        else:
            # Check for scene break typography (e.g. * * *, ---, ###)
            if re.match(r"^(\*|\-|\_)\s*\1\s*\1+$", raw_stripped):
                block_type = "scene_break"
            elif re.match(r"^#{1,6}\s*Abstract\b|^\*\*Abstract\*\*", raw_stripped, re.IGNORECASE):
                block_type = "abstract"
            else:
                block_type = "paragraph"

        normalized, _ = normalize_block_text(raw_stripped)
        if not normalized:
            return

        meta: Dict[str, Any] = {}
        if block_type == "heading":
            meta["level"] = level

        self._emit_block(
            block_type=block_type,
            raw_text=raw_content,
            normalized_text=normalized,
            tag=tag,
            attrs=attrs,
            metadata=meta,
        )
        self.current_anchor = None

    def _emit_block(
        self,
        block_type: BlockType,
        raw_text: str,
        normalized_text: str,
        tag: str,
        attrs: Dict[str, str],
        metadata: Optional[Dict[str, Any]] = None,
    ):
        self.block_index += 1
        line_num, col_offset = self.getpos()
        prov = SourceProvenance(
            source_file=self.source_file,
            source_type="epub",
            spine_item=self.spine_item,
            html_tag=tag,
            html_id=self.current_anchor,
            line_start=line_num,
            char_offset=col_offset,
            reading_order=self.base_reading_order + self.block_index,
            extraction_method="epub_dom",
        )
        block = CanonicalBlock(
            id=f"b-{self.spine_item}-{self.block_index:04d}",
            type=block_type,
            raw_text=raw_text,
            normalized_text=normalized_text,
            provenance=prov,
            confidence="HIGH",
            semantic_metadata=metadata or {},
        )
        self.blocks.append(block)

    def finalize(self) -> List[CanonicalBlock]:
        self._flush_current_block()
        return self.blocks


def _safe_xml_fromstring(xml_bytes_or_str: bytes | str) -> ET.Element:
    """
    Safely parses XML content, automatically resolving unescaped HTML entities
    (e.g., &mdash;, &nbsp;, &hellip;) to numeric character references if standard XML parsing fails.
    """
    if isinstance(xml_bytes_or_str, str):
        raw_text = xml_bytes_or_str
    else:
        raw_text = xml_bytes_or_str.decode("utf-8", errors="ignore")

    try:
        return ET.fromstring(raw_text.encode("utf-8"))
    except ET.ParseError:
        def _repl_entity(m: re.Match) -> str:
            name = m.group(1).lower()
            if name in ("amp", "lt", "gt", "quot", "apos"):
                return m.group(0)
            char = html.unescape(m.group(0))
            if char != m.group(0):
                return f"&#{ord(char)};"
            return m.group(0)

        cleaned_xml = re.sub(r"&([a-zA-Z0-9]+);", _repl_entity, raw_text)
        return ET.fromstring(cleaned_xml.encode("utf-8"))


class NavItem:
    """Represents a hierarchical navigation item from NCX or EPUB 3 Nav."""
    def __init__(
        self,
        label: str,
        src: str,
        parent_label: Optional[str] = None,
        children: Optional[List["NavItem"]] = None,
    ):
        self.label = label
        self.src = src
        self.parent_label = parent_label
        self.children = children or []

    def __repr__(self) -> str:
        return f"NavItem({self.label}, {self.src}, parent={self.parent_label}, children={len(self.children)})"


def _resolve_epub_href(base_dir: str, href: str, fallback_dir: str = "") -> str:
    """Normalizes and URL-decodes an EPUB manifest/nav href relative to base_dir."""
    clean = urllib.parse.unquote(href.strip()).replace("\\", "/")
    anchor = ""
    if "#" in clean:
        clean, anchor = clean.split("#", 1)
    if clean.startswith("/"):
        joined = posixpath.normpath(clean.lstrip("/"))
    elif base_dir:
        base_norm = posixpath.normpath(base_dir.replace("\\", "/").strip("/"))
        if clean == base_norm or clean.startswith(f"{base_norm}/"):
            joined = posixpath.normpath(clean)
        else:
            joined = posixpath.normpath(f"{base_norm}/{clean}")
    elif fallback_dir:
        fb_norm = posixpath.normpath(fallback_dir.replace("\\", "/").strip("/"))
        if clean == fb_norm or clean.startswith(f"{fb_norm}/"):
            joined = posixpath.normpath(clean)
        else:
            joined = posixpath.normpath(f"{fb_norm}/{clean}")
    else:
        joined = posixpath.normpath(clean)
    joined = joined.lstrip("/")
    if joined == ".":
        joined = ""
    return f"{joined}#{anchor}" if anchor else joined


def _parse_ncx_nav_tree(elem: ET.Element, opf_dir: str = "", parent_label: Optional[str] = None) -> List[NavItem]:
    """Recursively parses EPUB 2 NCX navMap preserving parent-child hierarchy."""
    items: List[NavItem] = []
    for child in elem:
        if child.tag.endswith("navPoint"):
            lbl_elem = None
            src_attr = None
            for sub in child:
                if sub.tag.endswith("navLabel"):
                    for t in sub:
                        if t.tag.endswith("text") and t.text and not lbl_elem:
                            lbl_elem = html.unescape(t.text.strip())
                elif sub.tag.endswith("content") and "src" in sub.attrib and not src_attr:
                    src_attr = sub.attrib.get("src", "").strip()

            if lbl_elem and src_attr:
                full_src = _resolve_epub_href(opf_dir, src_attr)

                child_navs = _parse_ncx_nav_tree(child, opf_dir=opf_dir, parent_label=lbl_elem)
                item = NavItem(label=lbl_elem, src=full_src, parent_label=parent_label, children=child_navs)
                items.append(item)
    return items


def _parse_epub3_nav_tree(elem: ET.Element, nav_base_dir: str = "", opf_dir: str = "", parent_label: Optional[str] = None) -> List[NavItem]:
    """Recursively parses EPUB 3 HTML5 nav list preserving nested ol/li structures."""
    items: List[NavItem] = []
    for child in elem:
        tag_lower = child.tag.lower().split("}")[-1]
        if tag_lower in ("ol", "ul", "nav", "body", "html"):
            items.extend(_parse_epub3_nav_tree(child, nav_base_dir=nav_base_dir, opf_dir=opf_dir, parent_label=parent_label))
        elif tag_lower == "li":
            a_elem = None
            nested_list = None
            for sub in child:
                sub_tag = sub.tag.lower().split("}")[-1]
                if sub_tag == "a" and not a_elem:
                    a_elem = sub
                elif sub_tag in ("ol", "ul") and not nested_list:
                    nested_list = sub

            if a_elem is not None:
                href = a_elem.attrib.get("href", "").strip()
                raw_text = "".join(a_elem.itertext()).strip()
                clean_lbl = " ".join(html.unescape(raw_text).split())
                if clean_lbl and href:
                    full_src = _resolve_epub_href(nav_base_dir, href, fallback_dir=opf_dir)

                    child_navs = []
                    if nested_list is not None:
                        child_navs = _parse_epub3_nav_tree(nested_list, nav_base_dir=nav_base_dir, opf_dir=opf_dir, parent_label=clean_lbl)

                    item = NavItem(label=clean_lbl, src=full_src, parent_label=parent_label, children=child_navs)
                    items.append(item)
    return items


class NavTarget:
    """Represents a flattened navigation chapter target with optional intra-chapter section breaks."""
    def __init__(
        self,
        title: str,
        src: str,
        parent_title: Optional[str] = None,
        section_breaks: Optional[List[Tuple[str, str]]] = None,
    ):
        self.title = title
        self.src = src
        self.parent_title = parent_title
        self.section_breaks = section_breaks or []

    def __repr__(self) -> str:
        return (
            f"NavTarget(title={self.title!r}, src={self.src!r}, "
            f"parent={self.parent_title!r}, section_breaks={len(self.section_breaks)})"
        )


_SUBSECTION_RE = re.compile(
    r"^(?:[IVXLCDM]+|\d+|part\s+(?:[IVXLCDM]+|\d+)|section\s+(?:[IVXLCDM]+|\d+)|scene\s+(?:[IVXLCDM]+|\d+)|§\s*\d+)$",
    re.IGNORECASE,
)


def _is_subsection_label(label: str) -> bool:
    """
    Matches Roman numerals (I, II, IV, VIII...), Arabic digits (1, 2, 3...),
    or short section labels (Part I, Part 1, Section 1, Scene 2, § 1).
    """
    clean = label.strip()
    if not clean:
        return False
    if bool(_SUBSECTION_RE.match(clean)):
        return True
    stripped = clean.rstrip(". :")
    return bool(stripped and _SUBSECTION_RE.match(stripped))


_ROMAN_NUMERAL_SET = {
    "I", "II", "III", "IV", "V", "VI", "VII", "VIII", "IX", "X",
    "XI", "XII", "XIII", "XIV", "XV", "XVI", "XVII", "XVIII", "XIX", "XX",
}

_STRICT_ROMAN_RE = re.compile(
    r"^(?:M{0,4}(?:CM|CD|D?C{0,3})(?:XC|XL|L?X{0,3})(?:IX|IV|V?I{0,3}))$",
    re.IGNORECASE,
)


def _is_roman_numeral(label: str) -> bool:
    """Matches Roman numerals (I through XX and canonical Roman strings)."""
    clean = label.strip().rstrip(". :").upper()
    if not clean:
        return False
    if clean in _ROMAN_NUMERAL_SET:
        return True
    return bool(_STRICT_ROMAN_RE.match(clean))


def _flatten_nav_tree(nodes: List[NavItem]) -> List[NavTarget]:
    """Flattens NavItem tree into linear chapter targets with parent context and intra-chapter section breaks."""
    targets: List[NavTarget] = []
    for n in nodes:
        clean_lbl = n.label.strip()
        display_lbl = clean_lbl.title() if clean_lbl.isupper() and len(clean_lbl.split()) > 1 else clean_lbl

        if not n.children:
            title = display_lbl
            p_display = None
            if n.parent_label:
                p_raw = n.parent_label.strip()
                p_display = p_raw.title() if p_raw.isupper() and len(p_raw.split()) > 1 else p_raw
                is_num = bool(re.match(r"^(?:[IVXLCDM]+|\d+)$", clean_lbl, re.IGNORECASE))
                if is_num:
                    title = f"{p_display} - Part {clean_lbl}"
                elif clean_lbl.lower().startswith("part ") or clean_lbl.lower().startswith("chapter "):
                    title = f"{p_display} - {clean_lbl}"
                else:
                    title = f"{p_display} - {clean_lbl}"
            targets.append(NavTarget(title=title, src=n.src, parent_title=p_display))
        else:
            num_sub = sum(1 for c in n.children if _is_subsection_label(c.label))
            is_sub_cluster = len(n.children) > 0 and (num_sub / len(n.children)) >= 0.60

            if is_sub_cluster:
                # Majority of children are scene/section breaks -> Authentic literary chapter!
                # Do NOT split into separate chapter targets. Keep parent as target and collect child breaks.
                p_display = None
                if n.parent_label:
                    p_raw = n.parent_label.strip()
                    p_display = p_raw.title() if p_raw.isupper() and len(p_raw.split()) > 1 else p_raw

                target_src = n.src or n.children[0].src
                section_breaks = [(c.label.strip(), c.src.strip()) for c in n.children]
                targets.append(
                    NavTarget(
                        title=display_lbl,
                        src=target_src,
                        parent_title=p_display,
                        section_breaks=section_breaks,
                    )
                )
            else:
                # Children are standalone chapters under parent (e.g. Book One -> Chapter 1, Chapter 2)
                for c in n.children:
                    if not c.parent_label:
                        c.parent_label = n.label
                targets.extend(_flatten_nav_tree(n.children))
    return targets


SKIP_NAV_PATTERNS = [
    r"^title\s*page\b",
    r"^welcome\b",
    r"^also\s+by\b",
    r"^(?:about|meet)\s+(?:the\s+)?(?:author|publisher|orbit|\w+\s+fiction)\b",
    r"^orbit\s+newsletter\b",
    r"^(?:newsletter|sign\s*up)\b",
    r"^(?:table\s+of\s+)?contents\b",
    r"^copyright\b",
    r"^praise\s+for\b",
    r"^preview\b",
    r"^a\s+preview\s+of\b",
    r"^extras\b",
    r"^cover\b",
]


def _is_non_literary_frontmatter(title: str) -> bool:
    """Detects commercial publishing frontmatter and marketing backmatter."""
    clean = title.strip().lower()
    return any(bool(re.search(pat, clean, re.IGNORECASE)) for pat in SKIP_NAV_PATTERNS)


def _deduplicate_leading_headings(
    blocks: List[CanonicalBlock],
    resolved_title: str,
    parent_title: Optional[str] = None,
) -> Tuple[List[CanonicalBlock], int]:
    """
    Identifies leading blocks that merely state the chapter title, parent story title,
    or part number. Marks their block.type as 'heading' and marks them with
    semantic_metadata['is_lead_heading'] = True.
    Returns: (blocks, keep_start_idx)
    """
    if not blocks:
        return blocks, 0

    t_clean = resolved_title.strip().upper()
    p_clean = (parent_title or "").strip().upper()

    part_match = re.search(r"Part\s+([IVXLCDM]+|\d+)", resolved_title, re.IGNORECASE)
    part_roman = part_match.group(1).upper() if part_match else ""

    keep_start_idx = 0
    for idx in range(min(4, len(blocks))):
        if blocks[idx].semantic_metadata.get("is_section_break"):
            break
        blk_text = blocks[idx].normalized_text.strip().upper()
        matches = (
            blk_text == p_clean
            or blk_text == t_clean
            or (part_roman and blk_text in (part_roman, f"PART {part_roman}", f"CHAPTER {part_roman}"))
        )
        if matches:
            blocks[idx].type = "heading"
            blocks[idx].semantic_metadata["is_lead_heading"] = True
            keep_start_idx = idx + 1
        else:
            break

    return blocks, keep_start_idx


def _apply_intra_chapter_section_breaks(
    blocks: List[CanonicalBlock],
    section_breaks: Optional[List[Tuple[str, str]]] = None,
    chapter_title: str = "",
    parent_title: Optional[str] = None,
) -> List[CanonicalBlock]:
    """
    Marks blocks corresponding to TOC sub-section children or intra-chapter Roman numerals
    (I, II, III, etc.) as heading level 2 (or inserts a heading block if only anchor/prose exists).
    Ensures that when to_markdown() is called, sections render cleanly as '## I', '## II', etc.
    within the single literary chapter without triggering chapter splits.
    """
    if not blocks:
        return blocks

    result_blocks = list(blocks)
    title_clean = chapter_title.strip().upper().rstrip(". :")
    parent_clean = (parent_title or "").strip().upper().rstrip(". :")

    # Extract Roman numeral from title if chapter title is e.g. "Chapter I" or "Part I"
    title_part_match = re.search(r"(?:Chapter|Part)\s+([IVXLCDM]+|\d+)", chapter_title, re.IGNORECASE)
    title_roman = title_part_match.group(1).upper() if title_part_match else ""

    if section_breaks:
        for sec_label, sec_src in section_breaks:
            clean_lbl = sec_label.strip()
            if not clean_lbl:
                continue

            parts = sec_src.split("#")
            sec_sf = parts[0]
            sec_anchor = parts[1] if len(parts) > 1 else ""

            match_idx: Optional[int] = None

            # 1. Match by HTML anchor
            if sec_anchor:
                for idx, b in enumerate(result_blocks):
                    b_sf = b.provenance.spine_item or ""
                    sf_matches = not sec_sf or b_sf == sec_sf or b_sf.endswith(sec_sf) or sec_sf.endswith(b_sf)
                    if sf_matches and b.provenance.html_id == sec_anchor:
                        match_idx = idx
                        break

            # 2. Fallback: match by label text if anchor didn't match
            if match_idx is None:
                clean_upper = clean_lbl.upper().rstrip(". :")
                for idx, b in enumerate(result_blocks):
                    b_txt = b.normalized_text.strip().upper().rstrip(". :")
                    if b_txt == clean_upper and not b.semantic_metadata.get("is_section_break"):
                        match_idx = idx
                        break

            if match_idx is not None:
                target_b = result_blocks[match_idx]
                clean_norm = clean_lbl.upper().rstrip(". :")
                found_lbl_idx: Optional[int] = None

                # Search around match_idx (including match_idx - 1, match_idx, and forward)
                scan_start = max(0, match_idx - 1)
                scan_end = min(match_idx + 4, len(result_blocks))
                for scan_idx in range(scan_start, scan_end):
                    cand = result_blocks[scan_idx]
                    cand_norm = cand.normalized_text.strip().upper().rstrip(". :")
                    if cand_norm in (title_clean, parent_clean) or (title_roman and cand_norm == title_roman and scan_idx == 0):
                        continue
                    if cand_norm == clean_norm or _is_roman_numeral(cand_norm) or _is_subsection_label(cand.normalized_text):
                        found_lbl_idx = scan_idx
                        break

                if found_lbl_idx is not None:
                    lbl_block = result_blocks[found_lbl_idx]
                    lbl_block.type = "heading"
                    clean_roman = lbl_block.normalized_text.strip().rstrip(". :").upper()
                    if _is_roman_numeral(clean_roman):
                        lbl_block.normalized_text = clean_roman
                    lbl_block.semantic_metadata["level"] = 2
                    lbl_block.semantic_metadata["is_section_break"] = True
                    lbl_block.semantic_metadata["is_lead_heading"] = False
                else:
                    # Target block is prose; insert a clean heading block
                    tgt_text = target_b.normalized_text.strip().upper().rstrip(". :")
                    is_title_block = (tgt_text in (title_clean, parent_clean))
                    insert_idx = match_idx + 1 if is_title_block else match_idx

                    inserted_heading = clean_lbl.strip().rstrip(". :")
                    if _is_roman_numeral(inserted_heading):
                        inserted_heading = inserted_heading.upper()

                    prov = target_b.provenance.model_copy(
                        update={"html_id": sec_anchor or target_b.provenance.html_id}
                    )
                    heading_block = CanonicalBlock(
                        id=f"{target_b.id}-sec-{clean_lbl.lower().replace(' ', '_')}",
                        type="heading",
                        raw_text=clean_lbl,
                        normalized_text=inserted_heading,
                        provenance=prov,
                        confidence="HIGH",
                        semantic_metadata={"level": 2, "is_section_break": True, "is_lead_heading": False},
                    )
                    result_blocks.insert(insert_idx, heading_block)

    # Post-processing pass: Reliably format all intra-chapter Roman numerals (I to X and beyond) as ## I, ## II, etc.
    for idx, b in enumerate(result_blocks):
        if b.semantic_metadata.get("is_section_break"):
            continue
        if b.semantic_metadata.get("is_lead_heading"):
            continue

        raw_clean = b.normalized_text.strip().rstrip(". :").upper()
        if not raw_clean:
            continue

        if _is_roman_numeral(raw_clean):
            # Guard against classifying the chapter title itself as an intra-chapter section break
            if raw_clean in (title_clean, parent_clean) or raw_clean in (f"CHAPTER {title_clean}", f"PART {title_clean}"):
                continue
            if title_roman and raw_clean == title_roman and idx < 2:
                continue

            b.type = "heading"
            b.normalized_text = raw_clean
            b.semantic_metadata["level"] = 2
            b.semantic_metadata["is_section_break"] = True
            b.semantic_metadata["is_lead_heading"] = False

    return result_blocks


def _stitch_severed_page_break_blocks(blocks: List[CanonicalBlock]) -> List[CanonicalBlock]:
    """
    Forensic Heuristic: Heals sentences and dialogue broken mid-flight across
    artificial print page-boundary <p> tags generated by EPUB conversion tools (e.g. Calibre).
    """
    if not blocks:
        return blocks

    terminators = ('.', '!', '?', '"', "'", '—', '–', ':', '…')
    sq = "'"
    dq = '"'

    stitched: List[CanonicalBlock] = []
    i = 0
    while i < len(blocks):
        curr = blocks[i]
        while i + 1 < len(blocks):
            nxt = blocks[i + 1]
            if curr.type != "paragraph" or nxt.type != "paragraph":
                break

            curr_text = curr.normalized_text.strip()
            nxt_text = nxt.normalized_text.strip()

            if not curr_text or not nxt_text:
                break

            # Condition 1: Mid-sentence cut (no terminal punctuation, lowercase continuation)
            c1 = not curr_text.endswith(terminators) and nxt_text[0].islower()

            # Condition 2: Open single-quote split across page boundary
            c2 = curr_text.startswith(sq) and not curr_text.endswith(sq) and not nxt_text.startswith(sq) and nxt_text.endswith(sq)

            # Condition 3: Open double-quote split across page boundary
            c3 = curr_text.startswith(dq) and not curr_text.endswith(dq) and not nxt_text.startswith(dq) and nxt_text.endswith(dq)

            if c1 or c2 or c3:
                curr.raw_text = curr.raw_text.rstrip() + " " + nxt.raw_text.lstrip()
                curr.normalized_text = (curr.normalized_text.rstrip() + " " + nxt.normalized_text.lstrip()).strip()
                i += 1
            else:
                break
        stitched.append(curr)
        i += 1

    return stitched


class ForensicEPUBParser:
    """
    Forensic structural parser for EPUB containers.
    Performs single-pass manifest and spine reading, NCX navigation mapping,
    and extracts structured CanonicalBook models with zero redundant unzipping.
    """

    def __init__(self, file_path: Path):
        self.file_path = Path(file_path).resolve()
        if not self.file_path.exists():
            raise FileNotFoundError(f"EPUB file not found: {self.file_path}")

    def parse(self) -> Tuple[CanonicalBook, List[Dict[str, Any]]]:
        """
        Parses the EPUB into a CanonicalBook and backward-compatible chapter dicts.
        Returns: (CanonicalBook, legacy_chapter_items)
        """
        metadata: Dict[str, Any] = {
            "title": self.file_path.stem.replace("_", " ").title(),
            "author": "Unknown Author",
            "format": "epub",
        }
        spine_items: List[str] = []
        manifest: Dict[str, str] = {}
        toc_href: Optional[str] = None
        opf_dir = ""

        with zipfile.ZipFile(self.file_path, "r") as zf:
            # 1. Locate OPF rootfile via META-INF/container.xml
            try:
                container_xml = zf.read("META-INF/container.xml")
                root = _safe_xml_fromstring(container_xml)
                rootfile_path = None
                for elem in root.iter():
                    if elem.tag.endswith("rootfile"):
                        rootfile_path = elem.attrib.get("full-path")
                        break
            except Exception:
                rootfile_path = None

            if not rootfile_path:
                for name in zf.namelist():
                    if name.endswith(".opf"):
                        rootfile_path = name
                        break

            if not rootfile_path:
                raise ValueError(f"Could not locate .opf manifest in EPUB: {self.file_path}")

            opf_dir = str(Path(rootfile_path).parent)
            if opf_dir == ".":
                opf_dir = ""

            opf_content = zf.read(rootfile_path)
            opf_root = _safe_xml_fromstring(opf_content)

            # 2. Extract Metadata
            for elem in opf_root.iter():
                if elem.tag.endswith("title") and elem.text and not metadata.get("found_title"):
                    metadata["title"] = html.unescape(elem.text.strip())
                    metadata["found_title"] = True
                elif elem.tag.endswith("creator") and elem.text and not metadata.get("found_author"):
                    metadata["author"] = html.unescape(elem.text.strip())
                    metadata["found_author"] = True
                elif elem.tag.endswith("language") and elem.text:
                    metadata["language"] = elem.text.strip()
            metadata.pop("found_title", None)
            metadata.pop("found_author", None)

            # 3. Parse Manifest
            epub3_nav_href: Optional[str] = None
            for elem in opf_root.iter():
                if elem.tag.endswith("item"):
                    item_id = elem.attrib.get("id", "")
                    href = elem.attrib.get("href", "")
                    media_type = elem.attrib.get("media-type", "")
                    properties = elem.attrib.get("properties", "")
                    if item_id and href:
                        full_href = _resolve_epub_href(opf_dir, href)
                        manifest[item_id] = full_href
                        if "ncx" in media_type.lower() or item_id.lower() in ("ncx", "toc.ncx"):
                            toc_href = full_href
                        elif "nav" in properties.split() or item_id.lower() in ("nav", "toc", "toc_nav") or href.endswith("nav.xhtml") or href.endswith("toc.xhtml"):
                            if not epub3_nav_href:
                                epub3_nav_href = full_href

            # 4. Parse Spine reading order
            for elem in opf_root.iter():
                if elem.tag.endswith("itemref"):
                    idref = elem.attrib.get("idref")
                    if idref in manifest:
                        spine_items.append(manifest[idref])

            # 5. Locate TOC navigation points (EPUB 3 Nav or EPUB 2 NCX)
            nav_tree: List[NavItem] = []

            # 5A. Check EPUB 3 Navigation Document (HTML5 <nav epub:type="toc">)
            if epub3_nav_href and epub3_nav_href in zf.namelist():
                try:
                    nav_html = zf.read(epub3_nav_href).decode("utf-8", errors="ignore")
                    nav_base_dir = str(Path(epub3_nav_href).parent).replace("\\", "/")
                    if nav_base_dir == ".":
                        nav_base_dir = ""

                    try:
                        nav_root = _safe_xml_fromstring(nav_html)
                        nav_tree = _parse_epub3_nav_tree(nav_root, nav_base_dir=nav_base_dir, opf_dir=opf_dir)
                    except Exception:
                        nav_tree = []

                    if not nav_tree:
                        matches = re.findall(
                            r'<a\s+(?:[^>]*?\s+)?href=["\']([^"\']+)["\'][^>]*>(.*?)</a>',
                            nav_html,
                            re.IGNORECASE | re.DOTALL,
                        )
                        for href_val, raw_label in matches:
                            clean_label = re.sub(r"<[^>]+>", "", raw_label).strip()
                            clean_label = html.unescape(clean_label)
                            clean_label = " ".join(clean_label.split())
                            if clean_label and href_val:
                                if nav_base_dir and not href_val.startswith(nav_base_dir):
                                    full_src = f"{nav_base_dir}/{href_val}".replace("\\", "/").lstrip("/")
                                elif opf_dir and not href_val.startswith(opf_dir):
                                    full_src = f"{opf_dir}/{href_val}".replace("\\", "/").lstrip("/")
                                else:
                                    full_src = href_val.lstrip("/")
                                nav_tree.append(NavItem(label=clean_label, src=full_src))
                except Exception:
                    nav_tree = []

            # 5B. Fallback to EPUB 2 NCX (<navPoint>)
            if not nav_tree:
                if not toc_href:
                    for name in zf.namelist():
                        if name.endswith(".ncx"):
                            toc_href = name
                            break

                if toc_href and toc_href in zf.namelist():
                    try:
                        toc_xml = zf.read(toc_href).decode("utf-8", errors="ignore")
                        toc_root = _safe_xml_fromstring(toc_xml)
                        nav_map = None
                        for c in toc_root.iter():
                            if c.tag.endswith("navMap"):
                                nav_map = c
                                break
                        if nav_map is not None:
                            nav_tree = _parse_ncx_nav_tree(nav_map, opf_dir=opf_dir)
                        else:
                            nav_tree = _parse_ncx_nav_tree(toc_root, opf_dir=opf_dir)
                    except Exception:
                        nav_tree = []

            resolved_nav_targets = _flatten_nav_tree(nav_tree)

            # 6. Parse Content & Extract Blocks (Node-Level Isolation)
            # Parse each spine document individually to eliminate cross-document tag bleeding
            spine_blocks_map: Dict[str, List[CanonicalBlock]] = {}
            global_order = 0
            for sf in spine_items:
                try:
                    c = zf.read(sf).decode("utf-8", errors="ignore")
                except Exception:
                    c = ""
                parser = EPUBStructuralHTMLParser(
                    source_file=str(self.file_path),
                    spine_item=sf,
                    base_reading_order=global_order,
                )
                parser.feed(c)
                blks = parser.finalize()
                global_order += len(blks)
                spine_blocks_map[sf] = blks

            chapters: List[CanonicalChapter] = []
            legacy_items: List[Dict[str, Any]] = []

            expected_target_count = len([t for t in resolved_nav_targets if not _is_non_literary_frontmatter(t.title)])

            if resolved_nav_targets:
                # Build unified ordered block list with spine coordinates
                ordered_blocks_with_loc: List[Tuple[str, int, CanonicalBlock]] = []
                for sf in spine_items:
                    for b_idx, blk in enumerate(spine_blocks_map.get(sf, [])):
                        ordered_blocks_with_loc.append((sf, b_idx, blk))

                # Resolve nav positions to exact block index in ordered_blocks_with_loc
                nav_block_starts: List[Tuple[str, int, str, Optional[str], List[Tuple[str, str]]]] = []
                for target in resolved_nav_targets:
                    lbl = target.title
                    src = target.src
                    parent_lbl = target.parent_title
                    section_breaks = target.section_breaks

                    parts = src.split("#")
                    sf = parts[0]
                    anchor = parts[1] if len(parts) > 1 else ""

                    # Find matching block in ordered_blocks_with_loc
                    match_idx: Optional[int] = None
                    if anchor:
                        for g_idx, (b_sf, _, b_obj) in enumerate(ordered_blocks_with_loc):
                            sf_match = (b_sf == sf or b_sf.endswith(f"/{sf}") or sf.endswith(f"/{b_sf}"))
                            if sf_match and b_obj.provenance.html_id == anchor:
                                match_idx = g_idx
                                break

                    if match_idx is None:
                        for g_idx, (b_sf, _, _) in enumerate(ordered_blocks_with_loc):
                            sf_match = (b_sf == sf or b_sf.endswith(f"/{sf}") or sf.endswith(f"/{b_sf}"))
                            if sf_match:
                                match_idx = g_idx
                                break

                    if match_idx is not None:
                        nav_block_starts.append((lbl, match_idx, sf, parent_lbl, section_breaks))

                for i, (title, start_idx, spine_file, parent_title, section_breaks) in enumerate(nav_block_starts):
                    if _is_non_literary_frontmatter(title):
                        continue
                    end_idx = nav_block_starts[i + 1][1] if i + 1 < len(nav_block_starts) else len(ordered_blocks_with_loc)
                    chap_block_triples = ordered_blocks_with_loc[start_idx:end_idx]
                    blocks = [b for _, _, b in chap_block_triples]

                    # Apply intra-chapter section breaks before deduplicating lead headings
                    blocks = _apply_intra_chapter_section_breaks(
                        blocks=blocks,
                        section_breaks=section_breaks,
                        chapter_title=title,
                        parent_title=parent_title,
                    )

                    # Deduplicate leading headings so title is not repeated as body prose
                    blocks, lead_heading_idx = _deduplicate_leading_headings(blocks, title, parent_title)
                    body_blocks = _stitch_severed_page_break_blocks(blocks[lead_heading_idx:])
                    blocks = blocks[:lead_heading_idx] + body_blocks

                    # Generate chapter text from parsed body blocks
                    clean_text = "\n\n".join(b.normalized_text for b in body_blocks if b.normalized_text.strip())
                    word_count = len(clean_text.split())

                    chap_num = len(chapters) + 1
                    is_valid = len(blocks) > 0 and word_count >= 5
                    canonical_chap = CanonicalChapter(
                        id=f"ch-{chap_num:03d}",
                        number=chap_num,
                        title=title,
                        blocks=blocks,
                        source_location=spine_file,
                        confidence="HIGH" if is_valid else "LOW",
                        words=word_count,
                        unit_type="literary_chapter",
                        is_literary_chapter=True,
                        is_production_chunk=False,
                        boundary_origin="toc_navigation",
                        literary_chapter_number=chap_num,
                        parent_chapter_title=parent_title or title,
                        chunk_index=1,
                        total_chunks_in_chapter=1,
                    )
                    chapters.append(canonical_chap)
                    legacy_items.append({
                        "title": title,
                        "content": clean_text,
                        "words": word_count,
                        "unit_type": "literary_chapter",
                        "is_literary_chapter": True,
                        "is_production_chunk": False,
                        "boundary_origin": "toc_navigation",
                        "literary_chapter_number": chap_num,
                        "parent_chapter_title": parent_title or title,
                        "chunk_index": 1,
                        "total_chunks": 1,
                        "source_location": spine_file,
                    })

            # Fallback to sequential spine document traversal
            if not chapters:
                lit_counter = 0
                for item_path in spine_items:
                    blocks = spine_blocks_map.get(item_path, [])
                    if not blocks:
                        continue
                    blocks = _stitch_severed_page_break_blocks(blocks)

                    clean_text = "\n\n".join(b.normalized_text for b in blocks if b.normalized_text.strip())
                    word_count = len(clean_text.split())
                    if word_count >= 5:
                        chap_num = len(chapters) + 1
                        has_heading = bool(blocks and blocks[0].type == "heading")
                        if has_heading:
                            cand_title = blocks[0].normalized_text.strip()
                            if _is_non_literary_frontmatter(cand_title):
                                continue
                            lit_counter += 1
                            title = cand_title
                            unit_type = "literary_chapter"
                            is_lit = True
                            is_prod = False
                            origin = "detected_heading"
                            lit_num: Optional[int] = lit_counter
                            parent_title: Optional[str] = title
                        else:
                            title = f"Production Chunk {chap_num}"
                            unit_type = "production_chunk"
                            is_lit = False
                            is_prod = True
                            origin = "spine_fallback"
                            lit_num = None
                            parent_title = None

                        canonical_chap = CanonicalChapter(
                            id=f"ch-{chap_num:03d}",
                            number=chap_num,
                            title=title,
                            blocks=blocks,
                            source_location=item_path,
                            confidence="HIGH" if is_lit else "MEDIUM",
                            words=word_count,
                            unit_type=unit_type,
                            is_literary_chapter=is_lit,
                            is_production_chunk=is_prod,
                            boundary_origin=origin,
                            literary_chapter_number=lit_num,
                            parent_chapter_title=parent_title,
                            chunk_index=1 if is_lit else chap_num,
                            total_chunks_in_chapter=1,
                        )
                        chapters.append(canonical_chap)

        # Meso-Tier 12k-word Semantic Split for oversized EPUB chapters
        chapters, legacy_items = self._split_oversized_epub_chapters(chapters, max_words=12000)

        # Build Quality Report
        total_words = sum(c.words for c in chapters)
        total_blocks = sum(len(c.blocks) for c in chapters)
        used_fallback = any(c.boundary_origin in ("fallback_production_chunk", "spine_fallback") for c in chapters)

        book_slug = re.sub(r"[^\w\-]", "_", self.file_path.stem.lower()).strip("_")
        canonical_book = CanonicalBook(
            book_id=book_slug,
            title=metadata.get("title", self.file_path.stem.replace("_", " ").title()),
            author=metadata.get("author", "Unknown Author"),
            source_type="epub",
            source_path=str(self.file_path),
            extraction_engine="epub_dom_structural",
            chapters=chapters,
            raw_metadata=metadata,
        )
        detected_lit = len(canonical_book.get_literary_chapters())
        prod_chunks = len(canonical_book.get_production_chunks())
        metadata["expected_literary_targets"] = expected_target_count
        canonical_book.raw_metadata["expected_literary_targets"] = expected_target_count

        has_critical_error = (
            len(chapters) == 0
            or total_words < 50
            or (expected_target_count > 0 and detected_lit < expected_target_count)
            or any(len(c.blocks) == 0 or c.words == 0 for c in canonical_book.chapters)
        )

        report = ExtractionQualityReport(
            overall_confidence="HIGH" if not has_critical_error and not used_fallback and total_words > 100 else ("MEDIUM" if used_fallback and not has_critical_error else "LOW"),
            gate_status="REVIEW" if has_critical_error else "PASS",
            source_type="epub",
            source_path=str(self.file_path),
            extraction_engine="epub_dom_structural",
            total_pages_or_docs=len(spine_items),
            total_words=total_words,
            total_chapters=len(chapters),
            detected_literary_chapters=detected_lit,
            expected_literary_targets=expected_target_count,
            production_chunks=prod_chunks,
            used_fallback_chunking=used_fallback,
            total_blocks=total_blocks,
        )
        canonical_book.quality_report = report

        return canonical_book, legacy_items

    @staticmethod
    def _split_oversized_epub_chapters(
        chapters: List[CanonicalChapter], max_words: int = 12000
    ) -> Tuple[List[CanonicalChapter], List[Dict[str, Any]]]:
        """
        Applies the 12,000-word Meso-Tier semantic split to any oversized EPUB CanonicalChapter
        while preserving block-level SourceProvenance and parent literary chapter links.
        """
        from audiobook_factory.extraction.segmenter import split_large_chapter_on_semantic_boundary
        from audiobook_factory.extraction.normalizer import normalize_block_text

        def _expand_oversized_blocks(blocks: List[CanonicalBlock]) -> List[CanonicalBlock]:
            expanded: List[CanonicalBlock] = []
            for blk in blocks:
                blk_words = len(blk.normalized_text.split())
                if blk_words <= max_words:
                    expanded.append(blk)
                    continue
                sub_parts = split_large_chapter_on_semantic_boundary(
                    "Block", blk.raw_text, max_words=max_words, base_char_start=blk.provenance.char_offset or 0
                )
                for sp_idx, sp in enumerate(sub_parts, 1):
                    norm_txt, warns = normalize_block_text(sp["content"])
                    prov_copy = blk.provenance.model_copy(
                        update={"char_offset": sp.get("char_start", blk.provenance.char_offset)}
                    )
                    expanded.append(
                        CanonicalBlock(
                            id=f"{blk.id}-p{sp_idx}",
                            type=blk.type,
                            raw_text=sp["content"],
                            normalized_text=norm_txt,
                            provenance=prov_copy,
                            semantic_metadata={"normalization_warnings": warns} if warns else {},
                        )
                    )
            return expanded

        def _partition_blocks(blocks: List[CanonicalBlock]) -> List[List[CanonicalBlock]]:
            total_w = sum(len(b.normalized_text.split()) for b in blocks)
            if total_w <= max_words or len(blocks) <= 1:
                return [blocks]
            target_w = total_w / 2.0
            cum_w = 0
            best_idx = 1
            best_score = float("inf")
            for idx in range(1, len(blocks)):
                cum_w += len(blocks[idx - 1].normalized_text.split())
                if cum_w == 0 or cum_w >= total_w:
                    continue
                dist = abs(cum_w - target_w)
                # Prefer splitting right after a scene_break or right before a heading in central 20%-80%
                if 0.20 * total_w <= cum_w <= 0.80 * total_w:
                    if blocks[idx - 1].type == "scene_break":
                        dist *= 0.25
                    elif blocks[idx].type == "heading":
                        dist *= 0.35
                if dist < best_score:
                    best_score = dist
                    best_idx = idx
            left = _partition_blocks(blocks[:best_idx])
            right = _partition_blocks(blocks[best_idx:])
            return left + right

        final_chapters: List[CanonicalChapter] = []
        legacy_items: List[Dict[str, Any]] = []
        seq_num = 0

        for ch in chapters:
            if ch.words <= max_words:
                seq_num += 1
                updated_ch = ch.model_copy(update={"id": f"ch-{seq_num:03d}", "number": seq_num})
                final_chapters.append(updated_ch)
                clean_text = "\n\n".join(b.normalized_text for b in updated_ch.blocks if b.normalized_text.strip())
                legacy_items.append({
                    "title": updated_ch.title,
                    "content": clean_text,
                    "words": updated_ch.words,
                    "unit_type": updated_ch.unit_type,
                    "is_literary_chapter": updated_ch.is_literary_chapter,
                    "is_production_chunk": updated_ch.is_production_chunk,
                    "boundary_origin": updated_ch.boundary_origin,
                    "literary_chapter_number": updated_ch.literary_chapter_number,
                    "parent_chapter_title": updated_ch.parent_chapter_title,
                    "chunk_index": updated_ch.chunk_index,
                    "total_chunks": updated_ch.total_chunks_in_chapter,
                    "source_location": updated_ch.source_location,
                })
                continue

            expanded_blocks = _expand_oversized_blocks(ch.blocks)
            groups = _partition_blocks(expanded_blocks)
            total_parts = len(groups)
            parent_id = ch.parent_chapter_id or (
                f"lit-ch-{ch.literary_chapter_number:03d}" if ch.literary_chapter_number else ch.id
            )
            parent_title = ch.title if ch.is_literary_chapter else ch.parent_chapter_title
            split_origin = "semantic_split_chunk" if ch.is_literary_chapter else ch.boundary_origin

            for part_idx, grp in enumerate(groups, 1):
                seq_num += 1
                part_title = f"{ch.title} (Part {part_idx})" if total_parts > 1 else ch.title
                clean_text = "\n\n".join(b.normalized_text for b in grp if b.normalized_text.strip())
                part_words = len(clean_text.split())
                chunk_chap = CanonicalChapter(
                    id=f"ch-{seq_num:03d}",
                    number=seq_num,
                    title=part_title,
                    blocks=grp,
                    source_location=ch.source_location,
                    confidence=ch.confidence,
                    words=part_words,
                    unit_type="production_chunk",
                    is_literary_chapter=False,
                    is_production_chunk=True,
                    boundary_origin=split_origin,
                    parent_chapter_id=parent_id,
                    parent_chapter_title=parent_title,
                    literary_chapter_number=ch.literary_chapter_number,
                    chunk_index=part_idx,
                    total_chunks_in_chapter=total_parts,
                )
                final_chapters.append(chunk_chap)
                legacy_items.append({
                    "title": part_title,
                    "content": clean_text,
                    "words": part_words,
                    "unit_type": "production_chunk",
                    "is_literary_chapter": False,
                    "is_production_chunk": True,
                    "boundary_origin": split_origin,
                    "parent_chapter_id": parent_id,
                    "parent_chapter_title": parent_title,
                    "literary_chapter_number": ch.literary_chapter_number,
                    "chunk_index": part_idx,
                    "total_chunks": total_parts,
                    "source_location": ch.source_location,
                })

        return final_chapters, legacy_items


def extract_epub(file_path: Path) -> Tuple[Dict[str, Any], List[Any]]:
    """
    Backward-compatible entry point for existing code.
    Delegates to ForensicEPUBParser to eliminate duplicate unzipping.
    """
    parser = ForensicEPUBParser(file_path)
    canonical_book, legacy_items = parser.parse()
    metadata = {
        "title": canonical_book.title,
        "author": canonical_book.author,
        "format": "EPUB",
    }
    return metadata, legacy_items
