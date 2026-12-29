"""Read a Word document as Markdown, retaining the author's maths where it still matches.

Pandoc reads and writes the prose. Each equation travels through its reader as a numbered
Math node so even an unreadable fragment has an unambiguous position in a table or note.
"""
from __future__ import annotations

import io
import json
import os
import re
import tempfile
import uuid
import zipfile
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from . import documents, latex_wrap, wordmarks, wordmath
from .pandoc_engine import (MC_NS, ConversionError, _DOCX_CONTENT_TYPES, _DOCX_RELS,
                            _run, split_math_paragraph)
from .texsource import _DELIMITERS
from .wordexport import _INLINE_CONTENT, _top_rows, _without_comments
from .wordmath import DELETED, INSERTED, M, W

_MC = "{%s}" % MC_NS
_VML = "{urn:schemas-microsoft-com:vml}"
_WP = "{http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing}"
_MARK = str(uuid.uuid4().int)  # digits survive texmath's OMML reader verbatim
_ATTR = ["", [], []]
_FORMAT = ("markdown+tex_math_dollars-raw_html-native_divs-native_spans-fenced_divs-bracketed_spans"
           "-header_attributes-link_attributes-simple_tables-multiline_tables-grid_tables+pipe_tables-smart")
# Pandoc's DOCX reader looks up qualified names such as r:id and a:blip by prefix.
for _prefix, _ns in (("r", documents.R_NS), ("a", documents.A_NS),
                     ("wp", _WP[1:-1]),
                     ("pic", "http://schemas.openxmlformats.org/drawingml/2006/picture"),
                     ("v", _VML[1:-1])):
    ET.register_namespace(_prefix, _ns)


@dataclass
class _Formula:
    fragment: ET.Element
    bookmark: Optional[int]
    display: bool
    numbers: list[Optional[str]]
    story: str
    legacy: bool = False
    picture: bool = False


def _placeholder(index):
    math = ET.Element(M + "oMath")
    ET.SubElement(ET.SubElement(math, M + "r"), M + "t").text = _MARK + str(index)
    return math


