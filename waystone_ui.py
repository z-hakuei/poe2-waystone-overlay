"""Small, dependency-free Fluent-inspired Tk widgets for Waystone Overlay.

The app intentionally stays on the Python standard library so the PyInstaller
build does not grow a UI-framework runtime.  Everything here is drawn with
Tk Canvas primitives and scales from the screen DPI.
"""
from __future__ import annotations

import math
from typing import Any, Callable

import tkinter as tk
import tkinter.font as tkfont

# ---------------------------------------------------------------------------
# Design tokens (dark, warm-gold data accent, cool-blue action accent)
# ---------------------------------------------------------------------------
BG = "#0D131B"
SURFACE = "#151E2A"
SURFACE_ALT = "#1C2836"
SURFACE_HOVER = "#243449"
HERO = "#182432"
HERO_BORDER = "#2C4057"
# Persistent account callout near the top of the main window.
LOGIN_BG = "#122941"
LOGIN_BORDER = "#2C5A8A"
BORDER = "#273648"
BORDER_STRONG = "#344A62"
TEXT = "#F2F6FB"
TEXT_SOFT = "#D7E0EB"
MUTED = "#9EADC0"
FAINT = "#7D91A8"
GOLD = "#F1C769"
BLUE = "#79BFFF"
GREEN = "#7DDDB1"
RED = "#F59B9B"
WARNING = "#F5B77B"
WARNING_TEXT = "#F1C8A4"
WARNING_BG = "#2A211B"
WARNING_BORDER = "#5A4030"
PRIMARY = "#2466E0"
PRIMARY_HOVER = "#2A6BE8"
PRIMARY_PRESSED = "#1F5FD6"
FOCUS = "#8FC4FF"

# Two deliberate density tiers share one button language (same radius, weight,
# hover/press/focus treatment). Size expresses hierarchy: primary commands use
# the default 32px tier; controls living inside a section use the compact
# 28px tier. Colour/kind still expresses primary vs secondary intent.
BUTTON_HEIGHT = 32
BUTTON_PAD_X = 10
BUTTON_FONT_SIZE = 10
BUTTON_RADIUS = 8
BUTTON_BOLD = True
COMPACT_BUTTON_HEIGHT = 28
COMPACT_BUTTON_PAD_X = 8
COMPACT_BUTTON_FONT_SIZE = 9
COMPACT_BUTTON_RADIUS = 8
BUTTON_SPECS = {
    "default": (BUTTON_HEIGHT, BUTTON_PAD_X, BUTTON_FONT_SIZE, BUTTON_RADIUS, BUTTON_BOLD),
    "compact": (COMPACT_BUTTON_HEIGHT, COMPACT_BUTTON_PAD_X,
                COMPACT_BUTTON_FONT_SIZE, COMPACT_BUTTON_RADIUS, BUTTON_BOLD),
}

# Price-unit colours requested by the user: E stays green, C uses gold and
# D uses red.  The letter itself always remains visible too, so colour is never
# the only cue.  All three keep >= 4.5:1 contrast on the dark surfaces.
PRICE_D = "#FF8585"
PRICE_C = "#FFE08A"
PRICE_E = "#79C7A4"


def price_color(unit: str) -> str:
    """Return the colour for a displayed currency unit (D/C/E)."""
    return {"D": PRICE_D, "C": PRICE_C, "E": PRICE_E}.get(unit.strip().upper(), GOLD)

# Resolved for the current machine in resolve_fonts().
FONT_UI = "Microsoft YaHei UI"
FONT_DISPLAY = "Segoe UI Variable Display"
FONT_MONO = "Cascadia Mono"


def resolve_fonts(root: tk.Misc) -> None:
    """Choose installed Windows faces, with sensible fallbacks for older systems."""
    global FONT_UI, FONT_DISPLAY, FONT_MONO
    families = set(tkfont.families(root))
    if "Microsoft YaHei UI" in families:
        FONT_UI = "Microsoft YaHei UI"
    elif "Microsoft YaHei" in families:
        FONT_UI = "Microsoft YaHei"
    else:
        FONT_UI = "Segoe UI"
    FONT_DISPLAY = "Segoe UI Variable Display" if "Segoe UI Variable Display" in families else "Segoe UI"
    FONT_MONO = "Cascadia Mono" if "Cascadia Mono" in families else "Consolas"


