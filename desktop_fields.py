"""File and folder selectors used by both launchers."""
import tkinter as tk
from tkinter import filedialog, ttk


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


def launch_window(title, description):
    from desktop_theme import dark_theme

    window = tk.Tk()
    window.title(title)
    window.geometry("900x720")
    window.minsize(700, 600)
    dark_theme(window)
    outer = ttk.Frame(window, padding=(24, 20))
    outer.pack(fill="both", expand=True)
    heading = ttk.Frame(outer)
    heading.pack(anchor="w")
    product, _, role = title.partition(" ")
    ttk.Label(heading, text="◆", style="Brand.TLabel").pack(side="left", padx=(0, 8))
    ttk.Label(heading, text=product, style="Title.TLabel").pack(side="left")
    if role:
        ttk.Label(heading, text=role, style="Title.TLabel", foreground="#8ea0bb").pack(side="left", padx=(8, 0))
    ttk.Label(outer, text=description, style="Muted.TLabel", wraplength=700).pack(anchor="w", pady=(4, 16))
    return window, outer