def _prepare(root, part, formulas, referenced, records):
    """Replace accepted OMML with IDs before pandoc can discard, regroup or reorder it."""
    books = {}
    pictures = {}

    def marker(el):
        if el.tag == W + "bookmarkStart":
            match = re.fullmatch(r"_MS(?:Eq|Recall)(\d+)", el.get(W + "name", ""))
            if match:
                books[el.get(W + "id")] = int(match[1])
        elif el.tag == W + "bookmarkEnd":
            books.pop(el.get(W + "id"), None)

    def replace(el, story):
        if el.tag in DELETED:
            return []
        if el.tag == _MC + "AlternateContent":
            branch = el.find(_MC + "Choice")
            if branch is None:
                branch = el.find(_MC + "Fallback")
            return children(branch, story) if branch is not None else []
        if el.tag in INSERTED:
            return children(el, story)
        if el.tag in (W + "footnote", W + "endnote"):
            story = "%s %s" % (el.tag[len(W):], el.get(W + "id", "?"))
        if el.tag in (W + "footnoteReference", W + "endnoteReference"):
            referenced.add("%s %s" % (el.tag[len(W):-len("Reference")], el.get(W + "id", "?")))
        if el.tag == W + "tr" and el.find(W + "trPr/" + W + "del") is not None:
            return []
        if el.tag == W + "tc" and el.find(W + "tcPr/" + W + "cellDel") is not None:
            return []
        marker(el)
        if el.tag == W + "drawing":
            # Pandoc reads the contents of VML text boxes, but skips DrawingML boxes.
            # A group of shapes or a drawing canvas holds one box per shape.
            boxes = el.findall(".//" + W + "txbxContent")
            inner = {id(e) for box in boxes for e in box.iter() if e is not box}
            picts = []
            for box in boxes:
                if id(box) not in inner:
                    pict = ET.Element(W + "pict")
                    ET.SubElement(ET.SubElement(pict, _VML + "shape"), _VML + "textbox").append(box)
                    pict[:] = children(pict, story)
                    picts.append(pict)
            if picts:
                return picts
        if el.tag == W + "r" and books and el.find(W + "drawing") is not None:
            original = records.get(next(reversed(books.values())))
            props = el.find(".//" + _WP + "docPr")
            # Pandoc writes each line break of the alt text as spaces.
            if (original and original.picture and props is not None
                    and (props.get("descr") or "").split() == original.body.split()
                    and all(c.tag in (W + "rPr", W + "drawing") for c in el)):
                placeholder = _placeholder(len(formulas))
                formula = _Formula(ET.Element(M + "oMath"), original.n, original.display, [], story, picture=True)
                formulas.append(formula)
                if original.display and original.numbers:
                    pictures[placeholder] = (formula, original)
                return [placeholder]
        if el.tag in documents._MATH_TAGS:
            view = wordmath.revision_view(el)
            book = next(reversed(books.values()), None)
            # Word can move the start of the range inside the equation on save.
            for child in view.iter():
                marker(child)
                if book is None and books:
                    book = next(reversed(books.values()))
            if wordmath.empty(view) and any(e.tag in DELETED for e in el.iter()):
                return []
            out = []
            for piece in split_math_paragraph(view):
                numbers = []
                original = records.get(book)
                if not wordmath.strip_numbers(piece, original.numbers if original else (), numbers):
                    numbers.clear()
                display = piece.tag == M + "oMathPara" or bool(numbers)
                out.append(_placeholder(len(formulas)))
                formulas.append(_Formula(piece, book, display, numbers, story))
            return out
        if el.tag == W + "r" and el.find(W + "object") is not None and any(
                documents._is_legacy_object(e) for e in el.iter()):
            placeholder = _placeholder(len(formulas))
            formulas.append(_Formula(ET.Element(M + "oMath"), None, False, [], story, legacy=True))
            return [placeholder]
        el[:] = children(el, story)
        if el.tag == W + "p" and el.find(M + "oMath") is not None:
            for child in el:
                if child in pictures:
                    # A picture number is a separate final run. Leave changed text alone.
                    formula, original = pictures[child]
                    if el[-1].tag == W + "r" and el[-1].findtext(W + "t", "").strip() == original.number:
                        formula.numbers = original.numbers
                        el.remove(el[-1])
            # Pandoc throws away maths in a Source Code paragraph. Keep it with its prose.
            props = el.find(W + "pPr")
            style = props.find(W + "pStyle") if props is not None else None
            if style is not None and style.get(W + "val") == "SourceCode":
                props.remove(style)
        return [el]

    def children(parent, story):
        result = []
        join_at = None
        for child in parent:
            deleted_break = child.tag == W + "p" and any(
                child.find(W + "pPr/" + W + "rPr/" + tag) is not None for tag in DELETED)
            for el in replace(child, story):
                # Accepting deletion of a paragraph mark joins the following paragraph.
                if join_at is not None and el.tag == W + "p":
                    # The surviving paragraph mark carries the paragraph style.
                    start = 1 if el.find(W + "pPr") is not None else 0
                    el[start:start] = [c for c in result[join_at] if c.tag != W + "pPr"] + result[join_at + 1:]
                    del result[join_at:]
                if el.tag not in wordmath._MARKERS:
                    join_at = len(result) if deleted_break else None
                result.append(el)
        return result

    root[:] = children(root, part)



def _title_styles(source):
    """The paragraph styles pandoc reads as the title, subtitle or date: Word's own, in any language."""
    ids = {"Title": "title", "Subtitle": "subtitle", "Date": "date"}
    try:
        styles = documents._parse(source.read("word/styles.xml"))
    except (KeyError, ET.ParseError):
        return ids
    for style in styles.iter(W + "style"):
        name = style.find(W + "name")
        name = (name.get(W + "val") or "").lower() if name is not None else ""
        if name in ("title", "subtitle", "date") and style.get(W + "styleId"):
            ids[style.get(W + "styleId")] = name
    return ids


