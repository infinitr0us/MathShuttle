"""What pandoc's LaTeX reader would drop from a paper without a word: an \\abstract{...} command, the lines of
an algorithm, LaTeX3 code it stops at; and the note on what is still left out."""
import os
import sys
import zipfile

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from mathshuttle import compare, markdown, wordmarks  # noqa: E402
from mathshuttle.documents import _read_latex_blocks, _with_abstract, read_document  # noqa: E402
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
                 "**if** $y = 1$ **then**", "stop at $y_1$", "**else if** $y = 2$ **then**", "**return** $y_2$",
                 "**end if**", "**end while**", "The end."):
        assert line in text
    assert len(records) == 10
    assert {r.file for r in records} == ({"paper.tex"} if where == "paper" else {"paper.tex", "part.tex"})
    assert not any("Left out" in n for n in notes)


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


def test_a_figure_keeps_its_number_after_an_algorithm():
    blocks, _, _ = _read_latex_blocks(
        ALGORITHM + "\\begin{figure}\\caption{F}\\label{fig:a}\\end{figure} See \\ref{fig:a}.", None, [])
    link = [i for i in blocks[-1]["c"] if i["t"] == "Link"][0]
    assert link["c"][1] == [{"t": "Str", "c": "1"}]


def test_latex3_code_in_the_body_does_not_stop_the_export(tmp_path):
    code = "\\ExplSyntaxOn\n\\cs_set_protected:Npn \\__make_fig_caption:nn #1#2 { \\tl_use:N #1 : #2 }\n\\ExplSyntaxOff\n"
    text, _, _ = export(tmp_path, paper(code + BODY))
    assert "Text $a=b$." in text and "tl_use" not in text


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
