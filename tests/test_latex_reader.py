"""What pandoc's LaTeX reader would drop from a paper without a word: an \\abstract{...} command, the lines of
an algorithm, LaTeX3 code it stops at; and the note on what is still left out."""
import os
import sys
import zipfile

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from mathshuttle import compare, markdown, wordmarks  # noqa: E402
from mathshuttle.documents import _for_pandoc, _read_latex_blocks, _with_abstract, _with_inputs, read_document  # noqa: E402
from mathshuttle.wordexport import document_to_word  # noqa: E402

BODY = "\\section{One}\nText $a=b$.\n"


def export(tmp_path, tex, name="paper.tex"):
    """The paper as a Word file and back: (Markdown, notes, records)."""
    source, docx = tmp_path / name, tmp_path / "paper.docx"
    source.write_text(tex, encoding="utf-8")
    notes = document_to_word(str(source), str(docx), pictures=False)
    with zipfile.ZipFile(docx) as z:
        records = wordmarks.manifest(z)
    assert {row.status for row in compare.compare(str(docx), str(source)).rows} <= {"unchanged"}
    return markdown.docx_to_markdown(str(docx))[0], notes, records


def paper(body, preamble="", cls="article"):
    return "\\documentclass{%s}\n%s\n\\begin{document}\n%s\n\\end{document}\n" % (cls, preamble, body)


def test_an_abstract_command_in_the_preamble_is_kept(tmp_path):
    text, notes, records = export(tmp_path, paper(BODY, "\\title{T}\n\\abstract{We show $\\R x$, 50\\% of {it}.}\n"
                                                  "\\newcommand{\\R}{\\mathbb{R}}"))
    assert text.count("We show $\\R x$, 50% of it.") == 1
    assert [r.tex for r in records] == ["$\\R x$", "$a=b$"] and all(r.file for r in records)
    assert not any("Left out" in n for n in notes)


def test_the_five_parts_of_an_astronomy_abstract(tmp_path):
    parts = "\\abstract{Context $c$.}\n{} % no aims\n{Methods $m$.}{Results $r$.}\n{Conclusion $k$.}\n"
    text, _, _ = export(tmp_path, paper(parts + "{\\bf First} words.", cls="aa"))
    assert all(p in text for p in ("Context $c$.", "Methods $m$.", "Results $r$.", "Conclusion $k$."))
    assert "First" in text and "no aims" not in text
    # only that class has five: what follows the command elsewhere is the text's own
    assert _with_abstract("\\abstract{A}{B}") == "\\begin{abstract}A\n\\end{abstract}{B}"


@pytest.mark.parametrize("tex", [
    "\\begin{abstract}A\\end{abstract} \\abstract{B}",
    "\\renewcommand\\abstract{B}",
    "\\def\\abstract{B}",
    "% \\abstract{B}",
    "\\begin{verbatim}\n\\abstract{B}\n\\end{verbatim}",
    "\\abstractname{B}",
    "\\renewcommand{\\abstract}[1]{In short: #1} \\abstract{B}",
])
def test_no_other_abstract_is_touched(tex):
    assert _with_abstract(tex) == tex


ALGORITHM = r"""\begin{algorithm}[t]
\caption{Find $p\in\R$}\label{alg:a}
\begin{algorithmic}[1]
\Require $x>0$
\State $y \gets x$ \Comment{start at $x_0$}
\While{$y > \R$}
  \If{$y = 1$} \State stop at $y_1$
  \ElsIf{$y = 2$} \State \Return $y_2$
  \EndIf
\EndWhile
\end{algorithmic}
\end{algorithm}
"""


