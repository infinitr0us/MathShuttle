"""Rewrite LaTeX table column specs pandoc cannot read into ones it can, and keep S-column cells intact.

Pandoc's tabular reader handles ``l c r p{} m{} b{} X``, ``*{n}{...}``, ``|``, ``@{...}``, ``>{...}``
and ``<{...}``.  Anything else (``siunitx`` ``S`` / ``s``, ``\\newcolumntype`` letters, ``w`` / ``W``,
``!{...}``, ``D{...}``) makes it drop the table to running text.  Only specs containing something pandoc
does not read are rewritten; anything that cannot be resolved safely stays unchanged so no cells are lost.
"""
from __future__ import annotations

import re
from typing import Dict, List, Optional, Tuple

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

# Zero-argument layout commands dropped inside >{...}/<{...} of a rewritten spec.
_LAYOUT_ZERO = frozenset("\\" + n for n in (
    "centering raggedright raggedleft RaggedRight RaggedLeft Centering arraybackslash "
    "noindent ignorespaces unskip relax strut leavevmode par hfill hfil vfill vfil "
    "enskip quad qquad enspace thinspace negthinspace"
).split()) | {"\\,", "\\;", "\\!", "\\:"}

_LENGTH_UNIT = r"(?:pt|pc|in|bp|cm|mm|dd|cc|sp|em|ex|mu|px|fil|fill|filll)(?![A-Za-z])"
_HSIZE_EXPR = re.compile(
    r"\\dimexpr[\s\S]*?\\relax(?![A-Za-z@])"
    r"|(?:[+-]?\s*(?:(?:\d+(?:\.\d*)?|\.\d+)\s*(?:" + _LENGTH_UNIT +
    r"|\\(?:hsize|linewidth|textwidth|columnwidth|tabcolsep)(?![A-Za-z@]))"
    r"|\\(?:hsize|linewidth|textwidth|columnwidth|tabcolsep)(?![A-Za-z@]))\s*)+"
)
_SETLENGTH_TARGETS = frozenset("\\" + n for n in (
    "hsize linewidth textwidth columnwidth parskip parindent tabcolsep baselineskip leftskip rightskip"
).split())

# In S-column tables: commands that must not get {} before a following number.
_SKIP_BRACE_CMDS = frozenset("\\" + n for n in (
    "hskip vskip kern mkern mskip "
    "hline toprule midrule bottomrule endhead endfirsthead endfoot endlastfoot cr"
).split())

_SKIP_IN_S = re.compile(
    r"\\[^()\[\]a-zA-Z]|%[^\n]*|\$\$[\s\S]*?\$\$|\$(?:\\[\s\S]|[^$\\\n]|\n(?!\s*\n))*\$"
    r"|\\\([\s\S]*?\\\)|\\\[[\s\S]*?\\\]"
    r"|\\begin\s*\{(?P<env>(?:equation|align|alignat|gather|multline|flalign|eqnarray|displaymath|math)\*?)\}"
    r"[\s\S]*?\\end\s*\{(?P=env)\}"
    r"|\\ensuremath(?![A-Za-z@])\s*(?=\{)"
)
_S_NUM_FOLLOW = re.compile(r"\s+[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?!" + _LENGTH_UNIT + r")")
_S_CMD = re.compile(r"(\\[A-Za-z@]+)((?:\s*\[[^\[\]{}]*\])?)")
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
                if end < 0:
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
                if end < 0:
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


