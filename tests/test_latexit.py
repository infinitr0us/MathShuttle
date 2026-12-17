"""LaTeXiT pictures in PowerPoint (.pptx) and Word (.docx), and text-only / missing-input picture notes."""
import base64
import struct
import xml.etree.ElementTree as ET
import zipfile
from unittest.mock import patch
from urllib.parse import quote
from xml.sax.saxutils import quoteattr

import pytest

from mathshuttle.documents import A_NS, MARK, OMML_NS, P_NS, REL_NS, R_NS, WML_NS, read_document
from mathshuttle.pandoc_engine import MC_NS

WP_NS = "http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing"
PIC_NS = "http://schemas.openxmlformats.org/drawingml/2006/picture"
V_NS = "urn:schemas-microsoft-com:vml"
O_NS = "urn:schemas-microsoft-com:office:office"


def emr(record_type: int, payload: bytes) -> bytes:
    """One EMF record (padded to 4 bytes). For type 70, payload is the GDI comment data."""
    if record_type == 70:
        body = struct.pack("<I", len(payload)) + payload
    else:
        body = payload
    pad = (-len(body)) % 4
    size = 8 + len(body) + pad
    return struct.pack("<II", record_type, size) + body + (b"\x00" * pad)


def emf_with_pdf(pdf: bytes, *, with_header: bool = True, split_at: int = 0) -> bytes:
    """Synthetic EMF wrapping `pdf` inside one or two EMR_GDICOMMENT (type 70) records."""
    comment = b"GDIC\x00\x00\x00\x00 FDP" + pdf
    records = []
    if with_header:
        records.append(emr(1, b"\x00" * 32 + b" EMF" + b"\x00" * 44))
    if split_at:
        records.append(emr(70, comment[:split_at]))
        records.append(emr(70, comment[split_at:]))
    else:
        records.append(emr(70, comment))
    if with_header:
        records.append(emr(14, b"\x00" * 12))
    return b"".join(records)


def latexit_pdf(source: str, preamble: str = "", mode=4, *, escaped: bool = True, xml_only: bool = False) -> bytes:
    """Synthetic minimal PDF holding LaTeXiT metadata fields (plain or XML base64 CDATA)."""
    fields = []
    if preamble:
        if escaped:
            fields.append(b"/EscapedPreamble (ESannoep" + quote(preamble, safe="").encode("ascii") + b"ESannoepend)")
        else:
            raw_pre = (preamble.replace("\\", "ESslash").replace("{", "ESleftbrack")
                       .replace("}", "ESrightbrack").replace("$", "ESdollar"))
            fields.append(b"/Preamble (ESannop" + raw_pre.encode("mac_roman") + b"ESannopend)")
    if escaped:
        # LaTeXiT writes the raw field (including unbalanced parentheses like [a, b)) between markers.
        fields.append(b"/EscapedSubject (ESannoes" + quote(source, safe="()[], ").encode("ascii") + b"ESannoesend)")
    else:
        raw_src = (source.replace("\\", "ESslash").replace("{", "ESleftbrack")
                   .replace("}", "ESrightbrack").replace("$", "ESdollar"))
        fields.append(b"/Subject (ESannot" + raw_src.encode("mac_roman") + b"ESannotend)")
    if mode is not None:
        fields.append(b"/Type (EEtype" + str(mode).encode("ascii") + b"EEtypeend)")
    block = b"\n".join(fields)
    if xml_only:
        b64 = base64.b64encode(block)
        # Include an unrelated CDATA block first to ensure all CDATA blocks are checked.
        body = (b"1 0 obj << /Type /Metadata /SubType /XML >> stream\n"
                b"<meta><![CDATA[not latexit]]></meta>\n"
                b"<latexit><![CDATA[" + b64[:12] + b"\n" + b64[12:] + b"]]></latexit>\n"
                b"endstream endobj\n")
    else:
        body = b"1 0 obj <<\n" + block + b"\n>> endobj\n"
    return b"%PDF-1.4\n" + body + b"%%EOF\n"