@pytest.mark.parametrize("where", ["paper", "input"])
def test_the_lines_of_an_algorithm_are_kept(tmp_path, where):
    if where == "input":
        (tmp_path / "part.tex").write_text(ALGORITHM, encoding="utf-8")
    tex = paper(BODY + (ALGORITHM if where == "paper" else "\\input{part}") + "\nThe end.",
                "\\usepackage{algorithm,algpseudocode}\n\\newcommand{\\R}{\\mathbb{R}}\n"
                "\\renewcommand{\\algorithmicrequire}{\\textbf{Input:}}")
    text, notes, records = export(tmp_path, tex)
    for line in (r"**Algorithm:** Find $p\in\R$", "**Input:** $x>0$", "start at $x_0$", r"**while** $y > \R$ **do**",
                 "**if** $y = 1$ **then**", "stop at $y_1$", "**else** **if** $y = 2$ **then**", "**return** $y_2$",
                 "**end** **if**", "**end** **while**", "The end."):
        assert line in text
    assert len(records) == 10
    assert {r.file for r in records} == ({"paper.tex"} if where == "paper" else {"paper.tex", "part.tex"})
    assert not any("Left out" in n for n in notes)


@pytest.mark.parametrize("condition, shown", [
    ("\\NOT $x \\in S$", "**not** $x \\in S$"),
    ("$x \\in S$", "$x \\in S$"),
    ("$a$ \\AND \\NOT $b$ \\OR \\TRUE", "$a$ **and** **not** $b$ **or** **true**"),
])
def test_a_condition_keeps_its_not(tmp_path, condition, shown):
    lines = "\\WHILE{%s} \\STATE $s$ is set \\ENDWHILE \\REPEAT \\STATE do $t$ \\UNTIL{%s}" % (condition, condition)
    text, _, _ = export(tmp_path, paper("\\begin{algorithmic}[1]%s\\end{algorithmic}" % lines,
                                        "\\usepackage{algorithmic}"))
    assert "**while** %s **do**" % shown in text and "**until** %s\n" % shown in text


@pytest.mark.parametrize("line,shown", [
    ("\\STATE $b \\gets \\NOT b$", "b \\gets \\NOT b"),
    ("\\STATE \\(f \\gets \\TRUE\\)", "f \\gets \\TRUE"),
    ("\\IF{$\\NOT b$}\n\\STATE $s$\n\\ENDIF", "\\NOT b"),
    ("\\FOR{$i = 1 \\TO n$} % cost: $5\n\\STATE $s$ \\AND $t$\n\\ENDFOR", "i = 1 \\TO n"),
])
def test_the_words_in_a_formula_come_back_in_markdown(tmp_path, line, shown):
    text, notes, records = export(tmp_path, paper("\\begin{algorithmic}\n%s\n\\end{algorithmic}" % line,
                                                  "\\usepackage{algorithmic}"))
    assert "$%s$" % shown in text and not notes
    word = shown.split("\\")[-1].split()[0].lower()
    assert "\\mathbf{%s}" % word in records[0].key  # (what the equation in Word says)


def test_the_arguments_of_a_call_are_found_in_the_paper():
    raw, _ = wordmarks.raw_equations(
        "\\begin{algorithmic}\\State \\Call{Solve}{$x$, $n$} and $y \\gets \\Call{f}{x}$\\end{algorithmic}", "latex")
    assert [eq.tex for eq in raw] == ["x", "n", "y \\gets \\Call{f}{x}"]


def test_the_words_of_an_algorithm_are_the_paper_s_and_only_there(tmp_path):
    text, notes, _ = export(tmp_path, paper(
        "\\maketitle\nOutside $u$ \\AND $v$.\n\\begin{algorithmic}\n\\ForAll{$i$}\n\\IfThenElse{$c$}{$d$}{$e$}\n"
        "\\Function{Solve}{$\\R$, $n$}\n\\end{algorithmic}",
        "\\newcommand{\\R}{\\mathbb{R}}\\title{T}\\author{Ann \\AND Bob}\n"
        "\\algrenewcommand\\algorithmicforall{\\textbf{for each}}\n"
        "\\algnewcommand{\\IfThenElse}[3]{\\State \\algorithmicif\\ #1\\ \\algorithmicthen\\ #2\\ \\algorithmicelse\\ #3}"))
    assert "Outside $u$ $v$." in text and "Ann Bob" in text
    assert "**for each** $i$ **do**" in text and "**function** Solve($\\R$, $n$)" in text
    assert "**if**\\ $c$\\ **then**\\ $d$\\ **else**\\ $e$" in text.replace("\u00a0", "\\ ")
    assert not any("already defined" in n for n in notes)


