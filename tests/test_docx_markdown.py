"""Word passages through the public Markdown command, including real Word revisions."""
import json
import re
import time
import zipfile
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

from mathshuttle.__main__ import main
from mathshuttle import documents, pandoc_engine
from mathshuttle.markdown import docx_to_markdown
from mathshuttle.pandoc_engine import _collect_math, _omml_docx, _run
from mathshuttle.wordexport import document_to_word, passage_to_word
from mathshuttle.wordmath import M, W

FIX = Path(__file__).parent / "fixtures"


def command(path, capsys, *options):
    assert main(["markdown", str(path), *map(str, options)]) == 0
    return capsys.readouterr()


def rewrite(src, dest, edit):
    with zipfile.ZipFile(src) as before, zipfile.ZipFile(dest, "w") as after:
        for entry in before.infolist():
            data = before.read(entry)
            if entry.filename == "word/document.xml":
                root = ET.fromstring(data)
                edit(root)
                data = ET.tostring(root, encoding="utf-8")
            after.writestr(entry, data)


@pytest.mark.parametrize("name,changed", [("exported", ""), ("returned-edits", "gradient"),
                                          ("returned-deleted-comment", "energy")])
def test_word_revisions_and_numbered_rows(name, changed, capsys):
    result = command(FIX / "word_roundtrip" / (name + ".docx"), capsys)
    text = result.out
    assert not result.err
    assert text.index("# Model") < text.index("The loss is") < text.index("and its gradient") < text.index("# Bounds")
    assert text.index("For all $") < text.index("and finally") < text.index("which ends the section.")
    assert "Should this be" not in text and "_MSEq" not in text and r"\#" not in text
    assert r"\tag{1}" in text and r"\tag{2}" in text
    assert (r"\frac{4}{N}" in text) == (changed == "gradient")
    assert (r"\tag{5}" in text) == (changed != "energy")
    if changed == "gradient":
        assert "a=b-c" in text.replace(" ", "")
        assert re.search(r"x\^\{?2\}? \+ y\^\{?2", text)
    else:
        assert r"\begin{align*}" in text
        assert re.search(r"b \+ c\s*\\tag\{3\}", text)
        assert re.search(r"e \+ f\s*\\tag\{4\}", text)
    if changed == "energy":
        assert re.search(r"a\^\{?2\}? \+ b\^\{?2", text)


def test_whole_file_source_recovery_and_word_edit(tmp_path, capsys):
    paper, sent = tmp_path / "paper.tex", tmp_path / "sent.docx"
    paper.write_text(r"""\documentclass{article}
\newcommand{\RR}{\mathbb{R}}
\begin{document}
First \(x  \in \RR\). Next $y\in\RR$.
\begin{equation} v  = x + 1 \label{eq:one} \end{equation}
\end{document}""", encoding="utf-8")
    document_to_word(str(paper), str(sent))
    edited = tmp_path / "edited.docx"

    def change(root):
        t = next(t for t in root.iter(M + "t") if t.text == "y")
        t.text = "z"

    rewrite(sent, edited, change)
    out = tmp_path / "draft.md"
    result = command(edited, capsys, "-o", out)
    assert not result.out and not result.err
    text = out.read_bytes().decode("utf-8")
    assert r"First $x  \in \RR$" in text
    assert re.search(r"\$z\s*\\in\s*\\mathbb\{R\}\$", text)
    assert r"v  = x + 1" in text and r"\tag{1}" in text
    assert r"\label" not in text and r"\begin{equation}" not in text


def test_prose_lists_table_link_note_and_dollars(tmp_path, capsys):
    paper, docx = tmp_path / "paper.md", tmp_path / "paper.docx"
    paper.write_text(r"""# Budget

**Bold** and *italic*, [link](https://example.org/a). Pay \$5 to \$8 for $x$.[^n]

1. First
    - Nested $y$
2. Last

| Key | Value |
|-----|-------|
| A   | $z$   |

[^n]: The note has $q$.
""", encoding="utf-8")
    document_to_word(str(paper), str(docx))
    result = command(docx, capsys)
    text = result.out
    assert not result.err
    assert "# Budget" in text and "**Bold**" in text and "*italic*" in text
    assert "[link](https://example.org/a)" in text and r"Pay \$5 to \$8 for $x$." in text
    assert re.search(r"1\.\s+First\n\s+[-*]\s+Nested \$y\$\n2\.\s+Last", text)
    assert re.search(r"\|\s*A\s*\|\s*\$z\$\s*\|", text)
    assert text.count("$q$") == 1 and re.search(r"\[\^[^\]]+\]:\s+The note has \$q\$", text)


def test_real_word_edits_with_current_source_records(tmp_path, capsys):
    # The captured Word files predate source keys. Use the current records for that same paper.
    returned = tmp_path / "returned.docx"
    sent = tmp_path / "sent.docx"
    document_to_word(str(FIX / "word_roundtrip/paper.tex"), str(sent))
    with zipfile.ZipFile(sent) as source, zipfile.ZipFile(FIX / "word_roundtrip/returned-edits.docx") as edited:
        with zipfile.ZipFile(returned, "w") as out:
            for entry in edited.infolist():
                data = source.read(entry.filename) if entry.filename == "customXml/item1.xml" else edited.read(entry)
                out.writestr(entry, data)
    result = command(returned, capsys)
    assert not result.err and r"$x \in \R^n$" in result.out
    assert r"\frac{1}{N} \sum_{i=1}^{N}" in result.out and r"\frac{4}{N}" in result.out
    assert r"E = m c^2 \tag{5}" in result.out


