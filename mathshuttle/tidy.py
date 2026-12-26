"""Paper-ready LaTeX from equations that come from Word / PowerPoint (MathML or OMML input).

texmath's TeX writer is faithful to the structure but not to what a LaTeX author would write,
and its MathML reader drops some of the meaning:

* ``<mi>OOD</mi>`` (upright, several letters) becomes ``OOD`` - italic in LaTeX; a function
  name such as ``<mi>softmax</mi><mo>&#x2061;</mo>`` becomes ``{softmax}``, which reads
  back as s*o*f*t*m*a*x;
* bold italic symbols (``\\boldsymbol{\\theta}``, ``\\bm{w}``) become ``\\mathbf{θ}`` / ``\\mathbf{w}``
  (bold upright, and a raw θ that pdfLaTeX rejects);
* a binomial with ``linethickness="0"`` becomes ``\\left( \\frac{n}{k} \\right)`` (before pandoc 3.15), and a
  stack without brackets becomes ``\\binom``, which prints some;
* an upright symbol becomes ``\\mathrm{\\Omega}``, ``\\mathrm{\\hbar}`` (since pandoc 3.15);
* a cell of an aligned block becomes ``a & {= b}``: the group loses the spacing of the relation;
* ``cases`` becomes ``\\left\\{ \\begin{matrix} ... \\end{matrix} \\right.``, sums carry
  ``\\limits`` even in display maths, scripts may be empty (``x_{i}^{}``).

:func:`mark_identifiers` replaces the identifiers texmath would misread by placeholder names
before texmath runs and :func:`restore` puts the right LaTeX in their place; :func:`tidy_tex`
cleans the TeX texmath wrote.  The caller checks that the result still converts.
"""
from __future__ import annotations

import bisect
import copy
import itertools
import re
import unicodedata
import xml.etree.ElementTree as ET
from typing import Dict, List, Optional

# operator names texmath already writes as \log, \max, ...
_KNOWN_FUNCTIONS = frozenset(
    "arccos arcsin arctan arg cos cosh cot coth csc deg det dim exp gcd hom inf ker lg lim liminf limsup "
    "ln log max min Pr sec sin sinh sup tan tanh".split())
_GREEK = {
    "α": "alpha", "β": "beta", "γ": "gamma", "δ": "delta", "ε": "varepsilon", "ϵ": "epsilon", "ζ": "zeta",
    "η": "eta", "θ": "theta", "ϑ": "vartheta", "ι": "iota", "κ": "kappa", "ϰ": "varkappa", "λ": "lambda",
    "μ": "mu", "ν": "nu", "ξ": "xi", "π": "pi", "ϖ": "varpi", "ρ": "rho", "ϱ": "varrho", "σ": "sigma",
    "ς": "varsigma", "τ": "tau", "υ": "upsilon", "φ": "varphi", "ϕ": "phi", "χ": "chi", "ψ": "psi",
    "ω": "omega", "Γ": "Gamma", "Δ": "Delta", "Θ": "Theta", "Λ": "Lambda", "Ξ": "Xi", "Π": "Pi",
    "Σ": "Sigma", "Υ": "Upsilon", "Φ": "Phi", "Ψ": "Psi", "Ω": "Omega", "∇": "nabla", "∂": "partial"}
# Symbols texmath leaves as literal characters.
_RAW_SYMBOLS = {
    **_GREEK, "ϝ": "digamma", "▫": "square", "▴": "blacktriangle", "▾": "blacktriangledown",
    "⊏": "sqsubset", "⊐": "sqsupset", "≔": "coloneqq", "≕": "eqqcolon", "⤳": "leadsto",
    "⌜": "ulcorner", "⌝": "urcorner", "⌞": "llcorner", "⌟": "lrcorner", "℧": "mho",
    "✓": "checkmark", "✠": "maltese",
}
# Choose the conventional name for shared glyphs. texmath reads □ as \square, but its
# writer needs \Box to keep □ distinct from ▫ (\square). Apply these before _RAW_SYMBOLS.
_COMMAND_ALIASES = {
    r"\hslash": r"\hbar", r"\preccurlyeq": r"\preceq", r"\succcurlyeq": r"\succeq",
    r"\bigtriangleup": r"\triangle", r"\land": r"\wedge", r"\lor": r"\vee", r"\square": r"\Box",
    r"\backslash": r"\setminus", r"\smallsetminus": r"\setminus", r"\varnothing": r"\emptyset",
}
# Placeholder identifiers: letters only (texmath keeps a multi-letter <mi> as one run of letters), with
# an index alphabet that cannot form the delimiters, so that adjacent placeholders split unambiguously.
_PLACEHOLDER = "QQXJ%sJXQQ"
_PLACEHOLDER_RE = re.compile(r"QQXJ[A-H]+?JXQQ")


def _letters(n: int) -> str:
    s = ""
    while True:
        s = "ABCDEFGH"[n % 8] + s
        n //= 8
        if not n:
            return s


def _base(ch: str) -> str:
    """The plain character behind a mathematical alphanumeric (𝜽 -> θ, 𝐱 -> x), from its Unicode name:
    NFKC would fold the Greek variants together (𝝓 PHI SYMBOL -> φ, but it is ϕ)."""
    try:
        name = unicodedata.name(ch)
    except ValueError:
        return ch
    m = re.match(r"MATHEMATICAL (?:BOLD |ITALIC |SCRIPT |FRAKTUR |DOUBLE-STRUCK |SANS-SERIF |MONOSPACE )+(.*)$", name)
    if not m:
        return ch
    rest = m.group(1)
    for candidate in ("GREEK " + rest.replace("SMALL ", "SMALL LETTER ").replace("CAPITAL ", "CAPITAL LETTER "),
                      "GREEK " + rest, "GREEK LUNATE " + rest, rest.replace("SMALL ", "LATIN SMALL LETTER ")
                      .replace("CAPITAL ", "LATIN CAPITAL LETTER "), rest):
        try:
            return unicodedata.lookup(candidate)
        except KeyError:
            continue
    return unicodedata.normalize("NFKC", ch)