def pic_shape(name: str, rid: str, descr: str = "latex-image-1.pdf", tag: int = 0) -> str:
    ref = '<p:custDataLst><p:tags r:id="tag%d"/></p:custDataLst>' % tag if tag else ""
    return (f'<p:pic><p:nvPicPr><p:cNvPr id="2" name={quoteattr(name)} descr={quoteattr(descr)}/>'
            f'<p:cNvPicPr/><p:nvPr>{ref}</p:nvPr></p:nvPicPr>'
            f'<p:blipFill><a:blip r:embed={quoteattr(rid)}/></p:blipFill>'
            f'<p:spPr/></p:pic>')


def group_shape(name: str, children: str) -> str:
    return (f'<p:grpSp><p:nvGrpSpPr><p:cNvPr id="3" name={quoteattr(name)}/>'
            f'<p:cNvGrpSpPr/><p:nvPr/></p:nvGrpSpPr><p:grpSpPr/>{children}</p:grpSp>')


def native_slide_math(letter: str) -> str:
    return (f'<p:sp><p:nvSpPr><p:cNvPr id="4" name="native"/><p:cNvSpPr/><p:nvPr/></p:nvSpPr>'
            f'<p:txBody><a:p><m:oMath><m:r><m:t>{letter}</m:t></m:r></m:oMath></a:p></p:txBody></p:sp>')


def slide_title(text: str) -> str:
    return (f'<p:sp><p:nvSpPr><p:cNvPr id="1" name="Title"/><p:cNvSpPr/>'
            f'<p:nvPr><p:ph type="title"/></p:nvPr></p:nvSpPr>'
            f'<p:txBody><a:p><a:r><a:t>{text}</a:t></a:r></a:p></p:txBody></p:sp>')


def build_pptx(tmp_path, slides, media, *, notes=None, name="deck.pptx"):
    """Build a minimal .pptx.

    `slides`: list of (body_xml, rels_list, tags_dict_list).
    `media`: dict of {"image1.emf": bytes, ...} written under ppt/media/.
    `notes`: optional (body_xml, rels_list) attached to slide 1.
    """
    path = tmp_path / name
    ns = f'xmlns:p="{P_NS}" xmlns:r="{R_NS}" xmlns:a="{A_NS}" xmlns:m="{OMML_NS}" xmlns:mc="{MC_NS}"'
    types = ET.Element("Types", xmlns="http://schemas.openxmlformats.org/package/2006/content-types")
    ET.SubElement(types, "Default", Extension="rels",
                  ContentType="application/vnd.openxmlformats-package.relationships+xml")

    def write_rels(z, rel_path, entries):
        rels = ET.Element("Relationships", xmlns=REL_NS)
        for rid, kind, target in entries:
            ET.SubElement(rels, "Relationship", Id=rid, Type=R_NS + "/" + kind, Target=target)
        z.writestr(rel_path, ET.tostring(rels))

    with zipfile.ZipFile(path, "w") as z:
        for fname, data in media.items():
            z.writestr("ppt/media/" + fname, data)
        ids, slide_rels = [], []
        for num, entry in enumerate(slides, 1):
            body, extra_rels = entry[0], list(entry[1])
            tags = entry[2] if len(entry) > 2 else []
            sname = f"slide{num}"
            ids.append(f'<p:sldId id="{255 + num}" r:id="rId{num}"/>')
            slide_rels.append((f"rId{num}", "slide", f"slides/{sname}.xml"))
            for tidx, tag_map in enumerate(tags, 1):
                tfile = f"{sname}-tag{tidx}.xml"
                extra_rels.append((f"tag{tidx}", "tags", "../tags/" + tfile))
                troot = ET.Element("p:tagLst", {"xmlns:p": P_NS})
                for k, v in tag_map.items():
                    ET.SubElement(troot, "p:tag", name=k, val=v)
                z.writestr("ppt/tags/" + tfile, ET.tostring(troot))
            if notes and num == 1:
                nbody, nrels = notes
                z.writestr("ppt/notesSlides/notesSlide1.xml",
                           f"<p:notes {ns}><p:cSld><p:spTree>{nbody}</p:spTree></p:cSld></p:notes>")
                write_rels(z, "ppt/notesSlides/_rels/notesSlide1.xml.rels", nrels)
                extra_rels.append(("notes1", "notesSlide", "../notesSlides/notesSlide1.xml"))
            z.writestr(f"ppt/slides/{sname}.xml",
                       f"<p:sld {ns}><p:cSld><p:spTree>{body}</p:spTree></p:cSld></p:sld>")
            write_rels(z, f"ppt/slides/_rels/{sname}.xml.rels", extra_rels)
        z.writestr("ppt/presentation.xml",
                   f'<p:presentation {ns}><p:sldIdLst>{"".join(ids)}</p:sldIdLst></p:presentation>')
        write_rels(z, "ppt/_rels/presentation.xml.rels", slide_rels)
        write_rels(z, "_rels/.rels", [("rId1", "officeDocument", "ppt/presentation.xml")])
        z.writestr("[Content_Types].xml", ET.tostring(types))
    return str(path)


