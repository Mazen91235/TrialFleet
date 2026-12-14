"""Shared dark styling for the desktop applications."""
import tkinter as tk
from tkinter import ttk


def dark_theme(window):
    navy = "#0d1626"
    panel_color = "#152237"
    field = "#101b2d"
    raised = "#1d2d45"
    border = "#344862"
    ink = "#e7eef8"
    muted = "#b0c0d6"
    accent = "#8bc5ff"
    selection = "#284e78"
    window.configure(bg=navy)
    style = ttk.Style(window)
    style.theme_use("clam")
    style.configure(".", background=navy, foreground=ink, bordercolor=border,
                    lightcolor=border, darkcolor=border, focuscolor=accent)
    style.configure("TFrame", background=navy)
    style.configure("Panel.TFrame", background=panel_color)
    style.configure("Panel.TLabel", background=panel_color)
    style.configure("Muted.TLabel", foreground=muted)
    style.configure("Muted.Panel.TLabel", foreground=muted)
    style.configure("TLabelFrame", background=panel_color, borderwidth=1, relief="solid")
    style.configure("TLabelFrame.Label", background=panel_color, foreground=accent,
                    font=("Segoe UI", 10, "bold"))
    style.configure("Treeview", background=field, fieldbackground=field, rowheight=29,
                    borderwidth=1, font=("Segoe UI", 10))
    style.configure("Treeview.Heading", background=raised, foreground=ink, relief="flat",
                    font=("Segoe UI", 10, "bold"), padding=(8, 6))
    style.map("Treeview.Heading", background=[("active", "#263b56")])
    style.map("Treeview", background=[("selected", selection)], foreground=[("selected", "#ffffff")])
    style.configure("TButton", background=raised, padding=(10, 6), borderwidth=1)
    style.map("TButton", background=[("disabled", panel_color), ("pressed", "#253a54"),
                                     ("active", "#293e5a")],
              foreground=[("disabled", "#8193ad")], bordercolor=[("focus", accent)])
    style.configure("Primary.TButton", background="#25598d", foreground="#ffffff")
    style.map("Primary.TButton", background=[("disabled", panel_color), ("pressed", "#224c75"),
                                             ("active", "#316ba3")])
    style.configure("TCheckbutton", background=panel_color, indicatorbackground=field,
                    indicatorforeground=ink, padding=(0, 3))
    style.map("TCheckbutton", background=[("active", raised)],
              indicatorbackground=[("selected", selection)])
    style.configure("TEntry", fieldbackground=field, insertcolor=ink, padding=(8, 6),
                    selectbackground=selection, selectforeground=ink)
    style.map("TEntry", bordercolor=[("focus", accent)])
    style.configure("TNotebook", background=navy, borderwidth=1, tabmargins=(0, 0, 0, 0))
    style.configure("TNotebook.Tab", background=field, foreground=muted, padding=(14, 8))
    style.map("TNotebook.Tab", background=[("selected", raised), ("active", panel_color)],
              foreground=[("selected", ink)])
    style.configure("Vertical.TScrollbar", background=border, troughcolor=field,
                    arrowcolor=muted, gripcount=0)
    style.map("Vertical.TScrollbar", background=[("active", "#496586")])

    def text_widget(parent, **options):
        return tk.Text(parent, bg=field, fg=ink, insertbackground=ink,
                       selectbackground=selection, selectforeground="#ffffff",
                       highlightbackground=border, highlightcolor=accent,
                       highlightthickness=1, bd=0, **options)

    return style, text_widget, navy, field, ink
