"""What differs between pandoc 3.15 (texmath 0.13.5) and older ones comes out the same."""
import re
import zipfile

import pytest

from mathshuttle import pandoc_engine as engine
from mathshuttle.compare import _content, compare
from mathshuttle.convert import convert
from mathshuttle.tidy import tidy_tex
from mathshuttle.wordexport import document_to_word

MATHML = '<math xmlns="http://www.w3.org/1998/Math/MathML" display="block">%s</math>'
OMML = '<m:oMath xmlns:m="http://schemas.openxmlformats.org/officeDocument/2006/math">%s</m:oMath>'


def run(text, style=None):
    props = '<m:rPr><m:sty m:val="%s"/></m:rPr>' % style if style else ""
    return "<m:r>%s<m:t>%s</m:t></m:r>" % (props, text)


def stack(top, bottom):
    return '<m:f><m:fPr><m:type m:val="noBar"/></m:fPr><m:num>%s</m:num><m:den>%s</m:den></m:f>' % (run(top), run(bottom))


def bracketed(content, properties):
    return "<m:d><m:dPr>%s</m:dPr><m:e>%s</m:e></m:d>" % (properties, content)


def from_mathml(content):
    return convert(MATHML % content, "mathml", "latex", wrapper="bare").text


def from_omml(content):
    return convert(OMML % content, "omml", "latex", wrapper="bare").text


@pytest.mark.parametrize("symbol, tex", [
    ("Ω", r"\Omega"), ("Δ", r"\Delta"), ("θ", r"\theta"), ("ℏ", r"\hbar"), ("ℜ", r"\Re"), ("ℓ", r"\ell"), ("∞", r"\infty")])
def test_an_upright_symbol_needs_no_mathrm(symbol, tex):
    assert from_mathml('<mi mathvariant="normal">%s</mi><mo>+</mo><mi>x</mi>' % symbol) == tex + " + x"
    assert from_omml(run("a") + run(symbol, "p") + run("b")) == "a%s b" % tex


@pytest.mark.parametrize("tex", [r"\Omega(x)", r"\int_{\Omega}f", r"\hbar\omega", r"\Delta t", r"{\mathrm{Var}}_{\theta}", r"\mathbf{\Theta}"])
@pytest.mark.parametrize("office", ["mathml", "omml"])
def test_symbols_round_trip_as_typed(tex, office):
    assert convert(convert(tex, "latex", office).text, office, "latex", wrapper="bare").text == tex


@pytest.mark.parametrize("tex, tidied", [
    (r"a\mathrm{\Omega}b", r"a\Omega b"),
    (r"\mathrm{\Omega}\theta", r"\Omega\theta"),
    (r"\frac{\mathrm{\Delta}}{2}", r"\frac{\Delta}{2}"),
    (r"x_\mathrm{\alpha\beta}y", r"x_{\alpha\beta}y"),
    (r"\mathrm{int}\mathrm{\_}\mathrm{adj}", r"\mathrm{int}\_\mathrm{adj}"),
    (r"\mathrm{d}x + \mathrm{\mu m} + \mathrm{H2}", r"\mathrm{d}x + \mathrm{\mu m} + \mathrm{H2}"),  # letters stay upright
    (r"\mathrm{\hat{\Omega}}", r"\mathrm{\hat{\Omega}}"),
])
def test_mathrm_goes_only_around_symbols(tex, tidied):
    assert tidy_tex(tex, True) == tidied


@pytest.mark.parametrize("office", ["mathml", "omml"])
def test_backslash_and_setminus_are_told_apart(office):
    assert ">\\<" in convert(r"G \backslash H", "latex", office).text
    assert ">∖<" in convert(r"A \setminus B", "latex", office).text
    both = convert(r"G \backslash H \setminus K", "latex", office).text
    assert both.index(">\\<") < both.index(">∖<")


def test_backslash_command_is_asked_of_pandoc(monkeypatch):
    engine._api(), engine._mathml_flags()
    for written, command in (("\u2216", r"\setminus"), ("\\", r"\backslash")):
        monkeypatch.setattr(engine, "_backslash", None)
        monkeypatch.setattr(engine, "_run", lambda *a, **k: (("<mo>%s</mo>" % written).encode("utf-8"), ""))
        assert engine.backslash_command() == command


INVISIBLE = '<m:begChr m:val=""/><m:endChr m:val=""/>'


@pytest.mark.parametrize("content", [stack("n", "k"), bracketed(stack("n", "k"), INVISIBLE)])
def test_a_stack_without_brackets_gets_none(content):
    assert from_omml(content).split() == r"\begin{matrix} n \\ k \end{matrix}".split()
    assert from_omml(run("a") + run("+") + content).startswith("a + \\begin{matrix}")


def test_a_stack_in_brackets_stays_one():
    assert from_omml(bracketed(stack("n", "k"), "")) == r"\binom{n}{k}"  # no begChr: a parenthesis
    assert from_omml(bracketed(stack("n", "k"), '<m:begChr m:val="("/><m:endChr m:val=")"/>')) == r"\binom{n}{k}"
    assert from_omml(bracketed(stack("n", "k"), '<m:begChr m:val="["/><m:endChr m:val="]"/>')) == r"\genfrac{[}{]}{0pt}{}{n}{k}"