def _style(ch: str) -> str:
    """"bold-italic", "bold" or "" for a mathematical alphanumeric character."""
    try:
        name = unicodedata.name(ch)
    except ValueError:
        return ""
    if name.startswith("MATHEMATICAL BOLD ITALIC "):
        return "bold-italic"
    if name.startswith("MATHEMATICAL BOLD "):
        return "bold"
    return ""


def _symbol_tex(ch: str) -> Optional[str]:
    if "a" <= ch <= "z" or "A" <= ch <= "Z":
        return ch
    name = _GREEK.get(ch)
    return "\\" + name if name else None


def _identifier_tex(mi: ET.Element, applied: bool) -> Optional[str]:
    """The LaTeX for an <mi> that texmath would misread, or None to leave it to texmath."""
    text = (mi.text or "").strip()
    if len(mi) or not text:
        return None
    variant = mi.get("mathvariant")
    if len(text) > 1:
        if not re.fullmatch(r"[A-Za-z]+", text) or variant not in (None, "normal") or text in _KNOWN_FUNCTIONS:
            return None
        return "\\operatorname{%s}" % text if applied else "\\mathrm{%s}" % text
    if variant == "normal" and re.fullmatch(r"[A-Za-z]", text):
        return "\\mathrm{%s}" % text
    style = _style(text) or (variant if variant in ("bold", "bold-italic") else "")
    base = _base(text)
    symbol = _symbol_tex(base)
    if not style or symbol is None or len(base) != 1:
        return None
    if style == "bold-italic":
        return "\\boldsymbol{%s}" % symbol
    if base in _GREEK and not base.isupper():  # bold upright lowercase Greek does not exist in LaTeX
        return "\\boldsymbol{%s}" % symbol
    if base in _GREEK:
        return "\\mathbf{%s}" % symbol
    return None  # bold upright Latin: texmath writes \mathbf{x} itself


def _is_mo(el: Optional[ET.Element], *texts: str) -> bool:
    return el is not None and el.tag == "mo" and (el.text or "").strip() in texts


def _infix_operators(row: ET.Element) -> None:
    """Arrows and bars in a row can inherit stretchy=true from the operator dictionary. texmath
    then invents invisible fences. A delimiter, a middle in a fenced row and a label base keep
    their stretchiness."""
    if row.tag not in ("math", "mrow", "mtd", "mstyle", "mpadded", "msqrt") or len(row) < 3:
        return
    fenced = any(edge.get("stretchy") != "false" and _is_mo(edge, *chars)
                 for edge, chars in ((row[0], "([{⟨⌊⌈|‖"), (row[-1], ")]}⟩⌋⌉|‖")))
    # bars that the MathML itself says stretch, in pairs (a |y/x| b): an absolute value or a norm
    declared = [i for i in range(1, len(row) - 1) if row[i].tag == "mo" and row[i].get("stretchy") == "true"
                and (row[i].text or "").strip() in ("|", "‖")]
    paired = set(declared) if len(declared) >= 2 and len(declared) % 2 == 0 else set()
    for i in range(1, len(row) - 1):
        mo = row[i]
        if mo.tag != "mo" or mo.get("stretchy") == "false" or mo.get("fence") == "true" or i in paired:
            continue
        ch = (mo.text or "").strip()
        name = unicodedata.name(ch, "") if len(ch) == 1 else ""
        if ch not in ("|", "‖", "∣", "∥") and "ARROW" not in name and "HARPOON" not in name:
            continue
        if mo.get("form") in ("prefix", "postfix"):
            continue
        if fenced and (ch in ("|", "‖") or mo.get("stretchy") == "true"):
            continue
        # With invisible outer fences, a declared \middle| can still stretch to a fraction or script.
        if ch in ("|", "‖") and mo.get("form") == "infix" and mo.get("stretchy") == "true" and any(map(len, row)):
            continue
        # A bar next to another operator can open or close an absolute value (a + |x|).
        if ch in ("|", "‖") and ((row[i - 1].tag == "mo" and row[i - 1].get("form") != "postfix")
                                  or (row[i + 1].tag == "mo" and row[i + 1].get("form") != "prefix")):
            continue
        mo.set("stretchy", "false")


def mark_identifiers(math: ET.Element, mapping: Dict[str, str], start: int = 0) -> None:
    """Replace the <mi>s texmath would misread by placeholder names (recorded in `mapping`, numbered
    from `start` so that the keys of several equations differ), and fix two readings of texmath's:
    a zero-thickness fraction between ( and ) is a binomial (texmath only knows ``0pt`` for that), and
    U+2225 with form prefix / postfix is a norm bar (texmath writes \\| so; a relation has no form).
    The element must have no namespace (tags ``mi``, ``mo``...)."""
    for parent in math.iter():
        _infix_operators(parent)
        children = list(parent)
        for i, child in enumerate(children):
            if child.tag == "mfrac":
                thickness = (child.get("linethickness") or "").strip()
                if not (thickness and re.fullmatch(r"0*\.?0*(?:pt|px|em|ex|mm|cm|in)?", thickness)) or len(child) != 2:
                    continue
                fenced = (0 < i < len(children) - 1 and _is_mo(children[i - 1], "(") and _is_mo(children[i + 1], ")"))
                if fenced:
                    child.set("linethickness", "0pt")
                else:
                    # a bar-less stack (Word's "stack", a \substack): texmath would read \frac (a bar) for
                    # "0" and \binom (parentheses) for "0pt" - two rows of a table keep what it shows
                    rows = [ET.Element("mtr") for _ in range(2)]
                    for row, part in zip(rows, list(child)):
                        cell = ET.SubElement(row, "mtd")
                        cell.append(part)
                    child.tag = "mtable"
                    child.attrib.clear()
                    child[:] = rows
            elif child.tag == "mo" and (child.text or "").strip() == "\u2225" and (
                    child.get("form") in ("prefix", "postfix") or child.get("fence") == "true"):
                child.text = "\u2016"  # a norm bar, not the relation "parallel to"
            elif i == 0 and parent.tag in ("mover", "munder", "munderover") and _is_mo(child, "→", "←") \
                    and child.get("stretchy") == "false":
                # This label sits on a fixed arrow; keep it distinct from an extensible xarrow.
                key = _PLACEHOLDER % _letters(start + len(mapping))
                arrow = "rightarrow" if child.text.strip() == "→" else "leftarrow"
                mapping[key] = "\\mathrel{\\%s}" % arrow
                child.tag, child.text = "mi", key
            elif child.tag == "mi":
                nxt = children[i + 1] if i + 1 < len(children) else None
                tex = _identifier_tex(child, _is_mo(nxt, "\u2061"))
                if tex is None:
                    continue
                key = _PLACEHOLDER % _letters(start + len(mapping))
                mapping[key] = tex
                child.text = key
                child.attrib.pop("mathvariant", None)


