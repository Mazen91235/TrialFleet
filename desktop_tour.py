"""Guided tours for the desktop apps: a spotlight on one control at a time and a card that explains it.

A tour is a list of `Step`s. It starts by itself the first time a window opens and can be replayed at any
time from the window's "Take the tour" button. Use the arrow keys to move between steps and Esc to leave.
"""
import json
import os
import re
import tkinter as tk
import tkinter.font as tkfont
from dataclasses import dataclass, field
from tkinter import ttk
from typing import Callable

from desktop_runtime import state_home
from desktop_theme import PALETTE, font

CARD_WIDTH = 400


@dataclass
class Step:
    title: str
    body: str | Callable
    section: str = ""
    # Returns the widget (or widgets) to highlight; None shows a centred card.
    target: Callable | None = None
    # Runs before the step is shown, e.g. to switch to the right tab.
    before: Callable | None = None
    side: str = "right"
    next_label: str = ""
    hero: bool = False
    # An extra button that runs `run` and ends the tour.
    action: tuple[str, Callable] | None = None
    pad: int = 6
    extra: dict = field(default_factory=dict)


def seen_file():
    return state_home() / "tours.json"


def tour_seen(key):
    try:
        return bool(json.loads(seen_file().read_text(encoding="utf-8")).get(key))
    except (OSError, ValueError):
        return False


