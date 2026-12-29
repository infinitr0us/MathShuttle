"""Rewrite LaTeX table column specs pandoc cannot read into ones it can, and keep the cells intact.

Pandoc's tabular reader handles ``l c r p{} m{} b{} X``, ``*{n}{...}``, ``|``, ``@{...}``, ``>{...}``
and ``<{...}``.  Anything else (``siunitx`` ``S`` / ``s``, ``\\newcolumntype`` letters, ``w`` / ``W``,
``!{...}``, ``D{...}``) makes it drop the table to running text.  Only specs containing something pandoc
does not read are rewritten; anything that cannot be resolved safely stays unchanged so no cells are lost.
"""
from __future__ import annotations

import re
from typing import Dict, List, Optional, Set, Tuple

from . import compat

_TABLE_BEGIN = re.compile(r"\\begin\s*\{(tabular\*?|tabularx|tabulary|longtable)\}")
_WIDTH_ENVS = frozenset(("tabular*", "tabularx", "tabulary"))
_NEWCOL = re.compile(r"\\newcolumntype(?![A-Za-z@])")
_SIUNITX = re.compile(r"\\(?:usepackage|RequirePackage)\s*(?:\[[^\]]*\])?\s*\{[^{}]*\bsiunitx\b[^{}]*\}")

# Declarations pandoc 3.15 knows in >{...}/<{...} without eating a following number.
_PANDOC_DECLS = frozenset("\\" + n for n in (
    "bfseries itshape ttfamily scshape slshape bf it em tt rm sl "
    "tiny scriptsize footnotesize small normalsize large Large LARGE huge Huge"
).split())

# Zero-argument layout commands (and fonts) dropped inside >{...}/<{...} of a rewritten spec.
_LAYOUT_ZERO = frozenset("\\" + n for n in (
    "centering raggedright raggedleft RaggedRight RaggedLeft Centering arraybackslash "
    "noindent ignorespaces unskip relax strut leavevmode par hfill hfil vfill vfil "
    "enskip quad qquad enspace thinspace negthinspace "
    "sffamily rmfamily normalfont mdseries upshape sf sc boldmath"  # (fonts pandoc does not know: only the look goes)
).split()) | {"\\,", "\\;", "\\!", "\\:"}

_LENGTH_UNIT = r"(?:pt|pc|in|bp|cm|mm|dd|cc|sp|em|ex|mu|px|fil|fill|filll)(?![A-Za-z])"
_HSIZE_EXPR = re.compile(
    r"\\dimexpr[\s\S]*?\\relax(?![A-Za-z@])"
    r"|(?:[+-]?\s*(?:(?:\d+(?:\.\d*)?|\.\d+)\s*(?:" + _LENGTH_UNIT +
    r"|\\(?:hsize|linewidth|textwidth|columnwidth|tabcolsep)(?![A-Za-z@]))"
    r"|\\(?:hsize|linewidth|textwidth|columnwidth|tabcolsep)(?![A-Za-z@]))\s*)+"
)
# What may stand in @{...} and !{...} of a rewritten spec: space and rules.  pandoc drops the group, so with anything
# else in it ($\pm$, a decimal point, an unknown command) two halves of one number would stand there unexplained.
_BETWEEN = re.compile(
    r"%[^\n]*|[~|]|\\[,;:!>/ ]"
    r"|\\(?:hspace|extracolsep|color|h?phantom)(?![A-Za-z@])\*?\s*(?:\[[^\[\]]*\]\s*)?(?:\{(?:[^{}]|\{[^{}]*\})*\}|\\[A-Za-z@]+)"
    r"|\\(?:hskip|kern|hfill?|hss|vrule|vline|quad|qquad|enspace|enskip|thinspace|tabcolsep|arrayrulewidth|linewidth"
    r"|textwidth|columnwidth|fill|strut|relax|ignorespaces|unskip)(?![A-Za-z@])"
    r"|(?:width|height|depth|plus|minus)(?![A-Za-z])"
    r"|[+-]?\s*(?:\d+\.?\d*|\.\d+)\s*(?:" + _LENGTH_UNIT + r"|(?=\\(?:tabcolsep|arrayrulewidth|linewidth|textwidth|columnwidth)))"
)
_SETLENGTH_TARGETS = frozenset("\\" + n for n in (
    "hsize linewidth textwidth columnwidth parskip parindent tabcolsep baselineskip leftskip rightskip"
).split())

