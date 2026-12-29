"""Неактивируемая OLED-плашка статуса (OSD) для голосового помощника Handy Tray.

Особенности:
  - Единый daemon-поток Tkinter (потокобезопасные вызовы через queue.Queue).
  - Win32 WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW | WS_EX_TOPMOST — не забирает фокус у активных окон.
  - context manager temporarily_hidden() — прячет плашку на время захвата скриншота Computer Use.
  - Закрывается по клику мыши или автоматически по таймеру.
"""
from __future__ import annotations

from contextlib import contextmanager
import ctypes
from ctypes import wintypes
import logging
import queue
import threading
import time
import tkinter as tk
from typing import Iterator

logger = logging.getLogger("handy_tray.osd")

# Win32 константы и сигнатуры (безопасно для 64-bit Windows)
GWL_EXSTYLE = -20
WS_EX_TOPMOST = 0x00000008
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_NOACTIVATE = 0x08000000
SWP_NOMOVE = 0x0002
SWP_NOSIZE = 0x0001
SWP_NOACTIVATE = 0x0010
SWP_FRAMECHANGED = 0x0020
HWND_TOPMOST = ctypes.c_void_p(-1)

_user32 = ctypes.windll.user32
_user32.GetParent.argtypes = [wintypes.HWND]
_user32.GetParent.restype = wintypes.HWND
_user32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
_user32.GetWindowLongW.restype = wintypes.LONG
_user32.SetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int, wintypes.LONG]
_user32.SetWindowLongW.restype = wintypes.LONG
_user32.SetWindowPos.argtypes = [
    wintypes.HWND,
    wintypes.HWND,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    wintypes.UINT,
]
_user32.SetWindowPos.restype = wintypes.BOOL

# Дизайн-токены (OLED Dark, Raycast/Linear)
BG_COLOR = "#12141A"
BORDER_COLOR = "#2A2E3B"
TEXT_PRIMARY = "#F3F4F6"
TEXT_SECONDARY = "#9CA3AF"

TONE_COLORS = {
    "info": "#3B82F6",       # слушаю / инфо
    "listening": "#3B82F6",  # слушаю
    "thinking": "#A855F7",   # думаю
    "success": "#22C55E",    # готово / ответ
    "working": "#F59E0B",    # Computer Use шаг
    "error": "#EF4444",      # ошибка / отмена
}

POLL_INTERVAL_MS = 35
TOP_OFFSET_PX = 28
MAX_WRAPLENGTH_PX = 490


def _apply_noactivate(root: tk.Tk) -> None:
    try:
        hwnd_raw = root.winfo_id()
        hwnd = _user32.GetParent(hwnd_raw) or hwnd_raw
        style = _user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
        _user32.SetWindowLongW(hwnd, GWL_EXSTYLE, style | WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW | WS_EX_TOPMOST)
        _user32.SetWindowPos(hwnd, HWND_TOPMOST, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE | SWP_FRAMECHANGED)
    except Exception as exc:
        logger.debug("Не удалось выставить WS_EX_NOACTIVATE: %s", exc)