def test_older_source_records_preserve_spelling_and_control_word_edits(tmp_path):
    paper, docx, old = (tmp_path / n for n in ("source.tex", "new.docx", "old.docx"))
    paper.write_text(r"""First $S_0 \rightarrow S_n$. Compare $\sin h$ and $\sinh$.
Use $\mathrm{ABC}_t$ and
\begin{align} a_i &= b_i & c_i &= d_i \end{align}""", encoding="utf-8")
    document_to_word(str(paper), str(docx))
    with zipfile.ZipFile(docx) as src, zipfile.ZipFile(old, "w") as dst:
        for item in src.infolist():
            data = src.read(item)
            if item.filename == "customXml/item1.xml":
                root = ET.fromstring(data)
                del root.attrib["files"]
                for eq in root:
                    eq.set("key", eq.get("key").replace(" ", ""))
                # The early writer grouped an upright base and flattened single-row arrays.
                root[3].set("key", r"{\mathrm{ABC}}_{t}")
                root[4].set("key", r"a_{i}=b_{i}c_{i}=d_{i}")
                data = ET.tostring(root)
            dst.writestr(item, data)

    def edit(root):
        _, first, second, *_ = root.iter(M + "oMath")
        first[:] = list(second)

    rewrite(old, docx, edit)
    text, _ = docx_to_markdown(docx)
    assert r"$S_0 \rightarrow S_n$" in text
    assert text.count(r"$\sinh$") == 2
    assert r"$\mathrm{ABC}_t$" in text
    assert r"a_i &= b_i & c_i &= d_i" in text


def test_bookmark_at_start_of_list_does_not_turn_math_into_code(tmp_path):
    source, path = tmp_path / "list.docx", tmp_path / "edited.docx"
    source.write_bytes(_run(["-f", "markdown", "-t", "docx", "-o", "-"],
                            b"1. []{#step} The first term $x$\n2. The second term\n")[0])

    def display(root):
        p = next(root.iter(W + "p"))
        eq = p.find(M + "oMath")
        p.remove(eq)
        ET.SubElement(p, M + "oMathPara").append(eq)

    rewrite(source, path, display)
    text, _ = docx_to_markdown(path)
    ast, _ = _run(["-f", "gfm+tex_math_dollars", "-t", "json"], text.encode("utf-8"))
    maths = []
    _collect_math(json.loads(ast)["blocks"], maths)
    assert len(maths) == 1 and maths[0].tex == "x" and maths[0].display


def test_heading_link_and_image_alt_text(tmp_path, capsys):
    path = tmp_path / "heading.docx"
    path.write_bytes(_run(["-f", "markdown", "-t", "docx", "-o", "-"],
                          b"# Loss $x$ {#loss}\n\n[Jump](#loss). See ![my plot](docs/images/window.png).")[0])
    result = command(path, capsys)
    assert not result.err and re.search(r"# Loss \$x\$", result.out) and "See my plot." in result.out
    target = re.search(r"\[Jump\]\(#([^)]+)\)", result.out)[1]
    assert target == "loss-x" and "{#" not in result.out


def test_unsupported_math_stays_in_place_among_accepted_text(tmp_path, capsys):
    path = tmp_path / "broken-equation.docx"
    broken = "<m:oMath><m:unknown><m:r><m:t>lost</m:t></m:r></m:unknown></m:oMath>"
    deleted = "<m:oMath><m:r><w:del><m:t>gone</m:t></w:del></m:r></m:oMath>"
    path.write_bytes(_omml_docx([
        '<w:r><w:t>before</w:t></w:r><w:del><w:r><w:delText>old</w:delText></w:r></w:del>'
        + broken + deleted + '<w:moveFrom><w:r><w:t>away</w:t></w:r></w:moveFrom>'
        '<w:moveTo><w:r><w:t>after</w:t></w:r></w:moveTo>',
        '<m:oMath><m:r><m:t>x</m:t></m:r></m:oMath>']))
    result = command(path, capsys)
    assert result.out.index("before") < result.out.index("lost") < result.out.index("after") < result.out.index("$x$")
    assert all(word not in result.out for word in ("gone", "old", "away"))
    assert "warning" in result.err.lower() and "equation" in result.err.lower()


def test_consecutive_displays_and_deleted_paragraph_mark(tmp_path, capsys):
    eq = "<m:oMath><m:r><m:t>x</m:t></m:r></m:oMath>"
    path = tmp_path / "displays.docx"
    path.write_bytes(_omml_docx([
        '<w:pPr><w:rPr><w:del/></w:rPr></w:pPr><w:r><w:t>Start </w:t></w:r>',
        '<w:r><w:t>here</w:t></w:r><m:oMathPara>' + eq * 2 + '</m:oMathPara><w:r><w:t>End</w:t></w:r>']))
    result = command(path, capsys)
    assert re.split(r"\n\s*\n", result.out.strip()) == ["Start here", "$$x$$", "$$x$$", "End"]


def test_deleted_shell_and_legacy_object(tmp_path, capsys):
    path = tmp_path / "old-editor.docx"
    gone = "<m:r><w:del><w:delText>y</w:delText></w:del></m:r>"
    path.write_bytes(_omml_docx([
        "<m:oMath><m:f><m:num>" + gone + "</m:num><m:den>" + gone + "</m:den></m:f></m:oMath>",
        '<w:r><w:object><o:OLEObject xmlns:o="urn:schemas-microsoft-com:office:office" '
        'ProgID="Equation.3"/></w:object></w:r>']))
    result = command(path, capsys)
    assert "$" not in result.out
    assert "Equation Editor" in result.out and "Equation Editor" in result.err
    assert result.err.lower().count("warning") == 1