def _one_title(root, styles):
    """Pandoc keeps only the last paragraph in the Title style (or Subtitle, Date). Join paragraphs in a row
    into one, with line breaks, and leave a later one in its place as an ordinary paragraph."""
    body = root.find(W + "body")
    if body is None:
        return
    seen, previous = set(), None

    def walk(container, box=None):
        nonlocal previous
        for el in list(container):
            if el.tag in wordmath._MARKERS:
                continue
            if el.tag == W + "sdt":
                content = el.find(W + "sdtContent")
                if content is not None:
                    walk(content, box)
                continue
            if el.tag != W + "p":
                previous = None
                continue
            boxes = el.findall(".//" + W + "txbxContent")
            style = el.find(W + "pPr/" + W + "pStyle")
            kind = styles.get(style.get(W + "val")) if style is not None else None
            if kind and previous is not None and previous[1] == kind and previous[2] is box:
                ET.SubElement(ET.SubElement(previous[0], W + "r"), W + "br")
                previous[0].extend(c for c in el if c.tag != W + "pPr")
                container.remove(el)
            else:
                if kind in seen:
                    el.find(W + "pPr").remove(style)
                    kind = None
                elif kind:
                    seen.add(kind)
                previous = (el, kind, box) if kind else None
            if boxes:
                inner = {id(e) for b in boxes for e in b.iter() if e is not b}
                for b in boxes:
                    if id(b) not in inner:
                        walk(b, b)
                previous = None

    walk(body)


def _source_body(tex):
    tex = tex.strip().replace("\r\n", "\n").replace("\r", "\n")
    for opening, closing, _ in _DELIMITERS:
        if tex.startswith(opening) and tex.endswith(closing):
            tex = tex[len(opening):-len(closing)]
            break
    # Paper labels and numbering directives are replaced by what Word actually shows.
    out, last = [], 0
    for token in latex_wrap._TOKEN_RE.finditer(tex):
        if token.start() < last:
            continue
        cmd = token[0]
        if cmd in (r"\label", r"\tag"):
            group = re.match(r"\*?\s*\{", tex[token.end():])
            if not group:
                continue
            end = documents._group_end(tex, token.end() + group.end() - 1)
            if end < 0:
                continue
        elif cmd in (r"\nonumber", r"\notag"):
            end = token.end()
        else:
            continue
        out.append(tex[last:token.start()])
        last = end
    body = latex_wrap.plain_form("".join(out) + tex[last:])
    return re.sub(r"\n[ \t]*\n+", "\n", body)


_TEX_ESCAPE = str.maketrans({**{c: "\\" + c for c in "#$%&_{}"}, "\\": r"\textbackslash{}",
                             "^": r"\textasciicircum{}", "~": r"\textasciitilde{}"})


def _tagged(tex, number):
    shown = number.translate(_TEX_ESCAPE)
    tag = r"\tag{%s}" % shown[1:-1] if shown.startswith("(") and shown.endswith(")") else r"\tag*{%s}" % shown
    return tex + ("\n" if latex_wrap._ends_in_comment(tex) else " ") + tag


def _numbered(tex, numbers):
    if not numbers:
        return tex + ("\n" if latex_wrap._ends_in_comment(tex) else "")
    if len(numbers) > 1:
        env, inner = latex_wrap.split_env(tex, ("aligned", "gathered", "split", "array"))
        if env == "array" and inner.startswith("{r}"):
            env, inner = "gathered", inner[3:]
        if env and env != "array":
            rows = _top_rows(inner)
            if len(rows[::2]) == len(numbers):
                for i, number in enumerate(numbers):
                    row = rows[2 * i].strip()
                    rows[2 * i] = _tagged(row, number) if number else row
                    if 2 * i + 1 < len(rows):
                        gap = "\n" if latex_wrap._ends_in_comment(rows[2 * i]) else " "
                        rows[2 * i + 1] = gap + rows[2 * i + 1] + "\n"
                return latex_wrap._env("gather*" if env == "gathered" else "align*", "".join(rows))
    return _tagged(tex, ", ".join(n for n in numbers if n))


# A line of a formula that ends the paragraph in Markdown, and the formula with it: one that reads as a
# heading's underline (= alone), a list ("+ b"), a quote ("> 0"), a heading or a rule. GitHub and most viewers
# look for those before they look for maths.
_BLOCK_LINE = re.compile(r"\n {0,3}(?=(?:=+|-+)[ \t]*(?:\n|$)|(?:[-+*]|#{1,6}|1[.)])(?:[ \t\n]|$)|>"
                         r"|([*_-])[ \t]*(?:\1[ \t]*){2,}(?:\n|$))")