# In S-column tables: signs that siunitx takes in a number, without $ (pandoc drops them, some with the number),
# and commands that must not get {} before a following number.
_SIGNS = {"pm": "\u00b1", "mp": "\u2213", "times": "\u00d7", "cdot": "\u00b7", "approx": "\u2248", "le": "\u2264",
          "leq": "\u2264", "ll": "\u226a", "ge": "\u2265", "geq": "\u2265", "gg": "\u226b", "infty": "\u221e"}
_SKIP_BRACE_CMDS = frozenset((
    "hskip vskip kern mkern mskip multirow multicolumn "
    "hline toprule midrule bottomrule endhead endfirsthead endfoot endlastfoot cr"
).split())

# A comment or a formula in the body of a table (nothing in them changes), or a command.
_IN_BODY = re.compile(
    r"%[^\n]*|\$\$[\s\S]*?\$\$|\$(?:\\[\s\S]|[^$\\\n]|\n(?!\s*\n))*\$"
    r"|\\\([\s\S]*?\\\)|\\\[[\s\S]*?\\\]"
    r"|\\begin\s*\{(?P<env>(?:equation|align|alignat|gather|multline|flalign|eqnarray|displaymath|math)\*?)\}"
    r"[\s\S]*?\\end\s*\{(?P=env)\}"
    r"|(?P<ensure>\\ensuremath(?![A-Za-z@])\s*(?=\{))"
    r"|\\(?P<command>[A-Za-z@]+)(?:\s*\[[^\[\]{}]*\])?|\\[\s\S]"
)
# What follows \cmidrule and \cline: [width](trim){2-3}, which pandoc prints into the next cell.
_RANGE = re.compile(r"\s*(?:\[[^\[\]]*\]\s*)?(?:\([^()]*\)\s*)?\{[^{}]*\}")
# A cell of two lines, \makecell[l]{a\\b}: pandoc drops its text, and gives up on the table in a \multirow.
_TWO_LINES = ("makecell", "shortstack", "thead")
_TWO_LINES_OPTIONS = re.compile(r"\*?\s*(?:\[[^\[\]]*\]\s*)?(?=\{)")
_OWN_TWO_LINES = re.compile(r"(?:command\s*\*?\s*\{?|def|\\let)\s*\\(%s)(?![A-Za-z@])" % "|".join(_TWO_LINES))
_NUMBER_FOLLOWS = re.compile(r"\s*[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?!\d|" + _LENGTH_UNIT + r")")
_MAX_DEPTH = 16


def _clean_source(text: str) -> str:
    return compat.without_verbatim(re.sub(r"(?<!\\)((?:\\\\)*)%[^\n]*", r"\1", text))


def _parse_newcolumntypes(whole: str) -> Dict[str, Tuple[int, Optional[str], str]]:
    """Map column letter -> (nargs, optional_default, body); last definition wins."""
    source = _clean_source(whole)
    defs: Dict[str, Tuple[int, Optional[str], str]] = {}
    for m in _NEWCOL.finditer(source):
        pos = compat._GAP.match(source, m.end()).end()
        if source[pos:pos + 1] == "{":
            end = compat._group_end(source, pos)
            if end < 0:
                continue
            name = source[pos + 1:end - 1].strip()
            pos = end
        elif pos < len(source):
            name = source[pos]
            pos += 1
        else:
            continue
        if len(name) != 1:
            continue
        pos = compat._GAP.match(source, pos).end()
        nargs, default = 0, None
        if source[pos:pos + 1] == "[":
            end = compat._bracket_end(source, pos)
            if end < 0:
                continue
            raw_n = source[pos + 1:end - 1].strip()
            if not raw_n.isdigit() or int(raw_n) > 9:
                continue
            nargs = int(raw_n)
            pos = compat._GAP.match(source, end).end()
            if nargs and source[pos:pos + 1] == "[":
                end = compat._bracket_end(source, pos)
                if end < 0:
                    continue
                default = source[pos + 1:end - 1]
                pos = compat._GAP.match(source, end).end()
        if source[pos:pos + 1] != "{":
            continue
        end = compat._group_end(source, pos)
        if end < 0:
            continue
        defs[name] = (nargs, default, source[pos + 1:end - 1])
    return defs