def test_complex_table_keeps_math_as_latex(tmp_path):
    path = tmp_path / "table.docx"
    path.write_bytes(_omml_docx([
        '</w:p><w:tbl><w:tr><w:tc><w:p><w:r><w:t>First</w:t></w:r></w:p>'
        '<w:p><m:oMath><m:r><m:t>x</m:t></m:r></m:oMath></w:p></w:tc></w:tr></w:tbl><w:p>']))
    text, warnings = docx_to_markdown(path)
    assert not warnings and text.index("First") < text.index("$x$")


def test_readable_main_story_in_a_partial_package(tmp_path, capsys):
    path = tmp_path / "partial.docx"
    with zipfile.ZipFile(FIX / "documents/sample.docx") as source, zipfile.ZipFile(path, "w") as target:
        target.writestr("word/document.xml", source.read("word/document.xml"))
    result = command(path, capsys)
    assert "The loss uses $" in result.out and r"\mathrm{OOD}" in result.out


def test_table_with_vertical_bars_survives_github_markdown(tmp_path):
    path = tmp_path / "bars.docx"
    path.write_bytes(_run(["-f", "markdown", "-t", "docx", "-o", "-"],
                          b"| Absolute | Next |\n|---|---|\n| $|x|$ | $y$ |\n| $P(A|B)$ | $\\|v\\|$ |\n")[0])
    text, warnings = docx_to_markdown(path)
    maths = []
    ast, _ = _run(["-f", "gfm+tex_math_dollars", "-t", "json"], text.encode("utf-8"))
    blocks = json.loads(ast)["blocks"]
    assert not warnings and [b["t"] for b in blocks] == ["Table"]
    _collect_math(blocks, maths)
    assert [eq.tex for eq in maths[:3]] == ["|x|", "y", "P(A|B)"]
    assert len(maths) == 4 and re.fullmatch(r"\\Vert\s+v\s*\\Vert", maths[3].tex)


def test_table_with_a_bar_in_code_survives_github_markdown(tmp_path):
    path = tmp_path / "code.docx"
    path.write_bytes(_run(["-f", "markdown", "-t", "docx", "-o", "-"],
                          b"| Code | Maths |\n|---|---|\n| `a | b` | $a \\lor b$ |\n| `x\\|y` | $p$ |\n")[0])
    text, warnings = docx_to_markdown(path)
    ast, _ = _run(["-f", "gfm+tex_math_dollars", "-t", "json"], text.encode("utf-8"))
    blocks, maths = json.loads(ast)["blocks"], []
    _collect_math(blocks, maths)
    assert not warnings and [eq.tex for eq in maths] == [r"a \vee b", "p"]
    codes = re.findall(r"'t': 'Code', 'c': \[\['', \[\], \[\]\], '((?:[^'\\]|\\.)*)'", str(blocks))
    assert codes == ["a | b", r"x\\|y"]


def test_title_on_two_paragraphs_keeps_both_lines(tmp_path):
    path = tmp_path / "titles.docx"
    path.write_bytes(_run(["-f", "markdown", "-t", "docx", "-o", "-"], (
        '::: {custom-style="Title"}\nDepartment of Physics\n\nFinal Exam\n:::\n\nShow $x$.\n\n'
        '::: {custom-style="Title"}\nAppendix\n:::\n').encode("utf-8"))[0])
    text, _ = docx_to_markdown(path)
    assert text.index("Department of Physics") < text.index("Final Exam") < text.index("Show $x$.")
    assert text.index("Show $x$.") < text.index("Appendix")


def test_titles_in_content_controls_and_text_boxes(tmp_path):
    base = tmp_path / "base.docx"
    base.write_bytes(_run(["-f", "markdown", "-t", "docx", "-o", "-"], b"x\n")[0])

    def make(name, body_xml):
        out = tmp_path / (name + ".docx")
        with zipfile.ZipFile(base) as src, zipfile.ZipFile(out, "w") as dst:
            for item in src.infolist():
                data = src.read(item)
                if item.filename == "word/document.xml":
                    xml = data.decode("utf-8")
                    xml = xml[:xml.index("<w:body>")] + "<w:body>" + body_xml + "</w:body></w:document>"
                    data = xml.encode("utf-8")
                dst.writestr(item, data)
        return docx_to_markdown(out)[0]

    def p(text, style=None):
        ppr = f'<w:pPr><w:pStyle w:val="{style}"/></w:pPr>' if style else ""
        return f"<w:p>{ppr}<w:r><w:t>{text}</w:t></w:r></w:p>"

    sdt = lambda inner: f"<w:sdt><w:sdtContent>{inner}</w:sdtContent></w:sdt>"
    box = lambda inner: f"<w:p><w:r><w:drawing><w:txbxContent>{inner}</w:txbxContent></w:drawing></w:r></w:p>"

    # sdt(Title) then Title, and the reverse: joined in document order
    t1 = make("sdt_then_title", sdt(p("Cover title", "Title")) + p("Paper title", "Title"))
    assert t1.count("Cover title") == 1 and t1.count("Paper title") == 1
    assert t1.index("Cover title") < t1.index("Paper title") and t1.startswith("# ")

    t2 = make("title_then_sdt", p("Paper title", "Title") + sdt(p("Cover title", "Title")))
    assert t2.count("Paper title") == 1 and t2.count("Cover title") == 1
    assert t2.index("Paper title") < t2.index("Cover title") and t2.startswith("# ")

    # Three Title paragraphs in one sdt (with nesting), and two Subtitles with one in an sdt
    t3 = make("three_and_sub",
              sdt(p("Line A", "Title") + sdt(p("Line B", "Title")) + p("Line C", "Title"))
              + p("Sub one", "Subtitle") + sdt(p("Sub two", "Subtitle")) + p("Body"))
    assert [t3.count(s) for s in ("Line A", "Line B", "Line C", "Sub one", "Sub two")] == [1] * 5
    assert t3.index("Line A") < t3.index("Line B") < t3.index("Line C") < t3.index("Sub one") < t3.index("Sub two")

    # Title in a text box (inside an sdt) then Title, and reverse: both kept, never joined across the box
    t4 = make("box_then_title", sdt(box(p("Box title", "Title"))) + p("Paper title", "Title"))
    assert t4.count("Box title") == 1 and t4.count("Paper title") == 1
    assert t4.index("Box title") < t4.index("Paper title")
    assert "# Box title" in t4 and "\n\nPaper title" in t4

    t5 = make("title_then_box", p("Paper title", "Title") + box(p("Box title", "Title")))
    assert t5.count("Paper title") == 1 and t5.count("Box title") == 1
    assert t5.index("Paper title") < t5.index("Box title")
    assert "# Paper title" in t5 and "\n\nBox title" in t5

    # Table cell Title stays untouched
    t6 = make("table_title",
              p("Main title", "Title") + "<w:tbl><w:tr><w:tc>" + p("Cell title", "Title") + "</w:tc></w:tr></w:tbl>")
    assert "# Main title" in t6 and "Cell title" in t6