def mark_seen(key):
    try:
        data = json.loads(seen_file().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    data[key] = True
    try:
        seen_file().parent.mkdir(parents=True, exist_ok=True)
        seen_file().write_text(json.dumps(data, indent=2), encoding="utf-8")
    except OSError:
        pass


def render_body(text_widget, body):
    """Minimal markup: **bold**, `code`, lines starting with "- " become bullets, blank lines separate paragraphs."""
    text_widget.configure(state="normal")
    text_widget.delete("1.0", "end")
    for index, paragraph in enumerate(body.strip().split("\n\n")):
        if index:
            text_widget.insert("end", "\n", "gap")
        for line_index, line in enumerate(paragraph.strip().splitlines()):
            if line_index:
                text_widget.insert("end", "\n")
            bullet = line.startswith("- ")
            if bullet:
                text_widget.insert("end", "•  ", ("bullet",))
                line = line[2:]
            for part in re.split(r"(\*\*[^*]+\*\*|`[^`]+`)", line):
                if part.startswith("**") and part.endswith("**"):
                    text_widget.insert("end", part[2:-2], ("bold", "item") if bullet else ("bold",))
                elif part.startswith("`") and part.endswith("`"):
                    text_widget.insert("end", part[1:-1], ("code", "item") if bullet else ("code",))
                elif part:
                    text_widget.insert("end", part, ("item",) if bullet else ())
    text_widget.configure(state="disabled")


def wrapped_lines(text, width):
    """How many lines `text` needs at `width` pixels, measured with the bold body font (a safe upper bound)."""
    measure = tkfont.Font(font=font(10, "bold")).measure
    total = 0
    for line in text.split("\n"):
        indent = 20 if line.startswith("•") else 0
        used, count = 0, 1
        for word in line.split(" "):
            size = measure(word + " ")
            if used and used + size > width - indent:
                count, used = count + 1, size
            else:
                used += size
        total += count
    return max(1, total)


class Tour:
    def __init__(self, window, steps, key):
        self.window, self.steps, self.key = window, [step for step in steps if step], key
        self.index = 0
        self.shades = []
        self.card = None
        self.active = False

    # Lifecycle -------------------------------------------------------------------------------------------
    def start(self, index=0):
        if self.active:
            self.show(index)
            return
        self.active = True
        c = PALETTE
        for _ in range(4):
            shade = tk.Toplevel(self.window, bg="#000000")
            shade.title("TrialFleet tour shade")
            shade.overrideredirect(True)
            shade.attributes("-alpha", 0.6)
            shade.bind("<Button-1>", lambda _event: self.card and self.card.lift())
            self.shades.append(shade)
        self.ring = []
        for _ in range(4):
            edge = tk.Toplevel(self.window, bg=c["accent"])
            edge.title("TrialFleet tour highlight")
            edge.overrideredirect(True)
            self.ring.append(edge)
        self.card = tk.Toplevel(self.window, bg=c["border"])
        self.card.title("TrialFleet tour")
        self.card.overrideredirect(True)
        self.build_card()
        for widget in (self.card, self.window):
            widget.bind("<Right>", self.on_next, add="+")
            widget.bind("<Left>", self.on_back, add="+")
            widget.bind("<Escape>", self.on_close, add="+")
        self.watch = self.window.bind("<Configure>", lambda _event: self.place(), add="+")
        self.window.bind("<Unmap>", lambda _event: self.hide_all(), add="+")
        self.window.bind("<Map>", lambda _event: self.place(), add="+")
        self.show(index)

    def close(self):
        if not self.active:
            return
        self.active = False
        mark_seen(self.key)
        for widget in (*self.shades, *self.ring, self.card):
            if widget is not None and widget.winfo_exists():
                widget.destroy()
        self.shades, self.ring, self.card = [], [], None
        for sequence in ("<Right>", "<Left>", "<Escape>"):
            self.window.unbind(sequence)
        if self.window.winfo_exists():
            self.window.focus_force()

    def on_next(self, _event=None):
        if self.index + 1 < len(self.steps):
            self.show(self.index + 1)
        else:
            self.close()
        return "break"

    def on_back(self, _event=None):
        if self.index:
            self.show(self.index - 1)
        return "break"

    def on_close(self, _event=None):
        self.close()
        return "break"

    # Card ------------------------------------------------------------------------------------------------
    def build_card(self):
        c = PALETTE
        inner = tk.Frame(self.card, bg=c["panel"], padx=20, pady=16)
        inner.pack(fill="both", expand=True, padx=1, pady=1)
        self.hero = tk.Label(inner, text="◆", bg=c["panel"], fg=c["accent"], font=font(26, "bold"))
        top = tk.Frame(inner, bg=c["panel"])
        top.pack(fill="x")
        self.section = tk.Label(top, bg=c["panel"], fg=c["accent"], font=font(8, "bold"))
        self.section.pack(side="left")
        self.count = tk.Label(top, bg=c["panel"], fg=c["muted"], font=font(8))
        self.count.pack(side="left", padx=(8, 0))
        close = tk.Label(top, text="✕", bg=c["panel"], fg=c["muted"], font=font(11), cursor="hand2")
        close.pack(side="right")
        close.bind("<Button-1>", self.on_close)
        self.title = tk.Label(inner, bg=c["panel"], fg=c["ink"], font=font(14, "bold"), justify="left",
                              anchor="w", wraplength=CARD_WIDTH - 40)
        self.title.pack(fill="x", pady=(8, 6))
        self.body = tk.Text(inner, bg=c["panel"], fg="#c9d4e5", font=font(10), wrap="word", relief="flat",
                            borderwidth=0, highlightthickness=0, width=40, height=4, cursor="arrow",
                            spacing1=1, spacing3=2)
        self.body.tag_configure("bold", font=font(10, "bold"), foreground=c["ink"])
        self.body.tag_configure("code", font=("Consolas", 10), foreground=c["accent"])
        self.body.tag_configure("bullet", foreground=c["accent"], lmargin1=4)
        self.body.tag_configure("item", lmargin1=4, lmargin2=20)
        self.body.tag_configure("gap", spacing1=6)
        # Text widths are in characters: fit the card's inner width (card minus 2 × 20 px padding).
        self.body.configure(width=max(20, (CARD_WIDTH - 44) // tkfont.Font(font=font(10)).measure("0")))
        self.body.pack(anchor="w")
        self.progress = tk.Canvas(inner, height=3, bg=c["field"], highlightthickness=0, borderwidth=0)
        self.progress.pack(fill="x", pady=(12, 10))
        self.bar = self.progress.create_rectangle(0, 0, 0, 3, fill=c["accent"], width=0)
        foot = tk.Frame(inner, bg=c["panel"])
        foot.pack(fill="x")
        self.skip = tk.Label(foot, bg=c["panel"], fg=c["muted"], font=font(9), cursor="hand2")
        self.skip.pack(side="left")
        self.skip.bind("<Button-1>", self.on_close)
        self.next_button = ttk.Button(foot, style="Primary.TButton", command=self.on_next)
        self.next_button.pack(side="right")
        self.action_button = ttk.Button(foot, command=self.run_action)
        self.back_button = ttk.Button(foot, text="Back", command=self.on_back)

    def run_action(self):
        step = self.steps[self.index]
        self.close()
        if step.action:
            step.action[1]()

    def show(self, index):
        self.index = index
        step = self.steps[index]
        if step.before:
            try:
                step.before()
            except tk.TclError:
                pass
        count = len(self.steps)
        last = index == count - 1
        if step.hero:
            self.hero.pack(before=self.hero.master.winfo_children()[1], anchor="w")
        else:
            self.hero.pack_forget()
        self.section.configure(text=step.section.upper())
        self.count.configure(text=f"Step {index + 1} of {count}")
        self.title.configure(text=step.title)
        render_body(self.body, step.body() if callable(step.body) else step.body)
        self.skip.configure(text="" if last else ("Skip tour" if index == 0 else "End tour"))
        self.next_button.configure(text=step.next_label or ("Finish" if last else "Next  →"))
        self.action_button.pack_forget()
        self.back_button.pack_forget()
        # The step's action, when there is one, is the main (teal) button.
        self.action_button.configure(style="Primary.TButton" if step.action else "TButton")
        self.next_button.configure(style="TButton" if step.action else "Primary.TButton")
        if step.action:
            self.action_button.configure(text=step.action[0])
            self.action_button.pack(side="right", padx=(0, 8))
        elif index:
            self.back_button.pack(side="right", padx=(0, 8))
        self.window.update_idletasks()
        self.place()
        self.card.focus_force()

    # Geometry --------------------------------------------------------------------------------------------
    def target_box(self, step):
        if not step.target:
            return None
        try:
            found = step.target()
        except (tk.TclError, AttributeError, KeyError):
            return None
        widgets = [widget for widget in (found if isinstance(found, (list, tuple)) else [found])
                   if widget is not None and widget.winfo_exists() and widget.winfo_ismapped()]
        if not widgets:
            return None
        left = min(widget.winfo_rootx() for widget in widgets)
        top = min(widget.winfo_rooty() for widget in widgets)
        right = max(widget.winfo_rootx() + widget.winfo_width() for widget in widgets)
        bottom = max(widget.winfo_rooty() + widget.winfo_height() for widget in widgets)
        return left - step.pad, top - step.pad, right + step.pad, bottom + step.pad

    def hide_all(self):
        for widget in (*self.shades, *self.ring, self.card):
            if widget is not None and widget.winfo_exists():
                widget.withdraw()

    def place(self):
        if not self.active or not self.card or not self.window.winfo_ismapped():
            return
        step = self.steps[self.index]
        wx, wy = self.window.winfo_rootx(), self.window.winfo_rooty()
        ww, wh = self.window.winfo_width(), self.window.winfo_height()
        box = self.target_box(step)
        if box:
            left, top, right, bottom = (max(wx, box[0]), max(wy, box[1]), min(wx + ww, box[2]), min(wy + wh, box[3]))
        else:
            left = top = right = bottom = None
        if box is None:
            regions = [(wx, wy, ww, wh), None, None, None]
            ring = [None] * 4
        else:
            regions = [(wx, wy, ww, top - wy), (wx, bottom, ww, wy + wh - bottom),
                       (wx, top, left - wx, bottom - top), (right, top, wx + ww - right, bottom - top)]
            ring = [(left - 2, top - 2, right - left + 4, 2), (left - 2, bottom, right - left + 4, 2),
                    (left - 2, top, 2, bottom - top), (right, top, 2, bottom - top)]
        for widget, region in [*zip(self.shades, regions), *zip(self.ring, ring)]:
            if region and region[2] > 0 and region[3] > 0:
                widget.geometry(f"{region[2]}x{region[3]}+{region[0]}+{region[1]}")
                widget.deiconify()
                widget.lift()
            else:
                widget.withdraw()
        # Size the body to its content, then position the card beside the target.
        self.card.geometry(f"{CARD_WIDTH}x700")
        self.card.deiconify()
        self.card.update_idletasks()
        self.body.configure(height=min(26, wrapped_lines(self.body.get("1.0", "end-1c"),
                                                            self.body.winfo_reqwidth() - 6)))
        self.card.update_idletasks()
        height = min(self.card.winfo_reqheight(), self.window.winfo_screenheight() - 40)
        screen_w, screen_h = self.window.winfo_screenwidth(), self.window.winfo_screenheight()
        if box is None:
            x, y = wx + (ww - CARD_WIDTH) // 2, wy + (wh - height) // 2
        else:
            gap = 14
            spots = {"right": (right + gap, (top + bottom - height) // 2),
                     "left": (left - gap - CARD_WIDTH, (top + bottom - height) // 2),
                     "below": ((left + right - CARD_WIDTH) // 2, bottom + gap),
                     "above": ((left + right - CARD_WIDTH) // 2, top - gap - height)}
            order = [step.side] + [side for side in ("right", "below", "left", "above") if side != step.side]

            def fits(spot):
                sx, sy = spot
                return 0 <= sx and sx + CARD_WIDTH <= screen_w and 0 <= sy and sy + height <= screen_h

            x, y = next((spots[side] for side in order if fits(spots[side])), spots["below"])
        x = min(max(0, x), screen_w - CARD_WIDTH)
        y = min(max(0, y), screen_h - height)
        self.card.geometry(f"{CARD_WIDTH}x{height}+{x}+{y}")
        self.card.lift()
        width = self.progress.winfo_width() or CARD_WIDTH - 40
        self.progress.coords(self.bar, 0, 0, width * (self.index + 1) / len(self.steps), 3)


def tour_button(parent, start):
    """The header button that replays a tour."""
    return ttk.Button(parent, text="?  Take the tour", command=start)


def offer(window, tour, smoke=False, delay=700):
    """Start a tour once, the first time this window opens."""
    if smoke or tour_seen(tour.key):
        return
    # TRIALFLEET_TOUR_STEP opens the tour at a given step, for screenshots and testing.
    first = min(max(0, int(os.environ.get("TRIALFLEET_TOUR_STEP", "0") or 0)), len(tour.steps) - 1)
    window.after(delay, lambda: window.winfo_exists() and not tour.active and tour.start(first))

def walk_tour(tour):
    """Show every step once and close: used by the GUI smoke tests."""
    tour.start()
    for index in range(len(tour.steps)):
        tour.show(index)
        assert tour.card.winfo_reqheight() < tour.window.winfo_screenheight()
    tour.close()