def _clean_decl_group(inner: str) -> Optional[str]:
    """Filter >{...}/<{...} in a rewritten spec: drop layout commands, keep pandoc-known declarations,
    and return None if anything else ($, text, unknown commands) is present."""
    kept: List[str] = []
    i, n = 0, len(inner)
    while i < n:
        gap = compat._GAP.match(inner, i)
        if gap.end() > i:
            i = gap.end()
            continue
        if inner[i] != "\\":
            return None
        cm = re.match(r"\\(?:[A-Za-z@]+|.)", inner[i:])
        if not cm:
            return None
        cmd = cm.group(0)
        end = i + cm.end()
        if cmd in _PANDOC_DECLS:
            kept.append(cmd)
            i = end
            continue
        if cmd in _LAYOUT_ZERO:
            i = end
            continue
        if cmd == "\\let":
            lm = re.match(r"\s*\\newline\s*=?\s*\\\\", inner[end:])
            if not lm:
                return None
            i = end + lm.end()
            continue
        if cmd in ("\\hspace", "\\vspace"):
            pos = end + (1 if inner[end:end + 1] == "*" else 0)
            pos = compat._GAP.match(inner, pos).end()
            if inner[pos:pos + 1] != "{":
                return None
            ge = compat._group_end(inner, pos)
            if ge < 0:
                return None
            i = ge
            continue
        if cmd in ("\\columncolor", "\\rowcolor", "\\color"):
            pos = compat._optional(inner, end, 1)
            pos = compat._GAP.match(inner, pos).end()
            if inner[pos:pos + 1] != "{":
                return None
            ge = compat._group_end(inner, pos)
            if ge < 0:
                return None
            i = compat._optional(inner, ge, 2) if cmd != "\\color" else ge
            continue
        if cmd == "\\hsize":
            pos = compat._GAP.match(inner, end).end()
            if inner[pos:pos + 1] == "=":
                pos = compat._GAP.match(inner, pos + 1).end()
            hm = _HSIZE_EXPR.match(inner, pos)
            if not hm:
                return None
            i = hm.end()
            continue
        if cmd == "\\setlength":
            a0, a1 = compat._argument(inner, end)
            b0, b1 = compat._argument(inner, a1)
            if a1 <= a0 or b1 <= b0 or compat._unbrace(inner[a0:a1]).strip() not in _SETLENGTH_TARGETS:
                return None
            i = b1
            continue
        return None
    return "".join(kept)


def _is_pandoc_native(spec: str, in_star: bool = False) -> bool:
    """True if pandoc already reads `spec` as-is (so it must not be rewritten)."""
    i, n = 0, len(spec)
    while i < n:
        gap = compat._GAP.match(spec, i)
        if gap.end() > i:
            i = gap.end()
            continue
        ch = spec[i]
        if ch in "lcrX|":
            i += 1
        elif ch in "pmb@":
            pos = compat._GAP.match(spec, i + 1).end()
            if spec[pos:pos + 1] != "{":
                return False
            end = compat._group_end(spec, pos)
            if end < 0:
                return False
            i = end
        elif ch in "><":
            pos = compat._GAP.match(spec, i + 1).end()
            if spec[pos:pos + 1] != "{":
                return False
            end = compat._group_end(spec, pos)
            if end < 0 or not spec[pos + 1:end - 1].strip():
                return False  # pandoc rejects empty >{}
            i = end
        elif ch == "*":
            if in_star:
                return False  # pandoc rejects nested *{n}{*{m}{...}}
            c0, c1 = compat._argument(spec, i + 1)
            if c1 <= c0 or not compat._unbrace(spec[c0:c1]).strip().isdigit():
                return False
            pos = compat._GAP.match(spec, c1).end()
            if spec[pos:pos + 1] != "{":
                return False
            end = compat._group_end(spec, pos)
            if end < 0 or not _is_pandoc_native(spec[pos + 1:end - 1], in_star=True):
                return False
            i = end
        else:
            return False
    return True


def _read_spec_arg(s: str, pos: int) -> Optional[Tuple[str, int]]:
    """Read one TeX argument in a column spec: `{...}` or a single token."""
    pos = compat._GAP.match(s, pos).end()
    if pos >= len(s):
        return None
    if s[pos] == "{":
        end = compat._group_end(s, pos)
        return (s[pos + 1:end - 1], end) if end > 0 else None
    if s[pos] == "\\":
        m = re.match(r"\\(?:[A-Za-z@]+|.)", s[pos:])
        return (m.group(0), pos + m.end()) if m else None
    return s[pos], pos + 1