def word_drawing(rid: str, name: str = "Picture 1") -> str:
    return (f'<w:drawing><wp:inline><wp:docPr id="1" name={quoteattr(name)} descr="latex-image-1.pdf"/>'
            f'<a:graphic><a:graphicData><pic:pic>'
            f'<pic:nvPicPr><pic:cNvPr id="1" name={quoteattr(name)}/><pic:cNvPicPr/></pic:nvPicPr>'
            f'<pic:blipFill><a:blip r:embed={quoteattr(rid)}/></pic:blipFill>'
            f'</pic:pic></a:graphicData></a:graphic></wp:inline></w:drawing>')


def word_vml_pict(rid: str, name: str = "OldPic", extra: str = "") -> str:
    return (f'<w:pict><v:shape id={quoteattr(name)} alt="latex-image-1.pdf">'
            f'<v:imagedata r:id={quoteattr(rid)}/></v:shape>{extra}</w:pict>')


def word_omath(text: str) -> str:
    return f"<m:oMath><m:r><m:t>{text}</m:t></m:r></m:oMath>"


def build_docx(tmp_path, body: str, rels, media, *, footnotes=None, footnote_rels=None, name="doc.docx"):
    ns = (f'xmlns:w="{WML_NS}" xmlns:m="{OMML_NS}" xmlns:r="{R_NS}" xmlns:a="{A_NS}" '
          f'xmlns:wp="{WP_NS}" xmlns:pic="{PIC_NS}" xmlns:v="{V_NS}" xmlns:o="{O_NS}" xmlns:mc="{MC_NS}"')
    styles = ('<w:styles xmlns:w="' + WML_NS + '">'
              '<w:style w:type="paragraph" w:styleId="H1"><w:name w:val="heading 1"/></w:style></w:styles>')
    path = tmp_path / name

    def write_rels(z, rel_path, entries):
        rel_root = ET.Element("Relationships", xmlns=REL_NS)
        for rid, kind, target in entries:
            ET.SubElement(rel_root, "Relationship", Id=rid, Type=R_NS + "/" + kind, Target=target)
        z.writestr(rel_path, ET.tostring(rel_root))

    with zipfile.ZipFile(path, "w") as z:
        z.writestr("[Content_Types].xml", "<Types/>")
        z.writestr("word/styles.xml", styles)
        z.writestr("word/document.xml", f"<w:document {ns}><w:body>{body}</w:body></w:document>")
        write_rels(z, "word/_rels/document.xml.rels", rels)
        for fname, data in media.items():
            z.writestr("word/media/" + fname, data)
        if footnotes is not None:
            z.writestr("word/footnotes.xml", f"<w:footnotes {ns}>{footnotes}</w:footnotes>")
            if footnote_rels:
                write_rels(z, "word/_rels/footnotes.xml.rels", footnote_rels)
    return str(path)