def test_a_line_of_a_formula_is_no_heading_or_list_on_github(tmp_path):
    """GitHub reads the lines of a paragraph before its maths: `=` alone underlines a heading."""
    source, docx = tmp_path / "paper.tex", tmp_path / "paper.docx"
    source.write_text("""\\documentclass{article}\\begin{document}
\\begin{equation}
v
=
\\frac{a}{b}
\\end{equation}
\\[ c
  + d % note
% more
- e
\\]
\\[ f
> 0 \\]
\\[ g
-h
    - i \\]
In a line $j
- k$ too.
\\end{document}""", encoding="utf-8")
    document_to_word(str(source), str(docx))
    text, _ = docx_to_markdown(str(docx))
    blocks = json.loads(_run(["-f", "gfm+tex_math_dollars", "-t", "json"], text.encode("utf-8"))[0])["blocks"]
    assert {b["t"] for b in blocks} == {"Para"}
    found = []
    _collect_math(blocks, found)
    assert [re.sub(r"\s+", " ", eq.tex).strip() for eq in found] == [
        r"v = \frac{a}{b} \tag{1}", "c + d - e", "f > 0", "g -h - i", "j - k"]
    assert "g\n-h\n    - i" in text  # as written where Markdown sees nothing in the line


def test_merged_table_and_nested_table(tmp_path):
    html = (b'<table><thead><tr><th colspan="2">Summary</th></tr></thead>'
            b'<tbody><tr><td>Item</td><td><math><mi>y</mi></math></td></tr></tbody></table>')
    path = tmp_path / "merged.docx"
    path.write_bytes(_run(["-f", "html", "-t", "docx", "-o", "-"], html)[0])
    text, _ = docx_to_markdown(path)
    assert text.startswith("|") and "Summary" in text and "$y$" in text
    nested = b"<table><tr><td><p>Start</p>" + html + b"</td></tr></table>"
    path.write_bytes(_run(["-f", "html", "-t", "docx", "-o", "-"], nested)[0])
    text, notes = docx_to_markdown(path)
    assert notes and text.index("Start") < text.index("Summary") < text.index("$y$")


def test_number_on_its_own_row_and_direct_display_number(tmp_path, capsys):
    path = tmp_path / "numbers.docx"
    row = "<m:e><m:r><m:t>%s</m:t></m:r></m:e>"
    array = "<m:eqArr>" + row % "a&amp;=b" + row % "c&amp;=d#(7)" + "</m:eqArr>"
    direct = "<m:r><m:t>x#(App.</m:t></m:r><m:r><m:t>2)</m:t></m:r>"
    path.write_bytes(_omml_docx(["<m:oMathPara><m:oMath>" + body + "</m:oMath></m:oMathPara>"
                                 for body in (array, direct)]))
    result = command(path, capsys)
    assert "#" not in result.out and r"\tag{App.2}" in result.out
    assert re.search(r"d\s*\\tag\{7\}", result.out)


def test_same_file_is_safe(tmp_path, capsys):
    path = tmp_path / "notes.docx"
    data = _omml_docx(["<w:r><w:t>Keep this</w:t></w:r>"])
    path.write_bytes(data)
    assert main(["markdown", str(path), "-o", str(path)]) == 1
    assert capsys.readouterr().err and path.read_bytes() == data


def test_passage_recall(tmp_path):
    passage = tmp_path / "notes.docx"
    passage_to_word("First $u  +  1$, then $u+1$.", str(passage))
    assert "First $u  +  1$, then $u+1$." in docx_to_markdown(passage)[0]


def test_equation_list_recall(tmp_path):
    paper, equations = tmp_path / "source.tex", tmp_path / "list.docx"
    paper.write_text(r"\newcommand{\Reals}{\mathbb{R}}" "\n" r"Take $x  \in \Reals$.", encoding="utf-8")
    documents.write_docx(documents.read_document(str(paper)), str(equations))
    assert r"$x  \in \Reals$" in docx_to_markdown(equations)[0]


