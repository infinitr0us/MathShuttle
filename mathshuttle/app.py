"""tkinter desktop UI: a local stand-in for https://johnmacfarlane.net/texmath.html
with direct Word / PowerPoint clipboard exchange."""
from __future__ import annotations

import ctypes
import json
import os
import queue
import re
import sys
import threading
import tkinter as tk
import traceback
import zipfile
from tkinter import filedialog
from tkinter import font as tkfont
from tkinter import ttk
from typing import Dict, Optional

from . import __version__, clipboard, compat, hotkeys, latex_wrap, preview, theme
from .convert import FORMAT_LABELS, MODES, Result, convert, input_equations, macro_notes, office_copy
from .latex_wrap import WRAPPERS
from .pandoc_engine import (INSTALL_HINT, READ_FORMATS, WRITE_FORMATS, ConversionError, Equation, PandocNotFound,
                            engine_description, engine_report)

SAMPLE = "\\begin{align}\n  \\nabla \\cdot \\mathbf{E} &= \\frac{\\rho}{\\varepsilon_0} \\\\\n  \\nabla \\times \\mathbf{B} - \\frac{1}{c^2}\\frac{\\partial \\mathbf{E}}{\\partial t} &= \\mu_0 \\mathbf{J}\n\\end{align}"

MAC = sys.platform == "darwin"
# the modifier of the app's own shortcuts, and of copy / paste in Office, as the user knows it
KEY = "Cmd" if MAC else "Ctrl"
APP_DATA = (os.path.join(os.path.expanduser("~"), "Library", "Application Support") if MAC
            else os.environ.get("APPDATA", os.path.expanduser("~")))
SETTINGS_PATH = os.path.join(APP_DATA, "MathShuttle", "settings.json")
# where the tool kept them under its former name (Equation Tool): read once if there are no settings yet
OLD_SETTINGS_PATH = os.path.join(APP_DATA, "EquationTool", "settings.json")
DEFAULT_GEOMETRY = "1200x720"
DEBOUNCE_MS = 450
MAX_SAVED_INPUT = 200_000  # characters of input kept for the next start

_HOTKEY_HELP = """\
  Hotkey (Control+Option+Shift+M, works in any program while MathShuttle runs, even minimised):
          an equation copied in Word / PowerPoint becomes LaTeX text on the clipboard;
          LaTeX text on the clipboard becomes an equation - then Cmd+V in Office.  The key
          is "hotkey" in the settings file (~/Library/Application Support/MathShuttle/
          settings.json), written with Windows' names: Alt there is Option, Cmd Command.
          macOS may ask once whether MathShuttle may paste from Word (paste privacy).""" if MAC else """\
  Hotkey (Ctrl+Alt+Shift+M, works in any program while MathShuttle runs, even minimised):
          an equation copied in Word / PowerPoint becomes LaTeX text on the clipboard;
          LaTeX text on the clipboard becomes an equation - then Ctrl+V in Office.  The key
          is "hotkey" in the settings file (%APPDATA%\\MathShuttle\\settings.json)."""

HELP = """MathShuttle %(version)s  -  texmath (via pandoc) running locally

INPUT (From)
  LaTeX   Any delimiters are recognised: bare, $...$, \\(...\\), $$...$$, \\[...\\],
          equation / align / gather / multline / eqnarray / alignat (+ starred),
          \\label, \\tag, \\nonumber, \\newcommand definitions, and several equations
          mixed with prose (each one is converted).  Input without any delimiter is
          one bare equation (even with $...$ inside \\text{} / \\mbox{}); it uses the Mode box.
          Plain-TeX font switches ({\\rm OOD}, \\cal L), \\notag, \\def / \\let macros,
          \\mathbbm, dcases, \\smash ... are rewritten for texmath, which does not know them.
  Macros...  your papers' macro files (math_commands.tex, a preamble) and extra
          definitions: \\newcommand, \\def, \\let, \\DeclareMathOperator,
          \\DeclarePairedDelimiter.  Every LaTeX input may then use those macros;
          LaTeX -> LaTeX output keeps them as you wrote them; with Expand macros
          ticked it writes them out (for a place without your macro file).
  MathML  <math> element(s), with or without the xmlns / XML prolog, also prefixed
          (<mml:math>) and with named entities (&InvisibleTimes;).
  OMML    <m:oMath> or <m:oMathPara>, alone or inside any Word XML.

OUTPUT (To)
  LaTeX   The "LaTeX wrapper" box picks the delimiters / environment.  Auto keeps
          the input's environment and otherwise uses \\[ \\] (display) or $ $ (inline).
          align <-> aligned, gather <-> gathered are converted as needed.
          Tidy LaTeX (MathML / OMML input): writes what an author would - \\mathrm{OOD},
          \\operatorname{softmax}, \\boldsymbol{\\theta}, \\binom, cases, a & = b - instead of
          texmath's literal rendering.
  MathML / OMML / eqn / Typst   Mode = Auto follows the input; Display / Inline force it.

WORD / POWERPOINT
  Copy for Word/PowerPoint   converts the input to MathML and places it on the clipboard
          in the "MathML" clipboard format; %(key)s+V in Word, PowerPoint or OneNote then
          inserts a native, editable equation (%(key)s+Shift+C).  align / aligned / split
          blocks arrive as an Office equation array, lined up at the = signs.  With several
          equations in the input, a menu lets you pick one; its first item, Next, is the
          one after the equation copied last (keys: N or a number; on the Mac, then Return).
  Paste from Word/PowerPoint   reads the equation you copied in Word / PowerPoint
          (select the equation, %(key)s+C) and converts it to LaTeX (%(key)s+Shift+V).
          A copied sentence with equations in it gives the LaTeX of each.
%(hotkey)s
  Open file...   every equation of a .docx / .pptx / .tex / .md file, with where it is.

LaTeX preview: the LaTeX side of the conversion as LaTeX sets it (needs latex + dvipng on PATH).

%(key)s+Enter converts; Auto-convert re-runs the conversion as you type.
""" % {"version": __version__, "key": KEY, "hotkey": _HOTKEY_HELP}


class _POINT(ctypes.Structure):
    _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]


class _CGPoint(ctypes.Structure):
    _fields_ = [("x", ctypes.c_double), ("y", ctypes.c_double)]


def _on_a_display_macos(x: int, y: int) -> bool:
    """CGGetDisplaysWithPoint; Quartz's global coordinates are Tk's on macOS (from the top left corner
    of the main display, growing downwards)."""
    try:
        displays_with_point = ctypes.CDLL("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics").CGGetDisplaysWithPoint
    except (OSError, AttributeError):
        return True
    displays_with_point.argtypes = [_CGPoint, ctypes.c_uint32, ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32)]
    displays_with_point.restype = ctypes.c_int32  # CGError, 0 = success
    count = ctypes.c_uint32(0)
    error = displays_with_point(_CGPoint(x, y), 0, None, ctypes.byref(count))
    return error != 0 or count.value > 0  # if Quartz cannot tell, trust the saved position


def _on_a_monitor(x: int, y: int) -> bool:
    if MAC:
        return _on_a_display_macos(x, y)
    try:
        monitor_from_point = ctypes.windll.user32.MonitorFromPoint
    except AttributeError:  # neither Windows nor macOS: on the X screen (all its monitors) as Tk sees it
        root = tk._default_root
        return root is None or (0 <= x < root.winfo_screenwidth() and 0 <= y < root.winfo_screenheight())
    monitor_from_point.argtypes = [_POINT, ctypes.c_uint32]
    monitor_from_point.restype = ctypes.c_void_p  # HMONITOR
    return bool(monitor_from_point(_POINT(x, y), 0))  # 0 = MONITOR_DEFAULTTONULL


def _enable_dpi_awareness() -> None:
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