def _run_tex(text: str, style: Optional[str], function_name: bool) -> Optional[str]:
    """The LaTeX for an OMML run (`style`: its m:sty, p b i bi) that texmath would misread, or None."""
    if len(text) > 1:
        if not re.fullmatch(r"[A-Za-z]+", text) or text in _KNOWN_FUNCTIONS:
            return None
        if function_name:
            return "\\operatorname{%s}" % text
        return "\\mathrm{%s}" % text if style == "p" else None
    symbol = _symbol_tex(text)
    if symbol is None:
        return None
    if style == "p" and text.isascii():
        return "\\mathrm{%s}" % text
    if style == "bi" or (style == "b" and text in _GREEK and not text.isupper()):
        return "\\boldsymbol{%s}" % symbol
    return None


def _split_styled_runs(fragment: ET.Element, m: str) -> None:
    """Word stores ``ℒ=`` as one run with a script style (m:scr) and the text "L="; texmath applies the
    style to the whole run (``\\mathcal{L =}``).  A style (m:scr, m:sty) only changes letters, so such
    a run is split: the letters keep the style, the other characters get a run without it."""
    parents = {child: parent for parent in fragment.iter() for child in parent}
    for run in list(fragment.iter(m + "r")):
        rpr = run.find(m + "rPr")
        t = run.find(m + "t")
        if rpr is None or t is None or not t.text or rpr.find(m + "nor") is not None:
            continue
        if not any(e.tag in (m + "scr", m + "sty") for e in rpr):
            continue
        pieces = ["".join(g) for _, g in itertools.groupby(t.text, key=str.isalnum)]  # bold A1 stays bold
        if len(pieces) < 2:
            continue
        parent = parents[run]
        index = list(parent).index(run)
        parent.remove(run)
        for offset, piece in enumerate(pieces):
            new = copy.deepcopy(run)
            new.find(m + "t").text = piece
            if not piece[0].isalnum():
                new_rpr = new.find(m + "rPr")
                for e in [e for e in new_rpr if e.tag in (m + "scr", m + "sty")]:
                    new_rpr.remove(e)
            new.tail = run.tail if offset == len(pieces) - 1 else None
            parent.insert(index + offset, new)


def _plain_stacks(fragment: ET.Element, m: str) -> None:
    """A fraction without a bar (m:type noBar) is a binomial inside its brackets.  Word's "stack" has
    none, or invisible ones (how pandoc writes \\genfrac{}{}{0pt}{}): texmath reads \\binom there too,
    which adds parentheses.  Two rows of a matrix keep what it shows, as in :func:`mark_identifiers`."""
    parents = {child: parent for parent in fragment.iter() for child in parent}
    for frac in list(fragment.iter(m + "f")):
        kind = frac.find("%sfPr/%stype" % (m, m))
        parts = [frac.find(m + "num"), frac.find(m + "den")]
        if kind is None or kind.get(m + "val") != "noBar" or None in parts:
            continue
        stack, inside = frac, parents.get(frac)
        fence = parents.get(inside)
        if fence is not None and fence.tag == m + "d" and len(fence.findall(m + "e")) == 1 \
                and [e for e in inside if e.tag not in (m + "argPr", m + "ctrlPr")] == [frac]:
            brackets = [fence.find("%sdPr/%s%s" % (m, m, side)) for side in ("begChr", "endChr")]
            if any(b is None or b.get(m + "val") for b in brackets):  # an absent one is a parenthesis
                continue
            stack = fence
        if parents.get(stack) is None:
            continue
        matrix = ET.Element(m + "m")
        for part in parts:
            part.tag = m + "e"
            ET.SubElement(matrix, m + "mr").append(part)
        matrix.tail = stack.tail
        parent = parents[stack]
        parent[list(parent).index(stack)] = matrix
        parents[matrix] = parent