def test_recall_does_not_give_a_variable_an_earlier_macro_equation(tmp_path):
    text = r"\newcommand{\N}{\mathbb{N}}" "\n\n" r"Let $n \in \N$. We proceed by induction on $n$."
    passage, notes, listing = tmp_path / "passage.docx", tmp_path / "notes.md", tmp_path / "list.docx"
    passage_to_word(text, str(passage))
    assert r"Let $n \in \N$. We proceed by induction on $n$." in docx_to_markdown(passage)[0]
    notes.write_text(text, encoding="utf-8")
    document_to_word(str(notes), str(tmp_path / "notes.docx"))
    assert r"Let $n \in \N$. We proceed by induction on $n$." in docx_to_markdown(tmp_path / "notes.docx")[0]
    found = documents.read_document(str(notes)).found
    assert [f.source_tex for f in found] == [r"n \in \N", "n"]
    documents.write_docx(documents.read_document(str(notes)), str(listing))
    assert re.findall(r"\$+([^$]+)\$+", docx_to_markdown(listing)[0]) == [r"n \in \N", "n"]


def test_raw_latex_environments_in_markdown_keep_macro_spelling(tmp_path):
    body = (
        "# Notes\n\n"
        "\\newcommand{\\R}{\\mathbb{R}}\n\n"
        "\\begin{align}\n  a &= b + c \\\\\n    &= \\R d\n\\end{align}\n\n"
        "\\begin{align*}\n  p &= \\R q\n\\end{align*}\n\n"
        "\\begin{equation}\n  u = \\R v\n\\end{equation}\n\n"
        "\\begin{gather}\n  w = \\R z\n\\end{gather}\n\n"
        "and $x \\in \\R d$.\n"
    )
    md, docx, passage, listing = (tmp_path / n for n in ("paper.md", "paper.docx", "passage.docx", "list.docx"))
    md.write_text(body, encoding="utf-8")
    document_to_word(str(md), str(docx))
    back, notes = docx_to_markdown(docx)
    assert not notes and r"\mathbb{R}" not in back
    assert back.count(r"\R") == 5

    # Passage and equation-list exports of the same text keep the macro spelling too.
    passage_to_word(body, str(passage))
    pback, pnotes = docx_to_markdown(passage)
    assert not pnotes and r"\mathbb{R}" not in pback and pback.count(r"\R") == 5

    documents.write_docx(documents.read_document(str(md)), str(listing))
    lback, lnotes = docx_to_markdown(listing)
    assert not lnotes and r"\mathbb{R}" not in lback and lback.count(r"\R") == 5

    # YAML header-includes definition.
    ym, ydocx = tmp_path / "yaml.md", tmp_path / "yaml.docx"
    ym.write_text("---\nheader-includes:\n  - |\n    \\newcommand{\\R}{\\mathbb{R}}\n---\n\n"
                  "\\begin{align}\n  a &= \\R d\n\\end{align}\n\nand $x \\in \\R d$.\n", encoding="utf-8")
    document_to_word(str(ym), str(ydocx))
    yback, ynotes = docx_to_markdown(ydocx)
    assert not ynotes and r"\mathbb{R}" not in yback and yback.count(r"\R") == 2

    # Regular markdown_maths / read_markdown keeps the expanded reading (no cache clash).
    assert all(r"\mathbb{R}" in eq.tex for eq in pandoc_engine.read_markdown(body))


def test_raw_latex_macro_edge_cases_in_markdown(tmp_path):
    # \renewcommand between two aligns, shorthand \be...\ee in raw TeX, \input definitions,
    # and a macro defined in the same raw block as the align.
    (tmp_path / "defs.tex").write_text("\\newcommand{\\Dom}{\\mathcal{D}}\n", encoding="utf-8")
    md, docx = tmp_path / "edges.md", tmp_path / "edges.docx"
    md.write_text(
        "\\input{defs}\n\n"
        "\\newcommand{\\R}{\\mathbb{R}}\n\n"
        "\\begin{align}\n  a &= \\R x\n\\end{align}\n\n"
        "\\renewcommand{\\R}{\\mathcal{R}}\n\n"
        "\\begin{align}\n  b &= \\R y\n\\end{align}\n\n"
        "\\newcommand{\\be}{\\begin{equation}}\n"
        "\\newcommand{\\ee}{\\end{equation}}\n\n"
        "\\begin{center}\n\\be\n  u = 1\n\\ee\n\\end{center}\n\n"
        "and $v = 2$.\n\n"
        "\\begin{align}\n  c &= \\Dom z\n\\end{align}\n\n"
        "\\newcommand{\\K}{\\mathbb{K}}\n"
        "\\begin{align}\n  d &= \\K w\n\\end{align}\n",
        encoding="utf-8",
    )
    document_to_word(str(md), str(docx))
    back, notes = docx_to_markdown(docx)
    assert not notes
    assert re.search(r"a\s*&=\s*(?:\\R|\\mathbb\{R\})\s*x", back)
    assert re.search(r"b\s*&=\s*(?:\\R|\\mathcal\{R\})\s*y", back)
    assert "u = 1" in back and "$v = 2$" in back
    assert re.search(r"c\s*&=\s*(?:\\Dom|\\mathcal\{D\})\s*z", back)
    assert re.search(r"d\s*&=\s*(?:\\K|\\mathbb\{K\})\s*w", back)
    # The two aligns around \renewcommand still hold distinct maths in Word.
    word_eqs = [f.equation.tex for f in documents.read_docx(str(docx)).found]
    assert any(r"\mathbb{R}" in t and "x" in t for t in word_eqs)
    assert any(r"\mathcal{R}" in t and "y" in t for t in word_eqs)