def _one_paragraph(tex):
    """The formula with such a line on the line before it (a comment there goes)."""
    if not _BLOCK_LINE.search(tex):
        return tex
    return _BLOCK_LINE.sub(" ", re.sub(r"\n[ \t]*\n+", "\n", _without_comments(tex)))


def _front_matter(meta):
    """Put the visible title, author lines and abstract back into the Markdown body."""
    def blocks(value, title=False):
        kind, content = value["t"], value["c"]
        if kind == "MetaList":
            return [b for entry in content for b in blocks(entry)]
        if kind == "MetaBlocks":
            return content
        if kind == "MetaInlines":
            return [{"t": "Header", "c": [1, _ATTR, content]}] if title else [{"t": "Para", "c": content}]
        return []

    return [b for key in ("title", "subtitle", "author", "date", "abstract") if key in meta
            for b in blocks(meta[key], title=key == "title")]


def _paragraphs(block):
    """A Word paragraph can contain prose and several independent display equations."""
    if not isinstance(block, dict):
        return [block]
    if block.get("t") == "Figure":
        # A caption is a separate block. It can contain maths absent from the image's alt text.
        _, (_, caption), content = block["c"]
        if caption:
            alt, visible = [], []
            documents._inline_text(content, alt)
            documents._inline_text(caption, visible)
            if "".join(alt) == "".join(visible).replace("$", ""):
                return caption
        return content + caption
    if block.get("t") not in ("Para", "Plain"):
        return [block]
    inlines = block["c"]
    # A hidden bookmark followed by a space indents an ordered list by an
    # extra column. Its four-space display continuation then becomes code.
    while inlines and (inlines[0]["t"] == "Space" or
                       inlines[0]["t"] == "Span" and not inlines[0]["c"][1]):
        inlines.pop(0)
    # Word unwraps a commented display to bare oMath. Pandoc has already removed
    # comments and bookmarks, but a deliberately inline equation still has a zero-width space.
    if block["t"] == "Para" and len(inlines) == 1 and inlines[0]["t"] == "Math":
        inlines[0]["c"][0]["t"] = "DisplayMath"
    _clean_inlines(inlines)
    displays = [i for i, n in enumerate(inlines) if n["t"] == "Math" and n["c"][0]["t"] == "DisplayMath"]
    if not displays or len(inlines) == 1:
        return [block]
    cuts = [0, *(edge for i in displays for edge in (i, i + 1)), len(inlines)]
    return [{"t": "Para", "c": inlines[a:b]} for a, b in zip(cuts, cuts[1:])
            if any(n["t"] not in ("Space", "SoftBreak") for n in inlines[a:b])]


def _clean_inlines(inlines):
    result = []
    for i, node in enumerate(inlines):
        if node["t"] == "Span" and node["c"][0] == _ATTR and not node["c"][1]:
            continue
        previous = result and result[-1]["t"] == "Math"
        if node["t"] == "Str" and node["c"] == "\u200b" and (
                previous or i + 1 < len(inlines) and inlines[i + 1]["t"] == "Math"):
            continue
        if previous and node["t"] == "Math":
            result.append({"t": "Space"})
        result.append(node)
    inlines[:] = result


def _table(node, warnings):
    """Give pandoc single-line cells so it can write a pipe table, including merged cells."""
    _, (_, caption), columns, head, bodies, foot = node["c"]
    rows = head[1] + [row for body in bodies for row in body[2] + body[3]] + foot[1]
    cells = [cell for row in rows for cell in row[1]]
    if any(b["t"] not in ("Para", "Plain") for cell in cells for b in cell[4]):
        # A list or a nested table cannot fit on one line. Keep the blocks in reading order.
        warnings.append("A complex table is shown as its contents in reading order.")
        node.update(t="Div", c=[_ATTR, [b for cell in cells for b in cell[4]] + caption])
        return
    for column in columns:
        column[1] = {"t": "ColWidthDefault"}
    for cell in cells:
        line = []
        for block in cell[4]:
            if line:
                line.append({"t": "Space"})
            line.extend(block["c"])
        cell[4] = [{"t": "Plain", "c": line}]
        _cell_maths(line)