class OsdOverlay:
    """Потокобезопасная тёмная OLED-плашка статуса в верхней части экрана."""

    def __init__(self) -> None:
        self._queue: queue.Queue[tuple] = queue.Queue()
        self._lock = threading.Lock()
        self._started = False
        self._thread: threading.Thread | None = None
        self._visible = False
        self._temp_hidden = False
        self._stop_requested = False

    def _ensure_started(self) -> None:
        with self._lock:
            if self._started or self._stop_requested:
                return
            self._started = True
            t = threading.Thread(target=self._worker, name="HandyOsdThread", daemon=True)
            self._thread = t
        t.start()

    def show(
        self,
        title: str,
        subtitle: str = "",
        tone: str = "info",
        duration_ms: int | None = 3500,
    ) -> None:
        self._ensure_started()
        self._queue.put(("show", str(title), str(subtitle), tone, duration_ms))

    def hide(self) -> None:
        if not self._started:
            return
        self._queue.put(("hide",))

    def stop(self) -> None:
        with self._lock:
            self._stop_requested = True
            started = self._started
            t = self._thread
        if started:
            self._queue.put(("quit",))
            if t is not None and t is not threading.current_thread():
                t.join(timeout=1.5)

    @contextmanager
    def temporarily_hidden(self, settle_sec: float = 0.06) -> Iterator[None]:
        """Временно прячет плашку на время захвата скриншота (всегда через очередь потока Tkinter)."""
        with self._lock:
            started = self._started
        if not started:
            yield
            return
        ev_hidden = threading.Event()
        self._queue.put(("temp_hide", ev_hidden))
        ev_hidden.wait(timeout=0.35)
        if settle_sec > 0:
            time.sleep(settle_sec)
        try:
            yield
        finally:
            self._queue.put(("temp_restore",))

    def _worker(self) -> None:
        try:
            root = tk.Tk()
            root.title("")
            root.withdraw()
            root.overrideredirect(True)
            root.wm_attributes("-topmost", True)
            root.attributes("-alpha", 0.96)
            root.configure(bg=BORDER_COLOR)

            inner = tk.Frame(root, bg=BG_COLOR, padx=16, pady=11)
            inner.pack(padx=1, pady=1, fill="both", expand=True)

            row = tk.Frame(inner, bg=BG_COLOR)
            row.pack(fill="x", anchor="w")

            dot_canvas = tk.Canvas(row, width=12, height=12, bg=BG_COLOR, highlightthickness=0, bd=0)
            dot_id = dot_canvas.create_oval(2, 2, 10, 10, fill=TONE_COLORS["info"], outline="")
            dot_canvas.pack(side="left", padx=(0, 9), pady=(2, 0), anchor="n")

            text_col = tk.Frame(row, bg=BG_COLOR)
            text_col.pack(side="left", fill="x", expand=True)

            title_lbl = tk.Label(
                text_col,
                text="",
                font=("Segoe UI", 11, "bold"),
                fg=TEXT_PRIMARY,
                bg=BG_COLOR,
                justify="left",
                anchor="w",
                wraplength=MAX_WRAPLENGTH_PX,
            )
            title_lbl.pack(fill="x", anchor="w")

            subtitle_lbl = tk.Label(
                text_col,
                text="",
                font=("Segoe UI", 9),
                fg=TEXT_SECONDARY,
                bg=BG_COLOR,
                justify="left",
                anchor="w",
                wraplength=MAX_WRAPLENGTH_PX,
            )

            hide_after_id: list[str | None] = [None]
            saved_state: list[tuple | None] = [None]

            def cancel_timer() -> None:
                if hide_after_id[0] is not None:
                    try:
                        root.after_cancel(hide_after_id[0])
                    except tk.TclError:
                        pass
                    hide_after_id[0] = None

            def do_hide() -> None:
                cancel_timer()
                self._visible = False
                root.withdraw()

            def on_click(_evt=None) -> None:
                do_hide()

            for w in (root, inner, row, dot_canvas, text_col, title_lbl, subtitle_lbl):
                w.bind("<Button-1>", on_click)

            def apply_show(title: str, subtitle: str, tone: str, duration_ms: int | None) -> None:
                cancel_timer()
                saved_state[0] = (title, subtitle, tone, duration_ms)
                color = TONE_COLORS.get(tone, TONE_COLORS["info"])
                dot_canvas.itemconfig(dot_id, fill=color)
                title_lbl.config(text=title)
                if subtitle.strip():
                    subtitle_lbl.config(text=subtitle)
                    subtitle_lbl.pack(fill="x", anchor="w", pady=(2, 0))
                else:
                    subtitle_lbl.pack_forget()

                root.update_idletasks()
                sw = root.winfo_screenwidth()
                ww = root.winfo_reqwidth()
                x = max(12, (sw - ww) // 2)
                y = TOP_OFFSET_PX
                root.geometry(f"+{x}+{y}")
                if not self._temp_hidden:
                    root.deiconify()
                    _apply_noactivate(root)
                    root.lift()
                    self._visible = True
                if duration_ms is not None and duration_ms > 0:
                    hide_after_id[0] = root.after(duration_ms, do_hide)

            root.update_idletasks()
            _apply_noactivate(root)

            def poll() -> None:
                while True:
                    try:
                        msg = self._queue.get_nowait()
                    except queue.Empty:
                        break
                    kind = msg[0]
                    if kind == "show":
                        _, title, subtitle, tone, duration_ms = msg
                        apply_show(title, subtitle, tone, duration_ms)
                    elif kind == "hide":
                        saved_state[0] = None
                        do_hide()
                    elif kind == "temp_hide":
                        ev = msg[1]
                        self._temp_hidden = True
                        if self._visible:
                            root.withdraw()
                        ev.set()
                    elif kind == "temp_restore":
                        self._temp_hidden = False
                        if saved_state[0] is not None and self._visible:
                            root.deiconify()
                            _apply_noactivate(root)
                            root.lift()
                    elif kind == "quit":
                        cancel_timer()
                        root.destroy()
                        return
                root.after(POLL_INTERVAL_MS, poll)

            root.after(POLL_INTERVAL_MS, poll)
            root.mainloop()
        except Exception:
            logger.exception("Ошибка в потоке OSD")
