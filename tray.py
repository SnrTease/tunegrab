"""TuneGrab — настольное мини-приложение в системном трее Windows.

Запуск:
    tray.bat
или:
    pythonw tray.py
"""

import ctypes
import json
import os
import queue
import sys
import threading
import time
import tkinter as tk
from datetime import datetime
from pathlib import Path
from tkinter import messagebox, ttk

import music as m

try:
    import pystray
    from PIL import Image, ImageDraw, ImageTk

    HAS_TRAY = True
    HAS_PIL = True
except ImportError:
    HAS_TRAY = False
    try:
        from PIL import Image, ImageDraw, ImageTk

        HAS_PIL = True
    except ImportError:
        HAS_PIL = False


# ---------- High-DPI и идентификация приложения в Windows ----------

def _enable_windows_polish():
    if sys.platform != "win32":
        return
    try:
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("SnrTease.TuneGrab.1.0")
    except Exception:
        pass
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)  # Per-Monitor v2 DPI
    except Exception:
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except Exception:
            try:
                ctypes.windll.user32.SetProcessDPIAware()
            except Exception:
                pass


def _apply_dark_titlebar(root):
    if sys.platform != "win32":
        return
    try:
        root.update_idletasks()
        hwnd = ctypes.windll.user32.GetParent(root.winfo_id())
        val = ctypes.c_int(1)
        for attr in (20, 19):
            ctypes.windll.dwmapi.DwmSetWindowAttribute(hwnd, attr, ctypes.byref(val), ctypes.sizeof(val))
    except Exception:
        pass


_enable_windows_polish()

# ---------- Цветовая палитра ----------

BG = "#12151e"
SURFACE = "#1a1f2c"
SURFACE_ALT = "#161b26"
INPUT_BG = "#10131b"
BORDER = "#293044"
FG = "#eef1f7"
MUTED = "#8e99b3"
ACCENT = "#4f8cff"
ACCENT_HOVER = "#6b9fff"
DANGER = "#dc5360"
DANGER_HOVER = "#eb6875"
OK_COLOR = "#46c98e"
WARN_COLOR = "#e8b454"
ERR_COLOR = "#eb6875"
SELECT_BG = "#28375a"

ASSETS_DIR = m.ROOT / "assets"
ICON_ICO = ASSETS_DIR / "icon.ico"
ICON_PNG = ASSETS_DIR / "icon.png"
HISTORY_FILE = m.ROOT / ".cache" / "history.json"
HISTORY_LIMIT = 200


# ---------- Иконка приложения ----------