class App(tk.Tk):
    def __init__(self) -> None:
        super().__init__()
        self.title("MathShuttle")
        self._seq = 0
        self._after_id: Optional[str] = None
        self._results: "queue.Queue[tuple]" = queue.Queue()
        self._polling = False
        self._running = 0  # conversion threads whose result has not been collected yet
        self._shown_args: Optional[tuple] = None  # conversion arguments of the result in the output pane
        self._last_copy: "tuple[Optional[tuple], int]" = (None, -1)  # (_copy_key, index) of the one copied last
        self._recalled: Optional[tuple] = None  # (pasted MathML, (LaTeX, display) it was copied from, or None)
        self._copy_menu: Optional[tk.Menu] = None
        self.settings = self._load_settings()
        # Tk's native macOS windowing, which has the Command modifier and the tk::mac:: hooks
        self.aqua = self.tk.call("tk", "windowingsystem") == "aqua"

        self._scale_fonts()
        self._build()
        self._apply_settings()
        self._bind_keys()
        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self.after(50, self._startup_check)

    # ---- UI construction --------------------------------------------------------------------
    def _scale_fonts(self) -> None:
        try:
            dpi = self.winfo_fpixels("1i")
            self.tk.call("tk", "scaling", dpi / 72.0)
        except Exception:
            pass
        ui = tkfont.nametofont("TkDefaultFont")
        if MAC:
            # Tk's default font there is the system font at the system size, which is 13 at Tk 8.6's 72 dpi
            # and 10 at Tk 9's 96 dpi: it stays as it is, and the monospace font (Menlo comes with every
            # macOS; Consolas does not) gets the same size
            self.mono = tkfont.Font(family="Menlo", size=abs(int(ui.actual("size"))) or 13)
        else:
            self.mono = tkfont.Font(family="Consolas", size=11)
            ui.configure(size=10)
        self.option_add("*Font", ui)
        self.theme_mode = theme.apply(self, self.settings.get("theme"))
        self.palette = theme.palette(self.theme_mode)
        style = ttk.Style(self)
        style.configure("TButton", padding=(10, 4))
        style.configure("Accent.TButton", padding=(12, 4))
        style.configure("Caption.TLabel", foreground=self.palette["muted"])
        style.configure("Status.TLabel", padding=(10, 3))
        style.configure("Engine.TLabel", padding=(10, 3), foreground=self.palette["muted"])
        if self.theme_mode == "dark":
            theme.dark_title_bar(self, True)

    def _build(self) -> None:
        pad = {"padx": 4, "pady": 3}
        self.src_var = tk.StringVar(value="latex")
        self.dst_var = tk.StringVar(value="omml")
        self.mode_var = tk.StringVar(value="auto")
        self.wrapper_var = tk.StringVar(value="auto")
        self.annotate_var = tk.BooleanVar(value=False)
        self.tidy_var = tk.BooleanVar(value=True)
        self.expand_var = tk.BooleanVar(value=False)
        self.auto_var = tk.BooleanVar(value=True)
        self.hotkey_var = tk.BooleanVar(value=True)
        self.preview_var = tk.BooleanVar(value=True)
        self._latex_found: Optional[bool] = None  # unknown until the startup check
        self.hotkey = hotkeys.DEFAULT
        self._listener: Optional[hotkeys.HotkeyListener] = None
        self.macro_files: list = []  # macro files and extra definitions for LaTeX input (Macros...)
        self.macro_text = ""

        # --- formats and options (fixed height) ---
        top = ttk.Frame(self, padding=(10, 8, 10, 0))
        top.pack(fill="x")
        self._top = top
        formats = ttk.Frame(top)
        formats.pack(fill="x")
        ttk.Label(formats, text="From").pack(side="left")
        self.src_box = self._combo(formats, [(k, FORMAT_LABELS[k]) for k in READ_FORMATS], self.src_var, 18)
        self.src_box.pack(side="left", padx=(8, 6))
        ttk.Button(formats, text="⇄", width=3, command=self.swap).pack(side="left")
        ttk.Label(formats, text="To").pack(side="left", padx=(10, 0))
        self.dst_box = self._combo(formats, [(k, FORMAT_LABELS[k]) for k in WRITE_FORMATS], self.dst_var, 18)
        self.dst_box.pack(side="left", padx=(8, 20))
        ttk.Label(formats, text="Mode").pack(side="left")
        self.mode_box = self._combo(formats, MODES, self.mode_var, 9)
        self.mode_box.pack(side="left", padx=(8, 0))
        ttk.Button(formats, text="?", width=3, command=self.show_help).pack(side="right")
        self.macros_button = ttk.Button(formats, text="Macros...", command=self.edit_macros)
        self.macros_button.pack(side="right", padx=(0, 8))

        # what the conversion does: the LaTeX wrapper and the options of one direction or format
        conversion = ttk.Frame(top)
        conversion.pack(fill="x", pady=(8, 0))
        ttk.Label(conversion, text="LaTeX wrapper").pack(side="left")
        self.wrapper_box = self._combo(conversion, WRAPPERS, self.wrapper_var, 34)
        self.wrapper_box.pack(side="left", padx=(8, 14))
        self.expand_chk = ttk.Checkbutton(conversion, text="Expand macros", variable=self.expand_var,
                                          command=self._schedule)
        self.expand_chk.pack(side="left", padx=(0, 10))
        self.tidy_chk = ttk.Checkbutton(conversion, text="Tidy LaTeX from Office", variable=self.tidy_var,
                                        command=self._schedule)
        self.tidy_chk.pack(side="left", padx=(0, 10))
        self.annotate_chk = ttk.Checkbutton(conversion, text="TeX annotation", variable=self.annotate_var,
                                            command=self._schedule)
        self.annotate_chk.pack(side="left")

        # how the app works (the button bar below keeps only actions, so that it fits)
        switches = ttk.Frame(top)
        switches.pack(fill="x", pady=(2, 0))
        ttk.Checkbutton(switches, text="Auto-convert", variable=self.auto_var, command=self._schedule).pack(side="left")
        self.preview_chk = ttk.Checkbutton(switches, text="LaTeX preview", variable=self.preview_var,
                                           command=self._toggle_preview, state="disabled")
        self.preview_chk.pack(side="left", padx=(10, 0))
        self.hotkey_chk = ttk.Checkbutton(switches, variable=self.hotkey_var, command=self._toggle_hotkey)
        self.hotkey_chk.pack(side="left", padx=(10, 0))

        # --- status bar and button bar are packed before the panes so they always stay visible ---
        # Two panes: conversion progress / messages on the left, the engine version (pandoc +
        # texmath) permanently on the right, so the messages never hide it.
        bar = ttk.Frame(self)
        bar.pack(fill="x", side="bottom")
        ttk.Separator(bar).pack(fill="x", side="top")
        self.engine_var = tk.StringVar(value="")
        ttk.Label(bar, textvariable=self.engine_var, style="Engine.TLabel").pack(side="right")
        self.status_var = tk.StringVar(value="")
        self.status_label = ttk.Label(bar, textvariable=self.status_var, anchor="w", style="Status.TLabel")
        self.status_label.pack(side="left", fill="x", expand=True)

        bottom = ttk.Frame(self, padding=(10, 4, 10, 8))
        bottom.pack(fill="x", side="bottom")
        self._bottom_bar = bottom
        ttk.Button(bottom, text="Open file...", command=self.open_document).pack(side="left")
        ttk.Button(bottom, text="Save as Word...", command=self.save_as_word).pack(side="left", padx=(6, 0))
        ttk.Button(bottom, text="Clear", command=self.clear).pack(side="left", padx=(6, 0))

        # --- the LaTeX preview (above the buttons; shown when a LaTeX installation is found) ---
        paper = self.palette["preview"]
        self.preview_frame = tk.Frame(self, bg=paper, height=10, highlightthickness=1,
                                      highlightbackground=self.palette["border"])
        self.preview_label = tk.Label(self.preview_frame, bg=paper, anchor="w", justify="left", padx=10, pady=6)
        self.preview_label.pack(fill="x")
        self._preview_image = None  # keeps the PhotoImage alive
        self._preview_seq = 0
        self._last_result: Optional[tuple] = None  # (Result, conversion args) of the output on show
        ttk.Button(bottom, text="Paste from Word/PowerPoint", command=self.paste_from_office,
                   style=self._accent()).pack(side="right")
        self.copy_button = ttk.Button(bottom, text="Copy for Word/PowerPoint", command=self.copy_for_office,
                                      style=self._accent())
        self.copy_button.pack(side="right", padx=(0, 6))
        ttk.Button(bottom, text="Copy output", command=self.copy_output).pack(side="right", padx=(0, 6))
        ttk.Button(bottom, text="Convert", command=self.convert_now).pack(side="right", padx=(0, 6))

        # --- input / output panes (take the remaining space) ---
        paned = ttk.PanedWindow(self, orient="horizontal")
        paned.pack(fill="both", expand=True, padx=10, pady=(8, 6))
        self.input_caption = tk.StringVar(value="Input")
        self.output_caption = tk.StringVar(value="Output")
        self.input = self._text(paned, self.input_caption)
        self.output = self._text(paned, self.output_caption)
        paned.add(self.input.master, weight=1)
        paned.add(self.output.master, weight=1)
        self.output.tag_configure("error", foreground=self.palette["error"])

        for var in (self.src_var, self.dst_var, self.mode_var, self.wrapper_var):
            var.trace_add("write", lambda *_: self._on_option_change())
        self.input.bind("<<Modified>>", self._on_input_modified)

    def _accent(self) -> str:
        """The style of the main actions: the theme's accent button (Tk's own look has none)."""
        return "Accent.TButton" if self.theme_mode in ("light", "dark") else "TButton"

    def _combo(self, parent, items, var, width):
        keys = [k for k, _ in items]
        labels = [lbl for _, lbl in items]
        box = ttk.Combobox(parent, values=labels, state="readonly", width=width)

        def sync_from_var(*_):
            key = var.get()
            if key in keys:
                box.current(keys.index(key))

        box.bind("<<ComboboxSelected>>", lambda e: var.set(keys[box.current()]))
        var.trace_add("write", sync_from_var)
        sync_from_var()
        return box

    def _text(self, parent, caption: Optional[tk.StringVar] = None) -> tk.Text:
        frame = ttk.Frame(parent, padding=(0, 0, 4, 0))
        if caption is not None:
            ttk.Label(frame, textvariable=caption, style="Caption.TLabel").pack(side="top", anchor="w", pady=(0, 4))
        text = tk.Text(frame, wrap="word", undo=True, font=self.mono, padx=8, pady=8, width=40, height=8)
        theme.style_text(text, self.theme_mode)
        scroll = ttk.Scrollbar(frame, command=text.yview)
        text.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        text.pack(side="left", fill="both", expand=True)
        text.bind("<Control-a>", lambda e: (text.tag_add("sel", "1.0", "end-1c"), "break")[1])
        if self.aqua:
            text.bind("<Command-a>", lambda e: (text.tag_add("sel", "1.0", "end-1c"), "break")[1])
        return text

    def _bind_keys(self) -> None:
        self.bind_all("<Control-Return>", lambda e: self.convert_now())
        for w in (self.input, self.output):  # do not also insert a newline
            w.bind("<Control-Return>", lambda e: (self.convert_now(), "break")[1])
        self.bind_all("<Control-Shift-C>", lambda e: self.copy_for_office())
        self.bind_all("<Control-Shift-c>", lambda e: self.copy_for_office())
        self.bind_all("<Control-Shift-V>", lambda e: self.paste_from_office())
        self.bind_all("<Control-Shift-v>", lambda e: self.paste_from_office())
        self.bind_all("<F1>", lambda e: self.show_help())
        if self.aqua:  # the Command key too: what Mac users press (the Control keys above keep working)
            self.bind_all("<Command-Return>", lambda e: self.convert_now())
            for w in (self.input, self.output):
                w.bind("<Command-Return>", lambda e: (self.convert_now(), "break")[1])
            self.bind_all("<Command-Shift-C>", lambda e: self.copy_for_office())
            self.bind_all("<Command-Shift-c>", lambda e: self.copy_for_office())
            self.bind_all("<Command-Shift-V>", lambda e: self.paste_from_office())
            self.bind_all("<Command-Shift-v>", lambda e: self.paste_from_office())
            # Quit in the application menu (Cmd+Q) would end Tk without WM_DELETE_WINDOW, losing the
            # settings and the input; Help in the Help menu opens this app's help
            self.createcommand("tk::mac::Quit", self._on_close)
            self.createcommand("tk::mac::ShowHelp", self.show_help)

    # ---- settings -----------------------------------------------------------------------------
    def _load_settings(self) -> dict:
        path = SETTINGS_PATH
        if not os.path.exists(path) and SETTINGS_PATH.endswith(os.path.join("MathShuttle", "settings.json")):
            path = OLD_SETTINGS_PATH  # first start after the rename; they are saved under the new name on exit
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
        except Exception:
            return {}
        return data if isinstance(data, dict) else {}

    def _restore_geometry(self, geometry) -> None:
        """Apply a saved geometry; drop a position that is on no monitor any more (a disconnected
        second screen), and ignore a malformed value rather than failing to start."""
        m = re.fullmatch(r"(\d+)x(\d+)([+-])(-?\d+)([+-])(-?\d+)", geometry) if isinstance(geometry, str) else None
        # An offset from the right / bottom edge (-X-Y: only from an edited settings file, Tk reports a
        # position the app set itself as +X+Y) cannot be checked against the monitors: keep the size only.
        if m and ("-" in m.group(3, 5) or not _on_a_monitor(int(m.group(4)) + 60, int(m.group(6)) + 15)):
            geometry = "%sx%s" % m.group(1, 2)  # (x + 60, y + 15) is a point in the title bar
        try:
            self.geometry(geometry)
        except tk.TclError:
            self.geometry(DEFAULT_GEOMETRY)

    def _apply_settings(self) -> None:
        s = self.settings
        for var, key, allowed in ((self.src_var, "src", READ_FORMATS), (self.dst_var, "dst", WRITE_FORMATS),
                                  (self.mode_var, "mode", [k for k, _ in MODES]),
                                  (self.wrapper_var, "wrapper", [k for k, _ in WRAPPERS])):
            if s.get(key) in allowed:
                var.set(s[key])
        self.auto_var.set(bool(s.get("auto_convert", True)))
        self.annotate_var.set(bool(s.get("annotate", False)))
        self.tidy_var.set(bool(s.get("tidy", True)))
        self.expand_var.set(bool(s.get("expand_macros", False)))
        self.hotkey_var.set(bool(s.get("hotkey_enabled", True)))
        self.preview_var.set(bool(s.get("preview", True)))
        if isinstance(s.get("hotkey"), str):
            try:
                hotkeys.parse(s["hotkey"])
                self.hotkey = s["hotkey"]
            except ValueError:
                pass  # keep the default; the settings file was edited by hand
        self.hotkey_chk.configure(text="Hotkey %s" % hotkeys.display(self.hotkey))
        if hotkeys.UNAVAILABLE:
            self.hotkey_var.set(False)
            self.hotkey_chk.configure(text="Hotkey (%s)" % hotkeys.UNAVAILABLE, state="disabled")
        files = s.get("macro_files")
        self.macro_files = [f for f in files if isinstance(f, str)] if isinstance(files, list) else []
        self.macro_text = s.get("macro_text") if isinstance(s.get("macro_text"), str) else ""
        self._update_macros_label()
        self._restore_geometry(s.get("geometry", DEFAULT_GEOMETRY))
        # as wide as the rows of options and buttons need (on a 150 % screen that is more than 960 pixels),
        # but never wider than the screen
        self.update_idletasks()
        self.minsize(min(max(960, self.winfo_reqwidth()), self.winfo_screenwidth() - 40), 420)
        self.input.insert("1.0", s.get("input") or SAMPLE)
        self.input.edit_modified(False)
        self._update_option_states()

    def _save_settings(self) -> None:
        text = self.input.get("1.0", "end-1c")
        data = {"src": self.src_var.get(), "dst": self.dst_var.get(), "mode": self.mode_var.get(),
                "wrapper": self.wrapper_var.get(), "auto_convert": self.auto_var.get(),
                "annotate": self.annotate_var.get(), "tidy": self.tidy_var.get(),
                "expand_macros": self.expand_var.get(),
                "hotkey": self.hotkey,
                # where there is no hotkey, the box is off without the user's say: keep their choice
                "hotkey_enabled": (bool(self.settings.get("hotkey_enabled", True)) if hotkeys.UNAVAILABLE
                                   else self.hotkey_var.get()),
                "preview": self.preview_var.get(),
                "macro_files": self.macro_files, "macro_text": self.macro_text, "geometry": self.geometry(),
                # whole or not at all: a cut could land inside an equation, and a very large input
                # (a whole document.xml) would be reloaded and converted again at every start
                "input": text if len(text) <= MAX_SAVED_INPUT else ""}
        if self.settings.get("theme") in theme.CHOICES:  # set by hand in the file: kept
            data["theme"] = self.settings["theme"]
        try:
            os.makedirs(os.path.dirname(SETTINGS_PATH), exist_ok=True)
            with open(SETTINGS_PATH, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=1)
        except Exception:
            pass

    def _on_close(self) -> None:
        self._save_settings()
        self._stop_hotkey()
        if getattr(self, "_fetching", False):  # a pandoc download: stopped, its part file removed
            self._fetch_cancel.set()
            self._fetch_thread.join(timeout=5)
        self.destroy()

    # ---- events ---------------------------------------------------------------------------------
    def _startup_check(self) -> None:
        try:
            self.engine_var.set(engine_description())
        except PandocNotFound as e:
            self.engine_var.set("pandoc not found")
            self._set_status("pandoc, the conversion engine, is not installed", error=True)
            self._show_pandoc_banner(str(e))
            return
        except Exception as e:  # pragma: no cover
            self.engine_var.set("engine check failed")
            self._set_status("pandoc check failed: %s" % e, error=True)
            return
        self._set_status("Ready")
        self._toggle_hotkey()
        self._in_background(preview.tools, self._latex_checked)  # latex --version takes a moment
        self._schedule()

    # ---- pandoc missing: offer to download it -----------------------------------------------------
    def _show_pandoc_banner(self, reason: str) -> None:
        """A strip at the top of the window: pandoc is missing, Download installs pandoc's own release
        (checked against its SHA-256) for this user.  Not offered when MATHSHUTTLE_PANDOC names a file
        that is not there: that setting would still win over the download."""
        from . import pandoc_engine, pandoc_fetch
        if getattr(self, "_banner", None) is not None:
            self._banner.destroy()
        banner = ttk.Frame(self, padding=(12, 10), style="Card.TFrame" if self.theme_mode != "native" else "TFrame")
        banner.pack(side="top", fill="x", padx=10, pady=(10, 0), before=self._top)
        self._banner = banner
        env_name, env_value = pandoc_engine._env_pandoc()
        self._banner_text = tk.StringVar(self)
        ttk.Label(banner, textvariable=self._banner_text, wraplength=760, justify="left").pack(side="left", fill="x",
                                                                                           expand=True)
        buttons = ttk.Frame(banner)
        buttons.pack(side="right")
        if env_value:
            self._banner_text.set(reason)
            return
        try:
            size = " (%d MB)" % round(pandoc_fetch._release_asset().size / 1e6)
        except pandoc_fetch.FetchError as e:  # no release for this system: only the manual way
            self._banner_text.set(str(e))
            return
        self._banner_text.set("MathShuttle needs pandoc, the conversion engine, and it is not installed. "
                              "Download pandoc %s%s from pandoc's own release (checked before it is used), "
                              "or install it yourself with  %s." % (pandoc_fetch.PANDOC_VERSION, size, INSTALL_HINT))
        self._fetch_progress = ttk.Progressbar(buttons, length=160, mode="determinate", maximum=100)
        self._fetch_button = ttk.Button(buttons, text="Download pandoc", style=self._accent(),
                                        command=self._download_pandoc)
        self._fetch_button.pack(side="right")

    def _download_pandoc(self) -> None:
        from . import pandoc_engine, pandoc_fetch
        cancel = threading.Event()
        state = {"done": 0, "total": None}

        def progress(done, total):  # (in the download thread: only numbers are handed over)
            state["done"], state["total"] = done, total

        def cancel_download():
            cancel.set()
            self._fetch_button.configure(state="disabled")

        def tick():
            # (after the end, a tick still queued must not put the progress back over the message)
            if not self._fetching or not self._fetch_progress.winfo_exists() or cancel.is_set():
                return
            if state["total"]:
                self._fetch_progress.configure(value=100 * state["done"] / state["total"])
                self._banner_text.set("Downloading pandoc %s: %d of %d MB" % (
                    pandoc_fetch.PANDOC_VERSION, state["done"] // 1_000_000, state["total"] // 1_000_000))
            if self._fetching:
                self.after(150, tick)

        def finished(path, error):
            self._fetching = False
            if error is None:
                pandoc_engine.reset_pandoc()
                self._banner.destroy()
                self._banner = None
                self._startup_check()
                self._set_status("pandoc %s installed: %s" % (pandoc_fetch.PANDOC_VERSION, path))
                return
            self._fetch_progress.pack_forget()
            self._fetch_button.configure(text="Try again", state="normal", style=self._accent(),
                                         command=self._download_pandoc)
            if isinstance(error, pandoc_fetch.FetchCancelled):
                self._banner_text.set("The download was cancelled. Nothing was installed.")
            else:
                message = str(error) if isinstance(error, pandoc_fetch.FetchError) else repr(error)
                self._banner_text.set(message)

        self._fetching = True
        self._fetch_cancel = cancel  # closing the window stops the download (its part file is removed)
        self._fetch_progress.configure(value=0)
        self._fetch_progress.pack(side="right", padx=(0, 10))
        self._fetch_button.configure(text="Cancel", style="TButton", command=cancel_download)
        self._banner_text.set("Downloading pandoc %s..." % pandoc_fetch.PANDOC_VERSION)
        self._fetch_thread = self._in_background(lambda: pandoc_fetch.install(progress=progress, cancel=cancel),
                                                 finished)
        self.after(150, tick)

    def _update_option_states(self) -> None:
        src, dst = self.src_var.get(), self.dst_var.get()
        self.wrapper_box.configure(state="readonly" if dst == "latex" else "disabled")
        self.annotate_chk.configure(state="normal" if dst == "mathml" else "disabled")
        self.tidy_chk.configure(state="normal" if src != "latex" else "disabled")
        self.expand_chk.configure(state="normal" if src == dst == "latex" else "disabled")
        self.input_caption.set("Input: %s" % FORMAT_LABELS.get(src, src))
        self.output_caption.set("Output: %s" % FORMAT_LABELS.get(dst, dst))

    def _macro_key(self) -> tuple:
        """The macro files (with their modification times: an edited file gives another result), the text."""
        return (tuple(self.macro_files), self.macro_text, compat.file_stamps(self.macro_files))

    def _macros(self, key: Optional[tuple] = None) -> Optional[compat.Macros]:
        files, text, _ = key or self._macro_key()
        return compat.load_macros(files, text)

    def _update_macros_label(self) -> None:
        macros = self._macros()
        self.macros_button.configure(text="Macros (%d)..." % len(macros) if macros is not None else "Macros...")

    def _on_option_change(self) -> None:
        self._update_option_states()
        self._schedule()

    def _on_input_modified(self, _event=None) -> None:
        if self.input.edit_modified():
            self.input.edit_modified(False)
            self._schedule()

    def _schedule(self) -> None:
        if self._after_id:
            self.after_cancel(self._after_id)
            self._after_id = None
        if self.auto_var.get():
            self._after_id = self.after(DEBOUNCE_MS, self.convert_now)

    # ---- actions --------------------------------------------------------------------------------
    def _conversion_args(self) -> tuple:
        """(text, src, dst, mode, wrapper, annotate, tidy, macro key, expand macros): everything a result
        depends on."""
        return (self.input.get("1.0", "end-1c"), self.src_var.get(), self.dst_var.get(), self.mode_var.get(),
                self.wrapper_var.get(), self.annotate_var.get(), self.tidy_var.get(), self._macro_key(),
                self.expand_var.get())

    def _new_conversion(self) -> None:
        """Results of conversions still running are stale from now on, and so is a pending debounced
        one (typing, option change): the conversion about to start replaces them."""
        if self._after_id:
            self.after_cancel(self._after_id)
            self._after_id = None
        self._seq += 1

    def convert_now(self) -> None:
        self._new_conversion()
        args = self._conversion_args()
        if not args[0].strip():
            self._set_output("")
            self._set_status("")
            self._clear_preview()
            return
        self._start(args)

    def _start(self, args, swap: bool = False) -> None:
        """Convert `args` in a background thread; with `swap`, the result completes a Swap."""
        self._set_status("Converting...")
        self._running += 1
        threading.Thread(target=self._worker, args=(self._seq, args, swap), daemon=True).start()
        if not self._polling:
            self._polling = True
            self.after(30, self._poll_results)

    def _worker(self, seq: int, args, swap: bool) -> None:
        """Runs in a background thread; only ever touches the queue."""
        try:
            result: object = convert(*args[:6], macros=self._macros(args[7]), tidy=args[6], expand_macros=args[8])
            recalled = self._recalled
            if (recalled and recalled[1] and recalled[0] == args[0] and args[1] == "mathml" and args[2] == "latex"
                    and args[6] and isinstance(result, Result)):
                # pasted from Office unedited: the LaTeX it was copied from, as written (recall); not
                # when Tidy is off, which asks for texmath's own LaTeX
                from . import recall
                tex, display = recalled[1]
                display = display if args[3] == "auto" else args[3] == "display"
                display = not latex_wrap.wrapper_is_inline(args[4], display)
                notes = [recall.NOTE]
                if latex_wrap.numbering_conflict(tex, args[4], display):
                    notes.append("\\tag / \\label commands were kept, but LaTeX allows no \\tag and at most one "
                                 "\\label in this wrapper - edit them, or choose the align wrapper.")
                result = Result([Equation(tex, latex_wrap.output_is_display(tex, args[4], display))],
                                [latex_wrap.wrap(tex, args[4], display)], notes)
        except (ConversionError, PandocNotFound) as e:
            result = e
        except Exception:  # pragma: no cover
            result = ConversionError("Unexpected error:\n" + traceback.format_exc())
        self._results.put((seq, args, result, swap))

    def _poll_results(self) -> None:
        while True:
            try:
                seq, args, result, swap = self._results.get_nowait()
            except queue.Empty:
                break
            self._running -= 1
            self._finish(seq, args, result, swap)
        if self._running:
            self.after(30, self._poll_results)
        else:
            self._polling = False

    def _finish(self, seq: int, args, result, swap: bool = False) -> None:
        if seq != self._seq:
            return  # a newer conversion has been started, or the input was cleared
        if swap and self._conversion_args() != args:
            # input or options changed while converting (auto-convert off: no newer conversion)
            self._set_status("Swap cancelled: the input or the options changed", error=True)
            return
        if isinstance(result, Exception):
            self._clear_preview()  # the picture of the previous result no longer applies
            self._set_output(str(result), error=True)
            self._set_status("Cannot swap: the input does not convert" if swap else "Conversion failed", error=True)
            return
        assert isinstance(result, Result)
        if swap:
            self._swap_with(args, result.text)
            return
        self._set_output(result.text)
        self._shown_args = args
        self._last_result = (result, args)
        self._start_preview(result, args)
        n = len(result.equations)
        mode = "display" if result.equations[0].display else "inline"
        summary = "%s \u2192 %s  (%s%s)" % (FORMAT_LABELS[args[1]], FORMAT_LABELS[args[2]],
                                             "%d equations, " % n if n > 1 else "", mode)
        self._set_status("  ".join([summary] + result.notes))

    def copy_output(self) -> None:
        text = self.output.get("1.0", "end-1c")
        if not text.strip():
            self._set_status("Nothing to copy", error=True)
            return
        self.clipboard_clear()
        self.clipboard_append(text)
        self._set_status("Output copied to the clipboard as text")

    def copy_for_office(self) -> None:
        """Word and PowerPoint paste one equation at a time: with several in the input, a menu lists
        them, after a first item "Next", the equation after the one copied last.  Keys: N (Windows; on the
        Mac N, then Return) copies the next one, 1-9 the one with that number."""
        text = self.input.get("1.0", "end-1c")
        if not text.strip():
            self._set_status("Nothing to copy", error=True)
            return
        # what the menu shows is what its items copy: input, settings and macros as they are now
        key = self._copy_key(text)
        macros = self._macros(key[4])
        try:
            eqs = input_equations(text, key[1], key[2], key[3])
        except (ConversionError, PandocNotFound) as e:
            self._set_output(str(e), error=True)
            self._set_status("Could not copy the equation", error=True)
            return
        if len(eqs) <= 1:
            self.copy_equation(0, key, eqs, macros)
            return
        labels = []
        for i, eq in enumerate(eqs):
            label = " ".join(eq.tex.split())
            labels.append("%d   %s" % (i + 1, label if len(label) <= 70 else label[:67] + "..."))
        last = self._last_copy[1] if self._last_copy[0] == key else -1
        nxt = (last + 1) % len(eqs)
        if self._copy_menu is not None:
            self._copy_menu.destroy()  # the menu of the copy before (and the commands it holds)
        menu = tk.Menu(self, tearoff=False)

        def item(i: int):
            return lambda: self.copy_equation(i, key, eqs, macros)
        # native menus highlight nothing when they open: the next equation is an item of its own, first
        menu.add_command(label="Next:   " + labels[nxt], underline=0, command=item(nxt))
        menu.add_separator()
        for i, label in enumerate(labels):
            menu.add_command(label=label, underline=0 if i < 9 else -1, command=item(i))
        self._copy_menu = menu
        button = self.copy_button
        menu.tk_popup(button.winfo_rootx(), button.winfo_rooty() + button.winfo_height())

    def _copy_key(self, text: str) -> tuple:
        """What decides the equations of the input: the text, the source format, the mode, Tidy, the macros
        (files with their modification times: an edited file starts Next again)."""
        return (text, self.src_var.get(), self.mode_var.get(), self.tidy_var.get(), self._macro_key())

    def copy_equation(self, index: int, key: Optional[tuple] = None, eqs=None, macros=None) -> None:
        """Copy equation `index` (0: the first) of the input for Word / PowerPoint; with `key`, `eqs` and
        `macros` as the menu took them (else the input and settings as they are now)."""
        if key is None:
            key, eqs = self._copy_key(self.input.get("1.0", "end-1c")), None
            macros = self._macros(key[4])
        text, src, mode, tidy = key[:4]
        try:
            copy = office_copy(text, src, mode, macros, tidy, index=index, eqs=eqs)
            clipboard.copy_mathml_for_office(copy.mathml)  # the plain text must be the MathML too (see there)
        except (ConversionError, PandocNotFound, clipboard.ClipboardError) as e:
            self._set_output(str(e), error=True)
            self._set_status("Could not copy the equation", error=True)
            return
        copy.remember()
        self._last_copy = (key, index)
        msg = "Equation copied  -  press %s+V in Word / PowerPoint / OneNote to insert it as a native equation" % KEY
        self._set_status("   ".join([msg] + copy.notes))

    def paste_from_office(self) -> None:
        try:
            found = clipboard.read_office_equation()
        except clipboard.ClipboardError as e:
            self._set_status(str(e), error=True)
            return
        if not found:
            self._set_status("No equation on the clipboard  -  select an equation in Word / PowerPoint and press %s+C first"
                             % KEY, error=True)
            return
        src, text = found  # MathML, or OMML from the HTML that Word copies with a selection of text
        self.src_var.set(src)
        if self.dst_var.get() == src:
            self.dst_var.set("latex")
        # an equation copied from here that comes back unedited: its LaTeX as written (recall); the
        # conversion of exactly this input gives that
        from . import recall
        recalled = recall.recall(text) if src == "mathml" else None
        self.input.delete("1.0", "end")
        self.input.insert("1.0", text)
        self.input.edit_modified(False)
        # (the input as the widget gives it back, which is what the conversion reads)
        self._recalled = (self.input.get("1.0", "end-1c"), recalled) if recalled else None
        self.convert_now()

    def swap(self) -> None:
        dst = self.dst_var.get()
        if dst not in READ_FORMATS:
            self._set_status("Cannot swap: %s cannot be used as input" % FORMAT_LABELS[dst], error=True)
            return
        args = self._conversion_args()
        if self._shown_args == args:
            self._swap_with(args, self.output.get("1.0", "end-1c"))  # the current result (possibly edited by hand)
        elif args[0].strip():
            # The output pane is stale (auto-convert off, or a conversion still pending) or shows an
            # error: it must not become input in the new format.  Convert the current input first, in
            # the background like any conversion; _finish completes the swap.
            self._new_conversion()
            self._start(args, swap=True)
        else:
            self._swap_with(args, "")

    def _swap_with(self, args, output: str) -> None:
        """Swap From and To of `args`; `output` (their result) becomes the input."""
        self.src_var.set(args[2])
        self.dst_var.set(args[1])
        if output.strip():
            self.input.delete("1.0", "end")
            self.input.insert("1.0", output)
            self.input.edit_modified(False)
        self.convert_now()

    def clear(self) -> None:
        self._seq += 1  # drop the result of a conversion that is still running
        self.input.delete("1.0", "end")
        self.input.edit_modified(False)
        self._set_output("")
        self._set_status("")
        self._clear_preview()
        self.input.focus_set()

    # ---- the LaTeX preview ------------------------------------------------------------------------
    PREVIEW_MAX_HEIGHT = 240

    def _latex_checked(self, found, error) -> None:
        self._latex_found = bool(found) and error is None
        if self._latex_found:
            self.preview_chk.configure(state="normal")
            preview.prune()
        else:
            self.preview_chk.configure(state="disabled", text="LaTeX preview (no LaTeX installation found)")
        self._toggle_preview()

    def _toggle_preview(self) -> None:
        if self._latex_found and self.preview_var.get():
            if not self.preview_frame.winfo_ismapped():
                # packed after the button bar (both at the bottom): it sits above the buttons
                self.preview_frame.pack(fill="x", side="bottom", padx=10, pady=(0, 2), after=self._bottom_bar)
            if self._last_result is not None and self._shown_args == self._last_result[1]:
                self._start_preview(*self._last_result)  # the result on show (not converted again: it may be edited)
        else:
            self._clear_preview()
            self.preview_frame.pack_forget()

    def _clear_preview(self) -> None:
        """No picture (Clear, an empty input, an error); renders still running are stale."""
        self._preview_seq += 1
        self._preview_image = None
        self.preview_label.configure(image="", text="")

    def _start_preview(self, result, args) -> None:
        """Draw the LaTeX side of a result in the background: the input when converting from LaTeX,
        else the LaTeX the input reads as (tidied, as Paste from Office gives it)."""
        if not (self._latex_found and self.preview_var.get()):
            return
        self._preview_seq += 1
        seq = self._preview_seq
        src, tidy, macros = args[1], args[6], self._macros(args[7])
        if src == "latex":  # with the definitions written into the input that pandoc does not apply, as converted
            from .convert import _MARKDOWN_NOTE, input_macros
            macros = input_macros(macros, args[0], src, _MARKDOWN_NOTE in result.notes)
        equations = list(result.equations[:6])
        dpi = max(96, int(self.winfo_fpixels("1i") * 1.15))

        def work():
            from . import packs
            from .convert import tidied
            eqs = [tidied(eq) if src != "latex" and tidy else eq for eq in equations]
            tex = " ".join(e.tex for e in eqs)
            definitions = preview.definitions_for(tex, macros if src == "latex" else None)
            needed: list = []
            if src == "latex":  # per equation (one equation's own \def\abs is not another's)
                defined = set(macros.definitions) if macros is not None else set()
                loaded = macros.packages if macros is not None else set()
                for e in eqs:
                    needed += [p for p in packs.packages_for(e.tex, defined, loaded) if p not in needed]
                if {"physics", "braket"} <= set(needed):
                    needed.remove("physics" if "braket" in loaded and "physics" not in loaded else "braket")
            return preview.render(eqs, definitions, dpi=dpi, packages=needed), len(result.equations)

        self._in_background(work, lambda value, error: self._show_preview(seq, value, error))

    def _show_preview(self, seq, value, error) -> None:
        if seq != self._preview_seq:
            return  # a newer result is being drawn
        if error is not None:
            self._preview_image = None
            message = str(error) if isinstance(error, (preview.PreviewError, ConversionError)) else repr(error)
            self.preview_label.configure(image="", text="Preview: " + message.splitlines()[0], fg="#8b1a1a")
            return
        path, total = value
        try:
            image = tk.PhotoImage(file=path)
        except tk.TclError as e:
            self.preview_label.configure(image="", text="Preview: %s" % e, fg="#8b1a1a")
            return
        width = max(200, self.winfo_width() - 40)
        factor = max(1, -(-image.width() // width), -(-image.height() // self.PREVIEW_MAX_HEIGHT))
        if factor > 1:
            image = image.subsample(factor)
        self._preview_image = image
        more = "  (first 6 of %d equations)" % total if total > 6 else ""
        self.preview_label.configure(image=image, text=more, compound="left", fg="#555555")

    # ---- the hotkey: shuttle the clipboard ------------------------------------------------------
    def _toggle_hotkey(self) -> None:
        """Listen for the hotkey while the box is ticked (and the app runs, even minimised)."""
        self._stop_hotkey()
        if not self.hotkey_var.get() or hotkeys.UNAVAILABLE:
            return
        listener = hotkeys.HotkeyListener(self.hotkey)
        error = listener.start_and_wait()
        if error:
            self.hotkey_var.set(False)
            self._set_status("Hotkey off: %s (change \"hotkey\" in %s)" % (error, SETTINGS_PATH), error=True)
            return
        self._listener = listener
        self._poll_hotkey(listener)

    def _stop_hotkey(self) -> None:
        if self._listener is not None:
            self._listener.stop()
            self._listener = None

    def _poll_hotkey(self, listener) -> None:
        if listener is not self._listener:
            return  # replaced or stopped
        pressed = False
        while True:
            try:
                listener.presses.get_nowait()
                pressed = True
            except queue.Empty:
                break
        if pressed:
            self.shuttle_clipboard()
        self.after(120, self._poll_hotkey, listener)

    def shuttle_clipboard(self, done=None) -> None:
        """The hotkey: an equation copied in Office (or MathML / OMML text) becomes LaTeX text; LaTeX text
        becomes an equation to paste into Office.  Uses the Mode, LaTeX wrapper, Macros and Tidy settings."""
        mode, wrapper, tidy, macros = self.mode_var.get(), self.wrapper_var.get(), self.tidy_var.get(), self._macros()

        def work():
            # what was copied: if something else is copied while this converts, it is not overwritten
            sequence = clipboard.sequence_number()
            found = clipboard.read_office_equation()
            if found:
                src, text = found
            else:
                text = clipboard.get_text() or ""
                src = ("mathml" if re.search(r"<(\w+:)?math\b", text) else
                       "omml" if re.search(r"<m:oMath", text) else "latex")
            if src != "latex":
                from . import recall
                recalled = recall.latex_for(text, wrapper, mode) if src == "mathml" and tidy else None
                latex = recalled or convert(text, src, "latex", mode, wrapper, tidy=tidy).text
                clipboard.set_text(latex, expect_sequence=sequence)
                return "LaTeX copied%s: %s" % (" (as it was copied, unedited)" if recalled else "",
                                              " ".join(latex.split())[:70]), False
            if not text.strip():
                return "Nothing to convert: copy LaTeX, or an equation in Word / PowerPoint, first", True
            copy = office_copy(text, "latex", mode, macros)
            clipboard.copy_mathml_for_office(copy.mathml, expect_sequence=sequence)
            copy.remember()
            return "   ".join(["Equation ready: press %s+V in Word / PowerPoint" % KEY] + copy.notes), False

        def finished(value, error):
            if error is not None:
                lines = str(error).strip().splitlines() or [repr(error)]
                message, failed = "Could not convert the clipboard: %s" % lines[-1], True
            else:
                message, failed = value
            self._set_status(message, error=failed)
            Toast(self, message, error=failed)
            if done:
                done(message, failed)

        self._in_background(work, finished)

    # ---- documents ------------------------------------------------------------------------------
    def _in_background(self, work, done, daemon: bool = True) -> threading.Thread:
        """Run `work()` in a thread; call `done(value, error)` in the Tk thread when it ends.  Not a daemon:
        work (a file being written) that the program finishes even when its window closes first."""
        result: dict = {}

        def run():
            try:
                result["value"] = work()
            except Exception as e:  # reported by `done`
                result["error"] = e

        thread = threading.Thread(target=run, daemon=daemon)
        thread.start()

        def poll():
            try:
                if thread.is_alive():
                    self.after(50, poll)
                else:
                    done(result.get("value"), result.get("error"))
            except tk.TclError:
                pass  # the window closed meanwhile (the thread still finishes its work)

        self.after(50, poll)
        return thread

    def save_as_word(self, path: Optional[str] = None) -> None:
        """The input as a Word document: a chat answer, notes or LaTeX text with its prose, and each
        equation a native Word equation (wordexport.passage_to_word)."""
        text = self.input.get("1.0", "end-1c")
        if self.src_var.get() != "latex":
            self._set_status("Save as Word takes LaTeX or Markdown input (a chat answer, notes)", error=True)
            return
        if not text.strip():
            self._set_status("Nothing to save: the input is empty", error=True)
            return
        path = path or filedialog.asksaveasfilename(
            parent=self, title="Save the input as a Word document", defaultextension=".docx",
            initialfile="equations.docx", filetypes=[("Word document", "*.docx"), ("All files", "*.*")])
        if not path:
            return
        from .wordexport import passage_to_word
        macros = self._macros()
        self._set_status("Writing %s..." % os.path.basename(path))

        def done(notes, error) -> None:
            if error is not None:
                if not isinstance(error, (ConversionError, PandocNotFound)):
                    raise error
                self._set_status(str(error).splitlines()[0] if str(error).strip() else "Could not save", error=True)
                return
            self._set_status("   ".join(["Written: %s" % os.path.basename(path)] + (notes or [])))
        self._in_background(lambda: passage_to_word(text, path, macros), done, daemon=False)

    def open_document(self, path: Optional[str] = None) -> None:
        """List the equations of a .docx / .pptx / .tex / .md file (Open file...)."""
        from .documents import FILE_TYPES, read_document
        path = path or filedialog.askopenfilename(parent=self, title="Open a document with equations",
                                                  filetypes=FILE_TYPES + [("All files", "*.*")])
        if not path:
            return
        self._set_status("Reading %s..." % os.path.basename(path))

        def done(doc, error):
            if error is not None:
                message = str(error) if isinstance(error, (ConversionError, PandocNotFound)) else repr(error)
                self._set_status("Could not read %s: %s" % (os.path.basename(path), message.splitlines()[0]), error=True)
                return
            self._set_status("%d equations in %s" % (len(doc.found), os.path.basename(path)))
            self._show_equations(doc)

        self._in_background(lambda: read_document(path), done)

    def _show_equations(self, doc) -> "EquationList":
        return EquationList(self, doc)

    def edit_macros(self) -> None:
        """Macro files and extra definitions applied to every LaTeX input."""
        win = self._dialog("MathShuttle macros")
        pad = {"padx": 10, "pady": 4}
        ttk.Label(win, text="Macro files (definitions are read from them; everything else is ignored):").pack(anchor="w", **pad)
        files = list(self.macro_files)
        listbox = tk.Listbox(win, height=5, width=90, font=self.mono)
        theme.style_text(listbox, self.theme_mode)
        listbox.pack(fill="x", **pad)
        for f in files:
            listbox.insert("end", f)
        row = ttk.Frame(win)
        row.pack(fill="x", **pad)

        def add():
            for path in filedialog.askopenfilenames(parent=win, title="Macro files",
                                                    filetypes=[("LaTeX", "*.tex *.sty *.cls"), ("All files", "*.*")]):
                path = os.path.normpath(path)
                if path not in files:
                    files.append(path)
                    listbox.insert("end", path)
            refresh()

        def remove():
            for i in reversed(listbox.curselection()):
                del files[i]
                listbox.delete(i)
            refresh()

        ttk.Button(row, text="Add files...", command=add).pack(side="left")
        ttk.Button(row, text="Remove", command=remove).pack(side="left", padx=6)
        ttk.Label(win, text="More definitions (\\newcommand, \\def, \\let, \\DeclareMathOperator, \\DeclarePairedDelimiter):").pack(anchor="w", **pad)
        text = tk.Text(win, height=8, width=90, font=self.mono, undo=True, padx=6, pady=6)
        theme.style_text(text, self.theme_mode)
        text.insert("1.0", self.macro_text)
        text.pack(fill="both", expand=True, **pad)
        info = tk.StringVar()
        ttk.Label(win, textvariable=info, wraplength=700, justify="left").pack(anchor="w", **pad)

        def refresh(*_):
            macros = compat.load_macros(files, text.get("1.0", "end-1c"))
            if macros is None:
                info.set("No macros: LaTeX input uses only what it defines itself.")
                return
            names = sorted(macros.definitions)
            shown = ", ".join(names[:30]) + (" ..." if len(names) > 30 else "")
            info.set("\n".join(["%d definitions: %s" % (len(names), shown)] + macro_notes(macros)))

        text.bind("<KeyRelease>", refresh)
        refresh()

        def ok():
            self.macro_files = list(files)
            self.macro_text = text.get("1.0", "end-1c")
            self._update_macros_label()
            self._save_settings()
            win.destroy()
            self._schedule()

        buttons = ttk.Frame(win)
        buttons.pack(fill="x", **pad)
        ttk.Button(buttons, text="Cancel", command=win.destroy).pack(side="right")
        ttk.Button(buttons, text="OK", command=ok).pack(side="right", padx=6)

    def show_help(self) -> None:
        try:
            engine = engine_report()
        except (PandocNotFound, ConversionError) as e:
            engine = str(e)
        win = self._dialog("MathShuttle help")
        buttons = ttk.Frame(win, padding=(10, 6, 10, 10))
        buttons.pack(fill="x", side="bottom")
        txt = tk.Text(win, wrap="word", font=self.mono, padx=12, pady=10, width=92, height=32)
        theme.style_text(txt, self.theme_mode)
        txt.insert("1.0", HELP + "\nENGINE\n" + "".join("  %s\n" % line for line in engine.splitlines()))
        txt.configure(state="disabled")
        txt.pack(fill="both", expand=True, padx=10, pady=(10, 0))

        def copy_details():
            self.clipboard_clear()
            self.clipboard_append(bug_report_details(self))
            done.set("Copied: paste it into the issue on GitHub.")

        done = tk.StringVar(win)
        ttk.Button(buttons, text="Close", command=win.destroy).pack(side="right")
        ttk.Button(buttons, text="Copy details for a bug report", command=copy_details).pack(side="left")
        ttk.Label(buttons, textvariable=done, style="Caption.TLabel").pack(side="left", padx=10)

    def _dialog(self, title: str) -> tk.Toplevel:
        """A window of the app's own (help, macros): in front of the main window, in its colours."""
        win = tk.Toplevel(self)
        win.title(title)
        win.transient(self)
        if self.theme_mode == "dark":
            theme.dark_title_bar(win, True)
        return win

    # ---- helpers --------------------------------------------------------------------------------
    def _set_output(self, text: str, error: bool = False) -> None:
        self._shown_args = None
        self.output.delete("1.0", "end")
        self.output.insert("1.0", text, ("error",) if error else ())

    def _set_status(self, text: str, error: bool = False) -> None:
        self.status_var.set(text)
        self.status_label.configure(foreground=self.palette["error"] if error else "")


def bug_report_details(app: Optional["App"] = None) -> str:
    """What an issue on GitHub needs to know: versions of MathShuttle, the system, Python, Tk and the
    engine. Paths under the home folder are written from ~, so the user name stays out of a public issue."""
    import platform
    lines = ["MathShuttle %s (%s)" % (__version__, "app" if getattr(sys, "frozen", False) else "Python source")]
    if MAC:
        lines.append("macOS %s (%s)" % (platform.mac_ver()[0], platform.machine()))
    else:
        lines.append("%s (%s)" % (platform.platform(), platform.machine()))
    tk_version = app.tk.call("info", "patchlevel") if app is not None else tk.TkVersion
    lines.append("Python %s, Tk %s%s" % (platform.python_version(), tk_version,
                                        ", %s look" % app.theme_mode if app is not None else ""))
    try:
        lines += engine_report().splitlines()
    except (PandocNotFound, ConversionError) as e:
        lines.append("pandoc: %s" % str(e).splitlines()[0])
    if app is not None:
        lines.append("LaTeX preview: %s" % {True: "on", False: "no LaTeX installation found",
                                            None: "not checked"}[app._latex_found])
    lines.append("Word / PowerPoint version: (please add: File > Account > About)")
    home = os.path.expanduser("~")
    text = "\n".join(lines)
    if len(home) > 3:  # not a bare drive or "/"
        # as written in paths, in Python's repr (C:\\Users\\...), with forward slashes; any case on Windows
        for form in dict.fromkeys((home, home.replace("\\", "\\\\"), home.replace("\\", "/"))):
            text = re.sub(re.escape(form), "~", text, flags=re.IGNORECASE if sys.platform == "win32" else 0)
    return text + "\n"


class Toast(tk.Toplevel):
    """A short message at the bottom right of the screen that does not take the focus (the user is
    working in Word / PowerPoint when the hotkey is pressed)."""

    def __init__(self, app: App, text: str, error: bool = False, ms: int = 2600) -> None:
        super().__init__(app)
        self.withdraw()
        self.overrideredirect(True)
        tk.Label(self, text="MathShuttle: " + text, padx=14, pady=9, wraplength=520, justify="left",
                 bg="#8b1a1a" if error else "#202124", fg="white").pack()
        self.update_idletasks()
        self.geometry("+%d+%d" % (self.winfo_screenwidth() - self.winfo_reqwidth() - 24,
                                  self.winfo_screenheight() - self.winfo_reqheight() - 72))
        try:
            user32 = ctypes.windll.user32
            user32.GetParent.restype = ctypes.c_void_p
            user32.GetParent.argtypes = [ctypes.c_void_p]
            user32.GetWindowLongW.argtypes = [ctypes.c_void_p, ctypes.c_int]
            user32.SetWindowLongW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_long]
            hwnd = user32.GetParent(self.winfo_id()) or self.winfo_id()
            # WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW: never the active window, no taskbar button
            user32.SetWindowLongW(hwnd, -20, user32.GetWindowLongW(hwnd, -20) | 0x08000000 | 0x80)
        except (AttributeError, OSError):
            pass
        self.attributes("-topmost", True)
        self.deiconify()  # (a program in the background cannot take the foreground from Word anyway)
        self.after(ms, self.destroy)


def _written(count: int, path: str) -> str:
    return "%d equation%s written to %s" % (count, "" if count == 1 else "s", path)


class EquationList(tk.Toplevel):
    """Browse and filter a document's equations, or export a selection."""

    def __init__(self, app: App, doc) -> None:
        super().__init__(app)
        self.app, self.doc = app, doc
        self.title("Equations in %s" % os.path.basename(doc.path))
        self.transient(app)
        if app.theme_mode == "dark":
            theme.dark_title_bar(self, True)
        pad = {"padx": 6, "pady": 4}
        self.info = tk.StringVar(self)
        ttk.Label(self, textvariable=self.info, wraplength=900, justify="left").pack(anchor="w", **pad)

        filters = ttk.Frame(self)
        filters.pack(fill="x", **pad)
        self.filter_var = tk.StringVar(self)
        self.display_var = tk.BooleanVar(self, value=len(doc.found) > 200)
        self.distinct_var = tk.BooleanVar(self, value=False)
        ttk.Label(filters, text="Filter").pack(side="left")
        ttk.Entry(filters, textvariable=self.filter_var).pack(side="left", fill="x", expand=True, padx=6)
        ttk.Checkbutton(filters, text="Display only", variable=self.display_var).pack(side="left")
        ttk.Checkbutton(filters, text="Distinct only", variable=self.distinct_var).pack(side="left")

        style = ttk.Style(self)
        style.configure("Equations.Treeview", rowheight=int(app.mono.metrics("linespace") * 1.35), font=app.mono)
        frame = ttk.Frame(self)
        frame.pack(fill="both", expand=True, **pad)
        self.tree = ttk.Treeview(frame, columns=("where", "equation", "context"), show="headings",
                                 selectmode="extended", style="Equations.Treeview", height=14)
        for column, title, width in (("where", "Where", 220), ("equation", "Equation (LaTeX)", 520),
                                     ("context", "Context", 300)):
            self.tree.heading(column, text=title, anchor="w")
            self.tree.column(column, width=width, anchor="w")
        scroll = ttk.Scrollbar(frame, command=self.tree.yview)
        self.tree.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        self.tree.pack(side="left", fill="both", expand=True)
        self._locations = {}
        self._refresh_id = None
        self._refresh()
        self._traces = [(var, var.trace_add("write", self._schedule_refresh))
                        for var in (self.filter_var, self.display_var, self.distinct_var)]
        self.tree.bind("<Double-1>", lambda e: self.use())
        self.tree.bind("<Return>", lambda e: self.use())

        buttons = ttk.Frame(self)
        buttons.pack(fill="x", **pad)
        ttk.Button(buttons, text="Use as input", command=self.use).pack(side="left")
        ttk.Button(buttons, text="Copy for Word/PowerPoint", command=self.copy_for_office).pack(side="left", padx=6)
        ttk.Button(buttons, text="Copy LaTeX", command=self.copy_latex).pack(side="left")
        ttk.Button(buttons, text="Export all as .tex...", command=self.export).pack(side="left", padx=6)
        ttk.Button(buttons, text="as .docx...", command=self.export_docx).pack(side="left")
        ttk.Button(buttons, text="Export selected as .tex...", command=self.export_selected).pack(side="left", padx=6)
        extension = os.path.splitext(doc.path)[1].lower()
        if extension in (".tex", ".md"):
            ttk.Button(buttons, text="Whole file as Word...", command=self.save_document_as_word).pack(side="left")
        elif extension == ".docx":
            ttk.Button(buttons, text="Whole file as Markdown...", command=self.save_document_as_markdown).pack(side="left")
        ttk.Button(buttons, text="Close", command=self.destroy).pack(side="right")
        if extension == ".tex":  # a co-author's Word file of this paper
            ttk.Button(buttons, text="Compare with a returned Word file...",
                       command=self.compare_with_word).pack(side="right", padx=6)

    def destroy(self):
        if self._refresh_id is not None:
            self.after_cancel(self._refresh_id)
        for var, callback in self._traces:
            var.trace_remove("write", callback)
        super().destroy()

    def _schedule_refresh(self, *_):
        if self._refresh_id is None:
            self._refresh_id = self.after_idle(self._refresh)

    def _refresh(self):
        self._refresh_id = None
        rows = self.doc.rows(self.display_var.get(), self.distinct_var.get(), self.filter_var.get())
        self._visible = {str(row.number - 1): row for row in rows}
        selection = self.tree.selection()
        for iid, row in self._visible.items():
            location = row.location
            if iid not in self._locations:
                self.tree.insert("", "end", iid=iid, values=(
                    location, " ".join(row.found.equation.tex.split()), row.found.context))
            elif self._locations[iid] != location:
                self.tree.set(iid, "where", location)
            self._locations[iid] = location
        # Reattach cached items in one Tk call. Filtering never deletes and rebuilds thousands of rows.
        self.tree.set_children("", *self._visible)
        selected = [iid for iid in selection if iid in self._visible]
        if not selected and rows:
            selected = [next(iter(self._visible))]
        self.tree.selection_set(selected)
        if selected:
            self.tree.focus(selected[0])
        total = len(self.doc.found)
        summary = f"{total} equation{'s' if total != 1 else ''}"
        if len(rows) != total:
            summary += f", {len(rows)} shown"
        self.info.set("   ".join([summary] + self.doc.notes))

    def _selected(self):
        selection = self.tree.selection()
        if not selection:
            self.info.set("Select an equation first")
            return None
        return self.doc.found[int(selection[0])]

    @staticmethod
    def _latex(found) -> str:
        return latex_wrap.wrap(found.equation.tex, "auto", found.equation.display)

    def _macros(self):
        """The user's macros, plus a .tex file's own definitions for its equations."""
        user = self.app._macros()
        return self.doc.macros(user) if self.doc.source == "latex" else user

    def _with_definitions(self, found) -> str:
        """The equation as LaTeX, after the document's own definitions it needs that pandoc left
        (\\DeclarePairedDelimiter...): in the main window they then apply as definitions in the input."""
        latex = self._latex(found)
        own = self.doc.macros(None) if self.doc.source == "latex" else None
        if own is None:
            return latex
        # (all of them: in the window they then win over the user's macros, as for the document), and the
        # packages that decide what pack commands mean (braket's \braket{a} is not physics')
        from .packs import PACKS
        packages = {p for p, _, _ in PACKS.values()} & own.packages
        needed = [d.source for d in own.needed(found.equation.tex)]
        return "\n".join(["\\usepackage{%s}" % p for p in sorted(packages)] + needed + [latex])

    def use(self) -> None:
        found = self._selected()
        if found is None:
            return
        app = self.app
        app.src_var.set("latex")
        app.input.delete("1.0", "end")
        app.input.insert("1.0", self._with_definitions(found))
        app.input.edit_modified(False)
        app.convert_now()
        app.lift()

    def copy_for_office(self) -> None:
        found = self._selected()
        if found is None:
            return
        try:
            copy = office_copy(self._latex(found), "latex", self.app.mode_var.get(), self._macros())
            clipboard.copy_mathml_for_office(copy.mathml)
        except (ConversionError, PandocNotFound, clipboard.ClipboardError) as e:
            self.info.set("Could not copy: %s" % str(e).splitlines()[0])
            return
        copy.remember()
        self.info.set("   ".join(["Copied: press %s+V in Word / PowerPoint" % KEY] + copy.notes))

    def copy_latex(self) -> None:
        found = self._selected()
        if found is None:
            return
        self.clipboard_clear()
        self.clipboard_append(self._latex(found))
        self.info.set("LaTeX copied")

    def export(self, path: Optional[str] = None) -> None:
        self._export_rows(self.doc.rows(), path)

    def export_selected(self, path: Optional[str] = None) -> None:
        selected = self.tree.selection()
        if not selected:
            self.info.set("Select an equation first")
            return
        self._export_rows([self._visible[i] for i in selected], path)

    def _export_rows(self, rows, path: Optional[str]) -> None:
        path = path or filedialog.asksaveasfilename(
            parent=self, title="Export the equations", defaultextension=".tex",
            initialfile=os.path.splitext(os.path.basename(self.doc.path))[0] + "-equations.tex",
            filetypes=[("LaTeX", "*.tex"), ("All files", "*.*")])
        if not path:
            return
        text = "".join("%% [%d] %s\n%s\n\n" % (row.number, row.location, self._latex(row.found)) for row in rows)
        try:
            with open(path, "w", encoding="utf-8", newline="\n") as f:
                f.write("%% equations of %s (MathShuttle)\n\n%s" % (os.path.basename(self.doc.path), text))
        except OSError as e:
            self.info.set("Could not write %s: %s" % (path, e.strerror or e))
            return
        self.info.set(_written(len(rows), path))

    def export_docx(self, path: Optional[str] = None) -> None:
        """All the equations as native equations in a Word document, each under where it was."""
        path = path or filedialog.asksaveasfilename(
            parent=self, title="Export the equations to Word", defaultextension=".docx",
            initialfile=os.path.splitext(os.path.basename(self.doc.path))[0] + "-equations.docx",
            filetypes=[("Word document", "*.docx"), ("All files", "*.*")])
        if not path:
            return
        from .documents import write_docx
        macros = self.app._macros()  # (write_docx adds the document's own definitions)
        self.info.set("Writing %s..." % os.path.basename(path))

        def done(notes, error) -> None:
            if not self.winfo_exists():
                return
            if error is not None:
                if not isinstance(error, (ConversionError, PandocNotFound)):
                    raise error
                self.info.set(str(error).splitlines()[-1] if str(error).strip() else "Could not export")
                return
            self.info.set("   ".join([_written(len(self.doc.found), path)] + notes))
        self.app._in_background(lambda: write_docx(self.doc, path, macros), done, daemon=False)

    def save_document_as_word(self, path: Optional[str] = None) -> None:
        """The whole .tex / .md file as a Word document: its text, headings and lists, each equation a
        native Word equation, numbered and referenced as in the paper (wordexport.document_to_word)."""
        path = path or filedialog.asksaveasfilename(
            parent=self, title="Save the whole file as a Word document", defaultextension=".docx",
            initialfile=os.path.splitext(os.path.basename(self.doc.path))[0] + ".docx",
            filetypes=[("Word document", "*.docx"), ("All files", "*.*")])
        if not path:
            return
        if os.path.normcase(os.path.abspath(path)) == os.path.normcase(os.path.abspath(self.doc.path)):
            self.info.set("Choose another file name: that is the file being read")
            return
        from .wordexport import document_to_word
        macros = self.app._macros()  # (document_to_word adds the file's own definitions)
        source = self.doc.path
        self._write_document(path, lambda: document_to_word(source, path, macros))

    def save_document_as_markdown(self, path: Optional[str] = None) -> None:
        """Save the opened Word file with its prose and equations in reading order."""
        from .markdown import write_markdown
        source = self.doc.path
        path = path or filedialog.asksaveasfilename(
            parent=self, title="Save the whole file as Markdown", defaultextension=".md",
            initialdir=os.path.dirname(os.path.abspath(source)),
            initialfile=os.path.splitext(os.path.basename(source))[0] + ".md",
            filetypes=[("Markdown", "*.md"), ("All files", "*.*")])
        if path:
            self._write_document(path, lambda: write_markdown(source, path))

    def _write_document(self, path, work) -> None:
        self.info.set("Writing %s..." % os.path.basename(path))

        def done(notes, error) -> None:
            if not self.winfo_exists():
                return
            if error is not None:
                if not isinstance(error, (ConversionError, PandocNotFound)):
                    raise error
                self.info.set(str(error).splitlines()[-1] if str(error).strip() else "Could not save")
                return
            self.info.set("   ".join(["Written: %s" % os.path.basename(path)] + (notes or [])))
        self.app._in_background(work, done, daemon=False)

    def compare_with_word(self, path: Optional[str] = None) -> None:
        """A Word file of this paper that came back (edited, with Track Changes, commented): which
        equations changed, in a window of their own (compare.compare)."""
        path = path or filedialog.askopenfilename(
            parent=self, title="The Word file that came back", filetypes=[("Word document", "*.docx")])
        if not path:
            return
        CompareWindow(self.app, path, self.doc.path)


class CompareWindow(tk.Toplevel):
    """What a co-author changed in the Word file of a paper: each equation changed, deleted, added or
    commented, with the LaTeX from Word, who changed it, their comments; and a corrected copy of the paper."""

    STATUS = {"changed": "Changed", "deleted": "Deleted", "added": "Added", "unchanged": "Unchanged",
              "moved": "Moved", "commented": "Commented", "unreadable": "Could not be read", "unmatched": "Unmatched"}

    def __init__(self, app: "App", returned: str, paper: str) -> None:
        super().__init__(app)
        self.app, self.returned, self.paper = app, returned, paper
        self.result = None
        self.title("Compare: %s and %s" % (os.path.basename(paper), os.path.basename(returned)))
        self.transient(app)
        if app.theme_mode == "dark":
            theme.dark_title_bar(self, True)
        pad = {"padx": 10, "pady": 4}
        self.info = tk.StringVar(self, value="Comparing %s with %s..." % (os.path.basename(returned),
                                                                          os.path.basename(paper)))
        ttk.Label(self, textvariable=self.info, wraplength=900, justify="left").pack(anchor="w", padx=10, pady=(10, 4))
        self.all_var = tk.BooleanVar(self, value=False)
        ttk.Checkbutton(self, text="Show unchanged equations too", variable=self.all_var,
                        command=self._fill).pack(anchor="w", **pad)

        self._buttons = ttk.Frame(self)  # (packed before the panes: the list never pushes them out)
        self._buttons.pack(fill="x", side="bottom", padx=10, pady=(4, 10))
        panes = ttk.PanedWindow(self, orient="vertical")
        panes.pack(fill="both", expand=True, **pad)
        frame = ttk.Frame(panes)
        style = ttk.Style(self)
        style.configure("Compare.Treeview", rowheight=int(app.mono.metrics("linespace") * 1.35), font=app.mono)
        self.tree = ttk.Treeview(frame, columns=("status", "where", "latex", "notes"), show="headings",
                                 selectmode="browse", style="Compare.Treeview", height=10)
        for column, title, width in (("status", "What", 90), ("where", "Where", 240),
                                     ("latex", "LaTeX (as it is now in Word)", 480), ("notes", "Notes", 260)):
            self.tree.heading(column, text=title, anchor="w")
            self.tree.column(column, width=width, anchor="w")
        scroll = ttk.Scrollbar(frame, command=self.tree.yview)
        self.tree.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        self.tree.pack(side="left", fill="both", expand=True)
        panes.add(frame, weight=3)
        self.detail = tk.Text(panes, wrap="word", font=app.mono, height=10, padx=10, pady=8)
        theme.style_text(self.detail, app.theme_mode)
        panes.add(self.detail, weight=2)
        self.tree.bind("<<TreeviewSelect>>", lambda e: self._show())

        buttons = self._buttons
        self.copy_button = ttk.Button(buttons, text="Copy LaTeX from Word", command=self.copy_returned, state="disabled")
        self.copy_button.pack(side="left")
        self.use_button = ttk.Button(buttons, text="Use as input", command=self.use, state="disabled")
        self.use_button.pack(side="left", padx=6)
        self.write_button = ttk.Button(buttons, text="Write a corrected copy of the paper...",
                                       command=self.write_corrected, style=app._accent(), state="disabled")
        self.write_button.pack(side="left", padx=6)
        ttk.Button(buttons, text="Close", command=self.destroy).pack(side="right")
        self._rows: Dict[str, object] = {}
        macros = app._macros()
        from . import compare

        def done(result, error) -> None:
            if not self.winfo_exists():
                return
            if error is not None:
                if not isinstance(error, (ConversionError, PandocNotFound, OSError, zipfile.BadZipFile)):
                    raise error
                self.info.set("Could not compare: %s" % (str(error).strip().splitlines() or ["?"])[-1])
                return
            self.result = result
            self.write_button.configure(state="normal")
            self._fill()
        app._in_background(lambda: compare.compare(returned, paper, macros), done)

    def _fill(self) -> None:
        if self.result is None:
            return
        self.tree.delete(*self.tree.get_children())
        self._rows.clear()
        rows = self.result.rows
        counts = {s: sum(1 for r in rows if r.status == s) for s in self.STATUS}
        commented = sum(1 for r in rows if r.comments)
        summary = ", ".join("%d %s" % (counts[s], s)
                            for s in ("changed", "deleted", "added", "moved", "unreadable", "unmatched")
                            if counts[s])
        self.info.set("%s compared with %s: %s%s." % (
            os.path.basename(self.paper), os.path.basename(self.returned), summary or "no equation changed",
            ", %d with comments" % commented if commented else ""))
        # all of them: an unchanged picture has no row but can be the place of an added equation
        originals = {o.n: o for o in self.result.originals} or {r.original.n: r.original for r in rows if r.original}
        for row in rows:
            if row.status == "unchanged" and not row.comments and not self.all_var.get():
                continue
            eq = row.original
            if eq is not None:
                where = "  ".join(x for x in (eq.number or "equation %d" % eq.n, " ".join(eq.labels), eq.section) if x)
            else:
                anchor = originals.get(row.after)
                where = ("after %s" % (anchor.number or "equation %d" % anchor.n)) if anchor else "at the start"
            latex = " ".join((row.returned or (eq.tex if eq else "")).split())
            notes = [row.note] if row.note else []
            if row.revisions:
                notes.append("tracked: " + ", ".join(sorted({r.author or "?" for r in row.revisions})))
            if row.comments:
                notes.append("%d comment%s" % (len(row.comments), "" if len(row.comments) == 1 else "s"))
            iid = self.tree.insert("", "end", values=(self.STATUS.get(row.status, row.status), where,
                                                      latex[:200], "; ".join(notes)))
            self._rows[iid] = row
        children = self.tree.get_children()
        if children:
            self.tree.selection_set(children[0])

    def _row(self):
        sel = self.tree.selection()
        return self._rows.get(sel[0]) if sel else None

    def _show(self) -> None:
        row = self._row()
        state = "normal" if self._latex() else "disabled"
        self.copy_button.configure(state=state)
        self.use_button.configure(state=state)
        self.detail.configure(state="normal")
        self.detail.delete("1.0", "end")
        if row is not None:
            parts = []
            if row.original is not None:
                parts.append("In the paper:\n" + row.original.tex.strip())
            if row.status != "deleted":
                parts.append("In Word now:\n" + (row.returned or "(empty)"))
            for r in row.revisions[:5]:
                parts.append("Tracked change by %s, %s" % (r.author or "?", r.date or "?"))
            for c in row.comments:
                parts.append("Comment by %s: %s" % (c.author or "?", c.text))
            if row.note:
                parts.append(row.note)
            self.detail.insert("1.0", "\n\n".join(parts))
        self.detail.configure(state="disabled")

    def _latex(self) -> Optional[str]:
        row = self._row()
        if row is None or row.status in ("deleted", "unreadable"):
            return None
        return latex_wrap.wrap(row.returned, "auto", row.display) if row.returned else None

    def copy_returned(self) -> None:
        latex = self._latex()
        if latex:
            self.clipboard_clear()
            self.clipboard_append(latex)
            self.info.set("Copied the LaTeX of the selected equation.")

    def use(self) -> None:
        latex = self._latex()
        if latex:
            self.app.src_var.set("latex")
            self.app.input.delete("1.0", "end")
            self.app.input.insert("1.0", latex)
            self.app.convert_now()
            self.app.lift()

    def write_corrected(self, path: Optional[str] = None) -> None:
        if self.result is None:
            return
        stem = os.path.splitext(os.path.basename(self.paper))[0]
        path = path or filedialog.asksaveasfilename(
            parent=self, title="Save the corrected copy of the paper", defaultextension=".tex",
            initialdir=os.path.dirname(self.paper), initialfile=stem + ".revised.tex",
            filetypes=[("LaTeX", "*.tex"), ("All files", "*.*")])
        if not path:
            return
        if os.path.normcase(os.path.abspath(path)) == os.path.normcase(os.path.abspath(self.paper)):
            self.info.set("Choose another file name: the paper itself is never overwritten.")
            return
        from . import compare
        result = self.result

        def done(notes, error) -> None:
            if not self.winfo_exists():
                return
            if error is not None:
                if not isinstance(error, (ConversionError, OSError)):
                    raise error
                self.info.set("Could not write it: %s" % (str(error).strip().splitlines() or ["?"])[-1])
                return
            diff = os.path.splitext(path)[0] + ".diff"
            self.info.set("   ".join(["Written: %s and %s" % (os.path.basename(path), os.path.basename(diff))]
                                     + list(notes or [])))
        self.app._in_background(lambda: compare.write_corrected(result, path), done, daemon=False)


def main() -> int:
    _enable_dpi_awareness()
    app = App()
    app.mainloop()
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
