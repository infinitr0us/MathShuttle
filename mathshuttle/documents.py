"""Equations in whole documents: .docx, .pptx, .tex, .md - with where each one is.

Office files are read here, not by pandoc's docx / pptx readers, so that their equations go through
:func:`pandoc_engine.read_omml` like a pasted one (Tidy LaTeX included) and keep their location
(the heading above them, the slide and its title, the footnote).  What a reader of the final document
sees is read: tracked deletions are skipped, one of a markup-compatibility block's alternatives is
read.  Equation objects of the old Equation Editor 3.0 and MathType (OLE objects, no OMML inside)
cannot be read; they are counted so that the user knows. PowerPoint shapes can also hold LaTeX
from IguanaTeX or TeXPoint in their tags, and PowerPoint or Word pictures can hold LaTeX from
LaTeXiT inside embedded EMF or PDF media parts.
"""
from __future__ import annotations

import base64
import binascii
import json
import os
import posixpath
import re
import struct
import tempfile
import time
import uuid
import zipfile
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Tuple, Union
from urllib.parse import unquote_to_bytes

from . import compat, tables, wordmath
from .pandoc_engine import (MC_NS, OMML_NS, WML_NS, ConversionError, Equation, _LATEX_DOCUMENT, _api,
                            _collect_math, _has_math_delimiters, _run, _without_tex_comments, markdown_blocks,
                            markdown_maths, read_omml, split_math_paragraph, strip_tex)

P_NS = "http://schemas.openxmlformats.org/presentationml/2006/main"
A_NS = "http://schemas.openxmlformats.org/drawingml/2006/main"
WP_NS = "http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing"
PIC_NS = "http://schemas.openxmlformats.org/drawingml/2006/picture"
V_NS = "urn:schemas-microsoft-com:vml"
R_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
REL_NS = "http://schemas.openxmlformats.org/package/2006/relationships"
# Strict Open XML (ISO 29500 strict) names the same vocabularies differently
_STRICT = {
    "http://purl.oclc.org/ooxml/officeDocument/math": OMML_NS,
    "http://purl.oclc.org/ooxml/wordprocessingml/main": WML_NS,
    "http://purl.oclc.org/ooxml/presentationml/main": P_NS,
    "http://purl.oclc.org/ooxml/drawingml/main": A_NS,
    "http://purl.oclc.org/ooxml/drawingml/wordprocessingDrawing": WP_NS,
    "http://purl.oclc.org/ooxml/drawingml/picture": PIC_NS,
    "http://purl.oclc.org/ooxml/officeDocument/relationships": R_NS,
}

READABLE = {".docx": "Word document", ".pptx": "PowerPoint presentation", ".tex": "LaTeX file",
            ".md": "Markdown file"}
FILE_TYPES = [("Documents with equations", "*.docx *.pptx *.tex *.md"), ("Word", "*.docx"),
              ("PowerPoint", "*.pptx"), ("LaTeX", "*.tex"), ("Markdown", "*.md")]
MARK = "\u25a1"  # where the equation is, in its context
_LEGACY = re.compile(r"Equation\.(?:3|DSMT\d*)|MathType", re.I)


@dataclass
class Found:
    equation: Equation
    where: str          # "Method", "slide 2: Update rule", "footnote 3", "Bounds  [eq:bound]"
    context: str = ""   # the text around it, shortened, with MARK for the equation
    numbers: List[str] = field(default_factory=list)  # printed Word number of each numbered row
    source_tex: str = ""  # before pandoc expanded the author's macros

    def numbered_location(self, labels: Dict[str, str]) -> str:
        if self.numbers:
            return self.where + "  " + ", ".join(self.numbers)
        if labels and r"\label" in self.equation.tex:
            # Skip commented labels and escaped backslashes. TeX permits whitespace before the key.
            for m in re.finditer(r"%[^\n]*|\\label(?:\s|%[^\n]*\n)*\{([^{}]+)\}|\\.", self.equation.tex):
                key = m[1]
                if key in labels:
                    heading = re.sub(r"  \[[^{}]*\]$", "", self.where)
                    return f"{heading}  [{key}]  ({labels[key]})"
        return self.where


@dataclass
class EquationRow:
    number: int         # original position in the document, starting at 1
    found: Found
    where: str          # location including the number from LaTeX, when available
    count: int = 0      # occurrence count when grouped

    @property
    def location(self) -> str:
        return f"{self.where}  ({self.count}x)" if self.count else self.where


@dataclass
class DocumentEquations:
    path: str
    source: str  # "latex" when the equations are the document's own LaTeX, else "office"
    found: List[Found] = field(default_factory=list)
    notes: List[str] = field(default_factory=list)
    # a .tex file: its own source and that of the local files it reads, for the definitions pandoc does
    # not apply (\DeclarePairedDelimiter, the \foreach alphabet idiom...); its \label numbers (.aux)
    definitions: str = ""
    labels: Dict[str, str] = field(default_factory=dict)
    # read for Expand macros: the preamble's definitions with an @ in them too (\text{a@b}; an \eqlabel made
    # of \@namedef, which is then kept as written with a note), which `definitions` leaves out
    expansion_definitions: str = ""

    def rows(self, display: bool = False, unique: bool = False, match: str = "") -> List[EquationRow]:
        """Matching occurrences in source order. Group equal LaTeX after applying both filters."""
        rows: List[EquationRow] = []
        first: Dict[str, EquationRow] = {}
        needle = match.casefold()
        for number, found in enumerate(self.found, 1):
            eq = found.equation
            if display and not eq.display:
                continue
            where = found.numbered_location(self.labels)
            if needle and needle not in eq.tex.casefold() and needle not in where.casefold():
                continue
            if unique and eq.tex in first:
                first[eq.tex].count += 1
                continue
            row = EquationRow(number, found, where, 1 if unique else 0)
            rows.append(row)
            if unique:
                first[eq.tex] = row
        return rows

    def macros(self, user: Optional[compat.Macros]) -> Optional[compat.Macros]:
        """The macros for this document's equations: the user's files apply to a document's own LaTeX
        (with its own definitions, which win), not to equations read from Office."""
        if self.source != "latex":
            return None
        return compat.with_document(user, self.definitions, self.labels, preamble=self.expansion_definitions)


def _q(ns: str, tag: str) -> str:
    return "{%s}%s" % (ns, tag)


_MATH_TAGS = (_q(OMML_NS, "oMathPara"), _q(OMML_NS, "oMath"))
# tracked changes: what the final document no longer holds
_DELETED = (_q(WML_NS, "del"), _q(WML_NS, "moveFrom"))