def test_the_upper_case_commands_with_the_template_s_own_package_file(tmp_path):
    (tmp_path / "algorithmic.sty").write_text(  # (as ICML's template has it, cut down)
        "\\newenvironment{algorithmic}[1][0]{\n\\newcommand{\\STATE}{\\ALC@it}\n"
        "\\newcommand{\\IF}[2][default]{\\ALC@it\\algorithmicif\\ ##2\\ \\algorithmicthen}}{}\n", encoding="utf-8")
    text, _, _ = export(tmp_path, paper(
        "\\begin{algorithmic}\n\\STATE $s$ is set\n\\IF{$c$}\n\\RETURN $t$\n\\ENDIF\n\\end{algorithmic}",
        "\\usepackage{algorithmic}"))
    assert "$s$ is set" in text and "**if** $c$ **then**" in text and "**return** $t$" in text


def test_a_paper_s_own_names_stay_its_own(tmp_path):
    text, _, records = export(tmp_path, paper(
        "\\begin{algorithm} Any $x$ will do. \\end{algorithm}\nThe state $\\State$.\n"
        "\\begin{algorithmic}\\If{$c$}\\end{algorithmic}",
        "\\newtheorem{algorithm}{Algorithm}\n\\newcommand{\\State}{\\mathcal{S}}"))
    assert "**Algorithm 1**" in text and "Any $x$ will do." in text.replace("*", "")
    assert [r.tex for r in records] == ["$x$", "$\\State$", "$c$"]
    blocks, _, _ = _read_latex_blocks("\\newcommand{\\State}{\\mathcal{S}}\\begin{algorithmic}$\\State$\\end{algorithmic}",
                                      None, [])
    assert "\\mathcal{S}" in str(blocks)


TABLE = "\\begin{tabular}{ll} $%s$ & 2 \\\\ 3 & 4 \\\\ \\end{tabular}"


@pytest.mark.parametrize("where", ["paper", "input"])
def test_a_wide_table_keeps_its_caption(tmp_path, where):
    floats = ("\\begin{table*}[t]\n\\caption{Wide $\\R w$.}\\label{tab:w}\n" + TABLE % "t" + "\n\\end{table*}\n"
              "\\begin{algorithm*}\\caption{Steps $s$.} Do $d$.\\end{algorithm*}\n")
    if where == "input":
        (tmp_path / "part.tex").write_text(floats, encoding="utf-8")
    text, notes, records = export(tmp_path, paper(
        BODY + (floats if where == "paper" else "\\input{part}\n") + "\\input{missing}\nThe end.",
        "\\newcommand{\\R}{\\mathbb{R}}\\newtheorem{thm*}{Theorem}"))
    assert "Wide $\\R w$." in text and "**Algorithm:** Steps $s$." in text and "The end." in text
    assert {r.file for r in records} == ({"paper.tex"} if where == "paper" else {"paper.tex", "part.tex"})
    assert any("missing" in n for n in notes)
    assert "\\R w" in " ".join(f.source_tex for f in read_document(str(tmp_path / "paper.tex")).found)


def test_a_sub_document_is_not_put_into_the_text(tmp_path):
    """(its \\end{document} would end the paper)"""
    (tmp_path / "part.tex").write_text(paper("\\begin{table*}\\caption{C $c$}" + TABLE % "t" + "\\end{table*}"),
                                       encoding="utf-8")
    text, _, _ = export(tmp_path, paper(BODY + "\\subfile{part}\n\nThe end.", "\\usepackage{subfiles}"))
    assert "The end." in text