def mark_omml(fragment: ET.Element, mapping: Dict[str, str], ns: str, start: int = 0) -> None:
    """:func:`mark_identifiers` for OMML: upright multi-letter runs, function names (m:fName),
    upright single letters (``\\mathrm{d}``) and bold italic symbols get placeholders."""
    m = "{%s}" % ns
    _plain_stacks(fragment, m)
    _split_styled_runs(fragment, m)
    names = {id(r) for f in fragment.iter(m + "fName") for r in f.iter(m + "r")}
    # The OMML reader turns a limLow on max into \max_x even inline. A marked base keeps
    # limLow/limUpp as an explicit underset/overset until the output style is known.
    limits = {base[0] for tag in ("limLow", "limUpp") for lim in fragment.iter(m + tag)
              for base in lim.findall(m + "e") if len(base) == 1}
    for run in fragment.iter(m + "r"):
        t = run.find(m + "t")
        if t is None or not (t.text or "").strip():
            continue
        rpr = run.find(m + "rPr")
        if rpr is not None and (rpr.find(m + "nor") is not None or rpr.find(m + "scr") is not None):
            continue  # normal text (\text{...}); script / fraktur / double-struck, which texmath reads itself
        sty = rpr.find(m + "sty") if rpr is not None else None
        word = t.text.strip()
        style = sty.get(m + "val") if sty is not None else None
        if run in limits and style in (None, "p") and (word in _NAMED_LIMITS or word == "arg"):
            tex = "\\" + word
        else:
            tex = _run_tex(word, style, id(run) in names)
        if tex is None:
            continue
        key = _PLACEHOLDER % _letters(start + len(mapping))
        mapping[key] = tex
        t.text = key
        if sty is not None:
            rpr.remove(sty)


def can_mark(text: str) -> bool:
    """`text`: the input and the text of its identifiers (texmath joins adjacent ones)."""
    return "QQXJ" not in text


# commands texmath writes with brace-group arguments; the second group of the two-argument ones
_ARG_COMMANDS = frozenset(
    "sqrt frac dfrac tfrac cfrac binom dbinom tbinom genfrac overset underset stackrel overline underline hat "
    "tilde bar vec dot ddot dddot breve check acute grave mathring widehat widetilde overbrace underbrace "
    "overrightarrow overleftarrow overleftrightarrow underrightarrow underleftarrow xrightarrow xleftarrow "
    "mathbf mathrm mathit mathcal mathbb mathfrak mathsf mathtt mathscr boldsymbol bm pmb operatorname text "
    "textrm textit textbf mbox substack color phantom boxed cancel".split())
_TWO_ARG_COMMANDS = frozenset("frac dfrac tfrac cfrac binom dbinom tbinom genfrac overset underset stackrel".split())


def _is_argument(tex: str, start: int) -> bool:
    """Whether the brace group opening at tex[start] is an argument (of a command, or a script)."""
    before = tex[:start].rstrip()
    if not before:
        return False
    if before[-1] in "_^":
        return True
    word = re.search(r"\\([a-zA-Z]+)\*?$", before)
    if word:
        return word.group(1) in _ARG_COMMANDS
    if before[-1] == "}":  # the second group of \frac{..}{..}?
        depth, i = 0, len(before) - 1
        while i >= 0:
            if before[i] == "}" and (i == 0 or before[i - 1] != "\\"):
                depth += 1
            elif before[i] == "{" and (i == 0 or before[i - 1] != "\\"):
                depth -= 1
                if not depth:
                    break
            i -= 1
        word = re.search(r"\\([a-zA-Z]+)\s*$", before[:max(i, 0)])
        return bool(word and word.group(1) in _TWO_ARG_COMMANDS)
    return False


def restore(tex: str, mapping: Dict[str, str]) -> Optional[str]:
    """`tex` with the placeholders replaced; None if one of them got lost or split."""
    def unbraced(m):
        # texmath groups a multi-letter identifier ({softmax}); the group goes where it is no argument
        # (it stays in \sqrt{..}, x_{..}, the second group of \frac)
        value = mapping.get(m.group(1), m.group(1))
        return "{%s}" % value if _is_argument(tex, m.start()) else value
    out = re.sub(r"\{(%s)\}" % _PLACEHOLDER_RE.pattern, unbraced, tex)
    out = _PLACEHOLDER_RE.sub(lambda m: mapping.get(m.group(0), m.group(0)), out)
    if "QQXJ" in out:
        return None
    # texmath's own MathML for \mathrm{OOD} has one <mi> per letter
    return re.sub(r"(?:\\mathrm\{[A-Za-z]+\}){2,}",
                  lambda m: "\\mathrm{%s}" % "".join(re.findall(r"\{([A-Za-z]+)\}", m.group())), out)


# ---- the TeX written by texmath ------------------------------------------------------------------
_TOKEN = re.compile(r"\\(?P<be>begin|end)\s*\{(?P<env>[^{}]*)\}|\\[a-zA-Z@]+|\\.|%[^\n]*|[{}&_^]", re.S)
_CELL_ENVS = frozenset("matrix pmatrix bmatrix Bmatrix vmatrix Vmatrix smallmatrix aligned alignedat gathered "
                       "split cases array subarray align align* alignat alignat* gather gather* eqnarray "
                       "eqnarray* flalign flalign*".split())


def _group_end(tex: str, start: int) -> int:
    depth = 0
    for m in _TOKEN.finditer(tex, start):
        if m.group() == "{":
            depth += 1
        elif m.group() == "}":
            depth -= 1
            if not depth:
                return m.end()
    return -1


def _env_end(tex: str, pos: int, env: str) -> "tuple[int, int]":
    """(start, end) of the \\end{env} matching a \\begin{env} that ends at `pos`; (-1, -1) if none."""
    depth = 1
    for m in _TOKEN.finditer(tex, pos):
        if m.group("be") and m.group("env") == env:
            depth += 1 if m.group("be") == "begin" else -1
            if not depth:
                return m.start(), m.end()
    return -1, -1


def _cells(body: str) -> "List[tuple[int, int]]":
    """(start, end) of the cells of an environment body: split at its own & and \\\\."""
    spans, start, depth = [], 0, 0
    for m in _TOKEN.finditer(body):
        tok = m.group()
        if tok == "{" or m.group("be") == "begin":
            depth += 1
        elif tok == "}" or m.group("be") == "end":
            depth -= 1
        elif not depth and tok in ("&", "\\\\", "\\cr"):
            spans.append((start, m.start()))
            start = m.end()
    spans.append((start, len(body)))
    return spans