def draw_round_rect(canvas: tk.Canvas, x1: float, y1: float, x2: float, y2: float,
                    radius: float, **kwargs: Any) -> int:
    """Smooth rounded rectangle as one Canvas polygon (no image assets needed)."""
    r = max(0.0, min(float(radius), (x2 - x1) / 2.0, (y2 - y1) / 2.0))
    if r <= 0:
        return canvas.create_rectangle(x1, y1, x2, y2, **kwargs)
    points = [
        x1 + r, y1, x1 + r, y1, x2 - r, y1, x2 - r, y1,
        x2, y1, x2, y1 + r, x2, y1 + r, x2, y2 - r, x2, y2 - r,
        x2, y2, x2 - r, y2, x2 - r, y2, x1 + r, y2, x1 + r, y2,
        x1, y2, x1, y2 - r, x1, y2 - r, x1, y1 + r, x1, y1 + r,
        x1, y1,
    ]
    kwargs.setdefault("splinesteps", 24)
    return canvas.create_polygon(points, smooth=True, **kwargs)


def _parent_bg(parent: tk.Misc, fallback: str = BG) -> str:
    try:
        return str(parent.cget("bg"))
    except Exception:
        return fallback


def hairline(parent: tk.Misc, color: str = BORDER, scale: float = 1.0) -> tk.Canvas:
    return tk.Canvas(parent, height=max(1, int(round(scale))), bg=color,
                     highlightthickness=0, bd=0)


class RoundedPanel(tk.Canvas):
    """A tonal rounded surface whose height follows its `.body` frame."""

    def __init__(self, parent: tk.Misc, *, width: float, scale: float,
                 radius: float = 14, fill: str = SURFACE, border: str = BORDER,
                 pad_x: float = 16, pad_y: float = 12, border_width: float = 1) -> None:
        parent_bg = _parent_bg(parent)
        super().__init__(parent, width=int(round(width * scale)), height=1, bg=parent_bg,
                         highlightthickness=0, bd=0, relief="flat")
        self._scale = scale
        self._width = int(round(width * scale))
        self._height = 1
        self._radius = radius * scale
        self._fill = fill
        self._border = border
        self._border_w = max(0, int(round(border_width * scale)))
        self._pad_x = int(round(pad_x * scale))
        self._pad_y = int(round(pad_y * scale))
        self.body = tk.Frame(self, bg=fill, bd=0, highlightthickness=0)
        self._body_w = max(1, self._width - 2 * self._pad_x)
        self._window = self.create_window(self._pad_x, self._pad_y, anchor="nw",
                                          window=self.body, width=self._body_w)
        self.body.bind("<Configure>", self._on_body_configure, add="+")
        self._redraw()

    def refresh_height(self) -> None:
        """Apply the body's requested height synchronously.

        Tk only maps a Canvas window item after the canvas itself has room for
        it, so the first layout pass needs this explicit nudge.  Later child
        changes arrive through the body's <Configure> event.
        """
        try:
            self.body.update_idletasks()
            want = max(2, int(self.body.winfo_reqheight()) + 2 * self._pad_y)
            if want != self._height:
                self._height = want
                self.configure(height=self._height)
                self._redraw()
        except tk.TclError:
            pass

    def _on_body_configure(self, event: tk.Event) -> None:
        content_h = max(int(event.height), int(self.body.winfo_reqheight()))
        want = content_h + 2 * self._pad_y
        if want != self._height:
            self._height = max(2, want)
            self.configure(height=self._height)
            self._redraw()

    def _redraw(self) -> None:
        self.delete("panel_bg")
        w, h = self._width, self._height
        draw_round_rect(self, 0, 0, w - 1, h - 1, self._radius,
                        fill=self._border, outline="", tags=("panel_bg",))
        if self._border_w > 0:
            b = self._border_w
            draw_round_rect(self, b, b, w - 1 - b, h - 1 - b,
                            max(0.0, self._radius - b), fill=self._fill, outline="",
                            tags=("panel_bg",))
        self.tag_lower("panel_bg")