def test_rotated_and_wrapped_floats_keep_their_captions(tmp_path):
    text, _, records = export(tmp_path, paper(
        "\\begin{sidewaystable}\\caption{Side $s$.}" + TABLE % "t" + "\\end{sidewaystable}\n"
        "\\begin{wrapfigure}[9]{r}{0.4\\textwidth}\\includegraphics{a}\\caption{Wrapped $w$.}\\end{wrapfigure}\n"
        "\\begin{wraptable}{l}{5cm}\\caption{Beside $b$.}" + TABLE % "u" + "\\end{wraptable}\n" + BODY))
    assert all(c in text for c in ("Side $s$.", "Wrapped $w$.", "Beside $b$.")) and "0.4" not in text and "5cm" not in text
    assert [r.tex for r in records if r.file] == ["$s$", "$t$", "$w$", "$b$", "$u$", "$a=b$"]


def test_numbers_stay_in_centred_columns(tmp_path):
    text, _, _ = export(tmp_path, paper(
        "\\begin{tabular}{l>{\\centering\\arraybackslash}p{2cm}>{\\centering}p{2cm}}\n"
        "A & 12.3 & 45\\\\ B & -6 & $x$\\\\ \\end{tabular}"))
    cells = [[c.strip() for c in row.split("|")[1:-1]] for row in text.splitlines() if row.startswith("|")]
    assert ["A", "12.3", "45"] in cells and ["B", "-6", "$x$"] in cells


def test_a_figure_keeps_its_number_after_an_algorithm():
    blocks, _, _ = _read_latex_blocks(
        ALGORITHM + "\\begin{figure}\\caption{F}\\label{fig:a}\\end{figure} See \\ref{fig:a}.", None, [])
    link = [i for i in blocks[-1]["c"] if i["t"] == "Link"][0]
    assert link["c"][1] == [{"t": "Str", "c": "1"}]


def test_latex3_code_in_the_body_does_not_stop_the_export(tmp_path):
    code = "\\ExplSyntaxOn\n\\cs_set_protected:Npn \\__make_fig_caption:nn #1#2 { \\tl_use:N #1 : #2 }\n\\ExplSyntaxOff\n"
    text, _, _ = export(tmp_path, paper(code + BODY))
    assert "Text $a=b$." in text and "tl_use" not in text
    text, _, _ = export(tmp_path, paper("% \\ExplSyntaxOn\nResults $x=1$.\n% \\ExplSyntaxOff\n" + code + BODY))
    assert "Results $x=1$." in text and "Text $a=b$." in text and "tl_use" not in text


def test_what_is_still_left_out_is_named(tmp_path):
    body = ("\\tablefoot{With $m$.} \\tablefoot{And $n$.} \\unknowncommand{no maths, 5\\$ and 6\\$}\n"
            "\\begin{tikzpicture}\\node{$a$};\\end{tikzpicture}\n" + BODY)
    _, notes, _ = export(tmp_path, paper(body, "\\setsomething{$x$}"))
    note = [n for n in notes if n.startswith("Left out")]
    assert note == ["Left out, as pandoc does not read them, with maths or a drawing in them: \\tablefoot (2), "
                    "tikzpicture."]
    assert note[0] in read_document(str(tmp_path / "paper.tex")).notes
    _, notes, _ = export(tmp_path, paper(BODY, "\\setsomething{$x$}"))
    assert not any(n.startswith("Left out") for n in notes)


SPCONF = (
    "\\def\\title#1{\\gdef\\@title{\\uppercase{#1}}}\n"
    "\\def\\name#1{\\gdef\\@name{{\\em #1}\\\\}}\n"
    "\\def\\address#1{\\gdef\\@address{#1}}\n"
)


def test_title_and_name_redefined_by_style_file(tmp_path):
    (tmp_path / "spconf.sty").write_text(SPCONF, encoding="utf-8")
    tex = paper(
        "\\title[Short]{Signal over $\\R$\n\nSecond line}\n"
        "\\name{A. Author$^{1}$, B. Author\\thanks{Grant 42.}}\n"
        "\\address{Dept of EE}\n\\maketitle\n" + BODY,
        "\\usepackage{spconf}\n\\newcommand{\\R}{\\mathbb{R}}",
    )
    _, prepared = _for_pandoc(tex, str(tmp_path))
    assert prepared.count("\n") == tex.count("\n")
    text, notes, records = export(tmp_path, tex)
    assert "# Signal over $\\R$" in text and "Second line" in text
    assert "A. Author" in text and "B. Author" in text and "Grant 42." in text
    assert any(r.tex == "$\\R$" for r in records)
    with zipfile.ZipFile(tmp_path / "paper.docx") as z:
        doc_xml = z.read("word/document.xml").decode("utf-8")
    assert 'w:val="Title"' in doc_xml and 'w:val="Author"' in doc_xml
    assert not any("came as running text" in n for n in notes)