@pytest.mark.parametrize("text,expected", [
    # another kind of equation (a matrix from a macro) stops the pairing by position
    (r"\newcommand{\N}{\mathbb{N}}" "\n" r"\newcommand{\col}[2]{\begin{pmatrix}#1\\#2\end{pmatrix}}" "\n\n"
     r"Let $n \in \N$. We proceed by induction on $n$. Start with $\col{1}{0}$.",
     [r"n \in \N", "n", r"\col{1}{0}"]),
    # a macro in the prose makes an equation of its own
    (r"\newcommand{\N}{\mathbb{N}}" "\n" r"\newcommand{\R}{\ensuremath{\mathbb{R}}}" "\n\n"
     r"Work over \R{}. Let $n \in \N$. We proceed by induction on $n$.",
     [r"\mathbb{R}", r"n \in \mathbb{N}", "n"]),
    (r"\DeclareMathOperator{\tr}{tr}" "\n" r"\def\eps{\varepsilon}" "\n\n" r"Take $\tr(A) \le \eps$ and $\eps$.",
     [r"\tr(A) \le \eps", r"\eps"]),
])
def test_recalled_sources_expand_to_their_equations(tmp_path, text, expected):
    passage = tmp_path / "passage.docx"
    passage_to_word(text, str(passage), pictures=False)
    assert re.findall(r"\$([^$]+)\$", docx_to_markdown(passage)[0]) == expected


def test_recall_check_reads_the_definitions_as_the_paper_does(tmp_path):
    # macros from an \input file, one built with \makeatletter, and a style file definition pandoc cannot read
    (tmp_path / "macros.tex").write_text(r"\newcommand{\actions}{\mathcal{A}}", encoding="utf-8")
    (tmp_path / "mystyle.sty").write_text("\\def\\maketitlesupplementary\n   {\n   \\newpage\n   \\centering\n   }\n",
                                          encoding="utf-8")
    paper = tmp_path / "paper.tex"
    paper.write_text("\n".join([
        r"\documentclass{article}", r"\usepackage{mystyle}",
        r"\makeatletter", r"\def\eqlabel#1{\global\@namedef{p@#1}{equality}\label{#1}}", r"\makeatother",
        r"\begin{document}", r"\input{macros}", r"Take $i \in \actions$ with",
        r"\begin{align}", r"x &= 1 \eqlabel{eq:x}", r"\end{align}", r"\end{document}"]), encoding="utf-8")
    found = documents.read_document(str(paper)).found
    assert [f.source_tex for f in found] == [r"i \in \actions",
                                             "\\begin{align}\nx &= 1 \\eqlabel{eq:x}\n\\end{align}"]


def test_title_equation_does_not_shift_an_equation_list(tmp_path):
    paper, listing = tmp_path / "same.tex", tmp_path / "list.docx"
    paper.write_text("\n".join([r"\documentclass{article}", r"\newcommand{\R}{\ensuremath{\mathbb{R}}}",
                                r"\title{The equation $x^2+1=0$}", r"\begin{document}", r"\maketitle",
                                r"Choose $a$ and $b$ in $\mathbb{R}$. Is \R{} algebraically closed?",
                                r"\end{document}"]), encoding="utf-8")
    documents.write_docx(documents.read_document(str(paper)), str(listing))
    assert re.findall(r"\$+([^$]+)\$+", docx_to_markdown(listing)[0]) == ["a", "b", r"\mathbb{R}", r"\mathbb{R}"]


def test_recall_check_keeps_the_space_that_ends_a_command(tmp_path):
    # The title and the prose macro shift the pairing by one; `\sin h` and `\sinh` must not pass as one.
    text = "\n".join([r"\documentclass{article}", r"\newcommand{\R}{\ensuremath{\mathbb{R}}}",
                      r"\title{A functional equation for $h$}", r"\begin{document}", r"\maketitle",
                      r"Can $\sin h(x)$ equal $\sinh(x)$ on all of \R{}?", r"\end{document}"])
    paper, passage, listing = tmp_path / "functions.tex", tmp_path / "passage.docx", tmp_path / "list.docx"
    paper.write_text(text, encoding="utf-8")
    passage_to_word(text, str(passage), pictures=False)
    documents.write_docx(documents.read_document(str(paper)), str(listing))
    for path in (passage, listing):
        assert re.findall(r"\$+([^$]+)\$+", docx_to_markdown(path)[0])[:2] == [r"\sin h(x)", r"\sinh(x)"]


def test_picture_equation_from_a_passage(tmp_path, monkeypatch):
    from mathshuttle import preview
    png = Path("docs/images/window.png").resolve()
    monkeypatch.setattr(preview, "render_picture", lambda *a: (str(png), 0.4, 0.2))
    path = tmp_path / "picture.docx"
    passage_to_word(r"Use $\ce{H2O}$ here. Then \[\ce{CO2}\tag{A}\]", str(path))
    text, warnings = docx_to_markdown(path)
    assert r"Use $\ce{H2O}$ here." in text
    assert r"$$\ce{CO2} \tag{A}$$" in text
    assert warnings and "picture" in warnings[0]


def test_picture_equation_on_several_source_lines(tmp_path, monkeypatch):
    from mathshuttle import preview
    png = Path("docs/images/window.png").resolve()
    monkeypatch.setattr(preview, "render_picture", lambda *a: (str(png), 0.4, 0.2))
    path = tmp_path / "picture.docx"
    passage_to_word("Then\n\\[\n\\ce{2H2 + O2 -> 2H2O}\n\\tag{A}\n\\]\nends.", str(path))
    text, warnings = docx_to_markdown(path)
    assert "$$\\ce{2H2 + O2 -> 2H2O} \\tag{A}$$" in text
    assert "begin" not in text and "(A)" not in text and "\\\\" not in text
    assert warnings and "picture" in warnings[0]