def _rewrite_spec(spec: str, defs: Dict[str, Tuple[int, Optional[str], str]],
                  has_siunitx: bool) -> Optional[Tuple[str, bool]]:
    """Rewrite a column spec into one pandoc reads; returns (new_spec, used_siunitx_S) or None."""
    used_s = [False]

    def expand(s: str, depth: int) -> Optional[str]:
        if depth > _MAX_DEPTH:
            return None
        out: List[str] = []
        i, n = 0, len(s)
        while i < n:
            ch = s[i]
            if ch.isspace():
                j = i
                while j < n and s[j].isspace():
                    j += 1
                chunk = s[i:j]
                out.append(chunk if depth == 0 else (" " if chunk else ""))
                i = j
                continue
            if ch == "%":
                end = s.find("\n", i)
                i = end if end >= 0 else n
                continue
            if ch in defs:
                nargs, default, body = defs[ch]
                pos = i + 1
                args: List[str] = []
                if nargs and default is not None:
                    gpos = compat._GAP.match(s, pos).end()
                    if s[gpos:gpos + 1] == "[":
                        bend = compat._bracket_end(s, gpos)
                        if bend < 0:
                            return None
                        args.append(s[gpos + 1:bend - 1])
                        pos = bend
                    else:
                        args.append(default)
                while len(args) < nargs:
                    arg = _read_spec_arg(s, pos)
                    if arg is None:
                        return None
                    args.append(arg[0])
                    pos = arg[1]
                expanded = re.sub(r"#([1-9])", lambda m: args[int(m.group(1)) - 1]
                                  if int(m.group(1)) <= len(args) else m.group(0), body) if nargs else body
                piece = expand(expanded, depth + 1)
                if piece is None:
                    return None
                out.append(piece)
                if depth == 0:
                    out.append("\n" * s[i:pos].count("\n"))
                i = pos
                continue
            if ch in "lcrX|":
                out.append(ch)
                i += 1
                continue
            if ch in "pmb@":
                pos = compat._GAP.match(s, i + 1).end()
                if s[pos:pos + 1] != "{":
                    return None
                end = compat._group_end(s, pos)
                if end < 0 or (ch == "@" and _BETWEEN.sub("", s[pos:end]).strip("{} \t\n")):
                    return None
                if depth == 0:
                    out.append("\n" * s[i + 1:pos].count("\n"))
                    out.append(ch + s[pos:end])
                else:
                    out.append(ch + s[pos:end].replace("\n", " "))
                i = end
                continue
            if ch == "!":
                pos = compat._GAP.match(s, i + 1).end()
                if s[pos:pos + 1] != "{":
                    return None
                end = compat._group_end(s, pos)
                if end < 0 or _BETWEEN.sub("", s[pos:end]).strip("{} \t\n"):
                    return None
                if depth == 0:
                    out.append("\n" * s[i:end].count("\n"))
                i = end
                continue
            if ch in "><":
                pos = compat._GAP.match(s, i + 1).end()
                if s[pos:pos + 1] != "{":
                    return None
                end = compat._group_end(s, pos)
                if end < 0:
                    return None
                cleaned = _clean_decl_group(s[pos + 1:end - 1])
                if cleaned is None:
                    return None
                if cleaned:
                    out.append("%s{%s}" % (ch, cleaned))
                if depth == 0:
                    out.append("\n" * s[i:end].count("\n"))
                i = end
                continue
            if ch == "*":
                c_arg = _read_spec_arg(s, i + 1)
                if c_arg is None or not c_arg[0].strip().isdigit():
                    return None
                count = int(c_arg[0].strip())
                if count > 200:
                    return None
                pos = compat._GAP.match(s, c_arg[1]).end()
                if s[pos:pos + 1] != "{":
                    return None
                end = compat._group_end(s, pos)
                if end < 0:
                    return None
                inner = expand(s[pos + 1:end - 1], depth + 1)
                if inner is None:
                    return None
                inner = inner.strip()
                if count and inner:
                    out.append("".join([inner] * count) if "*" in inner else "*{%d}{%s}" % (count, inner))
                if depth == 0:
                    out.append("\n" * s[i:end].count("\n"))
                i = end
                continue
            if ch in ("S", "s") and has_siunitx:
                pos = i + 1
                gpos = compat._GAP.match(s, pos).end()
                if s[gpos:gpos + 1] == "[":
                    bend = compat._bracket_end(s, gpos)
                    if bend < 0:
                        return None
                    pos = bend
                if ch == "S":
                    out.append("r")
                    used_s[0] = True
                else:
                    out.append("l")
                if depth == 0:
                    out.append("\n" * s[i:pos].count("\n"))
                i = pos
                continue
            if ch in ("w", "W"):
                a_arg = _read_spec_arg(s, i + 1)
                if a_arg is None or a_arg[0].strip() not in ("l", "c", "r"):
                    return None
                pos = compat._GAP.match(s, a_arg[1]).end()
                if s[pos:pos + 1] != "{":
                    return None
                end = compat._group_end(s, pos)
                if end < 0:
                    return None
                out.append(a_arg[0].strip())
                if depth == 0:
                    out.append("\n" * s[i:end].count("\n"))
                i = end
                continue
            return None
        return "".join(out)

    rewritten = expand(spec, 0)
    if rewritten is None or not rewritten.strip():
        return None
    diff = spec.count("\n") - rewritten.count("\n")
    if diff > 0:
        rewritten += "\n" * diff
    return rewritten, used_s[0]


