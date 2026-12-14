"""File and folder selectors used by both launchers."""
import tkinter as tk
from tkinter import filedialog, ttk

from desktop_geometry import size_window


def add_field(parent, row, label, value, mode=None):
    ttk.Label(parent, text=label).grid(row=row, column=0, sticky="w", padx=(0, 14), pady=5)
    entry = ttk.Entry(parent, textvariable=value)
    entry.grid(row=row, column=1, sticky="ew", pady=5)
    if mode:
        def browse():
            choose = {"open": filedialog.askopenfilename, "save": filedialog.asksaveasfilename,
                      "folder": filedialog.askdirectory}[mode]
            if picked := choose(parent=parent.winfo_toplevel()):
                value.set(picked)

        ttk.Button(parent, text="Browse", command=browse).grid(row=row, column=2, padx=(8, 0))
    return entry


def launch_window(title, description, size=(900, 720)):
    from desktop_theme import dark_theme

    window = tk.Tk()
    window.title(title)
    size_window(window, size, (650, 440))
    dark_theme(window)
    outer = ttk.Frame(window, padding=(24, 20))
    outer.pack(fill="both", expand=True)
    heading = ttk.Frame(outer)
    heading.pack(fill="x")
    window.header_bar = heading
    product, _, role = title.partition(" ")
    ttk.Label(heading, text="◆", style="Brand.TLabel").pack(side="left", padx=(0, 8))
    ttk.Label(heading, text=product, style="Title.TLabel").pack(side="left")
    if role:
        ttk.Label(heading, text=role, style="Title.TLabel", foreground="#8ea0bb").pack(side="left", padx=(8, 0))
    ttk.Label(outer, text=description, style="Muted.TLabel", wraplength=700).pack(anchor="w", pady=(4, 16))
    return window, outer


def scrollable(parent, padding=12):
    """A vertically scrolling frame; returns the inner frame to fill with widgets."""
    from desktop_theme import PALETTE

    holder = ttk.Frame(parent)
    holder.pack(fill="both", expand=True)
    canvas = tk.Canvas(holder, bg=PALETTE["base"], highlightthickness=0, borderwidth=0)
    bar = ttk.Scrollbar(holder, orient="vertical", command=canvas.yview)
    inner = ttk.Frame(canvas, padding=padding)
    inner.scroll_canvas = canvas
    item = canvas.create_window((0, 0), window=inner, anchor="nw")
    canvas.configure(yscrollcommand=bar.set)
    canvas.pack(side="left", fill="both", expand=True)

    def resize(_event=None):
        canvas.configure(scrollregion=canvas.bbox("all"))
        overflow = inner.winfo_reqheight() > canvas.winfo_height()
        if overflow and not bar.winfo_manager():
            bar.pack(side="right", fill="y", before=canvas)
        elif not overflow and bar.winfo_manager():
            bar.pack_forget()
            canvas.yview_moveto(0)

    inner.bind("<Configure>", resize)
    canvas.bind("<Configure>", lambda event: (canvas.itemconfigure(item, width=event.width), resize()))

    def wheel(event):
        if inner.winfo_reqheight() > canvas.winfo_height():
            step = -1 if (event.delta > 0 or event.num == 4) else 1
            canvas.yview_scroll(step * 3, "units")

    def bind_wheel(_event):
        for sequence in ("<MouseWheel>", "<Button-4>", "<Button-5>"):
            canvas.bind_all(sequence, wheel)

    def unbind_wheel(_event):
        for sequence in ("<MouseWheel>", "<Button-4>", "<Button-5>"):
            canvas.unbind_all(sequence)

    holder.bind("<Enter>", bind_wheel)
    holder.bind("<Leave>", unbind_wheel)
    return inner


def reveal_widgets(widgets):
    """Scroll a tour target into its form viewport when visiting a new step."""
    from desktop_geometry import bounds

    for widget in widgets:
        container = widget
        while container is not None and not hasattr(container, "scroll_canvas"):
            container = container.master
        if container is None:
            continue
        canvas = container.scroll_canvas
        view, target = bounds(canvas), bounds(widget)
        if target.y < view.y or target.bottom > view.bottom:
            content = bounds(container)
            canvas.yview_moveto(max(0, (target.y - content.y - 8) / max(1, content.height)))