def test_text_box_with_alternate_content(tmp_path):
    path = tmp_path / "box.docx"
    path.write_bytes(_omml_docx([
        '<w:r><w:t>Before </w:t></w:r><w:r>'
        '<mc:AlternateContent xmlns:mc="http://schemas.openxmlformats.org/markup-compatibility/2006">'
        '<mc:Choice Requires="wps"><w:drawing><w:txbxContent><w:p><w:r><w:t>Inside </w:t></w:r>'
        '<m:oMath><m:r><m:t>k</m:t></m:r></m:oMath></w:p></w:txbxContent></w:drawing></mc:Choice>'
        '<mc:Fallback><w:r><w:t>duplicate</w:t></w:r></mc:Fallback></mc:AlternateContent></w:r>',
        '<w:r><w:t>After</w:t></w:r>']))
    text, warnings = docx_to_markdown(path)
    assert not warnings and "duplicate" not in text
    assert text.index("Before") < text.index("Inside") < text.index("$k$") < text.index("After")


def test_every_text_box_of_a_group_of_shapes(tmp_path):
    path = tmp_path / "group.docx"
    box = ('<wps:wsp xmlns:wps="http://schemas.microsoft.com/office/word/2010/wordprocessingShape"><wps:txbx>'
           '<w:txbxContent><w:p><w:r><w:t>%s </w:t></w:r><m:oMath><m:r><m:t>%s</m:t></m:r></m:oMath></w:p>'
           '</w:txbxContent></wps:txbx></wps:wsp>')
    path.write_bytes(_omml_docx([
        '<w:r><w:t>Before </w:t></w:r><w:r><w:drawing>'
        '<wpg:wgp xmlns:wpg="http://schemas.microsoft.com/office/word/2010/wordprocessingGroup">'
        + box % ("First", "a") + box % ("Second", "b") + '</wpg:wgp></w:drawing></w:r>',
        '<w:r><w:t>After</w:t></w:r>']))
    text, warnings = docx_to_markdown(path)
    assert not warnings
    assert (text.index("Before") < text.index("First") < text.index("$a$") < text.index("Second")
            < text.index("$b$") < text.index("After"))


def test_incomplete_sum_is_visible_with_a_warning(tmp_path):
    path = tmp_path / "sum.docx"
    path.write_bytes(_omml_docx([
        '<m:oMath><m:nary><m:naryPr><m:chr m:val="&#8721;"/></m:naryPr><m:sub/><m:sup/></m:nary>'
        '<m:r><m:t>q</m:t></m:r></m:oMath>']))
    text, warnings = docx_to_markdown(path)
    assert "q" in text and warnings


def test_figure_caption_and_bare_image(tmp_path):
    path = tmp_path / "fig.docx"
    path.write_bytes(_run(["-f", "markdown", "-t", "docx", "-o", "-"],
                          b"![Mean $x$ by group](docs/images/window.png)\n\nSee ![](docs/images/window.png).")[0])
    def alt(root):
        next(e for e in root.iter() if e.tag.endswith("}docPr")).set("descr", "Two groups")
    out = tmp_path / "alt.docx"
    rewrite(path, out, alt)
    text, warnings = docx_to_markdown(out)
    assert not warnings and "<" not in text and "Two groups" in text
    assert text.count("Mean $x$ by group") == 1
    assert "image" in text and r"\[image\]" not in text


def test_commented_display_adjacent_inline_and_punctuation(tmp_path):
    path = tmp_path / "comments.docx"
    eq = "<m:oMath><m:r><m:t>%s</m:t></m:r></m:oMath>"
    path.write_bytes(_omml_docx([
        '<w:commentRangeStart w:id="0"/>' + eq % "x" + '<w:commentRangeEnd w:id="0"/>'
        '<w:r><w:commentReference w:id="0"/></w:r>',
        eq % "a" + eq % "b", eq % "c" + "<w:r><w:t>\u200b</w:t></w:r>",
        "<w:r><w:t>“Trial”\u2014result…</w:t></w:r>"]))
    text, _ = docx_to_markdown(path)
    assert text.split() == ["$$x$$", "$a$", "$b$", "$c$", "“Trial”\u2014result…"]


def test_deleted_paragraph_mark_across_bookmark(tmp_path):
    path = tmp_path / "join.docx"
    path.write_bytes(_omml_docx([
        '<w:pPr><w:rPr><w:del/></w:rPr></w:pPr><w:r><w:t>Our data</w:t></w:r>'
        '</w:p><w:bookmarkStart w:id="1" w:name="place"/><w:p><w:r><w:t>set grows.</w:t></w:r>'
        '<w:bookmarkEnd w:id="1"/>']))
    assert "Our dataset grows." in docx_to_markdown(path)[0]


def test_title_and_unnumbered_last_row(tmp_path):
    paper, path = tmp_path / "paper.tex", tmp_path / "paper.docx"
    paper.write_text(r"""\documentclass{article}
\title{Title with $x$}
\begin{document}
\maketitle
\begin{align}
a &= b \\
c &= d \notag
\end{align}
\end{document}""", encoding="utf-8")
    document_to_word(str(paper), str(path))
    text, notes = docx_to_markdown(path)
    assert not notes and "# Title with $x$" in text and "_MSEq" not in text
    assert r"\tag{1}" in text and r"\notag" not in text
    assert not re.search(r"\n\s*\n", text.split("$$")[1])