# ---- LaTeXiT decoding tests ----------------------------------------------------------------------

def test_pptx_latexit_modes_and_order(tmp_path):
    media = {
        "m0.emf": emf_with_pdf(latexit_pdf(r"x^2 + 1", mode=0)),
        "m1.emf": emf_with_pdf(latexit_pdf(r"\alpha + \beta", mode=1)),
        "m2.emf": emf_with_pdf(latexit_pdf(r"Here $u$ and \[v\].", mode=2)),
        "m3.emf": emf_with_pdf(latexit_pdf(r"a &=& b \\ c &=& d", mode=3)),
        "m3_pre.emf": emf_with_pdf(latexit_pdf(r"\begin{eqnarray*}p &=& q\end{eqnarray*}", mode=3)),
        "m4.emf": emf_with_pdf(latexit_pdf("x &= 1 \\\\\ny &= 2", mode=4)),
        "missing.emf": emf_with_pdf(latexit_pdf(r"z_0", mode=None)),
        "unknown.emf": emf_with_pdf(latexit_pdf(r"z_1", mode=99)),
        "one_line_align.emf": emf_with_pdf(latexit_pdf(r"\mu_{r}", mode=4)),
        "one_line_eqnarray.emf": emf_with_pdf(latexit_pdf(r"p = q", mode=3)),
    }
    rels = [(f"r{i}", "image", f"../media/{k}") for i, k in enumerate(media, 1)]
    slide1 = (slide_title("Modes") + native_slide_math("n")
              + "".join(pic_shape(f"Pic {i}", f"r{i}") for i in range(1, len(media) + 1)))
    result = read_document(build_pptx(tmp_path, [(slide1, rels)], media))
    assert result.source == "office"
    got = [(f.equation.tex, f.equation.display, f.where, f.context) for f in result.found]
    assert got[0] == ("n", True, "slide 1: Modes", "")
    assert got[1] == ("x^2 + 1", True, "slide 1: Modes (LaTeXiT)", "Pic 1")
    assert got[2] == (r"\alpha + \beta", False, "slide 1: Modes (LaTeXiT)", "Pic 2")
    assert got[3] == ("u", False, "slide 1: Modes (LaTeXiT)", "Pic 3")
    assert got[4] == ("v", True, "slide 1: Modes (LaTeXiT)", "Pic 3")
    assert got[5][1] is True and "eqnarray*" in got[5][0] and "a &=& b" in got[5][0]
    assert got[6][1] is True and got[6][0].count("eqnarray*") == 2  # begin and end, not double-wrapped
    assert got[7][1] is True and got[7][0].startswith(r"\begin{align*}") and "x &= 1" in got[7][0]
    assert got[8] == ("z_0", True, "slide 1: Modes (LaTeXiT)", "Pic 7")
    assert got[9] == ("z_1", True, "slide 1: Modes (LaTeXiT)", "Pic 8")
    # one line in align or eqnarray mode (LaTeXiT keeps the last mode used) is a plain display equation
    assert got[10] == (r"\mu_{r}", True, "slide 1: Modes (LaTeXiT)", "Pic 9")
    assert got[11] == ("p = q", True, "slide 1: Modes (LaTeXiT)", "Pic 10")
    assert any("10 LaTeXiT pictures" in n for n in result.notes)