def test_title_untouched_when_paper_defines_it_or_style_prints(tmp_path):
    (tmp_path / "spconf.sty").write_text(SPCONF, encoding="utf-8")
    own_title = paper("\\title{Own}\n" + BODY, "\\usepackage{spconf}\n\\def\\title#1{\\gdef\\@title{#1}}")
    assert "\\frontispiece" not in _for_pandoc(own_title, str(tmp_path))[1]

    (tmp_path / "printing.sty").write_text(
        "\\renewcommand{\\title}[1]{\\gdef\\@title{#1}\\textbf{#1}}\n"
        "\\def\\name#1{\\textbf{#1}}\n",
        encoding="utf-8",
    )
    printing = paper("\\title{Shown}\n\\name{A. One}\n" + BODY, "\\usepackage{printing}")
    out = _for_pandoc(printing, str(tmp_path))[1]
    assert "\\frontispiece" not in out and "\\author" not in out

    (tmp_path / "alt.sty").write_text(
        "\\long\\def\\title#1{\\gdef\\@title{#1}}\n"
        "\\renewcommand{\\name}[1]{\\def\\@name{#1}}\n",
        encoding="utf-8",
    )
    alt = paper(
        "% \\title{Comment}\n\\begin{verbatim}\n\\title{Verb}\n\\end{verbatim}\n"
        "\\title{Real}\n\\name{Real Name}\n" + BODY,
        "\\usepackage{alt}",
    )
    out = _for_pandoc(alt, str(tmp_path))[1]
    assert "% \\title{Comment}" in out and "\\title{Verb}" in out
    assert "\\frontispiece{Real}" in out and "\\author{Real Name}" in out


def _md_tables(md):
    """Each Markdown pipe table as a list of data rows (excluding the --- separator)."""
    tables, cur = [], []
    for line in md.splitlines():
        if line.startswith("|"):
            cells = [c.strip() for c in line.split("|")[1:-1]]
            if not all(set(c) <= {"-", ":"} for c in cells):
                cur.append(cells)
        elif cur:
            tables.append(cur)
            cur = []
    if cur:
        tables.append(cur)
    return tables