def _cell_maths(nodes):
    for node in nodes:
        if node["t"] == "Math":
            # GFM removes one backslash before a pipe. Spell TeX's double bar
            # as \Vert so escaping a single bar cannot turn it into a norm.
            tex = node["c"][1].replace(r"\|", r"\Vert ").replace("|", r"\|")
            node["c"][1] = tex.replace("\n", " ").strip()
        elif node["t"] == "Code":
            # GFM ends a cell at a bar inside code too, unless it is escaped.
            node["c"][1] = node["c"][1].replace("|", r"\|")
        elif node["t"] in _INLINE_CONTENT:
            index = _INLINE_CONTENT[node["t"]]
            _cell_maths(node["c"] if index is None else node["c"][index])
        elif node["t"] in ("LineBreak", "SoftBreak"):
            node["t"] = "Space"


def _matches_legacy(original, tex):
    """Compare an older export in the notation used when it was recorded."""
    if not original.legacy_key:
        return False
    # Word's split upright runs used to produce an extra group around a scripted name.
    saved = re.sub(r"\{(\\mathrm\{[A-Za-z]+\})\}(?=[_^])", r"\1", original.key)
    if saved == wordmarks.key(tex, legacy=True):
        return True
    # The old reader stripped the alignment points of a single numbered row.
    env, inner = latex_wrap.split_env(tex, ("aligned",))
    if env and len(original.numbers) == 1 and r"\\" not in inner and inner.count("&") == original.body.count("&"):
        return saved == wordmarks.key(re.sub(r"(?<!\\)&", "", inner), legacy=True)
    return False


def _fill(doc, formulas, by_number, referenced, warnings):
    by_key = {}
    for o in by_number.values():
        if o.key and by_key.setdefault(o.key, o.tex) != o.tex:
            by_key[o.key] = None  # identical Word maths with different source spellings

    values = wordmarks.read_maths([f.fragment for f in formulas])
    seen = set()
    headings, links = [], {}

    def equation(i):
        f, tex = formulas[i], values[i]
        seen.add(i)
        original = by_number.get(f.bookmark)
        if f.picture:
            warnings.append("Equation %d was a picture. Its LaTeX may need extra packages." % (i + 1))
            tex = _source_body(original.tex)
        elif not tex:
            blank = not f.legacy and tex is not None and wordmath.empty(f.fragment)
            source = _source_body(original.tex) if blank and original and original.key == "" else ""
            if source and _without_comments(source).strip():
                tex = source
            elif blank and not f.numbers and (
                    (original and original.key == "") or f.fragment.find(".//" + M + "e") is None):
                space = any(c.isspace() for t in f.fragment.iter(M + "t") for c in (t.text or ""))
                return {"t": "Space"} if space else {"t": "Span", "c": [_ATTR, []]}
            else:
                reason = "Equation Editor / MathType object" if f.legacy else "unreadable Word equation"
                visible = "".join(t.text or "" for t in f.fragment.iter(M + "t"))
                warnings.append("%s %d in %s" % (reason, i + 1, f.story))
                label = reason + (": " + visible if visible else "")
                if f.numbers:
                    label += " " + ", ".join(n for n in f.numbers if n)
                return {"t": "Code", "c": [_ATTR, "[" + label + "]"]}
        else:
            if any(op.find(M + "e") is None for op in f.fragment.iter(M + "nary")):
                warnings.append("Equation %d contains an incomplete operator. Check its operand." % (i + 1))
            key = wordmarks.key(tex)
            source = by_key.get(key) if original is None else None
            if original and (original.key == key or _matches_legacy(original, tex)):
                source = original.tex
            if source:
                tex = _source_body(source)
        body = _one_paragraph(_numbered(tex, f.numbers))
        return {"t": "Math", "c": [{"t": "DisplayMath" if f.display else "InlineMath"}, body]}

    def walk(node):
        if isinstance(node, list):
            for n in node:
                walk(n)
            node[:] = [part for n in node for part in _paragraphs(n)]
        elif isinstance(node, dict):
            if node.get("t") == "Math":
                match = re.fullmatch(_MARK + r"(\d+)", node["c"][1])
                if match and int(match[1]) < len(formulas):
                    node.update(equation(int(match[1])))
                    return
            if node.get("t") == "Image":
                alt = node["c"][1]
                node.update(t="Span", c=[_ATTR, alt or [{"t": "Code", "c": [_ATTR, "[image]"]}]])
            if node.get("t") == "Header":
                headings.append(node["c"])
            elif node.get("t") == "Link":
                target = node["c"][2]
                links.setdefault(target[0], []).append(target)
            walk(node.get("c"))
            if node.get("t") == "Table":
                _table(node, warnings)

    doc["blocks"] = _front_matter(doc["meta"]) + doc["blocks"]
    walk(doc["blocks"])
    # Pandoc derives heading IDs (and rewrites links to them) from the placeholder text.
    used = set()
    for _, attr, content in headings:
        old = attr[0]
        words = []
        documents._inline_text(content, words)
        base = re.sub(r"[^\w -]", "", "".join(words).lower()).replace(" ", "-")
        name, index = base, 0
        while name in used:
            index += 1
            name = "%s-%d" % (base, index)
        used.add(name)
        for target in links.get("#" + old, []):
            target[0] = "#" + name
    for i, f in enumerate(formulas):
        if i not in seen and f.story in referenced:
            warnings.append("Equation %d was in unsupported Word content. It follows the document." % (i + 1))
            doc["blocks"].append({"t": "Para", "c": [equation(i)]})