def _find_table_spec(plain: str, pos: int, env: str) -> Optional[Tuple[int, int]]:
    """(start, end) of the `{cols}` group after `\\begin{env}`, following LaTeX's argument order."""
    if env in _WIDTH_ENVS:
        pos = compat._GAP.match(plain, pos).end()
        if plain[pos:pos + 1] != "{":
            return None
        pos = compat._group_end(plain, pos)
        if pos < 0:
            return None
    pos = compat._GAP.match(plain, pos).end()
    if plain[pos:pos + 1] == "[":
        pos = compat._bracket_end(plain, pos)
        if pos < 0:
            return None
        pos = compat._GAP.match(plain, pos).end()
    if plain[pos:pos + 1] != "{":
        return None
    end = compat._group_end(plain, pos)
    return (pos, end) if end > 0 else None


def _find_env_end(plain: str, pos: int, env: str) -> int:
    """Start index of the matching `\\end{env}` (outside comments), or -1."""
    pat = re.compile(r"\\(begin|end)\s*\{" + re.escape(env) + r"\}")
    depth = 1
    for m in pat.finditer(plain, pos):
        if compat._in_comment(plain, m.start()):
            continue
        depth += 1 if m.group(1) == "begin" else -1
        if depth == 0:
            return m.start()
    return -1


def _body_edits(plain: str, start: int, end: int, siunitx: bool, own: Set[str]) -> List[Tuple[int, int, str]]:
    """What keeps the cells of a table as they are, outside maths and comments: \\hline for a rule under some of the
    columns, \\parbox for a cell of two lines (unless the paper has such a command of its `own`); with S columns
    also the signs of a number as characters, and {} after a command in front of a number, which pandoc drops with
    a command it does not know (in every table after \\addlinespace, where a row can start with a number)."""
    edits: List[Tuple[int, int, str]] = []
    pos = start
    while pos < end:
        m = _IN_BODY.search(plain, pos, end)
        if not m:
            break
        pos = m.end()
        if m["ensure"]:
            pos = max(pos, compat._group_end(plain, pos))
        elif m["command"] in ("cmidrule", "cline"):
            columns = _RANGE.match(plain, m.end("command"), end)
            if columns:
                pos = columns.end()
                edits.append((m.start(), pos, "\\hline " + "\n" * plain.count("\n", m.start(), pos)))
        elif m["command"] in _TWO_LINES and m["command"] not in own:
            options = _TWO_LINES_OPTIONS.match(plain, m.end("command"), end)
            if options:
                edits.append((m.start(), options.end(), "\\parbox{1cm}" + "\n" * options.group().count("\n")))
        elif not siunitx and m["command"] != "addlinespace":
            continue
        elif m["command"] in _SIGNS:
            edits.append((m.start(), m.start("command") + len(m["command"]), _SIGNS[m["command"]]))
        elif m["command"] and m["command"] not in _SKIP_BRACE_CMDS and _NUMBER_FOLLOWS.match(plain, m.end(), end):
            edits.append((m.end(), m.end(), "{}"))
    return edits


def rewrite_tables(text: str, whole: str) -> str:
    """The text with the column specs that pandoc does not read rewritten, and the cells it would spoil."""
    if not _TABLE_BEGIN.search(text):
        return text
    defs = _parse_newcolumntypes(whole)
    has_siunitx = bool(_SIUNITX.search(_clean_source(whole)))
    own = set(_OWN_TWO_LINES.findall(whole))
    plain = compat.without_verbatim(text)
    specs: List[Tuple[int, int, str]] = []
    cells = set()  # (a set: a table in a cell of another is in both bodies)
    for m in _TABLE_BEGIN.finditer(plain):
        if compat._in_comment(plain, m.start()):
            continue
        span = _find_table_spec(plain, m.end(), m.group(1))
        if not span:
            continue
        spec = text[span[0] + 1:span[1] - 1]
        res = None if _is_pandoc_native(spec) else _rewrite_spec(spec, defs, has_siunitx)
        if res:
            specs.append((span[0] + 1, span[1] - 1, res[0]))
        cells.update(_body_edits(plain, span[1], _find_env_end(plain, span[1], m.group(1)), bool(res and res[1]), own))
    out: List[str] = []
    last = 0
    for a, b, replacement in sorted(specs + [e for e in cells if not any(a <= e[0] < b for a, b, _ in specs)]):
        out += [text[last:a], replacement]
        last = b
    return "".join(out) + text[last:]