def test_custom_and_siunitx_table_columns_cell_by_cell(tmp_path):
    preamble = (
        "\\usepackage{siunitx,booktabs}\n"
        "\\DeclareRobustCommand{\\B}{\\fontseries{b}\\selectfont}\n"
        "\\newcolumntype{Y}{>{\\raggedright\\arraybackslash}X}\n"
        "\\newcolumntype{C}[1]{>{\\centering\\arraybackslash\\hspace{2pt}\\color{blue}"
        "\\columncolor[gray]{0.9}\\let\\newline\\\\\\hsize=0.5\\hsize\\RaggedRight}p{#1}}\n"
        "\\newcolumntype{J}[1]{wl{\\dimexpr#1\\linewidth\\relax}}\n"
        "\\newcolumntype{K}{>{\\bfseries\\raggedleft}C{1cm}}\n"
        "\\newcolumntype{R}{>{\\itshape\\small}r}\n"
    )
    t1 = (
        "\\begin{tabular}{\n"
        "  J{.2} !{\\vrule} w{c}{1cm} W{r}{1cm}\n"
        "  K R s S S[table-format=1.2] *{2}{S}\n"
        "}\n"
        "\\toprule\n"
        "{Head} & {--} & C & K & R & U & \\multicolumn{1}{c}{A} & {B} & {D} & {E} \\\\\n"
        "\\midrule\n"
        "m1 & 1.2(3) & 1.5e-3 & bold & ital & m & 1.2 \\pm 0.1 & 1.2 \\times 3 & $1.2 \\pm 0.1$ & \\num{1.2e3} \\\\\n"
        "\\addlinespace\n"
        "1 & \\textbf{1.2} & 1.2\\tnote{a} & 1.2$^a$ & x & s"
        " & \\B 1.2 & \\boldmath 1.2 & \\selectfont 1.2 & \\hskip 3pt 4.5 \\\\\n"
        "\\bottomrule\n"
        "\\end{tabular}\n"
    )
    t2 = "\\begin{tabularx}{\\linewidth}{@{}l Y@{}} Left & Right \\\\ \\end{tabularx}\n"
    t3 = "\\begin{tabular*}{\\linewidth}[t]{l S} Row & 9.8 \\\\ \\end{tabular*}\n"
    t4 = "\\begin{longtable}[c]{l S[table-format=2.1]} Long & 12.3 \\\\ \\end{longtable}\n"
    tex = paper(t1 + t2 + t3 + t4 + BODY, preamble)
    _, prepared = _for_pandoc(tex, str(tmp_path))
    assert prepared.count("\n") == tex.count("\n")

    md, notes, records = export(tmp_path, tex)
    assert not any("came as running text" in n for n in notes)
    assert "$1.2 \\pm 0.1$" in md
    assert any(r.tex == "$1.2 \\pm 0.1$" for r in records)

    tables = _md_tables(md)
    assert len(tables) == 4
    r0, r1, r2 = tables[0]
    assert r0 == ["Head", "\u2013", "C", "**K**", "*R*", "U", "A", "B", "D", "E"]
    assert r1[:9] == ["m1", "1.2(3)", "1.5e-3", "**bold**", "*ital*", "m",
                      "1.2 \u00b1 0.1", "1.2 \u00d7 3", "$1.2 \\pm 0.1$"]
    assert "1.2" in r1[9] and "10" in r1[9]
    assert r2[0] == "1"
    assert r2[1] == "**1.2**"
    assert r2[2].startswith("1.2")
    assert r2[3] == "**1.2**$^a$" or r2[3] == "**1.2$^a$**"
    assert r2[4] == "*x*" and r2[5] == "s"
    assert r2[6:] == ["1.2", "1.2", "1.2", "4.5"]
    assert tables[1] == [["Left", "Right"]]
    assert tables[2] == [["Row", "9.8"]]
    assert tables[3] == [["Long", "12.3"]]

    # Paper's own \newcolumntype{S} wins over siunitx; without siunitx bare S is not rewritten.
    own_s = paper("\\begin{tabular}{l S} A & 1.2 \\pm 0.1 \\\\ \\end{tabular}",
                  "\\usepackage{siunitx}\n\\newcolumntype{S}{c}")
    out_own = _for_pandoc(own_s, None)[1]
    assert "\\begin{tabular}{l c}" in out_own and "\u00b1" not in out_own
    no_si = paper("\\begin{tabular}{l S} A & 1 \\\\ \\end{tabular}")
    assert _for_pandoc(no_si, None)[1] == no_si
    cyc = paper("\\begin{tabular}{l Q} A & 1 \\\\ \\end{tabular}",
                "\\newcolumntype{Q}{P}\n\\newcolumntype{P}{Q}")
    assert _for_pandoc(cyc, None)[1] == cyc


def test_unrewritable_tables_stay_unchanged_with_note(tmp_path):
    bad_input = "\\begin{tabular*}{\\linewidth}{D{.}{.}{2}l}\n7.8 & $v$ \\\\\n\\end{tabular*}\n"
    (tmp_path / "badtab.tex").write_text(bad_input, encoding="utf-8")
    tex = paper(
        "\\begin{table}\\caption{C}\\label{tab:u}\n"
        "\\begin{tabular}{D{.}{.}{2}l}\n1.2 & $u$ \\\\\n\\end{tabular}\n\\end{table}\n"
        "\\begin{tabular}{l M}\nA & 2 \\\\\n\\end{tabular}\n"
        "$$\\begin{array}{D{.}{.}{2}} 1 \\end{array}$$\n"
        "\\input{badtab}\n" + BODY,
        "\\newcolumntype{M}{>{$}c<{$}}",
    )
    _, prepared = _for_pandoc(tex, str(tmp_path))
    assert "\\begin{tabular}{D{.}{.}{2}l}" in prepared
    assert "\\begin{tabular}{l M}" in prepared

    _, notes, _ = export(tmp_path, tex)
    running = [n for n in notes if "came as running text" in n]
    assert len(running) == 1
    assert running == ["3 tables came as running text, as pandoc does not read them: tab:u, badtab.tex line 1, "
                       "1 without a \\label."]
    assert not any(n.startswith("Left out") and "tabular" in n for n in notes)