def docx_to_markdown(path) -> tuple[str, list[str]]:
    """Return UTF-8-ready Markdown and warnings. Raise ConversionError for an unreadable document."""
    warnings, formulas = [], []
    referenced = {"document"}
    buf = io.BytesIO()
    try:
        with zipfile.ZipFile(path) as source, zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as target:
            if "word/document.xml" not in source.namelist():
                raise KeyError("word/document.xml")
            try:
                originals = {o.n: o for o in wordmarks.manifest(source) or []}
            except (ValueError, TypeError, KeyError, AttributeError, ET.ParseError):
                originals = {}
                warnings.append("Could not read the embedded LaTeX records. Using the Word equations.")
            for entry in source.infolist():
                data = source.read(entry)
                if entry.filename in wordmarks.PARTS:
                    root = documents._parse(data)
                    _prepare(root, Path(entry.filename).stem, formulas, referenced, originals)
                    if entry.filename == "word/document.xml":
                        _one_title(root, _title_styles(source))
                    data = ET.tostring(root, encoding="utf-8")
                target.writestr(entry, data)
            # The main story of a partial package can still be read using the minimal DOCX envelope.
            for name, default in (("_rels/.rels", _DOCX_RELS), ("[Content_Types].xml", _DOCX_CONTENT_TYPES)):
                if name not in source.namelist():
                    target.writestr(name, default)
        ast, err = _run(["-f", "docx", "-t", "json", "--track-changes=accept"], buf.getvalue())
        doc = json.loads(ast)
    except (OSError, KeyError, ValueError, ET.ParseError, zipfile.BadZipFile) as exc:
        raise ConversionError("Cannot read %s: %s" % (path, exc)) from exc
    warnings.extend(err.strip().splitlines())
    _fill(doc, formulas, originals, referenced, warnings)
    out, err = _run(["-f", "json", "-t", _FORMAT,
                     "--wrap=none", "--eol=lf"], json.dumps(doc).encode("utf-8"))
    warnings.extend(err.strip().splitlines())
    return out.decode("utf-8"), warnings


def write_markdown(path, output) -> list[str]:
    """Write a separate UTF-8 file, leaving any previous output intact if conversion fails."""
    target = Path(output)
    part = None
    try:
        if target.exists() and target.samefile(path):
            raise ConversionError("Choose a Markdown output file separate from the Word input.")
        text, warnings = docx_to_markdown(path)
        with tempfile.NamedTemporaryFile(dir=target.parent, mode="w", encoding="utf-8",
                                         newline="\n", delete=False) as f:
            part = f.name
            f.write(text)
        os.replace(part, target)
        part = None
        return warnings
    except OSError as exc:
        raise ConversionError("Cannot write %s: %s" % (output, exc)) from exc
    finally:
        if part:
            Path(part).unlink(missing_ok=True)