def _rewrite_s_body(body: str) -> str:
    """Keep S-column cells intact outside maths and comments: \\pm/\\times as Unicode, and {} after a
    command directly followed by whitespace and a non-length number."""
    def rewrite_plain(chunk: str) -> str:
        def repl(m: "re.Match") -> str:
            cmd, opt = m.group(1), m.group(2)
            if not opt and cmd == "\\pm":
                return "\u00b1"
            if not opt and cmd == "\\times":
                return "\u00d7"
            if cmd not in _SKIP_BRACE_CMDS and _S_NUM_FOLLOW.match(chunk, m.end()):
                return m.group(0) + "{}"
            return m.group(0)
        return _S_CMD.sub(repl, chunk)

    out: List[str] = []
    pos, n = 0, len(body)
    while pos < n:
        m = _SKIP_IN_S.search(body, pos)
        if not m:
            out.append(rewrite_plain(body[pos:]))
            break
        if m.start() > pos:
            out.append(rewrite_plain(body[pos:m.start()]))
        if m.group(0).startswith("\\ensuremath"):
            end = compat._group_end(body, m.end())
            if end > 0:
                out.append(body[m.start():end])
                pos = end
                continue
        out.append(m.group(0))
        pos = m.end()
    return "".join(out)


def _subtract_spans(ranges: List[Tuple[int, int]], exclude: List[Tuple[int, int]]) -> List[Tuple[int, int]]:
    """Merge `ranges` and cut out any sub-ranges in `exclude`."""
    if not ranges:
        return []
    merged: List[Tuple[int, int]] = []
    for a, b in sorted(ranges):
        if merged and a <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], b))
        else:
            merged.append((a, b))
    for xa, xb in sorted(exclude):
        nxt: List[Tuple[int, int]] = []
        for a, b in merged:
            if xb <= a or xa >= b:
                nxt.append((a, b))
            else:
                if a < xa:
                    nxt.append((a, xa))
                if xb < b:
                    nxt.append((xb, b))
        merged = nxt
    return merged


def would_rewrite(text: str, whole: str) -> bool:
    """True when `text` has at least one table whose column spec :func:`rewrite_tables` will rewrite."""
    if not _TABLE_BEGIN.search(text):
        return False
    defs = _parse_newcolumntypes(whole)
    has_siunitx = bool(_SIUNITX.search(_clean_source(whole)))
    plain = compat.without_verbatim(text)
    for m in _TABLE_BEGIN.finditer(plain):
        if compat._in_comment(plain, m.start()):
            continue
        span = _find_table_spec(plain, m.end(), m.group(1))
        if not span:
            continue
        spec = text[span[0] + 1:span[1] - 1]
        if not _is_pandoc_native(spec) and _rewrite_spec(spec, defs, has_siunitx) is not None:
            return True
    return False


def rewrite_tables(text: str, whole: str) -> str:
    """Rewrite unsupported table column specs (and S-column cell constructs) in `text` for pandoc."""
    if not _TABLE_BEGIN.search(text):
        return text
    defs = _parse_newcolumntypes(whole)
    has_siunitx = bool(_SIUNITX.search(_clean_source(whole)))
    plain = compat.without_verbatim(text)
    edits: List[Tuple[int, int, str]] = []
    headers: List[Tuple[int, int]] = []
    s_bodies: List[Tuple[int, int]] = []
    for m in _TABLE_BEGIN.finditer(plain):
        if compat._in_comment(plain, m.start()):
            continue
        env = m.group(1)
        span = _find_table_spec(plain, m.end(), env)
        if not span:
            continue
        headers.append((m.start(), span[1]))
        spec = text[span[0] + 1:span[1] - 1]
        if _is_pandoc_native(spec):
            continue
        res = _rewrite_spec(spec, defs, has_siunitx)
        if res is None:
            continue
        new_spec, has_s = res
        edits.append((span[0] + 1, span[1] - 1, new_spec))
        if has_s:
            body_end = _find_env_end(plain, span[1], env)
            if body_end > span[1]:
                s_bodies.append((span[1], body_end))
    if not edits:
        return text
    for a, b in _subtract_spans(s_bodies, headers):
        rewritten = _rewrite_s_body(text[a:b])
        if rewritten != text[a:b]:
            edits.append((a, b, rewritten))
    edits.sort(key=lambda e: e[0])
    out: List[str] = []
    last = 0
    for a, b, replacement in edits:
        out.append(text[last:a])
        out.append(replacement)
        last = b
    out.append(text[last:])
    return "".join(out)