class RoundedButton(tk.Canvas):
    """Keyboard-focusable pill button with hover/press/focus states."""

    def __init__(self, parent: tk.Misc, text: str, command: Callable[[], None], *,
                 scale: float, kind: str = "secondary", hint: str = "",
                 size: str = "default") -> None:
        if size not in BUTTON_SPECS:
            raise ValueError(f"unknown button size tier: {size!r}")
        height, pad_x, font_size, radius, bold = BUTTON_SPECS[size]
        self._parent_bg = _parent_bg(parent)
        super().__init__(parent, bg=self._parent_bg, highlightthickness=0, bd=0,
                         relief="flat", cursor="hand2", takefocus=1)
        self._scale = scale
        self._text = text
        self._hint = hint
        self._command = command
        self._kind = kind
        self._size = size
        self._height = int(round(height * scale))
        self._pad_x = int(round(pad_x * scale))
        self._radius = radius * scale
        self._main_font = tkfont.Font(root=self, family=FONT_UI, size=font_size,
                                      weight="bold" if bold else "normal")
        self._hint_font = tkfont.Font(root=self, family=FONT_UI, size=max(8, font_size - 2),
                                      weight="normal")
        self._hover = False
        self._pressed = False
        self._focused = False
        self._width = 1
        self._resize()
        self.bind("<Enter>", self._on_enter)
        self.bind("<Leave>", self._on_leave)
        self.bind("<ButtonPress-1>", self._on_press)
        self.bind("<ButtonRelease-1>", self._on_release)
        self.bind("<FocusIn>", self._on_focus_in)
        self.bind("<FocusOut>", self._on_focus_out)
        self.bind("<KeyPress-space>", self._on_key)
        self.bind("<KeyPress-Return>", self._on_key)

    def _styles(self) -> dict[str, str]:
        parent = self._parent_bg
        if self._kind == "primary":
            return {"bg": PRIMARY, "hover": PRIMARY_HOVER, "pressed": PRIMARY_PRESSED,
                    "border": "#3F7BE8", "fg": "#FFFFFF", "hint_fg": "#DCEBFF"}
        if self._kind == "secondary":
            return {"bg": "#1B2838", "hover": "#25364B", "pressed": "#172332",
                    "border": "#30445B", "fg": "#EAF1FA", "hint_fg": "#91A9C2"}
        if self._kind == "link":
            return {"bg": parent, "hover": "#16273A", "pressed": "#111E2D",
                    "border": "", "fg": "#8FC6FF", "hint_fg": "#8FC6FF"}
        # quiet
        return {"bg": parent, "hover": "#192738", "pressed": "#131F2D",
                "border": "", "fg": "#C7D5E5", "hint_fg": "#8CA3BC"}

    def _content_width(self) -> int:
        w = self._main_font.measure(self._text)
        if self._hint:
            w += int(round(6 * self._scale)) + self._hint_font.measure(self._hint)
        return w

    def _resize(self) -> None:
        self._width = max(self._height, self._content_width() + 2 * self._pad_x)
        self.configure(width=self._width, height=self._height)
        self._draw()

    def _draw(self) -> None:
        self.delete("all")
        style = self._styles()
        s = self._scale
        w, h = self._width, self._height
        ring = max(2, int(round(2 * s)))
        inset = ring if self._focused else 0
        if self._focused:
            draw_round_rect(self, 1, 1, w - 2, h - 2, self._radius + s, fill=FOCUS, outline="")
        bg_key = "pressed" if self._pressed else ("hover" if self._hover else "bg")
        bg = style[bg_key]
        border = style["border"] if not self._pressed else style.get("border", "")
        if border:
            draw_round_rect(self, inset, inset, w - 1 - inset, h - 1 - inset,
                            self._radius, fill=border, outline="")
            bw = max(1, int(round(s)))
            draw_round_rect(self, inset + bw, inset + bw, w - 1 - inset - bw,
                            h - 1 - inset - bw, max(0, self._radius - bw), fill=bg, outline="")
        else:
            draw_round_rect(self, inset, inset, w - 1 - inset, h - 1 - inset,
                            self._radius, fill=bg, outline="")
        main_w = self._main_font.measure(self._text)
        hint_w = self._hint_font.measure(self._hint) if self._hint else 0
        gap = int(round(6 * s)) if self._hint else 0
        x = (w - (main_w + gap + hint_w)) / 2.0
        cy = h / 2.0 + s * 0.35
        self.create_text(x, cy, text=self._text, anchor="w", fill=style["fg"],
                         font=self._main_font)
        if self._hint:
            self.create_text(x + main_w + gap, cy + s * 0.6, text=self._hint,
                             anchor="w", fill=style["hint_fg"], font=self._hint_font)

    def _invoke(self) -> None:
        if self._command is not None:
            self._command()

    def _on_enter(self, _e: tk.Event) -> None:
        self._hover = True
        self._draw()

    def _on_leave(self, _e: tk.Event) -> None:
        self._hover = False
        self._pressed = False
        self._draw()

    def _on_press(self, _e: tk.Event) -> None:
        self.focus_set()
        self._pressed = True
        self._draw()

    def _on_release(self, e: tk.Event) -> None:
        was = self._pressed
        self._pressed = False
        self._draw()
        if was and 0 <= e.x < self._width and 0 <= e.y < self._height:
            self._invoke()

    def _on_focus_in(self, _e: tk.Event) -> None:
        self._focused = True
        self._draw()

    def _on_focus_out(self, _e: tk.Event) -> None:
        self._focused = False
        self._pressed = False
        self._draw()

    def _on_key(self, _e: tk.Event) -> str:
        self._invoke()
        return "break"

    # Intentional small API so the main window doesn't touch Canvas internals.
    def set_text(self, text: str, hint: str | None = None) -> None:
        self._text = text
        if hint is not None:
            self._hint = hint
        self._resize()

    def set_kind(self, kind: str) -> None:
        if kind != self._kind:
            self._kind = kind
            self._draw()