def _unwrap_cells(tex: str) -> str:
    """``a & {= b + c}`` -> ``a & = b + c``: a cell is a group already, so braces around the
    whole cell only take the spacing away from a relation at its start."""
    changed = True
    while changed:
        changed = False
        for m in _TOKEN.finditer(tex):
            if m.group("be") != "begin" or m.group("env") not in _CELL_ENVS:
                continue
            open_end = m.end()
            if m.group("env") in ("array", "subarray", "alignat", "alignat*", "alignedat"):
                arg = re.compile(r"\s*(?:\[[^\[\]]*\]\s*)?\{").match(tex, open_end)
                if arg:
                    open_end = _group_end(tex, arg.end() - 1)
                    if open_end < 0:
                        continue
            end, _ = _env_end(tex, open_end, m.group("env"))
            if end < 0:
                continue
            body = tex[open_end:end]
            for a, b in reversed(_cells(body)):
                cell = body[a:b]
                inner = cell.strip()
                if len(inner) > 2 and inner[0] == "{" and _group_end(inner, 0) == len(inner):
                    lead = cell[:len(cell) - len(cell.lstrip())]
                    trail = cell[len(cell.rstrip()):]
                    body = body[:a] + lead + inner[1:-1].strip() + trail + body[b:]
                    changed = True
            if changed:
                tex = tex[:open_end] + body + tex[end:]
                break
    return tex


_RELATION_START = re.compile(
    r"\s*(?:\{\s*)*(?:[=<>:]|\\(?:leq?|geq?|neq?|ne|approx|equiv|sim|simeq|cong|propto|in|notin|ni|subset|subseteq|"
    r"supset|supseteq|to|rightarrow|leftarrow|Rightarrow|Leftarrow|iff|implies|mapsto|coloneqq|triangleq|ll|gg|"
    r"prec|succ|preceq|succeq|perp|mid|parallel|models|vdash)(?![a-zA-Z@]))")


def _cases(tex: str) -> str:
    """``\\left\\{ \\begin{matrix} a & b \\\\ c & d \\end{matrix} \\right.`` -> ``\\begin{cases}``."""
    # only array has a column specification: in matrix / aligned a {ll} is the first cell's content
    pattern = re.compile(r"\\left\s*\\\{\s*\\begin\{(?:(matrix|aligned)\}|(array)\}\s*\{l{1,2}\})")
    pos = 0
    while True:
        m = pattern.search(tex, pos)
        if not m:
            return tex
        env = m.group(1) or m.group(2)
        end, end2 = _env_end(tex, m.end(), env)
        close = re.compile(r"\s*\\right\s*\.").match(tex, end2) if end >= 0 else None
        body = tex[m.end():end] if end >= 0 else ""
        rows = [[body[a:b] for a, b in _cells(r)] for r in _rows(body)]
        # a system of equations ({ x + y &= 1 \\ x - y &= 0) has relations at the start of its right-hand
        # cells; the cells of cases are values and conditions
        if (not close or any(len(r) > 2 for r in rows)
                or any(len(r) == 2 and _RELATION_START.match(r[1]) for r in rows)):
            pos = m.end()
            continue
        new = "\\begin{cases}" + body + "\\end{cases}"
        tex = tex[:m.start()] + new + tex[close.end():]
        pos = m.start() + len(new)


def _rows(body: str) -> List[str]:
    """The rows of an environment body: split at its own \\\\."""
    rows, start, depth = [], 0, 0
    for m in _TOKEN.finditer(body):
        tok = m.group()
        if tok == "{" or m.group("be") == "begin":
            depth += 1
        elif tok == "}" or m.group("be") == "end":
            depth -= 1
        elif not depth and tok in ("\\\\", "\\cr"):
            rows.append(body[start:m.start()])
            start = m.end()
    rows.append(body[start:])
    return rows


_NAMED_LIMITS = frozenset("max min lim sup inf liminf limsup det gcd Pr".split())
_DISPLAY_LIMITS = {"\\" + name for name in _NAMED_LIMITS.union(
    "sum prod coprod bigcup bigcap bigoplus bigotimes bigodot biguplus bigsqcup bigvee bigwedge".split())}


def _labelled_operators(tex: str) -> str:
    """Recognise the two braced arguments that texmath writes for an over/underset. Work from
    the inside out, so a second label on an arrow can become its optional argument."""
    from .compat import _argument

    placements = [m for m in _TOKEN.finditer(tex) if m.group() in (r"\overset", r"\underset")]
    for m in reversed(placements):
        a, b = _argument(tex, m.end())
        c, d = _argument(tex, b)
        if tex[a:a + 1] != "{" or tex[c:c + 1] != "{":
            continue
        label, base = tex[a:b], tex[c + 1:d - 1]
        under = m.group() == r"\underset"
        script = "_" if under else "^"
        brace = r"\underbrace" if under else r"\overbrace"
        if base.startswith(brace + "{") and _group_end(base, len(brace)) == len(base):
            new = base + script + label
        elif not under and base in (r"\rightarrow", r"\leftarrow"):
            new = r"\x" + base[1:] + label
        elif under and (arrow := re.match(r"\\x(?:right|left)arrow(?=\{)", base)) \
                and _group_end(base, arrow.end()) == len(base):
            lower = label[1:-1]
            new = arrow.group() + "[" + (label if "]" in lower else lower) + "]" + base[arrow.end():]
        elif base in _DISPLAY_LIMITS or base == r"\arg":
            new = base + r"\limits" + script + label
        elif (arg := re.fullmatch(r"\\mathrm\{arg(max|min)\}|\\?arg\\,\\?(max|min)", base)):
            name = "arg" + (arg[1] or r"\," + arg[2])
            new = r"\operatorname*{" + name + r"}\limits" + script + label
        else:
            continue
        if tex[d:].lstrip().startswith(("_", "^", "'")):
            new = "{" + new + "}"  # the following script belongs to the entire annotated object
        tex = tex[:m.start()] + new + tex[d:]
    return tex