def test_one_unreadable_equation_does_not_split_every_fragment(tmp_path, monkeypatch):
    from unittest.mock import Mock
    path = tmp_path / "one-broken.docx"
    good = '<m:oMath><m:r><m:t>x</m:t></m:r></m:oMath>'
    bad = '<m:oMath><m:unknown><m:r><m:t>bad</m:t></m:r></m:unknown></m:oMath>'
    path.write_bytes(_omml_docx([good] * 15 + [bad] + [good] * 16))
    read = Mock(wraps=documents.read_omml)
    monkeypatch.setattr(documents, "read_omml", read)
    text, notes = docx_to_markdown(path)
    assert len(notes) == 1 and "bad" in text and text.count("$x$") == 31
    assert read.call_count <= 11


def test_tidy_validation_is_batched(tmp_path, monkeypatch):
    from unittest.mock import Mock
    path = tmp_path / "intervals.docx"
    path.write_bytes(_omml_docx(["<m:oMath><m:r><m:t>[0,%s]</m:t></m:r></m:oMath>" % n for n in range(20)]))
    run = Mock(wraps=pandoc_engine._run)
    monkeypatch.setattr(pandoc_engine, "_run", run)
    text, notes = docx_to_markdown(path)
    assert not notes and text.count("[0,") == 20
    assert run.call_count < 8


def test_large_document_performance(tmp_path):
    paper, path = tmp_path / "large.tex", tmp_path / "large.docx"
    lines = [r"\documentclass{article}", r"\newcommand{\R}{\mathbb{R}}", r"\begin{document}"]
    for i in range(1, 151):
        lines.append(rf"Term $x_{{{i}}} \in \R^{{{i}}}$ and $\operatorname{{softmax}}(z_{{{i}}})$ give:")
        lines.append(rf"\begin{{equation}} y_{{{i}}} = \frac{{{i}}}{{N}} \sum_{{k=1}}^{{{i}}} "
                     rf"\alpha_k x_k \label{{eq:b{i}}}\end{{equation}}")
    paper.write_text("\n".join(lines + [r"\end{document}"]), encoding="utf-8")
    document_to_word(str(paper), str(path))
    start = time.perf_counter()
    text, notes = docx_to_markdown(path)
    elapsed = time.perf_counter() - start
    assert not notes and text.count("$") == 1200 and r"\tag{150}" in text
    assert elapsed < 30.0, f"450-equation document took {elapsed:.2f}s"


@pytest.mark.parametrize("data", [None, b"not a ZIP"])
def test_unreadable_input(tmp_path, data, capsys):
    path = tmp_path / "bad.docx"
    if data is not None:
        path.write_bytes(data)
    assert main(["markdown", str(path)]) == 1
    result = capsys.readouterr()
    assert not result.out and "bad.docx" in result.err and "Traceback" not in result.err


def test_blank_equations_in_markdown_export(tmp_path, monkeypatch):
    paper, docx = tmp_path / "blank.tex", tmp_path / "blank.docx"
    paper.write_text(
        "\\documentclass{article}\n\\begin{document}\n"
        "Energy 10$\\,$GeV, tie $~$, wide $\\quad$, tight $\\!$, zero $\\hspace{0pt}$.\n\n"
        "Empty A$ $B and C$\\label{a}$D and E$%x\n$F.\n\n"
        "\\begin{equation}\\label{onlylabel}\\end{equation}\n"
        "\\end{document}\n",
        encoding="utf-8",
    )
    document_to_word(str(paper), str(docx))
    text, warnings = docx_to_markdown(docx)
    assert r"10$\,$GeV" in text and r"$~$" in text and r"$\quad$" in text
    assert r"$\!$" in text and r"$\hspace{0pt}$" in text
    assert "AB" in text and "CD" in text and "EF" in text
    assert len(warnings) == 1 and "[unreadable Word equation (1)]" in text

    # Unrecorded blank equations: space run -> space, zero-width run -> nothing,
    # structure (m:e) -> placeholder+warning, numbered blank -> placeholder+warning.
    raw = tmp_path / "unrecorded.docx"
    raw.write_bytes(_omml_docx([
        "<w:r><w:t>10</w:t></w:r><m:oMath><m:r><m:t>\u2009</m:t></m:r></m:oMath><w:r><w:t>GeV</w:t></w:r>",
        "<w:r><w:t>a</w:t></w:r><m:oMath><m:r><m:t>\u200b</m:t></m:r></m:oMath><w:r><w:t>b</w:t></w:r>",
        "<m:oMath><m:sSup><m:e/><m:sup/></m:sSup></m:oMath>",
        "<m:oMathPara><m:oMath><m:r><m:t>#(2)</m:t></m:r></m:oMath></m:oMathPara>",
    ]))
    raw_text, raw_warnings = docx_to_markdown(raw)
    assert "10 GeV" in raw_text and "ab" in raw_text
    assert len(raw_warnings) == 2 and raw_text.count("unreadable Word equation") == 2 and "(2)" in raw_text

    # Visible equation that could not be read back at export (key="") still gets placeholder+warning.
    real_read = documents._read_fragments

    def fail_x(fragments):
        return [None if any(t.text == "x" for t in f.iter(M + "t")) else v
                for f, v in zip(fragments, real_read(fragments))]

    monkeypatch.setattr(documents, "_read_fragments", fail_x)
    unr_tex, unr_docx = tmp_path / "unr.tex", tmp_path / "unr.docx"
    unr_tex.write_text("\\documentclass{article}\n\\begin{document}\nHere $x$.\n\\end{document}\n", encoding="utf-8")
    document_to_word(str(unr_tex), str(unr_docx))
    unr_text, unr_warnings = docx_to_markdown(unr_docx)
    assert len(unr_warnings) == 1 and "[unreadable Word equation: x]" in unr_text