class PillLabel(tk.Canvas):
    """Compact status badge / keycap."""

    _TONES = {
        "neutral": ("#1E2D3D", "#B8C9DB"),
        "accent": ("#17314B", "#9DCEFF"),
        "success": ("#17352F", "#8FE0BC"),
        "warning": ("#3A2B1E", "#F4C28C"),
        "danger": ("#3B2329", "#FFB0B0"),
        "gold": ("#332B1C", GOLD),
        "key": ("#101C2A", "#CFDEF0"),
        "quiet": ("#111C29", "#91A6BC"),
    }

    def __init__(self, parent: tk.Misc, text: str = "", *, scale: float,
                 kind: str = "neutral", height: float = 22, pad_x: float = 8,
                 font_size: int = 8, dot: bool = False, bold: bool = False) -> None:
        self._parent_bg = _parent_bg(parent)
        super().__init__(parent, bg=self._parent_bg, highlightthickness=0, bd=0,
                         relief="flat")
        self._scale = scale
        self._text = text
        self._kind = kind
        self._height = int(round(height * scale))
        self._pad_x = int(round(pad_x * scale))
        self._dot = dot
        self._font = tkfont.Font(root=self, family=FONT_UI, size=font_size,
                                 weight="bold" if bold else "normal")
        self._width = 1
        self._resize()

    def _resize(self) -> None:
        s = self._scale
        tw = self._font.measure(self._text)
        dot_w = int(round(14 * s)) if self._dot else 0
        self._width = max(self._height, tw + dot_w + 2 * self._pad_x)
        self.configure(width=self._width, height=self._height)
        self._draw()

    def _draw(self) -> None:
        self.delete("all")
        bg, fg = self._TONES.get(self._kind, self._TONES["neutral"])
        s = self._scale
        w, h = self._width, self._height
        draw_round_rect(self, 0, 0, w - 1, h - 1, h / 2.0, fill=bg, outline="")
        tw = self._font.measure(self._text)
        dot_w = int(round(14 * s)) if self._dot else 0
        x = (w - (tw + dot_w)) / 2.0
        if self._dot:
            cy = h / 2.0
            d = 2.2 * s
            cx = x + 2.6 * s
            self.create_oval(cx - d, cy - d, cx + d, cy + d, fill=fg, outline="")
            x += dot_w
        self.create_text(x, h / 2.0 + s * 0.2, text=self._text, anchor="w",
                         fill=fg, font=self._font)

    def set(self, text: str, kind: str | None = None) -> None:
        self._text = text
        if kind is not None:
            self._kind = kind
        self._resize()

    def set_kind(self, kind: str) -> None:
        self._kind = kind
        self._draw()