# commands whose arguments are set in a smaller style (\limits matters there)
_SMALL_ARGS = {"\\frac": 2, "\\tfrac": 2, "\\dfrac": 2, "\\cfrac": 2, "\\binom": 2, "\\dbinom": 2,
               "\\tbinom": 2, "\\genfrac": 6,
               "\\stackrel": 2, "\\overset": 2, "\\underset": 2}
# commands whose arguments keep the style
_SAME_STYLE_ARGS = {"\\sqrt": 1, "\\overline": 1, "\\underline": 1, "\\mathbf": 1, "\\mathrm": 1, "\\mathit": 1,
                    "\\mathcal": 1, "\\boldsymbol": 1, "\\operatorname": 1, "\\left": 0, "\\right": 0,
                    "\\widehat": 1, "\\widetilde": 1, "\\hat": 1, "\\tilde": 1, "\\bar": 1, "\\vec": 1,
                    "\\overbrace": 1, "\\underbrace": 1, "\\mathbb": 1}
_DISPLAY_ENVS = frozenset("aligned gathered split align align* gather gather* equation equation* multline "
                          "multline* flalign flalign* alignat alignat* alignedat eqnarray eqnarray*".split())


def _drop_display_limits(tex: str) -> str:
    """``\\sum\\limits_{i}`` -> ``\\sum_{i}`` where the sum is in display style (its limits go
    above and below anyway); kept inside fractions, scripts, matrices and unknown arguments."""
    from .compat import _optional, _argument

    out = []
    last = 0
    stack = [True]  # display style at the top and inside each open group / environment
    pending: Dict[int, List[bool]] = {}  # per group level: styles of the next arguments of a command there
    prev = ""
    starred_ends = set()  # \operatorname* has display limits; \operatorname and \arg do not
    prev_end = 0
    skip_to = 0
    for m in _TOKEN.finditer(tex):
        tok = m.group()
        if m.start() < skip_to or tok.startswith("%"):
            continue
        level = len(stack)
        if m.group("be") == "begin":
            stack.append(m.group("env") in _DISPLAY_ENVS)
        elif m.group("be") == "end":
            if len(stack) > 1:
                pending.pop(len(stack), None)
                stack.pop()
        elif tok == "{":
            if pending.get(level):
                stack.append(pending[level].pop(0))
            elif prev in ("_", "^") or (prev.startswith("\\") and prev[1:2].isalpha()):
                stack.append(False)  # a script, or an argument of a command we do not know
            else:
                stack.append(True)
        elif tok == "}":
            if len(stack) > 1:
                pending.pop(len(stack), None)  # arguments pending inside the group that closes
                stack.pop()
        elif tok in (r"\xleftarrow", r"\xrightarrow"):
            # Both labels are in script style, including the optional lower one.
            _, skip_to = _argument(tex, _optional(tex, m.end()))
        elif tok in _SMALL_ARGS:
            pending[level] = [False] * _SMALL_ARGS[tok]
        elif tok in _SAME_STYLE_ARGS:
            pending[level] = [True] * _SAME_STYLE_ARGS[tok]
            if tok == r"\sqrt":
                skip_to = _optional(tex, m.end())  # the root index is in script style
            elif tok == "\\operatorname" and (star := re.match(r"\s*\*\s*\{", tex[m.end():])):
                starred_ends.add(_group_end(tex, m.end() + star.end() - 1))
        elif tok in (r"\textstyle", r"\scriptstyle", r"\scriptscriptstyle"):
            stack[-1] = False
        elif tok == "\\limits" and (prev in _DISPLAY_LIMITS or prev_end in starred_ends) and all(stack):
            out.append(tex[last:m.start()])
            last = m.end()
        prev, prev_end = tok, m.end()
    out.append(tex[last:])
    return "".join(out)


def _symbol_commands(tex: str) -> str:
    """Raw symbols (including Greek inside \\mathbf) as control words; a bold
    lowercase Greek letter becomes \\boldsymbol, since \\mathbf does not embolden it."""
    from .compat import _text_spans  # text arguments keep their characters

    letters = "|".join(map(re.escape, _GREEK))

    def bold(m):
        ch = m.group(1)
        return ("\\mathbf{\\%s}" if ch.isupper() else "\\boldsymbol{\\%s}") % _GREEK[ch]

    def outside_text(pattern, repl, s):
        spans = _text_spans(s)
        return re.sub(pattern, lambda m: m.group(0) if any(a <= m.start() < b for a, b in spans) else repl(m), s)

    tex = outside_text(r"\\[a-zA-Z@]+|\\.", lambda m: _COMMAND_ALIASES.get(m[0], m[0]), tex)
    # The MathML reader joins a fixed infix arrow to its left operand (a\rightarrow b).
    tex = outside_text(r"(?<=[a-zA-Z0-9)}\]])\\(?:[a-zA-Z]*(?:arrow|harpoon)[a-zA-Z]*|(?:long)?mapsto|leadsto)"
                       r"(?= )", lambda m: " " + m[0], tex)
    tex = outside_text(r"\\mathbf\{(%s)\}" % letters, bold, tex)
    tex = outside_text("[" + "".join(_RAW_SYMBOLS) + "]", lambda m: "\\" + _RAW_SYMBOLS[m.group()] +
                       (" " if re.match("[a-zA-Z@]", m.string[m.end():m.end() + 1]) else ""), tex)
    # \mathbf leaves lowercase Greek (and \nabla, \partial) as it is
    lower = "|".join(n for ch, n in _GREEK.items() if not ch.isupper())
    tex = re.sub(r"\\mathbf\{\\(%s)\}" % lower, r"\\boldsymbol{\\\1}", tex)
    # ℓ: texmath writes \mathcal{l}, but calligraphic letters are capitals only
    tex = re.sub(r"\{\\mathcal\{l\}\}|\\mathcal\{l\}", r"\\ell", tex)
    # Word's italic run around ∇ / ∂ (symbols \mathit does not change)
    tex = re.sub(r"\\mathit\{\\(nabla|partial)\}", r"\\\1", tex)
    return outside_text(_UPRIGHT_SYMBOLS, _without_mathrm, tex)


