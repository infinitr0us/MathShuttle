"""What differs between pandoc 3.15 (texmath 0.13.5) and older ones comes out the same."""
import pytest

from mathshuttle import pandoc_engine as engine
from mathshuttle.convert import convert
from mathshuttle.tidy import tidy_tex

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