def test_table_in_input_file_and_ordinary_table_unchanged(tmp_path):
    part = "\\begin{tabularx}{\\linewidth}{@{}l Y@{}}\nRow & $x + \\R$ \\\\\n\\end{tabularx}\n"
    (tmp_path / "part.tex").write_text(part, encoding="utf-8")
    tex = paper("\\input{part}\n" + BODY,
                "\\newcommand{\\R}{\\mathbb{R}}\n\\newcolumntype{Y}{>{\\raggedright\\arraybackslash}X}")
    md, notes, records = export(tmp_path, tex)
    assert [["Row", "$x + \\R$"]] in _md_tables(md)
    assert {r.file for r in records} == {"paper.tex", "part.tex"}
    assert not any("came as running text" in n for n in notes)

    # Ordinary table in an \input file: _with_inputs must not join; _for_pandoc leaves text unchanged.
    plain_part = "\\begin{tabular}{l>{\\centering\\arraybackslash}p{2cm}*{2}{c}}\nA & 1 & 2 & 3 \\\\\n\\end{tabular}\n"
    (tmp_path / "plain.tex").write_text(plain_part, encoding="utf-8")
    ordinary = paper(
        plain_part + "\\input{plain}\n"
        "% \\begin{tabular}{Y} A \\\\ \\end{tabular}\n"
        "\\begin{verbatim}\n\\begin{tabular}{Y} A \\\\ \\end{tabular}\n\\end{verbatim}\n"
        "$$\\begin{array}{Y} 1 \\end{array}$$\n" + BODY,
        "\\newcolumntype{Y}{>{\\raggedright\\arraybackslash}X}",
    )
    src = tmp_path / "ordinary.tex"
    src.write_text(ordinary, encoding="utf-8")
    assert _with_inputs(str(src), ordinary) == ordinary
    assert _for_pandoc(ordinary, str(tmp_path))[1] == ordinary



def test_signs_and_commands_in_front_of_numbers_in_s_columns(tmp_path):
    md, _, records = export(tmp_path, paper(
        "\\begin{tabular}{ZSS}\na & \\le 5 & \\approx 3 \\\\\nb & 1.2\\pm0.1 & \\B-1.5 \\\\\n"
        "c & \\ge7 & \\color{red}8 \\\\\nd & \\multirow{2}{*}{9} & $\\le \\gamma 6$ \\\\\n\\end{tabular}\n" + BODY,
        "\\usepackage{siunitx}\\newrobustcmd{\\B}{\\bfseries}\\newcolumntype{Z}{>{\\sffamily}l}"))
    assert _md_tables(md) == [[["a", "\u2264 5", "\u2248 3"], ["b", "1.2\u00b10.1", "-1.5"], ["c", "\u22657", "8"],
                               ["d", "9", "$\\le \\gamma 6$"]]]
    assert "$\\le \\gamma 6$" in [r.tex for r in records]


def test_the_note_on_running_tables_is_the_word_export_s(tmp_path):
    (tmp_path / "paper.tex").write_text(paper("\\begin{tabular}{lQ} a & $b$ \\\\ \\end{tabular}"), encoding="utf-8")
    result = read_document(str(tmp_path / "paper.tex"))
    assert [f.source_tex for f in result.found] == ["b"] and not any("running text" in n for n in result.notes)