def make_icon(size=256):
    """Рисует чёткую иконку виниловой пластинки TuneGrab (без внешних файлов)."""
    s = size * 2
    img = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)

    radius = int(s * 0.22)
    d.rounded_rectangle((0, 0, s - 1, s - 1), radius=radius, fill=(22, 27, 40, 255))

    pad = int(s * 0.10)
    d.ellipse((pad, pad, s - pad, s - pad), fill=(18, 22, 33, 255), outline=(79, 140, 255, 255), width=max(4, s // 26))

    for frac in (0.18, 0.25):
        p = int(s * frac)
        d.ellipse((p, p, s - p, s - p), outline=(45, 58, 88, 255), width=max(2, s // 96))

    mid = s // 2
    r1 = int(s * 0.19)
    d.ellipse((mid - r1, mid - r1, mid + r1, mid + r1), fill=(79, 140, 255, 255))
    r2 = int(s * 0.14)
    d.ellipse((mid - r2, mid - r2, mid + r2, mid + r2), fill=(104, 160, 255, 255))
    r3 = int(s * 0.065)
    d.ellipse((mid - r3, mid - r3, mid + r3, mid + r3), fill=(18, 22, 33, 255))

    dot_r = int(s * 0.075)
    cx, cy = int(s * 0.77), int(s * 0.23)
    d.ellipse((cx - dot_r, cy - dot_r, cx + dot_r, cy + dot_r), fill=(70, 201, 142, 255), outline=(22, 27, 40, 255), width=max(2, s // 55))

    return img.resize((size, size), Image.Resampling.LANCZOS)


def ensure_icon_files():
    """Создаёт assets/icon.ico и assets/icon.png для окна, панели задач и README."""
    if not HAS_PIL:
        return None
    try:
        ASSETS_DIR.mkdir(parents=True, exist_ok=True)
        base = make_icon(256)
        if not ICON_PNG.is_file():
            base.save(ICON_PNG, format="PNG")
        if not ICON_ICO.is_file():
            base.save(ICON_ICO, format="ICO", sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)])
        return base
    except OSError:
        return None


# ---------- Всплывающие подсказки (Tooltips) ----------

class ToolTip:
    def __init__(self, widget, text, delay=320):
        self.widget = widget
        self.text = text
        self.delay = delay
        self.tip = None
        self.after_id = None
        widget.bind("<Enter>", self._schedule, add="+")
        widget.bind("<Leave>", self._hide, add="+")
        widget.bind("<ButtonPress>", self._hide, add="+")

    def _schedule(self, _event=None):
        self._cancel()
        self.after_id = self.widget.after(self.delay, self._show)

    def _cancel(self):
        if self.after_id:
            try:
                self.widget.after_cancel(self.after_id)
            except Exception:
                pass
            self.after_id = None

    def _show(self):
        if self.tip or not self.text:
            return
        try:
            x = self.widget.winfo_rootx() + 10
            y = self.widget.winfo_rooty() + self.widget.winfo_height() + 6
        except Exception:
            return
        self.tip = tw = tk.Toplevel(self.widget)
        tw.wm_overrideredirect(True)
        tw.wm_attributes("-topmost", True)
        tw.configure(bg=BORDER)
        lbl = tk.Label(
            tw,
            text=self.text,
            justify="left",
            wraplength=300,
            bg="#202638",
            fg=FG,
            font=("Segoe UI", 9),
            padx=10,
            pady=6,
            relief="flat",
        )
        lbl.pack(padx=1, pady=1)
        tw.wm_geometry(f"+{x}+{y}")

    def _hide(self, _event=None):
        self._cancel()
        if self.tip:
            try:
                self.tip.destroy()
            except Exception:
                pass
            self.tip = None


# ---------- Хранилище истории ----------

def load_history():
    if not HISTORY_FILE.is_file():
        return []
    try:
        data = json.loads(HISTORY_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except (OSError, ValueError):
        return []


def save_history(entries):
    try:
        HISTORY_FILE.parent.mkdir(parents=True, exist_ok=True)
        HISTORY_FILE.write_text(json.dumps(entries[:HISTORY_LIMIT], ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError:
        pass


def fmt_duration(seconds):
    sec = max(0, int(round(seconds or 0)))
    if sec < 60:
        return f"{sec} с"
    m_val, s_val = divmod(sec, 60)
    return f"{m_val} м {s_val:02d} с"


# ---------- Приложение ----------

STATUS_LABELS = {
    "downloaded": ("✓ Скачан", "downloaded"),
    "reused": ("↻ Дубль", "reused"),
    "not_found": ("— Не найден", "not_found"),
    "failed": ("! Ошибка", "failed"),
}


class TuneGrabApp:
    def __init__(self):
        self.root = tk.Tk()
        self.root.title("TuneGrab")
        self.root.geometry("980x735")
        self.root.minsize(860, 640)
        self.root.configure(bg=BG)

        self._icon_img = ensure_icon_files()
        self._photo = None
        self._apply_window_icon()
        _apply_dark_titlebar(self.root)

        self.q = queue.Queue()
        self.worker = None
        self.stop_event = threading.Event()
        self.tray_icon = None
        self.last_artist = None

        self.live_tracks = []
        self.live_filter = "all"
        self.history = load_history()
        self.history_filter = "all"

        self._setup_styles()
        self._build_ui()
        self._refresh_history_table()

        self.root.protocol("WM_DELETE_WINDOW", self.hide_to_tray if HAS_TRAY else self.quit_app)
        self.root.after(80, self._poll_queue)

        if HAS_TRAY:
            self._start_tray()

    def _apply_window_icon(self):
        if ICON_ICO.is_file():
            try:
                self.root.iconbitmap(default=str(ICON_ICO))
            except Exception:
                pass
        if self._icon_img is not None and HAS_PIL:
            try:
                self._photo = ImageTk.PhotoImage(self._icon_img.resize((64, 64), Image.Resampling.LANCZOS))
                self.root.iconphoto(True, self._photo)
            except Exception:
                pass

    def _setup_styles(self):
        style = ttk.Style(self.root)
        style.theme_use("clam")

        style.configure(
            "TG.TNotebook",
            background=BG,
            borderwidth=0,
            lightcolor=BG,
            darkcolor=BG,
            bordercolor=BG,
            tabmargins=(0, 0, 0, 0),
        )
        style.configure(
            "TG.TNotebook.Tab",
            background=SURFACE_ALT,
            foreground=MUTED,
            padding=(18, 8),
            font=("Segoe UI", 10),
            borderwidth=0,
            lightcolor=BG,
            darkcolor=BG,
            bordercolor=BG,
            focuscolor=SURFACE,
        )
        style.map(
            "TG.TNotebook.Tab",
            background=[("selected", SURFACE), ("active", "#232a3b")],
            foreground=[("selected", FG), ("active", FG)],
            lightcolor=[("selected", SURFACE)],
            darkcolor=[("selected", SURFACE)],
            bordercolor=[("selected", SURFACE)],
        )

        style.configure(
            "TG.Horizontal.TProgressbar",
            troughcolor=BORDER,
            background=ACCENT,
            bordercolor=BORDER,
            lightcolor=ACCENT,
            darkcolor=ACCENT,
            thickness=8,
        )

        style.configure(
            "TG.Treeview",
            background=SURFACE,
            fieldbackground=SURFACE,
            foreground=FG,
            rowheight=28,
            borderwidth=0,
            lightcolor=SURFACE,
            darkcolor=SURFACE,
            bordercolor=SURFACE,
            font=("Segoe UI", 9),
        )
        style.map(
            "TG.Treeview",
            background=[("selected", SELECT_BG)],
            foreground=[("selected", "#ffffff")],
        )
        style.configure(
            "TG.Treeview.Heading",
            background="#222839",
            foreground=MUTED,
            relief="flat",
            borderwidth=0,
            lightcolor="#222839",
            darkcolor="#222839",
            bordercolor="#222839",
            font=("Segoe UI", 9, "bold"),
            padding=(8, 6),
        )
        style.map("TG.Treeview.Heading", background=[("active", "#2a3146")], foreground=[("active", FG)])

        style.configure(
            "TG.Vertical.TScrollbar",
            background="#2a3247",
            troughcolor=SURFACE_ALT,
            bordercolor=SURFACE_ALT,
            lightcolor="#2a3247",
            darkcolor="#2a3247",
            arrowcolor=MUTED,
            relief="flat",
            borderwidth=0,
            width=12,
        )
        style.map("TG.Vertical.TScrollbar", background=[("active", "#3a4562")])

    def _make_btn(self, parent, text, cmd, primary=False, danger=False, width=None):
        bg = ACCENT if primary else DANGER if danger else SURFACE
        abg = ACCENT_HOVER if primary else DANGER_HOVER if danger else "#272e42"
        fg = "#ffffff" if (primary or danger) else FG
        kwargs = dict(
            text=text,
            command=cmd,
            font=("Segoe UI", 9, "bold" if primary else "normal"),
            bg=bg,
            fg=fg,
            activebackground=abg,
            activeforeground="#ffffff" if (primary or danger) else FG,
            disabledforeground="#5f6980",
            relief="flat",
            bd=0,
            padx=14,
            pady=6,
            cursor="hand2",
            highlightbackground=BORDER,
            highlightthickness=0 if (primary or danger) else 1,
        )
        if width is not None:
            kwargs["width"] = width
        return tk.Button(parent, **kwargs)

    def _build_ui(self):
        outer = tk.Frame(self.root, bg=BG, padx=16, pady=12)
        outer.pack(fill="both", expand=True)

        hdr = tk.Frame(outer, bg=BG)
        hdr.pack(fill="x", pady=(0, 10))
        title_box = tk.Frame(hdr, bg=BG)
        title_box.pack(side="left")
        tk.Label(title_box, text="TuneGrab", font=("Segoe UI", 16, "bold"), fg=FG, bg=BG).pack(side="left")
        tk.Label(title_box, text="  сбор и раскладка дискографий", font=("Segoe UI", 9), fg=MUTED, bg=BG).pack(
            side="left", pady=(5, 0)
        )
        self.status_lbl = tk.Label(hdr, text="Готов к работе", font=("Segoe UI", 9), fg=MUTED, bg=BG)
        self.status_lbl.pack(side="right", pady=(6, 0))

        self.tabs = ttk.Notebook(outer, style="TG.TNotebook")
        self.tabs.pack(fill="both", expand=True)

        self.tab_dl = tk.Frame(self.tabs, bg=BG, pady=10)
        self.tab_hist = tk.Frame(self.tabs, bg=BG, pady=10)
        self.tabs.add(self.tab_dl, text="  Загрузка  ")
        self.tabs.add(self.tab_hist, text="  История  ")

        self._build_download_tab()
        self._build_history_tab()

    def _build_download_tab(self):
        card = tk.Frame(self.tab_dl, bg=SURFACE, highlightbackground=BORDER, highlightthickness=1, padx=14, pady=12)
        card.pack(fill="x", pady=(0, 10))

        tk.Label(
            card,
            text="Исполнитель (можно несколько через запятую):",
            font=("Segoe UI", 9),
            fg=MUTED,
            bg=SURFACE,
        ).pack(anchor="w")

        row = tk.Frame(card, bg=SURFACE)
        row.pack(fill="x", pady=(6, 10))

        self.artist_var = tk.StringVar()
        entry_wrap = tk.Frame(row, bg=INPUT_BG, highlightbackground=BORDER, highlightthickness=1, highlightcolor=ACCENT)
        entry_wrap.pack(side="left", fill="x", expand=True, padx=(0, 8))
        self.entry = tk.Entry(
            entry_wrap,
            textvariable=self.artist_var,
            font=("Segoe UI", 11),
            bg=INPUT_BG,
            fg=FG,
            insertbackground=FG,
            relief="flat",
            bd=0,
        )
        self.entry.pack(fill="x", expand=True, padx=10, pady=6)
        self.entry.bind("<Return>", lambda _e: self.start_download())
        self.entry.focus_set()
        ToolTip(self.entry, "Например: OG Buda, heronwater, 163ONMYNECK\nНажми Enter для запуска.")

        self.start_btn = self._make_btn(row, "Скачать", self.start_download, primary=True)
        self.start_btn.pack(side="left", padx=(0, 6))
        ToolTip(self.start_btn, "Собрать дискографию и докачать недостающие треки.")

        self.stop_btn = self._make_btn(row, "Стоп", self.stop_download, danger=True)
        self.stop_btn.configure(state="disabled")
        self.stop_btn.pack(side="left")
        ToolTip(self.stop_btn, "Остановить текущую загрузку и очистить очередь.")

        opts = tk.Frame(card, bg=SURFACE)
        opts.pack(fill="x")

        self.multi_var = tk.BooleanVar(value=True)
        self.mb_var = tk.BooleanVar(value=False)
        self.refresh_var = tk.BooleanVar(value=False)
        self.workers_var = tk.IntVar(value=4)

        checks = [
            (
                "Запасной yt-dlp",
                self.multi_var,
                "Если трек не нашёлся на music.hitmo.net, попробует найти его на YouTube через yt-dlp.\nТребуется: pip install yt-dlp",
            ),
            (
                "MusicBrainz (фиты)",
                self.mb_var,
                "Бесплатная открытая база без ИИ. Добирает дополнительные фиты и редкие релизы, которых нет в Deezer/iTunes (немного увеличивает время поиска).",
            ),
            (
                "Обновить кэш",
                self.refresh_var,
                "Список релизов сохраняется на 24 часа в .cache/, чтобы повторный запуск был быстрым.\nВключай галочку, только если у артиста вышел новый релиз сегодня.",
            ),
        ]
        for text, var, tip in checks:
            cb = tk.Checkbutton(
                opts,
                text=text,
                variable=var,
                font=("Segoe UI", 9),
                fg=FG,
                bg=SURFACE,
                selectcolor=INPUT_BG,
                activebackground=SURFACE,
                activeforeground=FG,
                cursor="hand2",
            )
            cb.pack(side="left", padx=(0, 14))
            ToolTip(cb, tip)

        wbox = tk.Frame(opts, bg=SURFACE)
        wbox.pack(side="right")
        w_lbl = tk.Label(wbox, text="Потоки:", font=("Segoe UI", 9), fg=MUTED, bg=SURFACE)
        w_lbl.pack(side="left", padx=(0, 6))
        self.workers_spin = tk.Spinbox(
            wbox,
            from_=1,
            to=6,
            width=3,
            textvariable=self.workers_var,
            font=("Segoe UI", 9),
            bg=INPUT_BG,
            fg=FG,
            buttonbackground=BORDER,
            relief="flat",
            highlightbackground=BORDER,
            highlightthickness=1,
        )
        self.workers_spin.pack(side="left")
        w_tip = "Сколько треков качается одновременно.\n• 1 — бережно к сайту\n• 4 — оптимально (в 3–4× быстрее)\n• 6 — максимум, но возможны временные лимиты (429)"
        ToolTip(w_lbl, w_tip)
        ToolTip(self.workers_spin, w_tip)

        self.progress = ttk.Progressbar(self.tab_dl, style="TG.Horizontal.TProgressbar", mode="determinate", maximum=100)
        self.progress.pack(fill="x", pady=(0, 8))

        stats_bar = tk.Frame(self.tab_dl, bg=BG)
        stats_bar.pack(fill="x", pady=(0, 8))
        self.stat_labels = {}
        for key, title, color in (
            ("have", "В библиотеке", FG),
            ("downloaded", "Скачано", OK_COLOR),
            ("reused", "Дублей", WARN_COLOR),
            ("already", "Было", MUTED),
            ("not_found", "Не найдено", MUTED),
            ("failed", "Ошибок", ERR_COLOR),
        ):
            pill = tk.Frame(stats_bar, bg=SURFACE, highlightbackground=BORDER, highlightthickness=1, padx=10, pady=5)
            pill.pack(side="left", expand=True, fill="x", padx=(0, 6 if key != "failed" else 0))
            tk.Label(pill, text=title, font=("Segoe UI", 8), fg=MUTED, bg=SURFACE).pack(anchor="w")
            val_lbl = tk.Label(pill, text="0 / 0" if key == "have" else "0", font=("Segoe UI", 12, "bold"), fg=color, bg=SURFACE)
            val_lbl.pack(anchor="w")
            self.stat_labels[key] = val_lbl

        fbar = tk.Frame(self.tab_dl, bg=BG)
        fbar.pack(fill="x", pady=(2, 6))
        tk.Label(fbar, text="Треки:", font=("Segoe UI", 9, "bold"), fg=FG, bg=BG).pack(side="left", padx=(0, 10))
        self.live_filter_btns = {}
        for key, label in (("all", "Все"), ("downloaded", "Скачано"), ("not_found", "Не найдено"), ("failed", "Ошибки")):
            b = tk.Button(
                fbar,
                text=label,
                command=lambda k=key: self._set_live_filter(k),
                font=("Segoe UI", 8),
                bg=ACCENT if key == "all" else SURFACE,
                fg="#ffffff" if key == "all" else MUTED,
                activebackground=BORDER,
                activeforeground=FG,
                relief="flat",
                padx=10,
                pady=2,
                cursor="hand2",
            )
            b.pack(side="left", padx=(0, 4))
            self.live_filter_btns[key] = b

        tbl_wrap = tk.Frame(self.tab_dl, bg=SURFACE, highlightbackground=BORDER, highlightthickness=1)
        tbl_wrap.pack(fill="both", expand=True, pady=(0, 6))

        cols = ("status", "title", "album", "source", "note")
        self.track_tree = ttk.Treeview(tbl_wrap, columns=cols, show="headings", style="TG.Treeview", height=5)
        for col, heading, width, anchor in (
            ("status", "Статус", 122, "w"),
            ("title", "Трек", 280, "w"),
            ("album", "Альбом / Раздел", 220, "w"),
            ("source", "Источник", 104, "center"),
            ("note", "Примечание", 140, "w"),
        ):
            self.track_tree.heading(col, text=heading, anchor=anchor)
            self.track_tree.column(col, width=width, minwidth=75, anchor=anchor, stretch=(col in ("title", "album")))
        self.track_tree.tag_configure("downloaded", foreground=OK_COLOR)
        self.track_tree.tag_configure("reused", foreground=WARN_COLOR)
        self.track_tree.tag_configure("not_found", foreground=MUTED)
        self.track_tree.tag_configure("failed", foreground=ERR_COLOR)
        self.track_tree.tag_configure("alt", background=SURFACE_ALT)
        self.track_tree.bind("<Double-1>", self._open_selected_track)

        sb = ttk.Scrollbar(tbl_wrap, orient="vertical", command=self.track_tree.yview, style="TG.Vertical.TScrollbar")
        self.track_tree.configure(yscrollcommand=sb.set)
        self.track_tree.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        ToolTip(self.track_tree, "Двойной клик по скачанному треку открывает его в папке.")

        self.msg_lbl = tk.Label(self.tab_dl, text="", font=("Segoe UI", 8), fg=MUTED, bg=BG, anchor="w")
        self.msg_lbl.pack(fill="x", pady=(0, 8))

        footer = tk.Frame(self.tab_dl, bg=BG)
        footer.pack(fill="x")
        btn_dir = self._make_btn(footer, "Открыть папку", self.open_library)
        btn_dir.pack(side="left", padx=(0, 6))
        ToolTip(btn_dir, "Открыть папку последнего артиста или корень библиотеки.")

        btn_rep = self._make_btn(footer, "Открыть Отчёт.txt", self.open_report)
        btn_rep.pack(side="left", padx=(0, 6))
        ToolTip(btn_rep, "Подробный текстовый отчёт по всем релизам и текстам песен.")

        btn_clr = self._make_btn(footer, "Очистить список", self._clear_live_tracks)
        btn_clr.pack(side="left")

        if HAS_TRAY:
            tk.Label(footer, text="Закрытие (×) сворачивает в трей", font=("Segoe UI", 8), fg=MUTED, bg=BG).pack(
                side="right", pady=6
            )

    def _build_history_tab(self):
        top_wrap = tk.Frame(self.tab_hist, bg=SURFACE, highlightbackground=BORDER, highlightthickness=1)
        top_wrap.pack(fill="both", expand=True, pady=(0, 8))

        hcols = ("time", "artist", "have", "downloaded", "not_found", "failed", "duration")
        self.hist_tree = ttk.Treeview(top_wrap, columns=hcols, show="headings", style="TG.Treeview", height=6)
        for col, heading, width, anchor in (
            ("time", "Дата и время", 155, "w"),
            ("artist", "Исполнитель", 190, "w"),
            ("have", "В библиотеке", 130, "center"),
            ("downloaded", "Скачано", 98, "center"),
            ("not_found", "Не найдено", 118, "center"),
            ("failed", "Ошибок", 88, "center"),
            ("duration", "Время", 96, "center"),
        ):
            self.hist_tree.heading(col, text=heading, anchor=anchor)
            self.hist_tree.column(col, width=width, minwidth=65, anchor=anchor, stretch=(col == "artist"))
        self.hist_tree.tag_configure("alt", background=SURFACE_ALT)
        self.hist_tree.bind("<<TreeviewSelect>>", self._on_history_select)

        hsb = ttk.Scrollbar(top_wrap, orient="vertical", command=self.hist_tree.yview, style="TG.Vertical.TScrollbar")
        self.hist_tree.configure(yscrollcommand=hsb.set)
        self.hist_tree.pack(side="left", fill="both", expand=True)
        hsb.pack(side="right", fill="y")

        dbar = tk.Frame(self.tab_hist, bg=BG)
        dbar.pack(fill="x", pady=(2, 6))
        self.hist_detail_lbl = tk.Label(dbar, text="Выбери запуск выше, чтобы посмотреть детали:", font=("Segoe UI", 9), fg=MUTED, bg=BG)
        self.hist_detail_lbl.pack(side="left")

        self.hist_filter_btns = {}
        for key, label in reversed((("all", "Все"), ("downloaded", "Скачано"), ("not_found", "Не найдено"), ("failed", "Ошибки"))):
            b = tk.Button(
                dbar,
                text=label,
                command=lambda k=key: self._set_history_filter(k),
                font=("Segoe UI", 8),
                bg=ACCENT if key == "all" else SURFACE,
                fg="#ffffff" if key == "all" else MUTED,
                activebackground=BORDER,
                activeforeground=FG,
                relief="flat",
                padx=8,
                pady=2,
                cursor="hand2",
            )
            b.pack(side="right", padx=(4, 0))
            self.hist_filter_btns[key] = b

        det_wrap = tk.Frame(self.tab_hist, bg=SURFACE, highlightbackground=BORDER, highlightthickness=1)
        det_wrap.pack(fill="both", expand=True, pady=(0, 10))
        dcols = ("status", "title", "album", "source", "note")
        self.hist_detail_tree = ttk.Treeview(det_wrap, columns=dcols, show="headings", style="TG.Treeview", height=6)
        for col, heading, width, anchor in (
            ("status", "Статус", 122, "w"),
            ("title", "Трек", 280, "w"),
            ("album", "Альбом / Раздел", 220, "w"),
            ("source", "Источник", 104, "center"),
            ("note", "Примечание", 140, "w"),
        ):
            self.hist_detail_tree.heading(col, text=heading, anchor=anchor)
            self.hist_detail_tree.column(col, width=width, minwidth=70, anchor=anchor, stretch=(col in ("title", "album")))
        self.hist_detail_tree.tag_configure("downloaded", foreground=OK_COLOR)
        self.hist_detail_tree.tag_configure("reused", foreground=WARN_COLOR)
        self.hist_detail_tree.tag_configure("not_found", foreground=MUTED)
        self.hist_detail_tree.tag_configure("failed", foreground=ERR_COLOR)
        self.hist_detail_tree.tag_configure("alt", background=SURFACE_ALT)
        dsb = ttk.Scrollbar(det_wrap, orient="vertical", command=self.hist_detail_tree.yview, style="TG.Vertical.TScrollbar")
        self.hist_detail_tree.configure(yscrollcommand=dsb.set)
        self.hist_detail_tree.pack(side="left", fill="both", expand=True)
        dsb.pack(side="right", fill="y")

        hfoot = tk.Frame(self.tab_hist, bg=BG)
        hfoot.pack(fill="x")
        self._make_btn(hfoot, "Открыть папку", self._open_history_folder).pack(side="left", padx=(0, 6))
        self._make_btn(hfoot, "Открыть Отчёт.txt", self._open_history_report).pack(side="left", padx=(0, 6))
        self._make_btn(hfoot, "Удалить запись", self._delete_history_entry).pack(side="left", padx=(0, 6))
        self._make_btn(hfoot, "Очистить историю", self._clear_history, danger=True).pack(side="right")

    def _start_tray(self):
        tray_img = make_icon(64) if HAS_PIL else None
        menu = pystray.Menu(
            pystray.MenuItem("Открыть TuneGrab", lambda _icon, _item: self.root.after(0, self.show_window), default=True),
            pystray.MenuItem("Открыть папку библиотеки", lambda _icon, _item: self.root.after(0, self.open_library)),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("Выход", lambda _icon, _item: self.root.after(0, self.quit_app)),
        )
        self.tray_icon = pystray.Icon("TuneGrab", tray_img, "TuneGrab", menu)
        threading.Thread(target=self.tray_icon.run, daemon=True).start()

    def show_window(self):
        self.root.deiconify()
        self.root.lift()
        self.root.focus_force()
        self.entry.focus_set()

    def hide_to_tray(self):
        self.root.withdraw()
        if self.tray_icon:
            try:
                self.tray_icon.notify("TuneGrab работает в фоне", "Нажми на иконку в трее, чтобы открыть окно.")
            except Exception:
                pass

    def quit_app(self):
        self.stop_event.set()
        if self.tray_icon:
            try:
                self.tray_icon.stop()
            except Exception:
                pass
        self.root.destroy()

    def _insert_track_row(self, tree, idx, item):
        status_key = item.get("status", "not_found")
        label, tag = STATUS_LABELS.get(status_key, (status_key, "not_found"))
        tags = (tag, "alt") if idx % 2 else (tag,)
        tree.insert(
            "",
            "end",
            values=(label, item.get("title", ""), item.get("release", ""), item.get("source", "—"), item.get("note", "")),
            tags=tags,
        )

    def _set_live_filter(self, key):
        self.live_filter = key
        for k, b in self.live_filter_btns.items():
            b.configure(bg=ACCENT if k == key else SURFACE, fg="#ffffff" if k == key else MUTED)
        self._redraw_live_table()

    def _redraw_live_table(self):
        self.track_tree.delete(*self.track_tree.get_children())
        idx = 0
        for item in self.live_tracks:
            st = item.get("status")
            if self.live_filter == "downloaded" and st not in ("downloaded", "reused"):
                continue
            if self.live_filter == "not_found" and st != "not_found":
                continue
            if self.live_filter == "failed" and st != "failed":
                continue
            self._insert_track_row(self.track_tree, idx, item)
            idx += 1

    def _clear_live_tracks(self):
        self.live_tracks.clear()
        self._redraw_live_table()
        self.msg_lbl.configure(text="")

    def _open_selected_track(self, _event=None):
        sel = self.track_tree.selection()
        if not sel:
            return
        vals = self.track_tree.item(sel[0], "values")
        if not vals:
            return
        title, rel = vals[1], vals[2]
        for item in reversed(self.live_tracks):
            if item.get("title") == title and item.get("release") == rel and item.get("path"):
                p = Path(item["path"])
                if p.exists():
                    os.startfile(str(p.parent))
                    return

    def _refresh_history_table(self):
        self.hist_tree.delete(*self.hist_tree.get_children())
        for i, entry in enumerate(self.history):
            tags = ("alt",) if i % 2 else ()
            st = entry.get("stats", {})
            self.hist_tree.insert(
                "",
                "end",
                iid=str(i),
                values=(
                    entry.get("time", ""),
                    entry.get("artist", ""),
                    f"{st.get('have', 0)} / {st.get('total', 0)}",
                    st.get("downloaded", 0),
                    st.get("not_found", 0),
                    st.get("failed", 0),
                    fmt_duration(entry.get("duration", 0)),
                ),
                tags=tags,
            )

    def _selected_history_entry(self):
        sel = self.hist_tree.selection()
        if not sel:
            return None, None
        idx = int(sel[0])
        if 0 <= idx < len(self.history):
            return idx, self.history[idx]
        return None, None

    def _set_history_filter(self, key):
        self.history_filter = key
        for k, b in self.hist_filter_btns.items():
            b.configure(bg=ACCENT if k == key else SURFACE, fg="#ffffff" if k == key else MUTED)
        self._on_history_select()

    def _on_history_select(self, _event=None):
        _idx, entry = self._selected_history_entry()
        self.hist_detail_tree.delete(*self.hist_detail_tree.get_children())
        if not entry:
            self.hist_detail_lbl.configure(text="Выбери запуск выше, чтобы посмотреть детали:")
            return
        st = entry.get("stats", {})
        self.hist_detail_lbl.configure(
            text=f"{entry.get('artist')} ({entry.get('time')}) — было {st.get('already', 0)}, дублей {st.get('reused', 0)}"
        )
        idx = 0
        for item in entry.get("tracks", []):
            s = item.get("status")
            if self.history_filter == "downloaded" and s not in ("downloaded", "reused"):
                continue
            if self.history_filter == "not_found" and s != "not_found":
                continue
            if self.history_filter == "failed" and s != "failed":
                continue
            self._insert_track_row(self.hist_detail_tree, idx, item)
            idx += 1

    def _open_history_folder(self):
        _idx, entry = self._selected_history_entry()
        if not entry:
            return
        d = m.ROOT / m.safe(entry.get("artist", ""))
        os.startfile(str(d if d.exists() else m.ROOT))

    def _open_history_report(self):
        _idx, entry = self._selected_history_entry()
        if not entry:
            return
        rep = m.ROOT / m.safe(entry.get("artist", "")) / "Отчёт.txt"
        if rep.is_file():
            os.startfile(str(rep))
        else:
            messagebox.showinfo("TuneGrab", "Для этой записи отчёт не найден.")

    def _delete_history_entry(self):
        idx, _entry = self._selected_history_entry()
        if idx is None:
            return
        self.history.pop(idx)
        save_history(self.history)
        self._refresh_history_table()
        self._on_history_select()

    def _clear_history(self):
        if not self.history:
            return
        if messagebox.askyesno("TuneGrab", "Очистить всю историю загрузок?"):
            self.history.clear()
            save_history(self.history)
            self._refresh_history_table()
            self._on_history_select()

    def _update_stats(self, stats):
        total = stats.get("total", 0)
        have = stats.get("have", 0)
        self.stat_labels["have"].configure(text=f"{have} / {total}")
        self.stat_labels["downloaded"].configure(text=str(stats.get("downloaded", 0)))
        self.stat_labels["reused"].configure(text=str(stats.get("reused", 0)))
        self.stat_labels["already"].configure(text=str(stats.get("already", 0)))
        self.stat_labels["not_found"].configure(text=str(stats.get("not_found", 0)))
        self.stat_labels["failed"].configure(text=str(stats.get("failed", 0)))
        if total > 0:
            self.progress["value"] = round(have * 100 / total)

    def _poll_queue(self):
        try:
            while True:
                kind, payload = self.q.get_nowait()
                if kind == "stats":
                    self._update_stats(payload)
                elif kind == "track":
                    self.live_tracks.append(payload)
                    st = payload.get("status")
                    show = (
                        self.live_filter == "all"
                        or (self.live_filter == "downloaded" and st in ("downloaded", "reused"))
                        or (self.live_filter == st)
                    )
                    if show:
                        n = len(self.track_tree.get_children())
                        self._insert_track_row(self.track_tree, n, payload)
                        children = self.track_tree.get_children()
                        if children:
                            self.track_tree.see(children[-1])
                elif kind == "log":
                    short = str(payload).strip().splitlines()[0][:90] if payload else ""
                    if short:
                        self.msg_lbl.configure(text=short)
                elif kind == "status":
                    self.status_lbl.configure(text=payload)
                elif kind == "artist":
                    self.last_artist = payload
                elif kind == "history_add":
                    self.history.insert(0, payload)
                    self.history = self.history[:HISTORY_LIMIT]
                    save_history(self.history)
                    self._refresh_history_table()
                elif kind == "finished":
                    self.start_btn.configure(state="normal")
                    self.stop_btn.configure(state="disabled")
                    self.status_lbl.configure(text=payload)
                    if self.tray_icon:
                        try:
                            self.tray_icon.notify("TuneGrab", payload)
                        except Exception:
                            pass
        except queue.Empty:
            pass
        self.root.after(80, self._poll_queue)

    def start_download(self):
        if self.worker and self.worker.is_alive():
            return
        raw = self.artist_var.get().strip()
        artists = [x.strip() for x in raw.replace(";", ",").split(",") if x.strip()]
        if not artists:
            messagebox.showinfo("TuneGrab", "Впиши имя исполнителя.")
            return
        self.stop_event.clear()
        self.live_tracks.clear()
        self._redraw_live_table()
        self.progress["value"] = 0
        self.start_btn.configure(state="disabled")
        self.stop_btn.configure(state="normal")
        self.status_lbl.configure(text="Запуск...")
        self.msg_lbl.configure(text="Собираю дискографию...")

        multi = self.multi_var.get()
        use_mb = self.mb_var.get()
        refresh = self.refresh_var.get()
        try:
            workers = max(1, min(int(self.workers_var.get()), 6))
        except (ValueError, tk.TclError):
            workers = 4

        def job():
            m.INBOX.mkdir(exist_ok=True)
            files, _ = m.inbox()
            for q in artists:
                if self.stop_event.is_set():
                    break
                run_start = time.monotonic()
                run_tracks = []
                last_stats = {"total": 0, "already": 0, "downloaded": 0, "reused": 0, "not_found": 0, "failed": 0, "have": 0}

                def on_progress(event, stats, payload):
                    nonlocal last_stats
                    if stats is not None:
                        last_stats = dict(stats)
                        self.q.put(("stats", last_stats))
                    if event == "track" and isinstance(payload, dict):
                        run_tracks.append(payload)
                        self.q.put(("track", payload))
                    elif event == "log" and payload:
                        self.q.put(("log", payload))

                self.q.put(("status", f"Обработка: {q}"))
                self.q.put(("artist", q))
                try:
                    m.run(
                        q,
                        files,
                        source="hitmo",
                        multi_source=multi,
                        workers=workers,
                        use_mb=use_mb,
                        refresh=refresh,
                        on_progress=on_progress,
                        stop_event=self.stop_event,
                    )
                except Exception as e:
                    self.q.put(("log", f"Ошибка для «{q}»: {e}"))
                entry = {
                    "time": datetime.now().strftime("%Y-%m-%d %H:%M"),
                    "artist": q,
                    "duration": round(time.monotonic() - run_start, 1),
                    "stats": last_stats,
                    "tracks": run_tracks,
                }
                self.q.put(("history_add", entry))

            self.q.put(("finished", "Остановлено" if self.stop_event.is_set() else "Готово"))

        self.worker = threading.Thread(target=job, daemon=True)
        self.worker.start()

    def stop_download(self):
        self.stop_event.set()
        self.status_lbl.configure(text="Остановка...")
        self.stop_btn.configure(state="disabled")

    def open_library(self):
        target_dir = m.ROOT / m.safe(self.last_artist) if self.last_artist else m.ROOT
        if not target_dir.exists():
            target_dir = m.ROOT
        os.startfile(str(target_dir))

    def open_report(self):
        if self.last_artist:
            rep = m.ROOT / m.safe(self.last_artist) / "Отчёт.txt"
            if rep.is_file():
                os.startfile(str(rep))
                return
        reports = sorted(m.ROOT.glob("*/Отчёт.txt"), key=lambda p: p.stat().st_mtime, reverse=True)
        if reports:
            os.startfile(str(reports[0]))
            return
        messagebox.showinfo("TuneGrab", "Отчёт ещё не создан.")

    def run(self):
        self.root.mainloop()


if __name__ == "__main__":
    if sys.stdout:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    TuneGrabApp().run()
