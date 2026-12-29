# Changelog

What changed in each release of MathShuttle. The release pages on GitHub have the download files,
their SHA-256 sums and what each release was tested with.

## 0.10.3 (2026-12-29)

### Fixed
- A paper whose style file has its own `\title` or `\name` (ICASSP's `spconf.sty`) keeps its title and authors
  in the Word file.
- Tables with columns of the paper's own (`\newcolumntype`), of siunitx (`S`) or with `w{c}{2cm}` and `!{...}`
  come as Word tables; they came as running text. A note names the tables that still do, such as those with
  something printed between two columns (`S@{$\pm$}S`).
- A table cell of two lines (`\makecell`, `\shortstack`, `\thead`) keeps its text, and its table stays a table.
- The columns of a `\cmidrule(lr){2-3}` or `\cline{2-3}` are no longer printed into the next cell ("2-3 Method").
- A row that starts with a number keeps it after `\addlinespace`.

## 0.10.2 (2026-12-29)

### Fixed
- Blank and spacing-only equations (`$\!$`, `$\hspace{0pt}$`, `10$\,$GeV`, `$~$`, `$\quad$`) no longer abort
  Word export, are no longer marked as deleted by Compare, and come back cleanly in Markdown; a visible
  equation that cannot be read back at export is noted instead of aborting the export.
- Word to Markdown no longer loses Title, Subtitle or Date paragraphs inside Word content controls or text
  boxes (such as cover pages).
- Word to Markdown: a formula with `=` alone on a line, or a line that starts with `+`, `-` or `>`, fell apart
  on GitHub and in most Markdown viewers, which take such a line for a heading, a list or a quote.
- Raw LaTeX environments (`align`, `equation`, `gather`, ...) in Markdown files and passages now keep the
  author's macro spelling on export to Word and back to Markdown.
- A paper whose abstract is written as `\abstract{...}` (JHEP, Astronomy & Astrophysics and Springer classes)
  lost it in the Word file.
- Algorithms (`algpseudocode`, `algorithmic`) lost their caption and the conditions of `\If`, `\For` and
  `\While`. Each statement now has a line of its own, with the keywords LaTeX prints (`\NOT`, `\AND` and
  a paper's own wording of them too).
- Wide tables (`table*`), rotated ones (`sidewaystable`, `sidewaysfigure`) and `wrapfigure` lost their
  caption and label in the Word file.
- Table cells that start with a number vanished in columns set as `>{\centering\arraybackslash}p{...}`.
- Word export no longer stops at LaTeX3 code (`\ExplSyntaxOn`) in the text of a paper.
- A note now names the commands pandoc leaves out with maths or a drawing in them (`\tablefoot`,
  `tikzpicture`). Before, their contents went missing without a word.

## 0.10.1 (2026-12-26)

### Changed
- Works with pandoc 3.15, which *Download pandoc* and `get-pandoc` now install (3.14 before). Older
  versions keep working, one that MathShuttle downloaded too; `mathshuttle get-pandoc --force` replaces it.

### Fixed
- With pandoc 3.15, `\backslash` arrived in Office as the set-minus sign.
- With pandoc 3.15, symbols from Word and PowerPoint came back inside a needless `\mathrm`:
  `\mathrm{\Omega}` for `\Omega`, and `\mathrm{\hbar}`, which prints a different symbol, for `\hbar`.
- Compare no longer calls an equation changed because another pandoc version made the Word file
  (`\mathrm{\mu m}`, exported with 3.14 and compared with 3.15).
- Word's stacked fraction without a bar or brackets came back as `\binom`, which adds parentheses. It
  is now two rows without brackets. Real binomials stay `\binom`.

## 0.10.0 (2026-12-17)

### New
- LaTeXiT pictures in `.pptx` and `.docx` files (PDF drags in Mac PowerPoint and Word): *Open file...*
  and `extract` list their LaTeX in document order, with each picture's own preamble macros written out.
- Save a Word document as Markdown with LaTeX maths using *Whole file as Markdown...* or
  `mathshuttle markdown paper.docx -o paper.md`. Word files made from a passage or an equation list
  now keep the original LaTeX of unchanged equations too.

### Fixed
- IguanaTeX and LaTeXiT pictures that hold only text (no maths) are now reported as "text, no equation"
  instead of a LaTeX read failure, and a missing `\input` file in a picture is noted once in plain
  words instead of pandoc's raw include warning.

## 0.9.0 (2026-12-17)

### New
- Compare a Word file that came back from a co-author with the paper: the equations they changed,
  deleted, added, moved or commented, with their LaTeX, who changed them and the comments; a corrected
  copy of the `.tex` (environments, rows and labels kept, your macros written back where the equation had
  them) with a `.diff`, never overwriting a file. In the window of *Open file...* on a `.tex`, or
  `mathshuttle compare returned.docx paper.tex -o paper.revised.tex`. The Word export of a whole paper
  marks its equations for this (hidden bookmarks).
- Word export: an equation Word cannot take (tikz-cd, `\ce`, xy-pic) goes in as a picture drawn by your
  LaTeX, with its LaTeX as alt text, centred and numbered like the others; `--no-pictures` keeps the
  LaTeX text with the reason, as before.
- IguanaTeX and TeXPoint pictures on slides: *Open file...* and `extract` list their LaTeX, with each
  picture's own macros written out.

### Fixed
- An equation numbered at the right margin in Word (as the Word export writes them) read back as an
  `array` with `#(1)` in it; its number is now taken off and shown with its location.
- Tracked changes inside equations of a `.docx` are read as Word shows them with all changes accepted.
- Two copies made at the same moment (the window and a command, say) could leave one of them out of the
  memory that brings your LaTeX back from Office (Windows).
- *Expand macros* runs pandoc in its sandbox, so a definition cannot make it read other files.

## 0.8.0 (2026-11-28)

### New
- No terminal needed for pandoc: when it is not installed, the window offers to download it (pandoc's own
  release from GitHub, its size and SHA-256 checked, installed for you only), and so does
  `mathshuttle get-pandoc` on the command line.
- A Windows 11 look, light or dark as the system is set (the Sun Valley theme), with a calmer layout;
  the Mac keeps its own look.
- *Expand macros*: LaTeX output with your macros, the input's and the document's definitions and the
  built-in packs written out, for a place without your macro file: a web page, a chat, a submission form
  (`--expand-macros` for `convert` and `extract`).
- Help > *Copy details for a bug report*, issue templates, a shorter README with the reference in
  `docs/`, and this changelog.
- `pipx install mathshuttle` (on PyPI from this release on).
- Tests run on GitHub Actions on Windows, macOS and Linux for every change.

### Fixed
- In `.md` files, `\DeclarePairedDelimiter` definitions now apply to the equations.
- A macro named by one character (`\newcommand{\1}{\mathbf 1}`) is now read from macro files.

## 0.7.0 (2026-11-28)

### New
- A passage or a whole paper as a Word file: *Save as Word...* writes the input (a chat answer,
  Markdown notes, LaTeX) as a Word document with native equations; *Whole file as Word...* (or
  `mathshuttle word paper.tex -o paper.docx`) writes a whole `.tex` or `.md` paper with its title,
  authors, abstract, figures and own definitions.
- Equation numbers as LaTeX gives them, at the right margin, counted as LaTeX counts them and checked
  against the `.aux` file; `\eqref`, `\ref`, `\cref`, `\Cref`, `\autoref` and citations show what LaTeX
  prints.
- Your own LaTeX back: an equation copied with MathShuttle that returns from Word or PowerPoint unedited
  comes back as the LaTeX you wrote (macros, `\label`, spacing).
- Open file at document size: a filter, *Display only*, *Distinct only*, and the `.aux` numbers;
  `extract --display --unique --match`; one pandoc run for all equations of a document.

### Fixed
- A negative space as the base of a script (`e\!^{-x}`) gave Word incomplete MathML since 0.6.1.
- Word export details found by the reviews: tags with maths in them, footnotes, `subequations`,
  commented-out tags, raw LaTeX environments in Markdown.

## 0.6.1 (2026-11-27)

### Fixed
- Commas between brackets: Word made a comma or semicolon between brackets the separator of one bracket
  group and got nested groups wrong (`\max(\cos(a,b), 0)` showed as max(cos,(a,b)0)).
- Spaces: Word turned every space of a pasted equation into one ordinary space. `\,`, `\;`, `\quad` and
  `\qquad` now go to Office as the Unicode spaces Word keeps, and come back as the same commands.

## 0.6.0 (2026-11-27)

### New
- A paper's own definitions apply when you open it, also those pandoc does not apply itself
  (`\DeclarePairedDelimiter`, the `\foreach` alphabet loop), from the file, its `\input`s and a `.sty`
  next to it; the body alone is read when pandoc trips over a style file.
- Built-in packs: commands of physics, braket, slashed, tensor, AASTeX and siunitx are written out as
  their packages define them, unless you define them.
- Standard LaTeX that texmath rejected converts: `\hspace` in mm, `\kern`, `\text{a \textbf{b}}`,
  `\cfrac`, `\intertext`, `\sideset`, `\varlimsup`, `aligned[t]`, `\NewDocumentCommand` and more.
- Errors in plain words: the unknown command and a "did you mean", an unclosed brace, which equation.
- `-e TEXT`, `--version`, help texts with examples.

On 20 recent arXiv papers, the equations that could not be converted went from 829 of 9388 to 16 of 9550.

## 0.5.0 (2026-11-27)

### New
- Chat answers and Markdown notes can be pasted as they are; `.md` files are read the same way.
- Export a document's equations as a Word file (`extract FILE --docx OUT`).
- Install with pip: `mathshuttle` and `mathshuttle-gui`.

### Fixed
- Sized norm bars (`\left\lVert`, `\norm{x}` from `\DeclarePairedDelimiter`) paste into Word with the
  norm bar, not "parallel to".

## 0.4.0 (2026-11-27)

### New
- Pick which equation *Copy for Word/PowerPoint* copies; *Next* is the one after the last copied.
- Lines broken with Shift+Enter or *Insert Manual Break* in Word come back as one `aligned` block.
- The hotkey on the Mac (Control+Option+Shift+M).
- A note when a TeX annotation no longer matches its MathML.

## 0.3.0 (2026-11-27)

### New
- macOS: the whole app as a double-clickable `MathShuttle.app`, and the clipboard exchange with Word and
  PowerPoint for Mac.
- Paste from Word when Word copies no MathML (a sentence with equations; aligned lines on the Mac): the
  equations are read from the HTML Word copies along.

## 0.2.0 (2026-11-22)

First public release: LaTeX to Word and PowerPoint as native equations and back, your macros, Tidy
LaTeX, the hotkey on Windows, Open file for `.docx`, `.pptx`, `.tex` and `.md`, the LaTeX preview, and
conversion between LaTeX, MathML and OMML with eqn and Typst output.