# \mathrm around symbols only (no letter, no group): \mathrm{\Omega}, \mathrm{\hbar}, \mathrm{\_}
_UPRIGHT_SYMBOLS = r"\\mathrm\{((?:\\[a-zA-Z]+ *|\\_|[0-9.,:;!?'()+*/=<>|-])+)\}"


def _without_mathrm(m: "re.Match") -> str:
    """The symbols of an upright run (m:sty p, mathvariant="normal") as they are.  Word and pandoc mark
    symbols upright that LaTeX has in one shape only; texmath writes \\mathrm for that since pandoc 3.15,
    which at best changes nothing (\\Omega) and at worst the glyph (\\hbar)."""
    symbols = m.group(1).rstrip()
    if re.search(r"[_^]\s*$", m.string[:m.start()]):
        return "{%s}" % symbols
    follows = m.string[m.end():m.end() + 1]
    return symbols + (" " if re.search(r"\\[a-zA-Z]+$", symbols) and re.match("[a-zA-Z@]", follows) else "")


_RELATION_IN = re.compile(r"[=<>]|\\(?:leq?|geq?|neq?|approx|equiv|sim|in|subset|to|rightarrow|Rightarrow|mapsto|"
                          r"parallel|perp|mid)(?![a-zA-Z@])|&|,|\\\\")


_OPERAND_END = re.compile(r"(?:[A-Za-z0-9)\]}!'|]|\\[a-zA-Z]+|\\[}|])\s*$")
_NOT_OPERANDS = re.compile(r"\\(?:left|right|big[lr]?|Big[lr]?|bigg[lr]?|Bigg[lr]?|cdot|times|cdots|ldots|quad|qquad|"
                           r"leq?|geq?|neq?|approx|equiv|sim|in|to|mapsto|rightarrow|Rightarrow|div|pm|mp|"
                           r"oplus|otimes|circ|odot|setminus|cup|cap|wedge|vee|land|lor|frac|sqrt)\s*$")


def _norm_bars(tex: str) -> str:
    """``\\parallel x \\parallel`` -> ``\\| x \\|``: a norm written with U+2225 PARALLEL TO (texmath 0.13
    writes \\| as that character, so equations pasted into Office by earlier versions hold it).
    Only pairs at the same group level whose content has no relation, comma or alignment point, and
    whose first bar does not follow an operand: ``a \\parallel b \\parallel c`` stays two relations."""
    out, last = [], 0
    opened: Dict[int, int] = {}  # group level -> start of an unmatched opening \parallel
    depth = 0
    pairs = []
    for m in _TOKEN.finditer(tex):
        tok = m.group()
        if tok == "{":
            depth += 1
        elif tok == "}":
            opened.pop(depth, None)
            depth -= 1
        elif tok == "\\parallel":
            if depth in opened:
                start = opened.pop(depth)
                if not _RELATION_IN.search(tex, start + len("\\parallel"), m.start()):
                    pairs.append((start, m.start()))
                continue
            before = tex[:m.start()]
            if not _OPERAND_END.search(before) or _NOT_OPERANDS.search(before):
                opened[depth] = m.start()  # can open a norm: nothing, an operator or a bracket before it
    for a, b in pairs:
        out.append(tex[last:a] + "\\|")
        out.append(tex[a + len("\\parallel"):b] + "\\|")
        last = b + len("\\parallel")
    out.append(tex[last:])
    return re.sub(r"\\\|(?=[a-zA-Z])", r"\\| ", "".join(out))


def _bold_numbers(tex: str) -> str:
    """``\\mathbf{2}\\mathbf{5}.\\mathbf{2}`` (texmath reading a bold <mn>) -> ``\\mathbf{25.2}``."""
    def merge(m):
        return "\\mathbf{%s}" % re.sub(r"\\mathbf\{([0-9]+)\}", r"\1", m.group())
    return re.sub(r"\\mathbf\{[0-9]+\}(?:\.?\\mathbf\{[0-9]+\})+", merge, tex)


def tidy_tex(tex: str, display: bool) -> str:
    """Clean up the TeX that texmath wrote for an equation read from MathML / OMML."""
    out = _unwrap_cells(tex)
    out = _cases(out)
    out = re.sub(r"(?<!\\)[_^]\{\s*\}", "", out)  # x_{i}^{} -> x_{i}
    out = _edge_spaces(out)  # before \lbrack -> [ below: a row may start with the bracket once its space is gone
    out = _plain_brackets(out)
    out = _labelled_operators(out)
    if display:
        out = _drop_display_limits(out)
    out = _norm_bars(out)
    out = _bold_numbers(out)
    out = _symbol_commands(out)
    return out


# TeX tokens for _edge_spaces: a control word, a control symbol (\\, "\ ", \~ ...; \.? : a lone \ at
# the end too), ~, white space, a brace, a bracket, a star, a run of other characters
_EDGE_TOKEN = re.compile(r"\\[a-zA-Z@]+|\\.?|~|\s+|[{}\[\]*]|[^\\~\s{}\[\]*]+", re.S)
_TYPED_SPACES = frozenset(["~", "\\ "])                  # how texmath writes a space typed in Word
_SMALL_SPACES = frozenset(["\\,", "\\:", "\\;", "\\>"])  # removed with a typed space next to them
_ARGUMENT_ENVS = frozenset("array subarray alignat alignat* alignedat".split())  # \begin{array}{rl}
# environments that read a [...] right after \begin{env} as their option: amsmath's position option,
# array's, mathtools' starred matrices and multlined
_OPTION_ENVS = frozenset("aligned alignedat gathered array multlined matrix* pmatrix* bmatrix* Bmatrix* "
                         "vmatrix* Vmatrix* smallmatrix* psmallmatrix* bsmallmatrix* tabular".split())