def decode_text(data: bytes) -> str:
    """Text with a UTF-16 / UTF-8 byte-order mark, or UTF-8."""
    if data[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return data.decode("utf-16")
    return data.decode("utf-8-sig")


def _parse(data: bytes) -> ET.Element:
    """An Office XML part (UTF-8 or UTF-16, Transitional or Strict) as Transitional XML."""
    if data[:2] in (b"\xff\xfe", b"\xfe\xff"):
        text = data.decode("utf-16")
    elif data[1:2] == b"\0":  # UTF-16 without a byte-order mark: "<" then a zero byte
        text = data.decode("utf-16-le")
    elif data[:1] == b"\0":
        text = data.decode("utf-16-be")
    else:
        text = data.decode("utf-8-sig")
    text = re.sub(r"^\s*<\?xml[^>]*\?>", "", text)  # the declaration names the bytes' encoding, not the text's
    for strict, transitional in _STRICT.items():
        text = text.replace(strict, transitional)
    return ET.fromstring(text)


def _walk(el: ET.Element, visit: Callable[[ET.Element], bool], leave: Optional[Callable[[ET.Element], None]] = None) -> None:
    """Depth-first, in document order; of a markup-compatibility block only the first Choice (the
    Fallback repeats the same content, e.g. as a picture), nothing of a tracked deletion.  `visit`
    returns False to skip the children; `leave` is called after the children of a visited element."""
    for child in el:
        if child.tag == _q(MC_NS, "AlternateContent"):
            branches = list(child)
            branch = next((b for b in branches if b.tag == _q(MC_NS, "Choice")), branches[0] if branches else None)
            if branch is not None:
                _walk(branch, visit, leave)
            continue
        if child.tag in _DELETED:
            continue
        if visit(child):
            _walk(child, visit, leave)
            if leave:
                leave(child)


def _shorten(text: str, limit: int = 90) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[:limit - 1] + "\u2026"


def _context(para: Optional[ET.Element], ns: str, math: ET.Element) -> str:
    """The text of the paragraph holding `math`, with MARK where it is (other equations: …)."""
    if para is None:
        return ""
    parts: List[str] = []

    def visit(el):
        if el is math:
            parts.append(MARK)
            return False
        if el.tag in _MATH_TAGS:
            parts.append(MARK if math in el.iter() else "\u2026")
            return False
        if el.tag == _q(ns, "p") and el is not para:
            return False  # a paragraph nested in this one (a text box) has its own context
        if el.tag == _q(ns, "t") and el.text:
            parts.append(el.text)
        return True

    _walk(para, visit)
    text = "".join(parts).strip()
    return "" if text == MARK else _shorten(text)


def _is_legacy_object(el: ET.Element) -> bool:
    """An Equation Editor 3.0 / MathType OLE object (Word: o:OLEObject ProgID, PowerPoint: p:oleObj progId)."""
    return bool(_LEGACY.match(el.get("ProgID") or el.get("progId") or ""))


class _Collector:
    """Equations found while walking the parts of a document, with where they are."""

    def __init__(self) -> None:
        self.fragments: List[ET.Element] = []
        # An OMML fragment's place (and Word's number marks it had), or an equation read from a shape's tags.
        self.entries: List[Union[Tuple[str, str, bool, List[str]], Found]] = []
        self.legacy = 0
        self.pictures: Dict[str, int] = {}
        self.notes: List[str] = []

    def add(self, math: ET.Element, where: str, context: str, display: bool = False, word: bool = False,
            expected=()) -> None:
        revised = word and any(e.tag in wordmath.REVISIONS for e in math.iter())
        if word:
            math = wordmath.revision_view(math)
        for piece in split_math_paragraph(math):  # several equations in one math paragraph
            numbers = wordmath.strip_numbers(piece, expected) if word else []
            if revised and wordmath.empty(piece):
                continue
            self.fragments.append(piece)
            self.entries.append((where, context, display or piece.tag == _q(OMML_NS, "oMathPara"), numbers))

    def result(self, path: str) -> DocumentEquations:
        from .convert import tidied, _UNICODE_NOTE

        result = DocumentEquations(path, "office", notes=list(self.notes))
        native = iter(_read_fragments(self.fragments))
        for entry in self.entries:
            if isinstance(entry, Found):
                result.found.append(entry)
                continue
            where, context, display, numbers = entry
            eq = next(native)
            if eq is None:
                result.notes.append("an equation in %s could not be read" % where)
                continue
            # A standalone equation on a slide is display maths even in a bare m:oMath.
            eq = tidied(Equation(eq.tex, eq.display or display))
            result.found.append(Found(eq, where, context, numbers))
            if not eq.tex.isascii() and _UNICODE_NOTE not in result.notes:
                result.notes.append(_UNICODE_NOTE)
        if self.legacy:
            result.notes.append("%d Equation Editor 3.0 / MathType object(s) cannot be read (no OMML inside)"
                                % self.legacy)
        if self.pictures:
            result.notes.append(", ".join("%d %s picture%s" % (count, addin, "" if count == 1 else "s")
                                          for addin, count in self.pictures.items()))
        return result


def _read_fragments(fragments: List[ET.Element]) -> List[Optional[Equation]]:
    """The equations of OMML fragments, one per fragment: all in one pandoc
    run. Split failed batches until each fragment texmath skips is isolated."""
    if not fragments:
        return []
    xml = "".join(ET.tostring(f, encoding="unicode") for f in fragments)
    try:
        eqs: List[Optional[Equation]] = list(read_omml(xml))
        if len(eqs) != len(fragments):
            raise ConversionError("counts differ")
    except ConversionError:
        if len(fragments) == 1:
            return [None]
        mid = len(fragments) // 2
        return _read_fragments(fragments[:mid]) + _read_fragments(fragments[mid:])
    return eqs


# ---- Word ----------------------------------------------------------------------------------------
def _heading_styles(z: zipfile.ZipFile) -> set:
    """Style ids of headings and titles (localised Office versions use ids such as "1", "2")."""
    try:
        styles = _parse(z.read("word/styles.xml"))
    except KeyError:
        return set()
    ids = set()
    for st in styles.iter(_q(WML_NS, "style")):
        name = st.find(_q(WML_NS, "name"))
        value = ((name.get(_q(WML_NS, "val")) if name is not None else "") or "").lower()
        if re.match(r"(heading \d|title)$", value) or _outline_level(st) is not None:
            ids.add(st.get(_q(WML_NS, "styleId")))
    return ids


def _outline_level(el: ET.Element) -> Optional[int]:
    """The outline level 0-8 of a paragraph or style (9 is body text), or None."""
    outline = el.find("%s/%s" % (_q(WML_NS, "pPr"), _q(WML_NS, "outlineLvl")))
    try:
        level = int(outline.get(_q(WML_NS, "val"))) if outline is not None else None
    except (TypeError, ValueError):
        return None
    return level if level is not None and 0 <= level <= 8 else None


def _word_picture_name(container: ET.Element) -> str:
    """The picture name of a Word w:drawing or w:pict, or empty."""
    for tag in (_q(WP_NS, "docPr"), _q(PIC_NS, "cNvPr")):
        props = container.find(".//" + tag)
        if props is not None and props.get("name"):
            return _shorten(props.get("name", ""))
    shape = container.find(".//" + _q(V_NS, "shape"))
    if shape is not None:
        return _shorten(shape.get("title") or shape.get("id") or "")
    return ""


def _walk_word_part(root: ET.Element, headings: set, collector: _Collector, where: Optional[str] = None,
                    numbers=None, z: Optional[zipfile.ZipFile] = None, names: set = frozenset(),
                    targets: List[Tuple[str, str, str]] = (), pictures: Optional[list] = None,
                    media_cache: Optional[Dict[str, Optional[str]]] = None) -> None:
    """The equations of a Word part; `where`: a fixed location (a footnote), else the heading above."""
    state = {"heading": "", "paras": [], "containers": []}
    bookmarks = {}
    rel_paths = {rid: target for rid, _, target in targets}
    picture_containers = (_q(WML_NS, "drawing"), _q(WML_NS, "pict"))

    def mark(el):
        if el.tag == _q(WML_NS, "bookmarkStart") and numbers:
            book = el.get(_q(WML_NS, "name"))
            if book in numbers:
                bookmarks[el.get(_q(WML_NS, "id"))] = numbers[book]
        elif el.tag == _q(WML_NS, "bookmarkEnd"):
            bookmarks.pop(el.get(_q(WML_NS, "id")), None)

    def visit(el):
        mark(el)
        if el.tag == _q(WML_NS, "p"):
            style = el.find("%s/%s" % (_q(WML_NS, "pPr"), _q(WML_NS, "pStyle")))
            if where is None and ((style is not None and style.get(_q(WML_NS, "val")) in headings)
                                  or _outline_level(el) is not None):
                state["heading"] = _shorten("".join(t.text or "" for t in el.iter(_q(WML_NS, "t"))), 60)
            state["paras"].append(el)
            return True
        if el.tag in picture_containers:
            state["containers"].append(el)
            return True
        if _is_legacy_object(el):
            collector.legacy += 1
        if pictures is not None and z is not None and media_cache is not None:
            if el.tag == _q(A_NS, "blip"):
                rid = el.get(_q(R_NS, "embed"))
            elif el.tag == _q(V_NS, "imagedata"):
                rid = el.get(_q(R_NS, "id"))
            else:
                rid = None
            if rid:
                part = rel_paths.get(rid)
                doc = _latexit_media(z, names, part, media_cache) if part else None
                if doc is not None:
                    para = state["paras"][-1] if state["paras"] else None
                    container = state["containers"][-1] if state["containers"] else el
                    loc = "%s (LaTeXiT)" % (where or state["heading"] or "(before the first heading)")
                    name = _word_picture_name(container)
                    context = _context(para, WML_NS, container) or name
                    collector.pictures["LaTeXiT"] = collector.pictures.get("LaTeXiT", 0) + 1
                    pictures.append((len(collector.entries), (doc, False), loc, context, name))
                    return False
        if el.tag in _MATH_TAGS:
            para = state["paras"][-1] if state["paras"] else None
            expected = list(bookmarks.values())
            if numbers:
                for child in el.iter():
                    mark(child)
                    if child.tag == _q(WML_NS, "bookmarkStart"):
                        expected.extend(bookmarks.values())
            collector.add(el, where or state["heading"] or "(before the first heading)", _context(para, WML_NS, el),
                          word=True, expected=expected[0] if expected and all(n == expected[0] for n in expected) else ())
            return False
        return True

    def leave(el):
        if el.tag == _q(WML_NS, "p") and state["paras"]:
            state["paras"].pop()  # back to the paragraph around a text box
        elif el.tag in picture_containers and state["containers"]:
            state["containers"].pop()

    _walk(root, visit, leave)


def read_docx(path: str) -> DocumentEquations:
    from . import wordmarks
    collector = _Collector()
    pictures: list = []
    media_cache: Dict[str, Optional[str]] = {}
    with zipfile.ZipFile(path) as z:
        names = set(z.namelist())
        headings = _heading_styles(z)
        try:
            records = wordmarks.manifest(z) if any(n.startswith("customXml/") for n in names) else None
        except (ET.ParseError, KeyError, TypeError, ValueError, AttributeError):
            # Custom XML is optional. Ordinary Word equations are still readable without it.
            records = None
        numbers = {prefix + str(r.n): r.numbers for r in records or [] if r.numbers
                   for prefix in ("_MSEq", "_MSRecall")}
        _walk_word_part(_parse(z.read("word/document.xml")), headings, collector, numbers=numbers,
                        z=z, names=names, targets=_targets(z, "word/document.xml"),
                        pictures=pictures, media_cache=media_cache)
        for part, kind in (("word/footnotes.xml", "footnote"), ("word/endnotes.xml", "endnote")):
            if part not in names:
                continue
            part_targets = _targets(z, part)
            for note in _parse(z.read(part)):
                if note.get(_q(WML_NS, "type")) in ("separator", "continuationSeparator", "continuationNotice"):
                    continue
                _walk_word_part(note, headings, collector, "%s %s" % (kind, note.get(_q(WML_NS, "id"), "?")),
                                numbers, z=z, names=names, targets=part_targets,
                                pictures=pictures, media_cache=media_cache)
    if pictures:
        _resolve_pictures(collector, pictures)
    return collector.result(path)


# ---- PowerPoint ----------------------------------------------------------------------------------
def _targets(z: zipfile.ZipFile, part: str) -> List[Tuple[str, str, str]]:
    """(id, type, part name) of the relationships of `part`."""
    folder, name = posixpath.split(part)
    rels = posixpath.join(folder, "_rels", name + ".rels")
    if rels not in z.namelist():
        return []
    out = []
    for r in _parse(z.read(rels)).iter(_q(REL_NS, "Relationship")):
        if r.get("TargetMode") == "External":
            continue
        target = r.get("Target") or ""
        resolved = target.lstrip("/") if target.startswith("/") else posixpath.normpath(posixpath.join(folder, target))
        out.append((r.get("Id"), r.get("Type") or "", resolved))
    return out


def _slide_paths(z: zipfile.ZipFile) -> List[str]:
    """The slide parts in presentation order (the file names need not follow it)."""
    targets = {rid: target for rid, _, target in _targets(z, "ppt/presentation.xml")}
    pres = _parse(z.read("ppt/presentation.xml"))
    return [targets[s.get(_q(R_NS, "id"))] for s in pres.iter(_q(P_NS, "sldId")) if s.get(_q(R_NS, "id")) in targets]


def _picture_text(source: str, template: bool) -> str:
    """Extract the LaTeX from a shape or the formula field of a TeXPoint template."""
    text = source.replace("\r\n", "\n").replace("\r", "\n")
    if template:
        fields = text.split("\t")
        if len(fields) >= 4:
            text = fields[3]
        else:
            match = re.search(r"equation(.*?)template TP", text, re.I | re.S)
            text = match.group(1) if match else ""
        if not text.strip():
            raise ConversionError("the TeXPoint template contains no equation")
        text = "$" + text.strip() + "\n$"
    if "\\DeclareMathOperator" in text:
        text, _ = compat.before_equations(text, defer=False)
    return text


_MISSING_INCLUDE = re.compile(r"^Could not load include file (.+?)(?: at line \d+ column \d+)?$")
_LATEXIT_ESCAPED_SRC = re.compile(rb"ESannoes(.*?)ESannoesend", re.S)
_LATEXIT_PLAIN_SRC = re.compile(rb"ESannot(.*?)ESannotend", re.S)
_LATEXIT_ESCAPED_PRE = re.compile(rb"ESannoep(.*?)ESannoepend", re.S)
_LATEXIT_PLAIN_PRE = re.compile(rb"ESannop(.*?)ESannopend", re.S)
_LATEXIT_MODE = re.compile(rb"EEtype(\d+)EEtypeend")
_CDATA = re.compile(rb"<!\[CDATA\[(.*?)\]\]>", re.S)


def _emf_comments(data: bytes) -> bytes:
    """Concatenated payloads of all EMR_GDICOMMENT (type 70) records in an EMF."""
    if len(data) < 8:
        return b""
    first_type, _ = struct.unpack_from("<II", data, 0)
    if first_type not in (1, 70):
        return b""
    chunks: List[bytes] = []
    offset, end = 0, len(data)
    while offset + 8 <= end:
        rtype, rsize = struct.unpack_from("<II", data, offset)
        if rsize < 8 or offset + rsize > end:
            break
        if rtype == 70 and rsize >= 12:
            dlen = struct.unpack_from("<I", data, offset + 8)[0]
            if dlen <= rsize - 12:
                chunks.append(data[offset + 12:offset + 12 + dlen])
        if rtype == 14:  # EMR_EOF
            break
        offset += rsize
    return b"".join(chunks)


def _latexit_unescape(raw: bytes) -> str:
    """Decode a plain (non-URL-escaped) LaTeXiT field from Mac Roman and restore ES escapes."""
    text = raw.decode("mac_roman", "replace")
    for marker, char in (("ESslash", "\\"), ("ESleftbrack", "{"), ("ESrightbrack", "}"), ("ESdollar", "$")):
        text = text.replace(marker, char)
    return text


def _latexit_fields(blob: bytes) -> Optional[Tuple[str, str, Optional[int]]]:
    """(source, preamble, mode) from raw LaTeXiT marker bytes, or None if no source marker is present."""
    m = _LATEXIT_ESCAPED_SRC.search(blob)
    if m:
        source = unquote_to_bytes(m.group(1)).decode("utf-8", "replace")
    else:
        m = _LATEXIT_PLAIN_SRC.search(blob)
        if not m:
            return None
        source = _latexit_unescape(m.group(1))
    mp = _LATEXIT_ESCAPED_PRE.search(blob)
    if mp:
        preamble = unquote_to_bytes(mp.group(1)).decode("utf-8", "replace")
    else:
        mp = _LATEXIT_PLAIN_PRE.search(blob)
        preamble = _latexit_unescape(mp.group(1)) if mp else ""
    mt = _LATEXIT_MODE.search(blob)
    mode = int(mt.group(1)) if mt else None
    return source, preamble, mode


def _latexit_document(data: bytes) -> Optional[str]:
    """Build a LaTeX document from a LaTeXiT EMF or PDF media part, or return None if not LaTeXiT."""
    if data.startswith(b"%PDF"):
        pdf = data
    else:
        comments = _emf_comments(data)
        pos = comments.find(b"%PDF")
        if pos < 0:
            return None
        pdf = comments[pos:]
    fields = _latexit_fields(pdf)
    if fields is None:
        for match in _CDATA.finditer(pdf):
            try:
                decoded = base64.b64decode(match.group(1))
            except (binascii.Error, ValueError):
                continue
            fields = _latexit_fields(decoded)
            if fields is not None:
                break
    if fields is None:
        return None
    source, preamble, mode = fields
    source = source.replace("\r\n", "\n").replace("\r", "\n")
    preamble = preamble.replace("\r\n", "\n").replace("\r", "\n")
    plain = _without_tex_comments(source).strip()
    rows = "&" in plain or "\\\\" in plain
    if mode == 2:
        body = source
    elif not plain:
        body = source  # empty or comment-only source: do not wrap in an empty math environment
    elif mode in (3, 4) and not rows and not re.search(r"\\begin\s*\{", plain):
        # LaTeXiT remembers the last mode, so single formulas are often typeset in align mode;
        # one line without "&" reads (and exports) better as an ordinary display equation
        body = "\\[\n%s\n\\]" % source
    elif mode == 4:
        body = "\\begin{align*}\n%s\n\\end{align*}" % source
    elif mode == 3:
        body = source if re.search(r"\\begin\s*\{eqnarray", plain) else "\\begin{eqnarray*}\n%s\n\\end{eqnarray*}" % source
    elif mode == 1:
        body = "\\(\n%s\n\\)" % source
    else:  # mode 0 (display), missing or unknown
        body = "\\[\n%s\n\\]" % source
    if not re.search(r"\\documentclass\b", preamble):
        preamble = ("\\documentclass{article}\n" + preamble).rstrip()
    return "%s\n\\begin{document}\n%s\n\\end{document}" % (preamble, body)


def _is_emf_or_pdf_header(head: bytes) -> bool:
    if head.startswith(b"%PDF"):
        return True
    if len(head) < 8:
        return False
    first_type, first_size = struct.unpack_from("<II", head, 0)
    return first_type in (1, 70) and first_size >= 8


def _latexit_media(z: zipfile.ZipFile, names: set, part: str, media_cache: Dict[str, Optional[str]]) -> Optional[str]:
    """LaTeX document for a media part if it is a LaTeXiT EMF or PDF, cached by part name."""
    if part not in media_cache:
        if part not in names:
            media_cache[part] = None
        else:
            try:
                with z.open(part) as f:
                    head = f.read(8)
                    media_cache[part] = _latexit_document(head + f.read()) if _is_emf_or_pdf_header(head) else None
            except (KeyError, zipfile.BadZipFile):
                media_cache[part] = None
    return media_cache[part]


def _has_text(node) -> bool:
    """True if a pandoc JSON AST fragment holds visible non-math text."""
    if isinstance(node, dict):
        t = node.get("t")
        if t == "Math":
            return False
        if t == "Str":
            return bool(node.get("c", "").strip())
        if t == "Code":
            return bool(node["c"][1].strip())
        return _has_text(node.get("c"))
    if isinstance(node, list):
        return any(_has_text(item) for item in node)
    return False


# Maths the picture's author wrote. pandoc drops some of it (inside \fbox or \resizebox, say), so a
# picture with any of these is never called text only: it says that no equation could be read
_MATH_MARKS = re.compile(r"(?<!\\)\$|\\[(\[]|\\begin\s*\{(?:equation|align|alignat|gather|multline|flalign"
                         r"|eqnarray|math|displaymath|dmath|split|cases)\b")


def _picture_body(text: str) -> str:
    """The picture's LaTeX between \\begin{document} and \\end{document} (all of it if it has none),
    without TeX comments."""
    begin, end = _document_bounds(text)
    return _without_tex_comments(text[begin or 0:end])


def _missing_include_note(files: List[str]) -> str:
    if len(files) == 1:
        return r"its \input file %s was not read" % files[0]
    return r"its \input files %s were not read" % ", ".join(files)


def _picture_equations(text: str, notes: List[str], blocks: Optional[list] = None) -> List[Equation]:
    """Read a shape's equations with only that shape's preamble and definitions."""
    warnings, preamble = "", None
    if blocks is None:
        blocks, warnings, preamble = _read_latex_blocks(text, None, notes)
    missing_includes: List[str] = []
    for line in warnings.splitlines():
        if not line.startswith("[WARNING]"):
            continue
        msg = line.removeprefix("[WARNING]").strip()
        inc = _MISSING_INCLUDE.match(msg)
        if inc:
            path = inc.group(1).strip()
            if path not in missing_includes:
                missing_includes.append(path)
        else:
            notes.append(msg)
    equations: List[Equation] = []
    _collect_math(blocks, equations)
    if not equations:
        plain = _without_tex_comments(text).strip()
        if plain and not warnings and not _LATEX_DOCUMENT.search(plain) and not _has_math_delimiters(plain):
            equations.append(Equation(strip_tex(text)))  # a single bare formula, as in read_latex_text
    # The full LaTeX reader applies ordinary preamble definitions. If it only read the body, add
    # those too. Paired delimiters and package commands still need expanding in either case.
    macros = compat.Macros(text=(preamble or "") + "\n" + compat.pandoc_leftovers(text))
    expanded = []
    for eq in equations:
        tex, new = compat.expand_macros(eq.tex, macros)
        if tex.strip():
            expanded.append(Equation(tex, eq.display))
        notes.extend(n for n in new if n not in notes)
    if not expanded:
        suffix = " (%s)" % _missing_include_note(missing_includes) if missing_includes else ""
        if not equations and _has_text(blocks) and not _MATH_MARKS.search(_picture_body(text)):
            notes.append("text, no equation" + suffix)
            return []
        raise ConversionError("no equations found" + suffix)
    if missing_includes:
        notes.append(_missing_include_note(missing_includes))
    return expanded


def _picture_blocks(texts):
    """Read independent LaTeX sources together. Leave warnings and failed reads to the individual reader."""
    if len(texts) < 2:
        return {}
    groups = [[]]
    token = uuid.uuid4().hex
    try:
        with tempfile.TemporaryDirectory() as folder:
            # With file scope, each preamble applies only to its own input. Pandoc concatenates the
            # resulting blocks, so put a separate one-word document between neighbouring inputs.
            marker = token + ".tex"
            with open(os.path.join(folder, marker), "w", encoding="ascii") as f:
                f.write(token)
            args = ["-f", "latex", "-t", "json", "--sandbox", "--file-scope"]
            for i, text in enumerate(texts.values()):
                if i:
                    args.append(marker)
                filename = "%s-%d.tex" % (token, i)
                with open(os.path.join(folder, filename), "wb") as f:
                    f.write(text.encode("utf-8"))
                args.append(filename)
            out, warnings = _run(args, b"", cwd=folder)
    except (ConversionError, OSError):
        return {}
    if warnings:
        return {}
    separator = {"t": "Para", "c": [{"t": "Str", "c": token}]}
    for block in json.loads(out)["blocks"]:
        if block == separator:
            groups.append([])
        else:
            groups[-1].append(block)
    return dict(zip(texts, groups)) if len(groups) == len(texts) else {}


def _resolve_pictures(collector, pictures):
    """Read each distinct source once and put its equations back among the native equations."""
    keys = list(dict.fromkeys(key for _, key, _, _, _ in pictures))
    cache = {}
    for i in range(0, len(keys), 256):  # keep the file list within Windows' command line limit
        texts = {}
        for key in keys[i:i + 256]:
            try:
                texts[key] = _picture_text(*key)
            except ConversionError as e:
                cache[key] = [], ["could not read the LaTeX: " + _shorten(str(e), 140)]
        blocks = _picture_blocks(texts)
        for key, text in texts.items():
            notes = []
            try:
                equations = _picture_equations(text, notes, blocks.get(key))
            except ConversionError as e:
                equations = []
                notes.append("could not read the LaTeX: " + _shorten(str(e), 140))
            cache[key] = equations, notes

    written = compat._NOTES["written"].split("%s")[0]
    entries = []
    last = 0
    for index, key, where, context, name in pictures:
        entries.extend(collector.entries[last:index])
        last = index
        equations, notes = cache[key]
        for eq in equations:
            entries.append(Found(Equation(eq.tex, eq.display), where, context))
        for note in notes:
            if not note.startswith(written):
                collector.notes.append("%s: %s" % (where + (" " + name if name else ""), note))
    collector.entries = entries + collector.entries[last:]


_SHAPES = {_q(P_NS, name) for name in ("pic", "grpSp", "sp")}
_TAG_REF = "*/%s/%s/%s" % (_q(P_NS, "nvPr"), _q(P_NS, "custDataLst"), _q(P_NS, "tags"))


def _find_blip(el: ET.Element) -> Optional[ET.Element]:
    """First a:blip inside `el` along active markup-compatibility branches."""
    found: List[ET.Element] = []

    def visit(child):
        if found:
            return False
        if child.tag == _q(A_NS, "blip"):
            found.append(child)
            return False
        return True

    _walk(el, visit)
    return found[0] if found else None


def _read_picture(z: zipfile.ZipFile, shape: ET.Element, tag_paths: Dict[str, str], where: str,
                  collector: _Collector, pictures: list) -> bool:
    """Record the shape's source and return whether the shape is an add-in picture."""
    ref = shape.find(_TAG_REF)
    if ref is None:
        return False
    props = shape.find("*/" + _q(P_NS, "cNvPr"))
    name = _shorten(props.get("name", "")) if props is not None else ""
    try:
        part = tag_paths[ref.get(_q(R_NS, "id"), "")]
        root = _parse(z.read(part))
    except (KeyError, ET.ParseError, UnicodeDecodeError, zipfile.BadZipFile):
        collector.notes.append("%s: could not read the tags for %s" % (where, name or "a shape"))
        return False
    tags = {tag.get("name"): tag.get("val", "") for tag in root.findall(_q(P_NS, "tag"))}
    if "LATEXADDIN" in tags:
        addin, source = "IguanaTeX", tags["LATEXADDIN"]
    elif "SOURCE" in tags:
        addin, source = "TeXPoint", tags["SOURCE"]
    else:
        return False
    collector.pictures[addin] = collector.pictures.get(addin, 0) + 1
    location = "%s (%s)" % (where, addin)
    template = addin == "TeXPoint" and tags.get("TEXPOINT", "").strip().lower() == "template"
    pictures.append((len(collector.entries), (source, template), location, name, name))
    return True


def _walk_slide_part(z: zipfile.ZipFile, root: ET.Element, targets: List[Tuple[str, str, str]], where: str,
                     collector: _Collector, pictures: list, notes: bool = False,
                     names: set = frozenset(), media_cache: Optional[Dict[str, Optional[str]]] = None) -> None:
    state = {"paras": []}
    rel_paths = {rid: target for rid, _, target in targets}
    tag_paths = {rid: target for rid, kind, target in targets if kind == R_NS + "/tags"}

    def visit(el):
        if el.tag in _SHAPES and _read_picture(z, el, tag_paths, where, collector, pictures):
            if el.tag in (_q(P_NS, "grpSp"), _q(P_NS, "pic")):
                return False  # the children draw the tagged group's equation; a tagged pic is already handled
        if el.tag == _q(P_NS, "pic") and media_cache is not None:
            blip = _find_blip(el)
            rid = blip.get(_q(R_NS, "embed")) if blip is not None else None
            part = rel_paths.get(rid or "")
            doc = _latexit_media(z, names, part, media_cache) if part else None
            if doc is not None:
                props = el.find("*/" + _q(P_NS, "cNvPr"))
                name = _shorten(props.get("name", "")) if props is not None else ""
                collector.pictures["LaTeXiT"] = collector.pictures.get("LaTeXiT", 0) + 1
                pictures.append((len(collector.entries), (doc, False), "%s (LaTeXiT)" % where, name, name))
            return False
        if el.tag == _q(P_NS, "sp") and notes:
            ph = el.find(".//" + _q(P_NS, "ph"))
            if ph is None or ph.get("type") != "body":
                return False  # a notes page also holds the slide picture and a page number
        if el.tag == _q(A_NS, "p"):
            state["paras"].append(el)
            return True
        if _is_legacy_object(el):
            collector.legacy += 1
        if el.tag in _MATH_TAGS:
            para = state["paras"][-1] if state["paras"] else None
            context = _context(para, A_NS, el)
            # PowerPoint keeps every equation inline (m:oMath); one alone in its paragraph shows as display
            collector.add(el, where, context, display=not context)
            return False
        return True

    def leave(el):
        if el.tag == _q(A_NS, "p") and state["paras"]:
            state["paras"].pop()

    _walk(root, visit, leave)


def read_pptx(path: str) -> DocumentEquations:
    collector = _Collector()
    pictures: list = []
    media_cache: Dict[str, Optional[str]] = {}
    with zipfile.ZipFile(path) as z:
        names = set(z.namelist())
        for number, slide in enumerate(_slide_paths(z), 1):
            if slide not in names:
                continue
            root = _parse(z.read(slide))
            title = ""
            for sp in root.iter(_q(P_NS, "sp")):
                ph = sp.find(".//" + _q(P_NS, "ph"))
                if ph is not None and ph.get("type") in ("title", "ctrTitle"):
                    title = _shorten("".join(t.text or "" for t in sp.iter(_q(A_NS, "t"))), 50)
                    break
            where = "slide %d" % number + (": " + title if title else "")
            targets = _targets(z, slide)
            _walk_slide_part(z, root, targets, where, collector, pictures, names=names, media_cache=media_cache)
            for _, kind, target in targets:
                if kind.endswith("/notesSlide") and target in names:
                    _walk_slide_part(z, _parse(z.read(target)), _targets(z, target), "slide %d notes" % number,
                                     collector, pictures, notes=True, names=names, media_cache=media_cache)
    if pictures:
        _resolve_pictures(collector, pictures)
    return collector.result(path)


# ---- LaTeX and Markdown --------------------------------------------------------------------------
def _inline_text(node, words: List[str]) -> None:
    if isinstance(node, dict):
        t = node.get("t")
        if t == "Str":
            words.append(node["c"])
        elif t in ("Space", "SoftBreak"):
            words.append(" ")
        elif t == "Math":
            words.append("$%s$" % node["c"][1])
        else:
            _inline_text(node.get("c"), words)
    elif isinstance(node, list):
        for n in node:
            _inline_text(n, words)


_READS = re.compile(r"\\(input|include|subfile|usepackage|RequirePackage)\s*(?:\[[^\]]*\])?\s*\{([^{}]+)\}")
# \newlabel{key}{{number}{page}{title}{anchor}{}} (hyperref); without hyperref only {number}{page};
# cleveref adds \newlabel{key@cref}{{[equation][7][]7}{[1][1][]1}}
_NEWLABEL_START = re.compile(r"\\newlabel\{([^{}]+)\}\s*\{")
_AUX_INPUT = re.compile(r"\\@input\{([^{}]+)\}")
# \bibcite{key}{12}, or natbib's \bibcite{key}{{12}{2020}{{Smith et~al.}}{{Smith, Jones, and Lee}}} (its
# argument read by brace depth: a name holds {\"o})
_BIBCITE = re.compile(r"\\bibcite\{([^{}]+)\}\s*\{")
_TEX_ACCENTS = {'"': "\u0308", "'": "\u0301", "`": "\u0300", "^": "\u0302", "~": "\u0303", "=": "\u0304",
                ".": "\u0307", "c": "\u0327", "v": "\u030c", "u": "\u0306", "H": "\u030b", "r": "\u030a", "k": "\u0328"}
_TEX_LETTERS = {"ss": "ß", "o": "ø", "O": "Ø", "ae": "æ", "AE": "Æ", "oe": "œ", "OE": "Œ", "aa": "å", "AA": "Å",
                "l": "ł", "L": "Ł", "i": "ı", "j": "ȷ"}
_ACCENTED = re.compile(r"\\([\"'`^~=.])\s*(?:\{\s*(\\?[A-Za-z]+)\s*\}|(\\[A-Za-z]+|[A-Za-z]))"
                       r"|\\([cvuHrk])(?:\s*\{\s*(\\?[A-Za-z]+)\s*\}|\s+([A-Za-z]))")


def _group_end(text: str, start: int) -> int:
    """Index after the {...} group whose { is at `start` (-1 if it does not close)."""
    depth, i = 0, start
    while i < len(text):
        ch = text[i]
        if ch == "\\":
            i += 2
            continue
        depth += {"{": 1, "}": -1}.get(ch, 0)
        i += 1
        if not depth:
            return i
    return -1


def _groups(text: str) -> List[str]:
    """The contents of the top-level {...} groups of `text`, in order."""
    groups, depth, start = [], 0, 0
    for i, ch in enumerate(text):
        if ch == "{":
            depth += 1
            if depth == 1:
                start = i + 1
        elif ch == "}" and depth:
            depth -= 1
            if not depth:
                groups.append(text[start:i])
    return groups


def _aux_text(value: str) -> str:
    """Text from an .aux field as it prints: accents ({\\"o} as ö), \\ss and the like, ~, \\&, no braces."""
    import unicodedata

    def accent(m: "re.Match") -> str:
        mark = _TEX_ACCENTS[m.group(1) or m.group(4)]
        base = next(g for g in (m.group(2), m.group(3), m.group(5), m.group(6)) if g)
        base = {"\\i": "i", "\\j": "j"}.get(base, base.lstrip("\\"))
        return unicodedata.normalize("NFC", base[:1] + mark + base[1:])
    value = _ACCENTED.sub(accent, value)
    value = re.sub(r"\\(ss|ae|AE|oe|OE|aa|AA|o|O|l|L|i|j)(?![A-Za-z])\s*", lambda m: _TEX_LETTERS[m.group(1)], value)
    value = value.replace("~", " ").replace("\\&", "&").replace("\\ ", " ")
    return " ".join(value.replace("{", "").replace("}", "").split())


def _source_text(data: bytes) -> str:
    """A source file's text: as decode_text, but a style file in Latin-1 (an old author's é in a comment)
    is read all the same."""
    try:
        return decode_text(data)
    except UnicodeDecodeError:
        return data.decode("latin-1")


def _local_sources(path: str, text: str, styles: Optional[List[str]] = None) -> str:
    """The document's text with the local files it reads (\\input, \\include, \\subfile, and a
    \\usepackage'd .sty next to it) put in where they are read (so that definitions after an \\input
    win over the file's), without comments and verbatim parts, for its definitions.  At most 300
    files of up to 4 MB.  If `styles` is given, loaded .sty sources are appended to it."""
    folder = os.path.dirname(os.path.abspath(path))
    cache: Dict[str, Optional[str]] = {}
    size = [0]  # characters put in (a file \input twice is put in twice, as LaTeX reads it twice)

    def read(full: str) -> Optional[str]:
        if full not in cache:
            try:
                if os.path.getsize(full) > 4 << 20:
                    cache[full] = None
                else:
                    with open(full, "rb") as f:
                        cache[full] = _source_text(f.read())
            except OSError:
                cache[full] = None
        return cache[full]

    def expand(current: str, active: Tuple[str, ...], in_style: bool = False) -> str:
        current = compat.without_verbatim(re.sub(r"(?<!\\)((?:\\\\)*)%[^\n]*", r"\1", current))
        if in_style and styles is not None:
            styles.append(current)
        out, last = [], 0
        for m in _READS.finditer(current):
            package = m.group(1) in ("usepackage", "RequirePackage")
            inserted = []
            for name in m.group(2).split(","):
                name = name.strip()
                if package and name in _ALGORITHM_PACKAGES:
                    continue
                for candidate in ([name + ".sty"] if package else [name, name + ".tex"]) if name else []:
                    full = os.path.normcase(os.path.abspath(os.path.join(folder, candidate)))
                    if not os.path.isfile(full):
                        continue
                    # a file that includes itself (directly or not) once; a package once, as LaTeX loads it;
                    # at most 300 different files and 40 million characters in all
                    if full in active or (package and full in cache) or (full not in cache and len(cache) >= 300):
                        break
                    data = read(full)
                    if data is not None and size[0] + len(data) <= 40_000_000:
                        size[0] += len(data)
                        inserted.append(expand(data, active + (full,), in_style or package))
                    break
            out.append(current[last:m.end()])
            out += ["\n" + part + "\n" for part in inserted]
            last = m.end()
        return "".join(out) + current[last:]
    return expand(text, (os.path.normcase(os.path.abspath(path)),))


def _document_bounds(text: str) -> Tuple[Optional[int], Optional[int]]:
    """Where the body starts and ends (after \\begin{document}, at \\end{document}), not counting
    those in comments or verbatim parts."""
    plain = compat.without_verbatim(text)
    begin = end = None
    for m in re.finditer(r"\\(begin|end)\s*\{document\}", plain):
        if compat._in_comment(plain, m.start()):
            continue
        if m.group(1) == "begin" and begin is None:
            begin = m.end()
        elif m.group(1) == "end" and begin is not None and end is None:
            end = m.start()
    return begin, end


def _aux_labels(path: str) -> Dict[str, str]:
    """\\label -> number from the .aux file LaTeX wrote next to the document (and the .aux files of its
    \\include s), plus "page:key" and "title:key" for \\pageref and \\nameref; empty without one."""
    labels: Dict[str, str] = {}
    folder = os.path.dirname(os.path.abspath(path))
    todo, seen = [os.path.splitext(os.path.abspath(path))[0] + ".aux"], set()
    while todo and len(seen) < 300:
        aux = todo.pop(0)
        if aux in seen or not os.path.isfile(aux):
            continue
        seen.add(aux)
        try:
            with open(aux, "rb") as f:
                data = f.read().decode("utf-8", "replace")
        except OSError:
            continue
        for m in _NEWLABEL_START.finditer(data):  # (its fields read by brace depth: a title holds $L^{2}$)
            end = _group_end(data, m.end() - 1)
            if end < 0:
                continue
            fields = _groups(data[m.end():end - 1]) + ["", "", "", ""]
            key, number = m.group(1), fields[0].strip()
            if key.endswith("@cref"):  # what the label is a number of (cleveref): "type:key"
                kind = re.match(r"\[([A-Za-z]+)\]", number)
                if kind:
                    labels["type:" + key[:-len("@cref")]] = kind.group(1)
                continue
            if number.startswith("{") and number.endswith("}") and len(_groups(number)) == 1:
                number = number[1:-1].strip()  # a \tag{T}'s label: {T}
            if "@cref" in key or not number or number.startswith("\\"):
                continue
            labels.setdefault(key, number)
            for field, value in (("page:", fields[1]), ("title:", fields[2])):
                value = (value or "").strip()
                if value and "\\" not in value:
                    labels.setdefault(field + key, value)
            anchor = re.match(r"([A-Za-z]+)\.", (fields[3] or "").strip())  # hyperref's equation.2.1
            if anchor:
                labels.setdefault("type:" + key, anchor.group(1))
        for m in _BIBCITE.finditer(data):  # a citation's number ("cite:key"); natbib's author and year too
            end = _group_end(data, m.end() - 1)
            if end < 0:
                continue
            key, value = m.group(1), data[m.end():end - 1].strip()
            fields = _groups(value) if value.startswith("{") else [value]
            number = fields[0].strip() if fields else ""
            if re.fullmatch(r"[\w.\-]{1,12}", number):
                labels.setdefault("cite:" + key, number)
            if len(fields) >= 3 and _aux_text(fields[1]) and _aux_text(fields[2]):
                labels.setdefault("citeyear:" + key, _aux_text(fields[1]))
                labels.setdefault("citeauthor:" + key, _aux_text(fields[2]))
        todo += [os.path.join(folder, n) for n in _AUX_INPUT.findall(data)]
    return labels


# What pandoc's LaTeX reader does not know it drops, without a word and with all it says: the condition of an
# \If{$x>0$}, the caption of an algorithm.  So the commands of an algorithm (algpseudocode, algorithmic) go to
# it as definitions that hold in one: the keywords (\algorithmicif, which a paper may word differently), then
# the lines, each a paragraph: names, number of arguments, what LaTeX prints.
_KEYWORDS = {**{word: word for word in ("if", "then", "else", "end", "for", "do", "while", "loop", "repeat", "until",
                                        "return", "print", "and", "or", "xor", "not", "to", "true", "false",
                                        "procedure", "function", "globals", "inputs", "outputs")},
             "forall": "for all", "require": "Require:", "ensure": "Ensure:"}
_ALGORITHM_LINES = (
    ("Require REQUIRE", 0, r"\par<require>"), ("Ensure ENSURE", 0, r"\par<ensure>"), ("State STATE Statex STATEx STMT", 0, r"\par{}"),
    ("If IF", 1, r"\par<if>#1 <then>"), ("ElsIf ELSIF", 1, r"\par<else><if>#1 <then>"), ("Else ELSE", 0, r"\par<else>"),
    ("EndIf ENDIF", 0, r"\par<end><if>"), ("For FOR", 1, r"\par<for>#1 <do>"), ("ForAll FORALL", 1, r"\par<forall>#1 <do>"),
    ("EndFor ENDFOR", 0, r"\par<end><for>"), ("While WHILE", 1, r"\par<while>#1 <do>"),
    ("EndWhile ENDWHILE", 0, r"\par<end><while>"), ("Repeat REPEAT", 0, r"\par<repeat>"), ("Until UNTIL", 1, r"\par<until>#1 "),
    ("Loop LOOP", 0, r"\par<loop>"), ("EndLoop ENDLOOP", 0, r"\par<end><loop>"),
    ("Procedure", 2, r"\par<procedure>#1(#2) "), ("EndProcedure", 0, r"\par<end><procedure>"),
    ("Function", 2, r"\par<function>#1(#2) "), ("EndFunction", 0, r"\par<end><function>"), ("Call", 2, "#1(#2)"),
    ("Return", 0, "<return>"), ("RETURN", 0, r"\par<return>"), ("PRINT", 0, r"\par<print>"), ("GLOBALS", 0, r"\par<globals>"),
    ("INPUTS", 0, r"\par<inputs>"), ("OUTPUTS", 0, r"\par<outputs>"), ("Comment COMMENT", 1, " \u25b7 #1"),
    *((word.upper(), 0, "<%s>" % word) for word in ("and", "or", "xor", "not", "to", "true", "false")),
)
# Those that a formula can have in it ($b \gets \NOT b$); and a formula, or an escaped character or a comment.
_IN_FORMULAS = {"AND", "OR", "XOR", "NOT", "TO", "TRUE", "FALSE", "Return", "Call"}
_FORMULA = (r"\\[^()\[\]a-zA-Z]|%[^\n]*|\$\$[\s\S]*?\$\$|\$(?:\\[\s\S]|[^$\\\n]|\n(?!\s*\n))*\$"
            r"|\\\([\s\S]*?\\\)|\\\[[\s\S]*?\\\]"
            r"|\\begin\s*\{(?P<env>(?:equation|align|gather|multline|eqnarray|displaymath|math)\*?)\}[\s\S]*?"
            r"\\end\s*\{(?P=env)\}")
# (a copy of them next to the paper, as ICML's template has it, defines nothing of the paper's own)
_ALGORITHM_PACKAGES = {"algorithm", "algorithmic", "algorithmicx", "algpseudocode", "algpseudocodex",
                       "algcompatible", "algorithm2e"}
# Floats pandoc does not know, whose caption it drops: as definitions, by the float it knows.  It takes no
# definition of a name with a star, so the star goes from the text itself.
_FLOATS = (("sidewaystable", "[1][]", "table"), ("sidewaysfigure", "[1][]", "figure"),
           ("wraptable", "[3][]", "table"), ("wrapfigure", "[3][]", "figure"))
_STARRED_FLOAT = re.compile(r"(\\(?:begin|end)\s*\{(?:sideways)?(?:table|algorithm|(?<=sideways)figure))\*\}")
_OWN_NAMES = re.compile(r"\\(?:(?:alg)?(?:re|provide)?(?:new)?command|DeclareRobustCommand|DeclareMathOperator|[gex]?def|let"
                        r"|(?:New|Renew|Provide|Declare)DocumentCommand)(?![A-Za-z])\s*\*?\s*\{?\s*\\([A-Za-z@]+)"
                        r"|\\(?:[a-z]*theorem|newsiamthm|(?:re)?newenvironment"
                        r"|(?:New|Renew|Provide|Declare)DocumentEnvironment)(?![A-Za-z])"
                        r"\s*\*?\s*(?:\[[^\]]*\]\s*)?\{([^{}]*)\}")


_STORE_ASSIGN = re.compile(
    r"\\(?:(?:global|long)(?![A-Za-z@])\s*\\)*(?:[gxe]?def|protected@[ex]def|(?:re|provide)?newcommand\*?)(?![A-Za-z@])"
    r"\s*\{?\s*\\@[A-Za-z@]+\s*\}?\s*(?=\{)"
    r"|\\let(?![A-Za-z@])\s*\\[A-Za-z@]+\s*=?\s*\\[A-Za-z@]+")


def _stores_in(body: str, target: str) -> bool:
    """True when `body` only stores into internal @ macros (including `target`) and prints nothing."""
    if not re.search(re.escape(target) + r"(?![A-Za-z@])", body):
        return False
    i = 0
    while i < len(body):
        m = re.match(r"(?:\s|\\relax(?![A-Za-z@]))+", body[i:])
        if m:
            i += m.end()
            continue
        m = _STORE_ASSIGN.match(body, i)
        if not m:
            return False
        i = m.end()
        if body[i:i + 1] == "{":
            end = compat._group_end(body, i)
            if end < 0:
                return False
            i = end
    return True


def _style_stores_only(styles: List[str], name: str) -> bool:
    """Whether a loaded style file's last definition of `\\<name>` only stores its single argument in `\\@<name>`."""
    source = "\n".join(styles)
    pat = re.compile(
        r"\\(?P<kind>(?:(?:global|long)(?![A-Za-z@])\s*\\)*[gex]?def"
        r"|(?:re|provide)?newcommand\*?|DeclareRobustCommand\*?|let)"
        r"(?![A-Za-z@])\s*(?P<braced>\{)?\s*\\" + re.escape(name) + r"(?![A-Za-z@])(?:\s*\})?")
    last: Optional[bool] = None
    for m in pat.finditer(source):
        kind = re.sub(r"\s+", "", m.group("kind"))
        pos = m.end()
        ok = False
        if kind in ("def", "gdef", "long\\def", "long\\gdef", "global\\def", "global\\long\\def"):
            am = re.match(r"\s*#1\s*(?=\{)", source[pos:])
            if am:
                pos += am.end()
                ok = True
        elif kind in ("newcommand", "newcommand*", "renewcommand", "renewcommand*"):
            am = re.match(r"\s*\[\s*1\s*\]\s*(?=\{)", source[pos:])
            if am:
                pos += am.end()
                ok = True
        if ok:
            end = compat._group_end(source, pos)
            last = end > 0 and _stores_in(source[pos + 1:end - 1], "\\@" + name)
        else:
            last = False
    return bool(last)


def _rename_front(text: str, old: str, new: str, blank_lines: bool = False) -> str:
    """Rename calls to `\\<old>` (followed by `{` or `[`, outside comments/verbatim) to `\\<new>`;
    when `blank_lines`, turn blank lines inside the argument into `%` lines so pandoc does not abort."""
    plain = compat.without_verbatim(text)
    pat = re.compile(r"\\" + re.escape(old) + r"(?![A-Za-z@])")
    out, last = [], 0
    for m in pat.finditer(plain):
        if m.start() < last or compat._in_comment(plain, m.start()):
            continue
        pos = compat._GAP.match(plain, m.end()).end()
        if plain[pos:pos + 1] not in ("{", "["):
            continue
        opt_span = None
        if plain[pos:pos + 1] == "[":
            opt_end = compat._bracket_end(plain, pos)
            if opt_end < 0:
                continue
            opt_span = (pos, opt_end)
            pos = compat._GAP.match(plain, opt_end).end()
        if plain[pos:pos + 1] != "{":
            continue
        end = compat._group_end(plain, pos)
        if end < 0:
            continue
        out.append(text[last:m.start()])
        out.append("\\" + new)
        if blank_lines:
            chunk_start = m.end()
            if opt_span is not None:
                out.append(text[chunk_start:opt_span[0]])
                out.append(re.sub(r"(?<=\n)[ \t]*(?=\r?\n)", "%", text[opt_span[0]:opt_span[1]]))
                chunk_start = opt_span[1]
            out.append(text[chunk_start:pos])
            out.append(re.sub(r"(?<=\n)[ \t]*(?=\r?\n)", "%", text[pos:end]))
            last = end
        else:
            last = m.end()
    return "".join(out) + text[last:]


def _promote_frontispiece(meta: dict) -> None:
    """Turn the `frontispiece` placeholder back into `title` metadata after pandoc reads the document."""
    if "frontispiece" in meta and "title" not in meta:
        meta["title"] = meta.pop("frontispiece")


def _for_pandoc(text: str, folder: Optional[str]) -> Tuple[str, str]:
    """What pandoc reads for a LaTeX text, so that it keeps more of it: definitions to put before it (on its
    first line: pandoc's messages then name the paper's own lines), none of a name that the paper defines
    itself; and the text."""
    text = _without_expl3(_with_abstract(text))
    whole = text  # with the files it reads ("<paper>": a path that none of them can have)
    styles: List[str] = []
    if folder is not None:
        whole = _local_sources(os.path.join(folder, "<paper>"), text, styles=styles)
    own = {name for m in _OWN_NAMES.finditer(whole) for name in m.groups() if name}
    if styles:
        paper_plain = compat.without_verbatim(re.sub(r"(?<!\\)((?:\\\\)*)%[^\n]*", r"\1", text))
        paper_own = {name for m in _OWN_NAMES.finditer(paper_plain) for name in m.groups() if name}
        if "title" not in paper_own and "frontispiece" not in own and _style_stores_only(styles, "title"):
            text = _rename_front(text, "title", "frontispiece", blank_lines=True)
        if "name" not in paper_own and "author" not in own and _style_stores_only(styles, "name"):
            text = _rename_front(text, "name", "author")
    if not own & {"table*", "algorithm*", "sidewaystable*", "sidewaysfigure*"}:
        plain, out, last = compat.without_verbatim(text), [], 0
        for m in _STARRED_FLOAT.finditer(plain):
            out += [text[last:m.end(1)], "}"]
            last = m.end()
        text = "".join(out) + text[last:]
    text = tables.rewrite_tables(text, whole)

    def define(commands) -> str:
        return "".join("\\newcommand{\\%s}%s{%s}" % (name, "[%d]" % count if count else "", body)
                       for name, count, body in commands if name not in own)
    macros, environments = [], []
    if re.search(r">\s*\{[^{}]*\\(?:centering|arraybackslash)", whole):
        # pandoc drops a number after a command it does not know: the cells of a >{\centering\arraybackslash}p{..}
        macros += [("centering", 0, ""), ("arraybackslash", 0, "")]
    if re.search(r"\\begin\s*\{algorithmic\}", whole):
        macros += [("algnewcommand", 0, r"\newcommand"), ("algrenewcommand", 0, r"\renewcommand")]
        lines = [("algorithmic" + name, 0, r"\textbf{%s}" % shown) for name, shown in _KEYWORDS.items()]
        lines += [(name, count, re.sub("<([a-z]+)>", r"\\algorithmic\1{} ", body))
                  for names, count, body in _ALGORITHM_LINES for name in names.split()]
        # (what one environment defines ends with it; a # in it is doubled)
        environments.append(("algorithmic", "[1][]", define(lines).replace("#", "##"), ""))
    if re.search(r"\\begin\s*\{algorithm\*?\}", whole):  # (pandoc knows a \caption in a figure or a table only)
        environments.append(("algorithm", "[1][]", r"\renewcommand{\caption}[2][]{\par\textbf{Algorithm:} ##2 }", ""))
    environments += [(name, arguments, r"\begin{%s}" % float_, r"\end{%s}" % float_)
                     for name, arguments, float_ in _FLOATS if "{" + name in whole]
    return define(macros) + "".join(r"\newenvironment{%s}%s{%s}{%s}" % e for e in environments if e[0] not in own), text


def without_reader_macros(text: str, folder: Optional[str]) -> str:
    """The text for a reading that applies no macros: the commands that :func:`_for_pandoc` defines are taken
    out here and their arguments stay, with their maths (`\\If{$x>0$}` is `{$x>0$}`); a word in a formula stays."""
    definitions, text = _for_pandoc(text, folder)
    names = set(re.findall(r"\\newcommand\{\\(?!alg)([A-Za-z]+)\}", definitions))
    if names:
        command = r"\\(?:%s)(?![A-Za-z])"
        in_formula = re.compile(command % "|".join(names - _IN_FORMULAS))
        text = re.sub("(?P<formula>%s)|%s" % (_FORMULA, command % "|".join(names)),
                      lambda m: in_formula.sub(" ", m[0]) if m["formula"] else " ", text)
    for name in set(re.findall(r"\\newenvironment\{([a-z]+)\}", definitions)) - {"algorithmic"}:
        arguments = r"\s*(?:\[[^\]]*\]\s*)?\{[^{}]*\}" * 2 if name.startswith("wrap") else ""
        text = re.sub(r"\\begin\s*\{%s\}%s|\\(end)\s*\{%s\}" % (name, arguments, name),
                      lambda m: "\\%s{%s}" % (m.group(1) or "begin", "table" if name.endswith("table") else "figure"), text)
    return text


def _with_inputs(path: str, text: str) -> str:
    """A paper's text; with its \\input files put in if one of them has a float or a table that only a
    change of the text makes readable (:func:`_for_pandoc`)."""
    from .texsource import SourceTree
    tree = SourceTree(path)
    parts = [plain for part, plain in tree.mask.items() if part != tree.paper]
    if not parts or any(re.search(r"\\begin\s*\{document\}|\\endinput(?![A-Za-z])", plain) for plain in parts):
        return text
    if any(_STARRED_FLOAT.search(plain) for plain in parts):
        return tree.joined()
    if any(tables._TABLE_BEGIN.search(plain) for plain in parts):
        whole = _local_sources(path, text)
        if any(tables.rewrite_tables(data, whole) != data for part, data in tree.text.items() if part != tree.paper):
            return tree.joined()
    return text


def _with_abstract(text: str) -> str:
    """\\abstract{...}, as many journal classes have it (JHEP, A&A, Springer) and pandoc drops it, as the
    abstract environment, which pandoc reads; one in the preamble moves to right after \\begin{document}."""
    plain = compat.without_verbatim(text)
    if any(not compat._in_comment(plain, m.start()) for m in re.finditer(r"\\begin\s*\{abstract\}", plain)) or \
            any("abstract" in m.groups() for m in _OWN_NAMES.finditer(plain)):  # (a class's own says the same as this)
        return text
    for m in re.finditer(r"\\abstract\s*(?=\{)", plain):
        if compat._in_comment(plain, m.start()):
            continue
        # A&A has five parts, {context}{aims}{methods}{results}{conclusions}, some of them empty
        parts, end = [], m.end()
        for _ in range(5 if re.search(r"\\documentclass\s*(?:\[[^\]]*\]\s*)?\{aa\}", plain) else 1):
            start = re.compile(r"(?:\s|%[^\n]*\n)*").match(plain, end).end()
            stop = compat._group_end(plain, start) if plain.startswith("{", start) else -1
            if stop < 0:
                break
            parts.append(text[start + 1:stop - 1])
            end = stop
        if not parts:
            continue
        found = "\\begin{abstract}" + "\n\n".join(p for p in parts if p.strip()) + "\n\\end{abstract}"
        begin = _document_bounds(text)[0]
        if begin is None or m.start() > begin:
            return text[:m.start()] + found + text[end:]
        return text[:m.start()] + text[end:begin] + found + text[begin:]
    return text


def _without_expl3(text: str) -> str:
    """The body without LaTeX3 code, which prints nothing there and stops pandoc."""
    if "\\ExplSyntaxOn" not in text:
        return text
    plain, last = compat.without_verbatim(text), _document_bounds(text)[0] or 0
    out = [text[:last]]
    for m in re.compile(r"\\ExplSyntaxOn(?![A-Za-z])[\s\S]*?\\ExplSyntaxOff(?![A-Za-z])").finditer(plain, last):
        if not compat._in_comment(plain, m.start()):
            out += [text[last:m.start()], re.sub(r"[^\n]", " ", m.group())]
            last = m.end()
    return "".join(out) + text[last:]


def _left_out(log: list, first: int) -> List[str]:
    """What pandoc says it skipped (its --log), from line `first` of the text on, if maths or a drawing is in
    it: one note, or none.  Nothing from a style file, and no table already reported by :func:`_running_tables`."""
    seen, names = set(), {}
    for entry in log:
        source, line, content = entry.get("source") or "", entry.get("line") or 0, entry.get("contents") or ""
        place = (source, line, entry.get("column"), content)
        if entry.get("type") != "SkippedContent" or place in seen or source.lower().endswith((".sty", ".cls")) or \
                (not source and line < first) or tables._TABLE_BEGIN.match(content):
            continue
        seen.add(place)
        # (\settowidth and the settings of drawings print nothing)
        name = re.match(r"\\begin\s*\{([^{}]*)\}|(\\(?!setto|pgf|tikzset)(?:[A-Za-z@]+|.))", content)
        if name and (re.search(r"tikz|picture$|^forest$", name.group(1) or "") or _SKIPPED_MATHS.search(content)):
            shown = name.group(1) or name.group(2)
            names[shown] = names.get(shown, 0) + 1
    if not names:
        return []
    return ["Left out, as pandoc does not read them, with maths or a drawing in them: %s." % ", ".join(
        name + (" (%d)" % n if n > 1 else "") for name, n in sorted(names.items(), key=lambda item: -item[1])[:12])]


_TABLE_FLOAT = re.compile(r"\\(begin|end)\s*\{(?:sideways|wrap|long)?table\*?\}")


def _running_tables(log: list, first: int, text: str) -> List[str]:
    """The tables that pandoc did not read, whose cells come as running text, by the \\label of their float: one
    note, or none.  (No line numbers of `text`: its \\input files can be put in.)"""
    places, names, floats = set(), {}, None
    for entry in log:
        source, line, content = entry.get("source") or "", entry.get("line") or 0, entry.get("contents") or ""
        place = (source, line, entry.get("column"))
        if entry.get("type") != "SkippedContent" or not tables._TABLE_BEGIN.match(content) or place in places or \
                source.lower().endswith((".sty", ".cls")) or (not source and line < first):
            continue
        places.add(place)
        name = "%s line %d" % (source, line) if source else ""
        if not source:
            if floats is None:
                floats, starts = list(_TABLE_FLOAT.finditer(text)), [0] + [m.end() for m in re.finditer("\n", text)]
            at = starts[min(line, len(starts)) - 1] + (entry.get("column") or 1)
            before = [m for m in floats if m.start() < at][-1:]
            after = [m for m in floats if m.start() >= at][:1]
            if before and after and before[0][1] == "begin" and after[0][1] == "end":
                label = re.search(r"\\label\s*\{([^{}]*)\}", text[before[0].start():after[0].start()])
                name = label[1] if label else ""
        names[name] = names.get(name, 0) + 1
    if not names:
        return []
    count, unnamed = len(places), names.pop("", 0)
    shown = [name + (" (%d)" % n if n > 1 else "") for name, n in list(names.items())[:12]]
    shown += ["..."] * (len(names) > 12) + ["%d without a \\label" % unnamed] * bool(unnamed)
    return ["%d %s came as running text, as pandoc does not read %s%s." % (
        count, "table" if count == 1 else "tables", "it" if count == 1 else "them",
        ": " + ", ".join(shown) if names else "")]


_SKIPPED_MATHS = re.compile(r"(?<!\\)\$[^$]*[^$\s][^$]*\$|\\\(|\\\[|\\begin\s*\{(?:equation|align|gather|multline|eqnarray)")


def _run_logged(args: List[str], data: bytes, folder: Optional[str]) -> Tuple[bytes, str, list]:
    """:func:`_run`, and pandoc's own log of what it did (its --log file)."""
    handle, path = tempfile.mkstemp(suffix=".json")
    os.close(handle)
    try:
        out, err = _run(args + ["--log=" + path], data, cwd=folder)
        try:
            with open(path, encoding="utf-8") as f:
                return out, err, json.load(f)
        except (OSError, ValueError):
            return out, err, []
    finally:
        try:
            os.remove(path)
        except OSError:
            pass


def _read_latex_blocks(text: str, folder: Optional[str], notes: List[str], raw: bool = False,
                       meta: Optional[dict] = None, left_out: bool = False) -> Tuple[list, str, Optional[str]]:
    """pandoc's reading of a .tex file; if pandoc cannot read the file (a style file it trips over:
    "unexpected \\@ ... \\maketitle"), the body alone, whose macros then come from the preamble.
    Returns the blocks, pandoc's warnings, and the preamble when the body was read alone.  `raw`: keep
    what the reader does not know as raw TeX (it drops it otherwise, without a word).  `meta`, if given,
    gets pandoc's metadata (title, authors, date, abstract).  `left_out`: a note in `notes` on what it
    dropped with maths in it.  An embedded source has no folder from which to read other files."""
    fmt = "latex+raw_tex" if raw else "latex"
    flags = ["--sandbox"] if folder is None else []
    args = ["-f", fmt, "-t", "json"] + flags
    definitions, text = _for_pandoc(text, folder)
    begin, end = _document_bounds(text)

    def read(source: str, first: int) -> Tuple[dict, str]:
        data = (definitions + source).encode("utf-8")
        if not left_out:
            out, err = _run(args, data, cwd=folder)
        else:
            out, err, log = _run_logged(args, data, folder)
            notes.extend(_left_out(log, first))
            if meta is not None:  # (the Word export: in a list of the equations no table is missed)
                notes.extend(_running_tables(log, first, source))
        document = json.loads(out)
        if meta is not None:
            meta.update(document.get("meta") or {})
            _promote_frontispiece(meta)
        return document, err
    try:
        document, err = read(text, text.count("\n", 0, begin or 0) + 1)
        return document["blocks"], err, None
    except ConversionError as e:
        if begin is None:
            raise
        document, err = read(text[begin:end if end is not None else len(text)], 1)
        reason = next((line.strip() for line in str(e).splitlines() if line.strip() and "WARNING" not in line
                       and not line.startswith("pandoc failed (exit")), str(e))
        notes.append("pandoc could not read the preamble (%s): the body was read alone, with the preamble's "
                     "definitions." % _shorten(reason, 120))
        if meta is not None:
            front = _front_matter(text[:begin])
            if front:  # the title, authors and date of the preamble pandoc could not read, read alone
                try:
                    meta.update(json.loads(_run(["-f", "latex", "-t", "json"] + flags, (
                        front + "\n\\begin{document}\\end{document}").encode("utf-8"), cwd=folder)[0]).get("meta") or {})
                    _promote_frontispiece(meta)
                except (ConversionError, ValueError):
                    pass
        return document["blocks"], err, text[:begin]


_FRONT = re.compile(r"\\(title|frontispiece|author|date)\s*(?:\[[^\]]*\])?\s*\{")


def _front_matter(preamble: str) -> str:
    """The \\title{...}, \\author{...} and \\date{...} commands of a preamble (comments out)."""
    preamble = re.sub(r"(?<!\\)%[^\n]*", "", preamble)
    found = []
    for m in _FRONT.finditer(preamble):
        depth, i = 1, m.end()
        while i < len(preamble) and depth:
            if preamble[i] == "\\":
                i += 2
                continue
            depth += {"{": 1, "}": -1}.get(preamble[i], 0)
            i += 1
        if not depth:
            found.append("\\%s{%s}" % (m.group(1), preamble[m.end():i - 1]))
    return "\n".join(found)


def read_text_document(path: str, fmt: str, expand_macros: bool = False) -> DocumentEquations:
    """A .tex file (\\input and \\include found next to it) or a .md file, read by pandoc: each
    equation as LaTeX, with the heading above it and its \\label; pandoc's warnings (a file that
    \\input names but that is not there) become notes.  A .tex file also gets its own definitions and
    \\label numbers (see :class:`DocumentEquations`)."""
    folder = os.path.dirname(os.path.abspath(path))
    with open(path, "rb") as f:
        text = _source_text(f.read())  # (an old paper in Latin-1 too)
    result = DocumentEquations(path, "latex")
    # a .md file: pandoc's Markdown, where \[1\] is an escaped bracket (pandoc writes [1] so), not maths
    # as in pasted chat text (MARKDOWN); raw TeX environments in it are read all the same
    markdown = fmt == "markdown"
    raw_equations: List[Equation] = []
    if markdown:  # (with money before maths read right: "$5.00 ($p$ after tax)")
        blocks, err = markdown_blocks(text, "markdown", folder)
        # what pandoc's Markdown reader does not apply either (\DeclarePairedDelimiter...), not from code
        from .pandoc_engine import _without_code
        result.definitions = compat.pandoc_leftovers(_without_code(text))
    else:
        read_text = text = _with_inputs(path, text)
        if expand_macros and "\\DeclareMathOperator" in text:
            read_text, _ = compat.before_equations(text, defer=False)
        blocks, err, preamble = _read_latex_blocks(read_text, folder, result.notes, left_out=True)
        # what pandoc did not apply (\DeclarePairedDelimiter...); with the body read alone, also the whole
        # preamble's definitions, which pandoc did not see
        result.definitions = compat.pandoc_leftovers(_local_sources(path, text))
        if preamble is not None:
            result.definitions = _local_sources(path, preamble) + "\n" + result.definitions
        if expand_macros and preamble is None:
            begin, end = _document_bounds(text)
            body, leading = compat.before_equations(text[begin:end])
            if begin is not None:
                local = _local_sources(path, text[:begin])
                # also those with an @ in what they stand for (\text{a@b}, or \eqlabel made of \@namedef,
                # which expand_macros then keeps as written, with a note); not internal names (\@foo)
                top = [d.source for d in compat.parse_definitions(local)[0]
                       if "@" not in d.name and not compat._depth(local, d.span[0])]
                leading = "\n".join(top + [leading])
                result.expansion_definitions = "\n".join(s for s in top if "@" in s)
            if leading.strip():
                # Keep the raw macro calls for the LaTeX writer. Some macros produce whole
                # equations in prose, so use the full reading if the body alone loses any.
                result.definitions = leading + "\n" + result.definitions
                try:
                    raw_blocks, _, _ = _read_latex_blocks(body, folder, [])
                except ConversionError:
                    pass
                else:
                    original: List[Equation] = []
                    raw: List[Equation] = []
                    _collect_math(blocks, original)
                    _collect_math(raw_blocks, raw)
                    raw_equations = _matched(original, raw)
        result.labels = _aux_labels(path)
    result.notes += [" ".join(line.replace("[WARNING]", "").split()) for line in err.splitlines()
                     if line.startswith("[WARNING]")]
    definitions: List[str] = []  # the raw TeX definitions so far (a .md file)
    heading = ""
    for block in blocks:
        context = ""
        if isinstance(block, dict) and block.get("t") == "Header":
            words: List[str] = []
            _inline_text(block["c"][2], words)
            heading = _shorten("".join(words), 60)
        elif isinstance(block, dict) and block.get("t") in ("Para", "Plain"):
            words = []
            _inline_text(block["c"], words)
            context = _shorten("".join(words))
        eqs: List[Equation] = []
        if markdown:  # with the maths of raw TeX in the text (\begin{align} ... without $$)
            markdown_maths(block, eqs, definitions, folder)
        else:
            _collect_math(block, eqs)  # also the maths of a heading
        for eq in eqs:
            label = re.search(r"\\label\{([^{}]*)\}", eq.tex)
            where = (heading or "(before the first heading)") + ("  [%s]" % label.group(1) if label else "")
            if len(result.found) < len(raw_equations) and raw_equations[len(result.found)] is not None:
                eq = raw_equations[len(result.found)]
            result.found.append(Found(eq, where, "" if eq.display else context))
    if not expand_macros:
        from . import wordmarks
        sources = wordmarks.unexpanded([f.equation for f in result.found], text, fmt, folder,
                                       _local_sources(path, text))
        for found, source in zip(result.found, sources):
            found.source_tex = source.tex
    return result


def _shape(eq: Equation) -> tuple:
    """An equation as a macro leaves it: inline or display, its environment, and what it shows apart from
    commands (letters and digits), which tells two equations of the same kind apart."""
    env = re.match(r"\s*\\begin\s*\{([^{}]*)\}", eq.tex)
    return eq.display, env.group(1) if env else "", _skeleton(eq.tex)


def _skeleton(tex: str) -> str:
    return re.sub(r"[^A-Za-z0-9]", "", re.sub(r"\\(?:[a-zA-Z@]+|.)", "", tex))


def _matched(expanded: List[Equation], raw: List[Equation]) -> "List[Optional[Equation]]":
    """For each equation of pandoc's reading (macros expanded), the same equation as written, from the
    reading without the preamble (macros kept), or None where the two do not line up: a macro in the
    prose that makes an equation of its own is in the first reading only.  Equations that differ only
    where macros were expanded pair up when they are of the same kind and mostly show the same."""
    import difflib
    out: "List[Optional[Equation]]" = [None] * len(expanded)
    a, b = [_shape(e) for e in expanded], [_shape(e) for e in raw]
    if len(a) == len(b) and all(x[:2] == y[:2] for x, y in zip(a, b)):
        # The same equations in the same order. Matching what they show would pair `$n$` with an earlier
        # `$n \in \N$`, which shows only n once its macro is taken out.
        return list(raw)
    matcher = difflib.SequenceMatcher(None, a, b, autojunk=False)
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            pairs = zip(range(i1, i2), range(j1, j2))
        elif tag == "replace" and i2 - i1 == j2 - j1:
            pairs = ((i, j) for i, j in zip(range(i1, i2), range(j1, j2))
                     if a[i][:2] == b[j][:2]
                     and difflib.SequenceMatcher(None, a[i][2], b[j][2], autojunk=False).ratio() >= 0.5)
        else:
            continue
        for i, j in pairs:
            out[i] = raw[j]
    return out


def read_document(path: str, *, expand_macros: bool = False) -> DocumentEquations:
    """Every equation in document order. For expanded LaTeX, retain preamble macros for the writer."""
    ext = os.path.splitext(path)[1].lower()
    if ext not in READABLE:
        raise ConversionError("Cannot read %s files (only %s)." % (ext or "these", ", ".join(READABLE)))
    try:
        if ext == ".docx":
            return read_docx(path)
        if ext == ".pptx":
            return read_pptx(path)
        return read_text_document(path, "latex" if ext == ".tex" else "markdown", expand_macros)
    except OSError as e:
        raise ConversionError("Cannot read %s: %s" % (path, e.strerror or e))
    except (zipfile.BadZipFile, KeyError, ET.ParseError, UnicodeDecodeError) as e:
        raise ConversionError("%s is not a readable %s (%s)" % (os.path.basename(path), READABLE[ext], e))


def _inlines(text: str) -> list:
    """Plain text as pandoc JSON inlines."""
    out: list = []
    for word in text.split():
        if out:
            out.append({"t": "Space"})
        out.append({"t": "Str", "c": word})
    return out


# the TeX keeps its line breaks (continuation lines indented by two spaces), then texmath's message
_UNCONVERTED = re.compile(r"\[WARNING\] Could not convert TeX math ([\s\S]*?), rendering as TeX:\n((?:  .*\n?)*)")


def _unconverted(err: str, prepared: List[str]) -> Dict[int, str]:
    """Which equations (1-based) pandoc wrote as TeX text, with texmath's reason, from its warnings
    ("[WARNING] Could not convert TeX math <tex>, rendering as TeX:" then texmath's message)."""
    by_text: Dict[str, str] = {}
    for m in _UNCONVERTED.finditer(err.replace("\r\n", "\n")):
        lines = [ln.strip() for ln in m.group(2).split("\n") if ln.strip()]
        reason = next((b for a, b in zip(lines, lines[1:]) if a.startswith("^") and not b.startswith("^")), "")
        by_text.setdefault(" ".join(m.group(1).split()), reason)
    out: Dict[int, str] = {}
    for i, tex in enumerate(prepared, 1):
        key = " ".join(tex.split())
        if key in by_text:
            out[i] = by_text[key] or "texmath could not read it"
    return out


def write_docx(doc: DocumentEquations, path: str, macros: Optional[compat.Macros] = None,
               rows: Optional[List[EquationRow]] = None) -> List[str]:
    """The document's equations (`rows`, all of them by default) as a Word document (`path`), each a
    native equation under a line that says where it was, as the list shows it ("[3] Method  [eq:x]
    (2.1)": its place in the document, its LaTeX number), in one pandoc run; for a collaborator who
    edits them in Word.  Macros apply to a document's own LaTeX.  Returns notes: equations that texmath
    cannot write are in the file as LaTeX text.  The file is written next to `path` first and then put
    in its place, so a failed export leaves an older file as it was.  An equation that texmath cannot
    write is in the file as LaTeX text, under its line with the reason."""
    from . import wordexport, wordmarks
    own = doc.source == "latex"
    bookmark = wordmarks.temporary_prefix()
    used = doc.macros(macros)
    rows = doc.rows() if rows is None else rows
    notes: List[str] = []
    tags = False
    prepared: List[str] = []
    for found in [row.found for row in rows]:
        try:
            tex, new = compat.for_texmath(found.equation.tex, used, "omml")
        except ConversionError:  # (a definition compat cannot use): as it is, pandoc writes it as text
            tex, new = found.equation.tex, []
        if own:  # what was approximated (a colour, a resized fraction...); LaTeX from Office has none
            notes += [n for n in new if n not in notes]
            # (a % after an even number of backslashes starts a comment: \\% \tag{old} is one)
            active = re.sub(r"(?<!\\)((?:\\\\)*)%[^\n]*", r"\1", tex)
            tags |= bool(re.search(r"\\tag(?![a-zA-Z@])", active))
        prepared.append(tex)

    def source(reasons: Dict[int, str]) -> bytes:
        blocks: list = [{"t": "Header", "c": [1, ["", [], []],
                                              _inlines("Equations of " + os.path.basename(doc.path))]}]
        for i, (row, tex) in enumerate(zip(rows, prepared), 1):
            kind = "DisplayMath" if row.found.equation.display else "InlineMath"
            line = [{"t": "Emph", "c": _inlines("[%d] %s" % (row.number, row.location))}]
            if i in reasons:
                line += [{"t": "Space"}, {"t": "Strong", "c": _inlines(
                    "(not converted: %s; it is here as LaTeX text)" % reasons[i])}]
            blocks.append({"t": "Para", "c": line})
            math = {"t": "Math", "c": [{"t": kind}, tex]}
            blocks.append({"t": "Para", "c": [{"t": "Span", "c": [[bookmark + str(i), [], []], [math]]}]})
        return json.dumps({"pandoc-api-version": _api(), "meta": {}, "blocks": blocks}).encode("utf-8")

    target = os.path.abspath(path)
    try:  # a name of its own next to the target (two exports at once do not meet)
        handle, part = tempfile.mkstemp(dir=os.path.dirname(target), prefix="." + os.path.basename(target) + ".",
                                        suffix=".part")
        os.close(handle)
    except OSError as e:
        raise ConversionError("Could not write %s: %s" % (path, e.strerror or e))
    try:
        _, err = _run(["-f", "json", "-t", "docx", "-o", part], source({}))
        reasons = _unconverted(err, prepared)
        from . import diagnose
        for i in sorted(reasons)[:50]:  # in plain words (a probe each: not for hundreds of them)
            words = diagnose.explain(rows[i - 1].found.equation.tex, prepared[i - 1], reasons[i], short=True)
            reasons[i] = words[0] if words else reasons[i]
        if reasons:  # once more, with the reason above each equation that stays LaTeX text
            _, err = _run(["-f", "json", "-t", "docx", "-o", part], source(reasons))
        originals = [wordmarks.Original(i, row.found.source_tex or row.found.equation.tex,
                                        row.found.equation.display, row.where) for i, row in enumerate(rows, 1)]
        _, unreadable = wordexport._finish_docx(part, None, bookmark, originals)
        for attempt in range(5):
            try:
                os.replace(part, target)
                break
            except PermissionError:  # another export replacing it this moment, or open in Word
                if attempt == 4:
                    raise
                time.sleep(0.1)
    except OSError as e:  # e.g. the file is open in Word
        raise ConversionError("Could not write %s: %s" % (path, e.strerror or e))
    finally:
        try:
            os.remove(part)
        except OSError:
            pass  # moved into place, or held for a moment by a virus scanner
    failed = len(re.findall(r"^\[WARNING\] Could not convert TeX math", err, re.M))
    if failed:
        notes.append("%d equation%s could not be converted; %s in the file as LaTeX text, under %s line with "
                     "the reason.%s"
                     % (failed, "" if failed == 1 else "s", "it is" if failed == 1 else "they are",
                        "its" if failed == 1 else "their",
                        " Definitions from a file that the document does not read itself can be given as a "
                        "macro file (Macros..., --macros)." if own else ""))
    if unreadable:
        notes.append("%d equation%s cannot be read back from the Word file, so Compare and the Markdown export "
                     "will not recognize %s." % (unreadable, "" if unreadable == 1 else "s",
                                                 "it" if unreadable == 1 else "them"))
    if tags:
        notes.append("\\tag numbers are not carried over: number the equations in Word if they need numbers.")
    return compat.merge_notes(notes)