class ToggleSwitch(tk.Canvas):
    """Label + animated-looking (but instant) Windows-style toggle."""

    def __init__(self, parent: tk.Misc, variable: tk.BooleanVar,
                 command: Callable[[], None] | None, *, label: str, scale: float,
                 font_size: int = 10) -> None:
        self._parent_bg = _parent_bg(parent)
        self._font = tkfont.Font(root=parent, family=FONT_UI, size=font_size)
        self._scale = scale
        self._variable = variable
        self._command = command
        self._label = label
        self._hover = False
        self._focused = False
        s = scale
        self._track_w = int(round(42 * s))
        self._track_h = int(round(24 * s))
        self._knob = int(round(16 * s))
        self._gap = int(round(9 * s))
        self._height = int(round(32 * s))
        label_w = self._font.measure(label)
        self._width = label_w + self._gap + self._track_w + int(round(4 * s))
        super().__init__(parent, width=self._width, height=self._height,
                         bg=self._parent_bg, highlightthickness=0, bd=0,
                         cursor="hand2", takefocus=1)
        self._trace = variable.trace_add("write", self._on_variable)
        self.bind("<Button-1>", self._on_click)
        self.bind("<Enter>", lambda _e: self._set_hover(True))
        self.bind("<Leave>", lambda _e: self._set_hover(False))
        self.bind("<FocusIn>", lambda _e: self._set_focus(True))
        self.bind("<FocusOut>", lambda _e: self._set_focus(False))
        self.bind("<KeyPress-space>", self._on_key)
        self.bind("<KeyPress-Return>", self._on_key)
        self._draw()

    def _on_variable(self, *_args: Any) -> None:
        self._draw()

    def _set_hover(self, value: bool) -> None:
        self._hover = value
        self._draw()

    def _set_focus(self, value: bool) -> None:
        self._focused = value
        self._draw()

    def _on_click(self, _e: tk.Event) -> None:
        self.focus_set()
        self._variable.set(not bool(self._variable.get()))
        if self._command is not None:
            self._command()

    def _on_key(self, _e: tk.Event) -> str:
        self._on_click(_e)
        return "break"

    def _draw(self) -> None:
        self.delete("all")
        s = self._scale
        w, h = self._width, self._height
        if self._focused:
            draw_round_rect(self, 1, 1, w - 2, h - 2, 9 * s, fill=FOCUS, outline="")
            draw_round_rect(self, 3 * s, 3 * s, w - 3 * s, h - 3 * s, 7 * s,
                            fill=self._parent_bg, outline="")
        cy = h / 2.0
        self.create_text(2 * s, cy + s * 0.2, text=self._label, anchor="w",
                         fill=TEXT if self._hover else TEXT_SOFT, font=self._font)
        x1 = w - self._track_w - 1 * s
        y1 = cy - self._track_h / 2.0
        x2 = x1 + self._track_w
        y2 = y1 + self._track_h
        on = bool(self._variable.get())
        if on:
            track = "#2C70ED" if self._hover else PRIMARY
            knob_fg = "#FFFFFF"
        else:
            track = "#2B3E54" if self._hover else "#223247"
            knob_fg = "#AEBFD2"
        draw_round_rect(self, x1, y1, x2, y2, self._track_h / 2.0, fill=track, outline="")
        pad = (self._track_h - self._knob) / 2.0
        ky1 = cy - self._knob / 2.0
        if on:
            kx1 = x2 - pad - self._knob
        else:
            kx1 = x1 + pad
        self.create_oval(kx1, ky1, kx1 + self._knob, ky1 + self._knob,
                         fill=knob_fg, outline="")