def test_latexit_unbalanced_parens_es_escapes_mac_roman_and_xml_cdata(tmp_path):
    # Raw field with unbalanced parenthesis "[a, b)" (must NOT be parsed as PDF literal string).
    p_unbalanced = emf_with_pdf(latexit_pdf("[a, b)", mode=0), with_header=False)
    # Fallback to ESannot / ESannop with Mac Roman (e-acute) and ES escapes.
    p_legacy = emf_with_pdf(latexit_pdf(r"\text{café} = \field", r"\newcommand{\field}{\mathbb{R}}",
                                        mode=1, escaped=False))
    # XML metadata stream base64 CDATA fallback, split across two type-70 records.
    raw_xml_pdf = latexit_pdf(r"\frac{1}{2}", mode=0, xml_only=True)
    p_xml = emf_with_pdf(raw_xml_pdf, split_at=len(raw_xml_pdf) // 2)
    # Direct PDF media part (starts with %PDF, no EMF wrapper).
    p_direct = latexit_pdf(r"\mu_{r}", mode=0)
    media = {"a.emf": p_unbalanced, "b.emf": p_legacy, "c.emf": p_xml, "d.pdf": p_direct}
    rels = [(f"r{i}", "image", f"../media/{k}") for i, k in enumerate(media, 1)]
    slide = "".join(pic_shape(f"P{i}", f"r{i}") for i in range(1, 5))
    result = read_document(build_pptx(tmp_path, [(slide, rels)], media))
    assert [(f.equation.tex, f.equation.display) for f in result.found] == [
        ("[a, b)", True),
        (r"\text{café} = \mathbb{R}", False),
        (r"\frac{1}{2}", True),
        (r"\mu_{r}", True),
    ]
    assert any("4 LaTeXiT pictures" in n for n in result.notes)


def test_latexit_preamble_macros_scoped_per_picture(tmp_path):
    pre1 = "\\documentclass[10pt]{article}\n\\usepackage{mathtools}\n\\newcommand{\\K}{\\mathbb{F}_p}\n\\DeclarePairedDelimiter{\\abs}{\\lvert}{\\rvert}"
    pre2 = "\\documentclass[10pt]{article}\n\\newcommand{\\K}{\\mathbb{Q}}"
    media = {
        "a.emf": emf_with_pdf(latexit_pdf(r"\abs{x} \in \K", pre1, mode=0)),
        "b.emf": emf_with_pdf(latexit_pdf(r"y \in \K", pre2, mode=1)),
    }
    rels = [("r1", "image", "../media/a.emf"), ("r2", "image", "../media/b.emf")]
    slide = pic_shape("A", "r1") + pic_shape("B", "r2")
    result = read_document(build_pptx(tmp_path, [(slide, rels)], media))
    first, second = [f.equation for f in result.found]
    assert r"\mathbb{F}_p" in first.tex and r"\lvert" in first.tex and r"\K" not in first.tex and r"\abs" not in first.tex
    assert second.tex == r"y \in \mathbb{Q}" and not second.display


def test_latexit_tricky_constructs_in_align_mode(tmp_path):
    samples = [
        r"\mathbb F_p",
        r"\mathopen{<} a, b \mathclose{>}",
        r"\Big | x \Big |",
        r"a \not \equiv b \pmod{p}",
        r"x \text{\ if \ } y",
        "a &= b \\\\\nc &= d",
    ]
    media = {f"e{i}.emf": emf_with_pdf(latexit_pdf(s, mode=4)) for i, s in enumerate(samples, 1)}
    rels = [(f"r{i}", "image", f"../media/e{i}.emf") for i in range(1, len(samples) + 1)]
    slide = "".join(pic_shape(f"S{i}", f"r{i}") for i in range(1, len(samples) + 1))
    result = read_document(build_pptx(tmp_path, [(slide, rels)], media))
    assert len(result.found) == len(samples)
    for eq, expected in zip((f.equation for f in result.found), samples):
        assert eq.display and expected in eq.tex


def test_pptx_groups_notes_non_latexit_and_media_cache(tmp_path):
    from mathshuttle import documents

    shared_emf = emf_with_pdf(latexit_pdf(r"\mu_r", mode=0))
    group_emf = emf_with_pdf(latexit_pdf(r"\lambda", mode=1))
    note_emf = emf_with_pdf(latexit_pdf(r"\sigma", mode=0))
    plain_pdf = b"%PDF-1.4\n1 0 obj << /Title (Plain figure) >> endobj\n%%EOF\n"
    plain_emf = emf_with_pdf(plain_pdf)
    png_bytes = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32

    media = {
        "shared.emf": shared_emf,
        "group.emf": group_emf,
        "note.emf": note_emf,
        "plain.pdf": plain_pdf,
        "plain.emf": plain_emf,
        "photo.png": png_bytes,
    }
    rels1 = [
        ("r1", "image", "../media/shared.emf"),
        ("r2", "image", "../media/group.emf"),
        ("r3", "image", "../media/plain.pdf"),
        ("r4", "image", "../media/plain.emf"),
        ("r5", "image", "../media/photo.png"),
        ("r6", "image", "../media/missing.emf"),
    ]
    slide1 = (pic_shape("First", "r1") + group_shape("G", pic_shape("InGroup", "r2"))
              + pic_shape("Second", "r1") + pic_shape("PlainPDF", "r3")
              + pic_shape("PlainEMF", "r4") + pic_shape("Photo", "r5")
              + pic_shape("Dangling", "r6"))
    notes = (pic_shape("InNotes", "rn1"), [("rn1", "image", "../media/note.emf")])
    path = build_pptx(tmp_path, [(slide1, rels1)], media, notes=notes)

    with patch.object(documents, "_latexit_document", wraps=documents._latexit_document) as decode:
        result = read_document(path)

    assert [(f.equation.tex, f.equation.display, f.where, f.context) for f in result.found] == [
        (r"\mu_r", True, "slide 1 (LaTeXiT)", "First"),
        (r"\lambda", False, "slide 1 (LaTeXiT)", "InGroup"),
        (r"\mu_r", True, "slide 1 (LaTeXiT)", "Second"),
        (r"\sigma", True, "slide 1 notes (LaTeXiT)", "InNotes"),
    ]
    # shared.emf is referenced twice; 5 distinct EMF/PDF media parts decoded once each (photo.png skipped at header).
    assert decode.call_count == 5
    # Non-LaTeXiT pictures produce no count and no notes.
    assert any("4 LaTeXiT pictures" in n for n in result.notes)
    assert not any("Plain" in n or "Photo" in n or "Dangling" in n for n in result.notes)


def test_iguanatex_tagged_pic_not_double_counted_as_latexit(tmp_path):
    media = {"both.emf": emf_with_pdf(latexit_pdf(r"y", mode=0))}
    rels = [("r1", "image", "../media/both.emf")]
    tags = [{"LATEXADDIN": r"\documentclass{article}\begin{document}$x$\end{document}"}]
    slide = pic_shape("Tagged", "r1", tag=1)
    result = read_document(build_pptx(tmp_path, [(slide, rels, tags)], media))
    assert [(f.equation.tex, f.where) for f in result.found] == [("x", "slide 1 (IguanaTeX)")]
    assert any("1 IguanaTeX picture" in n for n in result.notes)
    assert not any("LaTeXiT" in n for n in result.notes)


# ---- Word (.docx) LaTeXiT tests ------------------------------------------------------------------

def test_docx_latexit_drawing_vml_footnotes_order_and_cache(tmp_path):
    from mathshuttle import documents

    media = {
        "inline.emf": emf_with_pdf(latexit_pdf(r"\alpha", mode=1)),
        "disp.emf": emf_with_pdf(latexit_pdf(r"\beta^2", mode=0)),
        "vml.emf": emf_with_pdf(latexit_pdf("a &= b \\\\\nc &= d", mode=4)),
        "foot.emf": emf_with_pdf(latexit_pdf(r"\gamma", mode=1)),
        "plain.png": b"\x89PNG\r\n\x1a\n" + b"\x00" * 16,
    }
    rels = [
        ("r1", "image", "media/inline.emf"),
        ("r2", "image", "media/disp.emf"),
        ("r3", "image", "media/vml.emf"),
        ("r4", "image", "media/plain.png"),
    ]
    body = (
        f'<w:p><w:r>{word_drawing("r2", "IntroPic")}</w:r></w:p>'
        '<w:p><w:pPr><w:pStyle w:val="H1"/></w:pPr><w:r><w:t>Method</w:t></w:r></w:p>'
        f'<w:p><w:r><w:t>Use </w:t></w:r><w:r>{word_drawing("r1", "Alpha")}</w:r>'
        f'<w:r><w:t> with </w:t></w:r>{word_omath("n")}<w:r><w:t>.</w:t></w:r></w:p>'
        f'<w:p><w:del w:id="1" w:author="a"><w:r>{word_drawing("r1", "Deleted")}</w:r></w:del>'
        f'<mc:AlternateContent><mc:Choice Requires="wps"><w:r>{word_drawing("r1", "Chosen")}</w:r></mc:Choice>'
        f'<mc:Fallback><w:r>{word_vml_pict("r1", "Fallback")}</w:r></mc:Fallback></mc:AlternateContent></w:p>'
        f'<w:p><w:r>{word_vml_pict("r3", "LegacyVML")}</w:r><w:r>{word_drawing("r4", "Photo")}</w:r></w:p>'
        '<w:p><w:r><w:pict><o:OLEObject ProgID="Equation.DSMT4"/></w:pict></w:r></w:p>'
    )
    footnotes = ('<w:footnote w:type="separator" w:id="-1"><w:p/></w:footnote>'
                 f'<w:footnote w:id="1"><w:p><w:r>{word_drawing("rf1", "FootPic")}</w:r></w:p></w:footnote>')
    fn_rels = [("rf1", "image", "media/foot.emf")]
    path = build_docx(tmp_path, body, rels, media, footnotes=footnotes, footnote_rels=fn_rels)

    with patch.object(documents, "_latexit_document", wraps=documents._latexit_document) as decode:
        result = read_document(path)

    got = [(f.equation.tex, f.equation.display, f.where) for f in result.found]
    assert got[0] == (r"\beta^2", True, "(before the first heading) (LaTeXiT)")
    assert got[1] == (r"\alpha", False, "Method (LaTeXiT)")
    assert result.found[1].context == f"Use {MARK} with \u2026."
    assert got[2] == ("n", False, "Method")
    assert got[3] == (r"\alpha", False, "Method (LaTeXiT)")
    assert got[4][1] is True and got[4][0].startswith(r"\begin{align*}") and got[4][2] == "Method (LaTeXiT)"
    assert got[5] == (r"\gamma", False, "footnote 1 (LaTeXiT)")
    assert len(got) == 6
    # inline.emf is referenced twice in active content; 4 distinct EMF parts decoded once each (plain.png skipped).
    assert decode.call_count == 4
    assert any("5 LaTeXiT pictures" in n for n in result.notes)
    assert any("1 Equation Editor 3.0 / MathType" in n for n in result.notes)


# ---- Text-only pictures and missing \input notes -------------------------------------------------

def test_text_only_pictures_and_missing_input_notes(tmp_path):
    ig_text = r"\documentclass{article}\begin{document}masks\end{document}"
    ig_input_text = (
        "\\documentclass{article}\n"
        "\\input{C:/Users/author/my_latex_packages.tex}\n"
        "\\begin{document}\n"
        "\\begin{minipage}{12em}\n"
        "\\centering\n"
        "Write your equations using \\blue{\\LaTeX} in PowerPoint\n"
        "\\end{minipage}\n"
        "\\end{document}"
    )
    ig_input_eq = (
        "\\documentclass{article}\n"
        "\\input{C:/Users/author/macros.tex}\n"
        "\\begin{document}\n$x + 1$\n\\end{document}"
    )
    ig_broken = r"\documentclass{article}\begin{document}\begin{align*} x\end{document}"
    ig_empty = "% comment only\n"

    media = {
        "lit_text.emf": emf_with_pdf(latexit_pdf("Plain heading without maths", mode=2)),
        "lit_empty.emf": emf_with_pdf(latexit_pdf("% just a comment", mode=4)),
    }
    rels = [("r1", "image", "../media/lit_text.emf"), ("r2", "image", "../media/lit_empty.emf")]
    tags = [
        {"LATEXADDIN": ig_text},
        {"LATEXADDIN": ig_input_text},
        {"LATEXADDIN": ig_input_eq},
        {"LATEXADDIN": ig_broken},
        {"LATEXADDIN": ig_empty},
    ]
    slide = (
        pic_shape("MaskPic", "r1", tag=1)
        + pic_shape("MiniPic", "r1", tag=2)
        + pic_shape("EqInputPic", "r1", tag=3)
        + pic_shape("BrokenPic", "r1", tag=4)
        + pic_shape("EmptyPic", "r1", tag=5)
        + pic_shape("LaTeXiTText", "r1")
        + pic_shape("LaTeXiTEmpty", "r2")
    )
    result = read_document(build_pptx(tmp_path, [(slide, rels, tags)], media))

    assert [f.equation.tex for f in result.found] == ["x + 1"]

    def notes_for(name):
        return [n for n in result.notes if name in n]

    # Text-only pictures report "text, no equation", not "could not read the LaTeX".
    mask_notes = notes_for("MaskPic")
    assert mask_notes == ["slide 1 (IguanaTeX) MaskPic: text, no equation"]

    lit_text_notes = notes_for("LaTeXiTText")
    assert lit_text_notes == ["slide 1 (LaTeXiT) LaTeXiTText: text, no equation"]

    # Text-only picture with missing \input: ONE note in plain words, no raw pandoc warning.
    mini_notes = notes_for("MiniPic")
    assert len(mini_notes) == 1
    assert "text, no equation" in mini_notes[0]
    assert r"its \input file C:/Users/author/my_latex_packages.tex was not read" in mini_notes[0]
    assert "Could not load include file" not in mini_notes[0]
    assert "could not read the LaTeX" not in mini_notes[0]

    # Picture with equation + missing \input: plain words warning, no raw pandoc warning.
    eq_in_notes = notes_for("EqInputPic")
    assert eq_in_notes == [r"slide 1 (IguanaTeX) EqInputPic: its \input file C:/Users/author/macros.tex was not read"]

    # Real failures stay as "could not read the LaTeX: ...".
    assert any("could not read the LaTeX:" in n for n in notes_for("BrokenPic"))
    assert any("could not read the LaTeX:" in n for n in notes_for("EmptyPic"))
    assert any("could not read the LaTeX:" in n for n in notes_for("LaTeXiTEmpty"))


def test_docx_text_only_latexit_picture_reports_text_note(tmp_path):
    media = {"txt.emf": emf_with_pdf(latexit_pdf("Just a label", mode=2))}
    rels = [("r1", "image", "media/txt.emf")]
    body = ('<w:p><w:pPr><w:pStyle w:val="H1"/></w:pPr><w:r><w:t>Results</w:t></w:r></w:p>'
            f'<w:p><w:r>{word_drawing("r1", "LabelPic")}</w:r></w:p>')
    result = read_document(build_docx(tmp_path, body, rels, media))
    assert result.found == []
    assert "Results (LaTeXiT) LabelPic: text, no equation" in result.notes
    assert any("1 LaTeXiT picture" in n for n in result.notes)


def test_boxed_maths_that_pandoc_drops_is_not_called_text(tmp_path):
    # pandoc drops \fbox{...} with its maths; the picture has maths, so it is a failed read, not text
    boxed = r"\documentclass{article}\begin{document}Answer: \fbox{$x=2$}\end{document}"
    media = {"boxed.emf": emf_with_pdf(latexit_pdf(r"Answer: \fbox{$x=2$}", mode=2))}
    rels = [("r1", "image", "../media/boxed.emf")]
    slide = pic_shape("IgBoxed", "r1", tag=1) + pic_shape("LitBoxed", "r1")
    result = read_document(build_pptx(tmp_path, [(slide, rels, [{"LATEXADDIN": boxed}])], media))
    for name in ("IgBoxed", "LitBoxed"):
        notes = [n for n in result.notes if name in n]
        assert notes and all("text, no equation" not in n for n in notes), notes
        assert any("could not read the LaTeX" in n for n in notes), notes
