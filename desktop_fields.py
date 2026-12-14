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
    window.geometry("845x635")
    window.minsize(650, 515)
    dark_theme(window)
    outer = ttk.Frame(window, padding=22)
    outer.pack(fill="both", expand=True)
    ttk.Label(outer, text=title, font=("Segoe UI", 23, "bold")).pack(anchor="w")
    ttk.Label(outer, text=description, style="Muted.TLabel", wraplength=700).pack(anchor="w", pady=(4, 16))
    return window, outer