class CheckRow(tk.Canvas):
    """A keyboard-operable checkbox with a drawn tick; text may be multi-line."""

    def __init__(self, parent: tk.Misc, variable: tk.BooleanVar, text: str, *,
                 command: Callable[[], None] | None, scale: float,
                 font_size: int = 9, fg: str = "#F6D5CD", accent: str = GOLD,
                 check_fg: str = "#1A160F") -> None:
        self._parent_bg = _parent_bg(parent)
        self._scale = scale
        self._variable = variable
        self._command = command
        self._text = text
        self._fg = fg
        self._accent = accent
        self._check_fg = check_fg
        self._hover = False
        self._focused = False
        self._focus_from_mouse = False
        self._font = tkfont.Font(root=parent, family=FONT_UI, size=font_size)
        self._box = int(round(18 * scale))
        self._gap = int(round(9 * scale))
        self._base_pad = int(round(2 * scale))
        lines = text.split("\n") or [""]
        line_h = self._font.metrics("linespace")
        content_h = max(self._box, line_h * len(lines))
        self._height = int(math.ceil(content_h + 2 * self._base_pad))
        text_w = max(self._font.measure(line) for line in lines)
        self._width = int(math.ceil(text_w + self._box + self._gap + self._base_pad * 2))
        super().__init__(parent, width=self._width, height=self._height,
                         bg=self._parent_bg, highlightthickness=0, bd=0,
                         cursor="hand2", takefocus=1)
        self._trace = variable.trace_add("write", self._on_variable)
        self.bind("<Button-1>", self._on_click)
        self.bind("<Enter>", lambda _e: self._set_hover(True))
        self.bind("<Leave>", lambda _e: self._set_hover(False))
        self.bind("<FocusIn>", self._on_focus_in)
        self.bind("<FocusOut>", self._on_focus_out)
        self.bind("<KeyPress-space>", self._on_key)
        self.bind("<KeyPress-Return>", self._on_key)
        self._draw()

    def _on_variable(self, *_args: Any) -> None:
        self._draw()

    def _set_hover(self, value: bool) -> None:
        self._hover = value
        self._draw()

    def _set_focus(self, value: bool) -> None:
        self._focused = value
        self._draw()

    def _on_focus_in(self, _event: tk.Event | None = None) -> None:
        # Mouse clicks should toggle without leaving a persistent blue focus
        # ring. Keyboard/Tab focus still gets the visible ring.
        if self._focus_from_mouse:
            self._focus_from_mouse = False
            self._focused = False
        else:
            self._focused = True
        self._draw()

    def _on_focus_out(self, _event: tk.Event | None = None) -> None:
        self._focus_from_mouse = False
        self._focused = False
        self._draw()

    def _on_click(self, _e: tk.Event) -> None:
        self._focus_from_mouse = True
        self.focus_set()
        self._focused = False
        self._draw()
        self._variable.set(not bool(self._variable.get()))
        if self._command is not None:
            self._command()

    def _on_key(self, _e: tk.Event) -> str:
        self._focus_from_mouse = False
        self._focused = True
        self._draw()
        self._variable.set(not bool(self._variable.get()))
        if self._command is not None:
            self._command()
        return "break"

    def _draw(self) -> None:
        self.delete("all")
        s = self._scale
        w, h = self._width, self._height
        ring = max(2, int(round(2 * s)))
        if self._focused:
            draw_round_rect(self, 0, 0, w - 1, h - 1, 7 * s, fill=FOCUS, outline="")
            draw_round_rect(self, ring, ring, w - 1 - ring, h - 1 - ring,
                            5 * s, fill=self._parent_bg, outline="")
        left = self._base_pad
        top = (h - self._box) / 2.0
        checked = bool(self._variable.get())
        if checked:
            draw_round_rect(self, left, top, left + self._box - 1, top + self._box - 1,
                            4.5 * s, fill=self._accent, outline="")
            # tick
            pts = [
                left + 4.3 * s, top + 9.2 * s,
                left + 7.8 * s, top + 12.6 * s,
                left + 13.7 * s, top + 5.9 * s,
            ]
            self.create_line(*pts, fill=self._check_fg, width=max(1, int(round(2.1 * s))),
                             capstyle="round", joinstyle="round")
        else:
            outline = self._accent if self._hover else "#927B67"
            draw_round_rect(self, left, top, left + self._box - 1, top + self._box - 1,
                            4.5 * s, fill=outline, outline="")
            bw = max(1, int(round(1.4 * s)))
            draw_round_rect(self, left + bw, top + bw, left + self._box - 1 - bw,
                            top + self._box - 1 - bw, max(1.0, 4.5 * s - bw),
                            fill=self._parent_bg, outline="")
        tx = left + self._box + self._gap
        self.create_text(tx, h / 2.0 + s * 0.2, text=self._text, anchor="w",
                         fill="#FFE7DF" if self._hover else self._fg, font=self._font,
                         justify="left")