def test_the_columns_of_a_rule_are_not_text(tmp_path):
    table = ("\\begin{tabular}{lcc}\n\\toprule\n& \\multicolumn{2}{c}{Head} \\\\ \\cmidrule(l{2pt}r){2-3}\nMethod & $a$ & 1 \\\\\n"
             "\\cmidrule[1pt](lr){1-1}\\cmidrule(l){2-3}\n2020 & $b$ & 2 \\\\ \\cline{2-3}3 & 4 & 5 \\\\ \\addlinespace\n7 & 7 & 7 \\\\ %s\\bottomrule\n"
             "\\end{tabular}\n")
    (tmp_path / "part.tex").write_text(table % "", encoding="utf-8")
    tex = paper(table % "% \\cline{1-2}\n6 & $\\begin{array}{c} x\\\\ \\cline{1-1} y\\end{array}$ & 8 \\\\" + "\\input{part}\n" + BODY)
    prepared = _for_pandoc(tex, str(tmp_path))[1]
    assert prepared.count("\n") == tex.count("\n") and "\\cline{1-1} y" in prepared and "\\cmidrule" not in prepared
    md, _, records = export(tmp_path, tex)
    rows = [["", "Head"], ["Method", "$a$", "1"], ["2020", "$b$", "2"], ["3", "4", "5"], ["7", "7", "7"]]
    first, second = _md_tables(md)
    assert [[c for c in r if c] for r in second] == [[c for c in r if c] for r in rows]
    assert [[c for c in r if c] for r in first[:5]] == [[c for c in r if c] for r in rows] and first[5][0] == "6"
    assert {r.file for r in records} == {"paper.tex", "part.tex"}


def test_a_cell_of_two_lines(tmp_path):
    table = ("\\begin{tabular}{lcc}\n\\multirow{2}[6]{*}{\\makecell[c]{ID\\\\Data $u$}} & \\multicolumn{2}{c}{\\thead{A\\\\B}} \\\\\n"
             "& 1 & 2 \\\\\n\\shortstack{q\\\\r $v$} & \\makecell*{3\\\\4} & $\\sum_{\\shortstack{i\\\\j}}$ \\\\\n\\end{tabular}\n")
    tex = paper(table + BODY)
    md, _, records = export(tmp_path, tex)
    rows = [[c for c in r if c] for r in _md_tables(md)[0]]
    assert rows[:2] == [["ID Data $u$", "A B"], ["1", "2"]] and rows[2][:2] == ["q r $v$", "3 4"]
    assert {"$u$", "$v$"} <= {r.tex for r in records} and "\\shortstack{i" in _for_pandoc(tex, None)[1]
    own = paper(table, "\\newcommand{\\thead}[1]{\\textbf{#1}}")
    assert "\\thead{A" in _for_pandoc(own, None)[1]


def test_a_table_stays_running_text_when_its_columns_print_something_between_them():
    head = "\\usepackage{siunitx}\\newcolumntype{N}{S@{$\\pm$}S}\\newcolumntype{Y}{>{\\centering}X}"
    for spec in ("lS@{$\\pm$}S", "lS!{$\\times$}S", "S@{.}l", "S@{\\,--\\,}S", "l*{2}{S@{/}}", "lN", "S@{\\hspace{2pt}:}S", "S@{\\unit}S"):
        tex = paper("\\begin{tabular}{%s} a & 1 & 2 \\\\ \\end{tabular}" % spec, head)
        assert _for_pandoc(tex, None)[1] == tex, spec
    for between in ("", "\\hspace{3pt}", "\\hspace*{0.5\\tabcolsep}", "\\extracolsep{\\fill}", "\\quad", "\\,", "~", "\\hskip 1.5em plus 2pt",
                    "\\hspace{-1pt}\\vrule width 0.4pt\\;", "\\vrule", "\\color{gray!20}\\vline", "\\kern-2pt", "|"):
        out = _for_pandoc(paper("\\begin{tabular}{l@{%s}S!{%s}Y} a & 1 & 2 \\\\ \\end{tabular}" % (between, between), head), None)[1]
        out = out[out.index("\\begin{tabular}"):]
        assert "}S" not in out and "Y}" not in out, between