def test_a_stack_next_to_something_in_brackets():
    out = from_omml(bracketed(stack("n", "k") + run("+") + run("1"), ""))
    assert "\\binom" not in out and out.count("(") == 1


def test_a_stack_under_a_sum_is_a_substack():
    sub = '<m:nary><m:naryPr><m:chr m:val="∑"/><m:limLoc m:val="undOvr"/><m:supHide m:val="on"/></m:naryPr><m:sub>%s</m:sub><m:sup/><m:e>%s</m:e></m:nary>'
    assert from_omml(sub % (stack("i", "j"), run("x"))) == r"\sum_{\substack{i \\ j}}x"


def exported_by(tmp_path, pandoc, key, tex=r"A gap of $5\,\mathrm{\mu m}$ and $x=2$."):
    """A paper's Word file whose record of the first equation is what another pandoc read back."""
    paper, made, other = tmp_path / "paper.tex", tmp_path / "made.docx", tmp_path / "returned.docx"
    paper.write_text(tex)
    document_to_word(str(paper), str(made))
    with zipfile.ZipFile(made) as old, zipfile.ZipFile(other, "w") as new:
        for name in old.namelist():
            data = old.read(name).decode("utf-8") if name.endswith(".xml") else old.read(name)
            if name == "customXml/item1.xml":
                assert ' pandoc="%s"' % engine.pandoc_number() in data
                data = re.sub(' pandoc="[^"]*"', pandoc, data)
                data = re.sub(r'(<eq n="1"[^>]*? key=")[^"]*', lambda m: m[1] + key, data)
            new.writestr(name, data)
    return other, paper


@pytest.mark.parametrize("pandoc", ["", ' pandoc="0.1"'])  # MathShuttle 0.10.0 and older wrote none
def test_compare_with_a_file_another_pandoc_made(tmp_path, pandoc):
    returned, paper = exported_by(tmp_path, pandoc, r"5\ \mu m")
    assert [r.status for r in compare(returned, paper).rows] == ["unchanged", "unchanged"]


def test_compare_still_sees_an_edit_in_a_file_another_pandoc_made(tmp_path):
    returned, paper = exported_by(tmp_path, ' pandoc="0.1"', r"5\ \mu m")
    paper.write_text(r"A gap of $6\,\mathrm{\mu m}$ and $x=2$.")  # the paper went on: its record no longer applies
    assert [r.status for r in compare(returned, paper).rows] == ["changed", "unchanged"]


def test_compare_trusts_the_record_of_the_same_pandoc(tmp_path):
    returned, paper = exported_by(tmp_path, ' pandoc="%s"' % engine.pandoc_number(), r"5\ \mu m")
    assert [r.status for r in compare(returned, paper).rows] == ["changed", "unchanged"]


def test_compare_keeps_an_edit_that_equals_a_later_value_of_the_macro(tmp_path):
    paper, made, returned = tmp_path / "paper.tex", tmp_path / "made.docx", tmp_path / "returned.docx"
    paper.write_text("\\newcommand{\\samples}{10}First $n=\\samples$.\n\n\\renewcommand{\\samples}{20}Second $n=\\samples$.\n")
    document_to_word(str(paper), str(made))
    with zipfile.ZipFile(made) as old, zipfile.ZipFile(returned, "w") as new:
        for name in old.namelist():
            data = old.read(name)
            if name == "word/document.xml":
                assert data.count(b">10</m:t>") == 1
                data = data.replace(b">10</m:t>", b">20</m:t>")
            elif name == "customXml/item1.xml":
                data = re.sub(b' pandoc="[^"]*"', b"", data)
            new.writestr(name, data)
    assert [r.status for r in compare(returned, paper).rows] == ["changed", "unchanged"]


def test_compare_exports_the_paper_again_only_in_doubt(tmp_path, monkeypatch):
    returned, paper = exported_by(tmp_path, ' pandoc="0.1"', "6x")  # another number: an edit whatever the version
    monkeypatch.setattr("mathshuttle.wordexport.document_to_word", lambda *a, **k: pytest.fail("not needed"))
    assert [r.status for r in compare(returned, paper).rows] == ["changed", "unchanged"]


@pytest.mark.parametrize("record,returned", [
    (r"\begin{aligned}h&=5\ \mu m\\w&=3\ \mu m\end{aligned}",
     "\\begin{aligned}\nh & = 5\\ \\mathrm{\\mu m} \\\\\nw & = 3\\ \\mathrm{\\mu m}\n\\end{aligned}"),
    (r"\genfrac{}{}{0pt}{}{n}{k}", r"\begin{matrix} n \\ k \end{matrix}"),
    (r"^{14}\mathrm{C}", r"{}^{14}\mathrm{C}"),
])
def test_the_content_of_an_equation_is_the_same_for_every_version(record, returned):
    assert _content(record) == _content(returned)


def test_compare_with_rows_another_pandoc_made(tmp_path):
    tex = "\\begin{align}\nh &= 5\\,\\mathrm{\\mu m} \\\\\nw &= 3\\,\\mathrm{\\mu m}\n\\end{align}"
    returned, paper = exported_by(tmp_path, ' pandoc="0.1"', r"\begin{aligned}h&amp;=5\ \mu m\\w&amp;=3\ \mu m\end{aligned}", tex)
    assert [r.status for r in compare(returned, paper).rows] == ["unchanged"]