def _plain_brackets(tex: str) -> str:
    r"""A bracket after a symbol such as \in or \left is safe. Guard the commands and line starts
    where LaTeX would consume it as an option."""
    if r"\lbrack" not in tex and r"\rbrack" not in tex:
        return tex
    tokens = _EDGE_TOKEN.findall(tex)
    starts, _ = _line_starts_and_ends(tokens)
    guarded = set()
    for i, kind in starts.items():
        if kind:
            while i < len(tokens) and tokens[i].isspace():
                i += 1
            guarded.add(i)
    options = {r"\sqrt", r"\cfrac", r"\xleftarrow", r"\xrightarrow", r"\smash", r"\cr"}
    prev = ""
    option = False  # inside an [option] (\sqrt[\lbrack n\rbrack]{x}): a plain ] there would end it
    for i, token in enumerate(tokens):
        if option:
            option = token != "]"
            prev = token if token.strip() else prev
            continue
        if token == "[" and prev in options:
            option, prev = True, token
            continue
        if token == r"\rbrack" or (token == r"\lbrack" and i not in guarded and prev not in options):
            tokens[i] = "[" if token == r"\lbrack" else "]"
            if i + 1 < len(tokens):
                tokens[i + 1] = tokens[i + 1].removeprefix(" ")  # texmath's control-word terminator
        if token.strip():
            prev = token
    return "".join(tokens)


def _line_starts_and_ends(tokens: List[str]) -> "tuple[dict, list]":
    """({token index where a line starts: what a "[" or "*" there would turn into an option of, or ""},
    sorted token indices where a line ends).  A line starts at the equation's start, after a row break
    \\\\ (and its \\\\*, \\\\[2pt]) and after \\begin{env} (and its [t], and the {rl} of an array); it
    ends at the end, at a row break and at \\end."""
    starts, ends = {0: ""}, [len(tokens)]

    def skip_space(i: int) -> int:
        while i < len(tokens) and tokens[i].isspace():
            i += 1
        return i

    def group_end(i: int) -> int:
        """Index after the {...} group that starts at tokens[i] (balanced), or -1."""
        depth = 0
        for j in range(i, len(tokens)):
            depth += {"{": 1, "}": -1}.get(tokens[j], 0)
            if not depth:
                return j + 1
        return -1

    def option_end(i: int) -> int:
        """Index after a [...] option at tokens[i] or after white space there (LaTeX looks past white
        space for an option), or i if there is none."""
        j = skip_space(i)
        if j < len(tokens) and tokens[j] == "[":
            close = next((k for k in range(j, len(tokens)) if tokens[k] == "]"), -1)
            if close >= 0:
                return close + 1
        return i

    for i, token in enumerate(tokens):
        if token == "\\\\":
            ends.append(i)
            k = i + 1
            star = skip_space(k)
            if star < len(tokens) and tokens[star] == "*":  # \\* (LaTeX looks past white space for it)
                k = star + 1
            after = option_end(k)
            # after a bare \\ a "[" or "*" would be read as its option or star; after \\* a "["
            starts[after] = "" if after != k else ("row" if k == i + 1 else "row*")
        elif token == "\\end":
            ends.append(i)
        elif token == "\\begin":
            j = skip_space(i + 1)
            if j >= len(tokens) or tokens[j] != "{":
                continue
            k = group_end(j)
            if k < 0:
                continue
            env = "".join(tokens[j + 1:k - 1]).strip()
            after = option_end(k) if env in _OPTION_ENVS else k  # \begin{aligned}[t]; matrix has none
            if env in _ARGUMENT_ENVS:
                after = skip_space(after)
                if after < len(tokens) and tokens[after] == "{":
                    after = group_end(after)
                if after < 0:
                    continue
            starts[after] = "begin" if after == k and env in _OPTION_ENVS else ""
    return starts, sorted(set(ends))


def _edge_spaces(tex: str) -> str:
    """Drop a space typed at the very start or end of the equation, or of a line of an aligned block or
    a matrix (texmath writes it "~" or "\\ "; with a thin space \\, next to it, that goes too): Word keeps
    the space typed after the last symbol, a LaTeX author does not write it.  Spaces inside a line are
    left alone, and so is a line start where what follows would become an option: [x] after a row break
    (\\\\[x]) or a \\begin{..} ([t]), * after a row break (\\\\*)."""
    tokens = _EDGE_TOKEN.findall(tex)
    starts, ends = _line_starts_and_ends(tokens)
    start_list = sorted(starts)
    drop = set()

    def edge_run(indices) -> List[int]:
        run = []
        for i in indices:
            if i in drop or not (tokens[i].isspace() or tokens[i] in _TYPED_SPACES or tokens[i] in _SMALL_SPACES):
                break
            run.append(i)
        return [i for i in run if not tokens[i].isspace()] if any(tokens[i] in _TYPED_SPACES for i in run) else []

    for start in start_list:
        stop = ends[bisect.bisect_left(ends, start)] if start <= ends[-1] else len(tokens)
        gone = edge_run(range(start, stop))
        nxt = next((i for i in range(start, stop) if i not in gone and not tokens[i].isspace()), None)
        guarded = {"row": ("[", "*"), "row*": ("[",), "begin": ("[",)}.get(starts[start], ())
        if gone and not (nxt is not None and tokens[nxt].startswith(guarded) and guarded):
            drop.update(gone)
    for end in ends:
        begin = start_list[bisect.bisect_right(start_list, end) - 1]
        drop.update(edge_run(range(end - 1, begin - 1, -1)))
    out = "".join(t for i, t in enumerate(tokens) if i not in drop)
    return out if out.strip() else tex