class WaystoneMark(tk.Canvas):
    """Product-specific motif: a faceted waystone gem inside a quiet tile."""

    def __init__(self, parent: tk.Misc, *, scale: float, size: float = 40) -> None:
        self._scale = scale
        d = int(round(size * scale))
        super().__init__(parent, width=d, height=d, bg=_parent_bg(parent),
                         highlightthickness=0, bd=0)
        s = scale
        r = 11 * s
        draw_round_rect(self, 1, 1, d - 2, d - 2, r, fill="#31445B", outline="")
        draw_round_rect(self, 1 + s, 1 + s, d - 2 - s, d - 2 - s, r - s,
                        fill="#1A2838", outline="")
        cx = d / 2.0
        cy = d / 2.0
        outer = [(cx, 8.2 * s), (cx + 10.6 * s, cy), (cx, d - 8.2 * s), (cx - 10.6 * s, cy)]
        self.create_polygon(*[v for p in outer for v in p], fill="", outline=GOLD,
                            width=max(1, int(round(1.8 * s))), joinstyle="round")
        inner = [(cx, cy - 5.0 * s), (cx + 4.5 * s, cy), (cx, cy + 5.0 * s), (cx - 4.5 * s, cy)]
        self.create_polygon(*[v for p in inner for v in p], fill=GOLD, outline=GOLD)
        # small facet highlight, drawn as a crisp line on the upper-left face
        self.create_line(cx - 3.8 * s, cy - 2.2 * s, cx, cy - 4.2 * s, fill="#FFF2C8",
                         width=max(1, int(round(1.1 * s))), capstyle="round")


class AppIcon(tk.Label):
    """Transparent cutout of the waystone art, used as the product mark.

    The bundled 408px PNG is an integer multiple of the 34px logical header
    size.  Tk's stdlib-only PhotoImage subsample therefore keeps the mark crisp
    at common 100%, 150%, 200% and 300% Windows display scales.
    """

    def __init__(self, parent: tk.Misc, *, path: Any, scale: float,
                 size: float = 34) -> None:
        raw = tk.PhotoImage(master=parent, file=str(path))
        target = max(1, int(round(size * scale)))
        factor = max(1, int(round(raw.width() / target)))
        self._source = raw
        self._photo = raw.subsample(factor, factor) if factor > 1 else raw
        super().__init__(parent, image=self._photo, bg=_parent_bg(parent),
                         bd=0, padx=0, pady=0, highlightthickness=0)
