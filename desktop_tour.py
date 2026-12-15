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

from desktop_fields import reveal_widgets
from desktop_geometry import Rect, bounds, place_window, work_area, work_areas
from desktop_runtime import state_home
from desktop_theme import PALETTE, font

CARD_WIDTH = 400


def card_position(area, host, target, width, height, preferred):
    if target is None:
        return area.fit(Rect(host.x + (host.width - width) // 2,
                             host.y + (host.height - height) // 2, width, height))
    gap = 14
    middle_x = target.x + (target.width - width) // 2
    middle_y = target.y + (target.height - height) // 2
    spots = {"right": Rect(target.right + gap, middle_y, width, height),
             "left": Rect(target.x - gap - width, middle_y, width, height),
             "below": Rect(middle_x, target.bottom + gap, width, height),
             "above": Rect(middle_x, target.y - gap - height, width, height)}
    order = dict.fromkeys((preferred, "right", "below", "left", "above"))
    for limit in (host.intersect(area), area):
        if limit:
            for side in order:
                if limit.contains(spots[side]):
                    return spots[side]
    return area.fit(spots[preferred])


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
        self.pending = None
        self.bindings = {}

    # Lifecycle -------------------------------------------------------------------------------------------
    def start(self, index=0):
        if self.active:
            self.show(index)
            return
        self.active = True
        c = PALETTE
        # X11 without a compositor renders translucent windows as solid black.
        for _ in range(4 if self.window.tk.call("tk", "windowingsystem") == "win32" else 0):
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
        self.card.withdraw()
        self.build_card()
        for sequence, command in (("<Right>", self.on_next), ("<Left>", self.on_back),
                                  ("<Escape>", self.on_close)):
            self.card.bind(sequence, command, add="+")
            self.bindings[sequence] = self.window.bind(sequence, command, add="+")
        for sequence in ("<Configure>", "<Unmap>", "<Map>"):
            self.bindings[sequence] = self.window.bind(sequence, self.window_changed, add="+")
        self.show(index)

    def close(self):
        if not self.active:
            return
        self.active = False
        if self.pending is not None:
            self.window.after_cancel(self.pending)
            self.pending = None
        mark_seen(self.key)
        for widget in (*self.shades, *self.ring, self.card):
            if widget is not None and widget.winfo_exists():
                widget.destroy()
        self.shades, self.ring, self.card = [], [], None
        for sequence, handler in self.bindings.items():
            self.window.unbind(sequence, handler)
        self.bindings.clear()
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
        self.body_panel = tk.Frame(inner, bg=c["panel"])
        self.body = tk.Text(self.body_panel, bg=c["panel"], fg="#c9d4e5", font=font(10), wrap="word", relief="flat",
                            borderwidth=0, highlightthickness=0, width=40, height=4, cursor="arrow",
                            spacing1=1, spacing3=2)
        self.body.tag_configure("bold", font=font(10, "bold"), foreground=c["ink"])
        self.body.tag_configure("code", font=("Consolas", 10), foreground=c["accent"])
        self.body.tag_configure("bullet", foreground=c["accent"], lmargin1=4)
        self.body.tag_configure("item", lmargin1=4, lmargin2=20)
        self.body.tag_configure("gap", spacing1=6)
        # Text widths are in characters: fit the card's inner width (card minus 2 × 20 px padding).
        self.body.configure(width=max(20, (CARD_WIDTH - 44) // tkfont.Font(font=font(10)).measure("0")))
        self.body_scroll = ttk.Scrollbar(self.body_panel, command=self.body.yview)
        self.body.configure(yscrollcommand=self.body_scroll.set)
        self.body.pack(side="left", fill="both", expand=True)
        self.progress = tk.Canvas(inner, height=3, bg=c["field"], highlightthickness=0, borderwidth=0)
        self.bar = self.progress.create_rectangle(0, 0, 0, 3, fill=c["accent"], width=0)
        foot = tk.Frame(inner, bg=c["panel"])
        foot.pack(side="bottom", fill="x")
        self.progress.pack(side="bottom", fill="x", pady=(12, 10))
        self.body_panel.pack(fill="both", expand=True)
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
        self.body.yview_moveto(0)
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
        reveal_widgets(self.targets(step))
        self.window.update_idletasks()
        self.place()
        self.card.focus_force()

    # Geometry --------------------------------------------------------------------------------------------
    def targets(self, step):
        if not step.target:
            return []
        try:
            found = step.target()
        except (tk.TclError, AttributeError, KeyError):
            return []
        return [widget for widget in (found if isinstance(found, (list, tuple)) else [found])
                if widget is not None and widget.winfo_exists() and widget.winfo_ismapped()]

    def target_box(self, step):
        regions = []
        for widget in self.targets(step):
            region = bounds(widget)
            container = widget.master
            while container is not None and region:
                if hasattr(container, "scroll_canvas"):
                    region = region.intersect(bounds(container.scroll_canvas))
                container = container.master
            if region:
                regions.append(region)
        if not regions:
            return None
        left, top = min(rect.x for rect in regions), min(rect.y for rect in regions)
        right, bottom = max(rect.right for rect in regions), max(rect.bottom for rect in regions)
        return Rect(left - step.pad, top - step.pad, right - left + 2 * step.pad, bottom - top + 2 * step.pad)

    def window_changed(self, event):
        if event.widget != self.window:
            return
        if event.type == tk.EventType.Unmap:
            self.hide_all()
        elif self.pending is None:
            self.pending = self.window.after_idle(self.reposition)

    def reposition(self):
        self.pending = None
        self.place()

    def hide_all(self):
        for widget in (*self.shades, *self.ring, self.card):
            if widget is not None and widget.winfo_exists():
                widget.withdraw()

    def place(self):
        if not self.active or not self.card or not self.window.winfo_ismapped():
            return
        step = self.steps[self.index]
        work = work_area(self.window)
        client = bounds(self.window)
        host = client.intersect(work) or work.fit(client)
        target = self.target_box(step)
        box = target.intersect(host) if target else None
        if box:
            left, top, right, bottom = box.x, box.y, box.right, box.bottom
        else:
            left = top = right = bottom = None
        if box is None:
            regions = [host, None, None, None]
            ring = [None] * 4
        else:
            regions = [Rect(host.x, host.y, host.width, top - host.y),
                       Rect(host.x, bottom, host.width, host.bottom - bottom),
                       Rect(host.x, top, left - host.x, box.height),
                       Rect(right, top, host.right - right, box.height)]
            ring = [Rect(left - 2, top - 2, box.width + 4, 2), Rect(left - 2, bottom, box.width + 4, 2),
                    Rect(left - 2, top, 2, box.height), Rect(right, top, 2, box.height)]
        for widget, region in [*zip(self.shades, regions), *zip(self.ring, ring)]:
            region = region.intersect(work) if region else None
            if region:
                if not widget.winfo_ismapped():
                    widget.deiconify()
                    widget.update_idletasks()
                place_window(widget, region)
                widget.lift()
            else:
                widget.withdraw()
        area = Rect(work.x + 8, work.y + 8, max(1, work.width - 16), max(1, work.height - 16))
        width = min(CARD_WIDTH, area.width)
        self.title.configure(wraplength=max(1, width - 42))
        line_height = tkfont.Font(font=font(10)).metrics("linespace") + 3
        lines = wrapped_lines(self.body.get("1.0", "end-1c"), max(1, width - 48))
        self.card.update_idletasks()
        chrome = self.card.winfo_reqheight() - self.body_panel.winfo_reqheight()
        height = min(area.height, chrome + lines * line_height + 6)
        if chrome + lines * line_height + 6 > area.height:
            if not self.body_scroll.winfo_manager():
                self.body_scroll.pack(side="right", fill="y", before=self.body)
        else:
            self.body_scroll.pack_forget()
        if not self.card.winfo_ismapped():
            self.card.deiconify()
            self.card.update_idletasks()
        place_window(self.card, card_position(area, host, box, width, height, step.side))
        self.card.update_idletasks()
        if self.body.yview()[1] < 1 and not self.body_scroll.winfo_manager():
            self.body_scroll.pack(side="right", fill="y", before=self.body)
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
    """Check each step, with real monitor moves when running the desktop regression."""
    window = tour.window
    window.update()
    tour.start()
    if os.environ.get("TRIALFLEET_TEST_MONITORS"):
        areas = work_areas(window)
        assert len(areas) >= 2, "The monitor regression requires two active displays"
        for area in areas:
            frame = bounds(window, frame=True)
            # Move across monitors during the same tour, deliberately overlapping the taskbar first.
            place_window(window, Rect(area.x + 20, area.bottom - 80, frame.width, frame.height))
            settled = tk.BooleanVar(master=window)
            window.after(260, lambda: settled.set(True))
            window.wait_variable(settled)
            assert work_area(window) == area, (area, work_area(window))
            assert area.contains(bounds(window, frame=True)), (area, bounds(window, frame=True))
            assert area.contains(bounds(tour.card, frame=True)), (area, bounds(tour.card, frame=True))
            check_steps(tour, area)
            print(f"{tour.key}: {len(tour.steps)} steps passed on work area {area}", flush=True)
    else:
        check_steps(tour, work_area(window))
    tour.close()


def check_steps(tour, area):
    for index in range(len(tour.steps)):
        tour.show(index)
        tour.window.update()
        for widget in (tour.card, tour.next_button, *tour.shades, *tour.ring):
            if widget.winfo_ismapped():
                assert area.contains(bounds(widget)), (tour.key, index, area, bounds(widget))
        assert tour.next_button.winfo_ismapped() and bounds(tour.card).contains(bounds(tour.next_button)), (
            tour.key, index, bounds(tour.card), bounds(tour.next_button))
