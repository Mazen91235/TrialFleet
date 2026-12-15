"""Shared dark styling for the TrialFleet desktop applications."""
import tkinter as tk
from tkinter import ttk

PALETTE = {
    "base": "#0a1120", "panel": "#111b2e", "field": "#0d1626", "raised": "#18253c",
    "border": "#24344f", "ink": "#e6edf7", "muted": "#8ea0bb", "accent": "#5eead4",
    "accent_ink": "#04201c", "selection": "#1f4a5a", "good": "#5eead4", "warn": "#fbbf24",
    "bad": "#f87171",
}


def font(size=10, weight="normal"):
    return ("Segoe UI", size, weight)


def dark_theme(window):
    c = PALETTE
    navy, panel_color, field, raised, border, ink, muted, accent = (
        c["base"], c["panel"], c["field"], c["raised"], c["border"], c["ink"], c["muted"], c["accent"])
    window.configure(bg=navy)
    style = ttk.Style(window)
    style.theme_use("clam")
    # Keep keyboard navigation and the keyboard focus ring. Pointer presses do not take focus.
    window.tk.call("bind", "TButton", "<ButtonPress-1>", "%W instate !disabled {%W state pressed}")
    style.configure(".", background=navy, foreground=ink, bordercolor=border, font=font(),
                    lightcolor=border, darkcolor=border, focuscolor=accent, troughcolor=field)
    style.configure("TFrame", background=navy)
    style.configure("TLabel", background=navy, foreground=ink)
    style.configure("Panel.TFrame", background=panel_color)
    style.configure("Card.TFrame", background=panel_color, relief="solid", borderwidth=1)
    style.configure("Panel.TLabel", background=panel_color, foreground=ink)
    style.configure("Muted.TLabel", foreground=muted)
    style.configure("Muted.Panel.TLabel", background=panel_color, foreground=muted)
    style.configure("Eyebrow.TLabel", background=navy, foreground=accent, font=font(9, "bold"))
    style.configure("Eyebrow.Panel.TLabel", background=panel_color, foreground=muted, font=font(9, "bold"))
    style.configure("Metric.Panel.TLabel", background=panel_color, foreground=ink, font=font(19, "bold"))
    style.configure("Accent.Panel.TLabel", background=panel_color, foreground=accent, font=font(19, "bold"))
    style.configure("Title.TLabel", background=navy, foreground=ink, font=font(20, "bold"))
    style.configure("Brand.TLabel", background=navy, foreground=accent, font=font(20, "bold"))
    style.configure("Pill.TLabel", background=raised, foreground=muted, padding=(10, 4), font=font(9, "bold"))
    style.configure("Live.Pill.TLabel", background="#0f3b36", foreground=accent)
    style.configure("TLabelframe", background=panel_color, borderwidth=1, relief="solid", bordercolor=border)
    style.configure("TLabelframe.Label", background=panel_color, foreground=accent, font=font(10, "bold"))
    style.configure("Treeview", background=field, fieldbackground=field, foreground=ink, rowheight=30,
                    borderwidth=0, font=font(10))
    style.configure("Treeview.Heading", background=raised, foreground=muted, relief="flat",
                    font=font(9, "bold"), padding=(8, 7))
    style.map("Treeview.Heading", background=[("active", "#22324d")])
    style.map("Treeview", background=[("selected", c["selection"])], foreground=[("selected", "#ffffff")])
    style.configure("TButton", background=raised, foreground=ink, padding=(12, 7), borderwidth=1,
                    bordercolor=border)
    style.map("TButton", background=[("disabled", panel_color), ("pressed", "#1d2d47"), ("active", "#22324d")],
              foreground=[("disabled", "#5d6f8b")])
    style.configure("Primary.TButton", background=accent, foreground=c["accent_ink"], bordercolor=accent,
                    font=font(10, "bold"))
    style.map("Primary.TButton", background=[("disabled", panel_color), ("pressed", "#2dd4bf"),
                                             ("active", "#99f6e4")],
              foreground=[("disabled", "#5d6f8b")], bordercolor=[("disabled", border)])
    style.configure("TCheckbutton", background=panel_color, foreground=ink, indicatorbackground=field,
                    indicatorforeground=accent, padding=(0, 3))
    style.map("TCheckbutton", background=[("active", panel_color)],
              indicatorbackground=[("selected", c["selection"])])
    style.configure("TEntry", fieldbackground=field, foreground=ink, insertcolor=ink, padding=(8, 6),
                    selectbackground=c["selection"], selectforeground=ink)
    style.map("TEntry", bordercolor=[("focus", accent)])
    style.configure("TCombobox", fieldbackground=field, foreground=ink, background=raised, arrowcolor=muted,
                    padding=(8, 5))
    style.map("TCombobox", fieldbackground=[("readonly", field)], foreground=[("readonly", ink)])
    window.option_add("*TCombobox*Listbox.background", field)
    window.option_add("*TCombobox*Listbox.foreground", ink)
    window.option_add("*TCombobox*Listbox.selectBackground", c["selection"])
    style.configure("TNotebook", background=navy, borderwidth=0, tabmargins=(0, 6, 0, 0))
    style.configure("TNotebook.Tab", background=navy, foreground=muted, padding=(16, 9), borderwidth=0,
                    font=font(10, "bold"), bordercolor=navy, lightcolor=navy, darkcolor=navy)
    style.map("TNotebook.Tab", background=[("selected", panel_color), ("active", raised)],
              lightcolor=[("selected", accent)],
              foreground=[("selected", accent), ("active", ink)])
    style.configure("Vertical.TScrollbar", background=raised, troughcolor=field, arrowcolor=muted,
                    bordercolor=field, gripcount=0)
    style.map("Vertical.TScrollbar", background=[("active", "#2b3d5c")])

    def text_widget(parent, **options):
        defaults = dict(bg=field, fg=ink, insertbackground=ink, selectbackground=c["selection"],
                        selectforeground="#ffffff", highlightbackground=border, highlightcolor=accent,
                        font=("Cascadia Mono", 9), highlightthickness=1, bd=0, padx=10, pady=8)
        return tk.Text(parent, **(defaults | options))

    return style, text_widget, navy, field, ink


def stat_card(parent, label, variable, accent=False):
    """A dashboard tile: small caps label above a large value."""
    card = ttk.Frame(parent, style="Card.TFrame", padding=(16, 12))
    caption = {"text": label.upper()} if isinstance(label, str) else {"textvariable": label}
    ttk.Label(card, **caption, style="Eyebrow.Panel.TLabel").pack(anchor="w")
    ttk.Label(card, textvariable=variable, style="Accent.Panel.TLabel" if accent else "Metric.Panel.TLabel"
              ).pack(anchor="w", pady=(4, 0))
    return card
