"""Визуальный агент Gemini Computer Use (Interactions API)."""
from __future__ import annotations

import base64
import ctypes
from ctypes import wintypes
import io
import logging
import os
import struct
import threading
import time
from typing import Any, Callable

import mss
from PIL import Image

from osd_overlay import OsdOverlay
from pc_commands import open_url

logger = logging.getLogger("handy_tray.computer_use")

CU_MODEL = os.getenv("GEMINI_CU_MODEL", os.getenv("GEMINI_MODEL", "gemini-2.5-flash"))
MAX_STEPS = 12
SCREENSHOT_MAX_W = 1280
ACTION_SETTLE_SEC = 0.65

VK_ESCAPE = 0x1B
VK_CONTROL = 0x11
VK_SHIFT = 0x10
VK_MENU = 0x12
VK_LWIN = 0x5B
VK_RETURN = 0x0D
VK_TAB = 0x09
VK_BACK = 0x08
VK_DELETE = 0x2E
VK_SPACE = 0x20
VK_HOME = 0x24
VK_END = 0x23
VK_PRIOR = 0x21
VK_NEXT = 0x22
VK_LEFT = 0x25
VK_UP = 0x26
VK_RIGHT = 0x27
VK_DOWN = 0x28

INPUT_MOUSE = 0
INPUT_KEYBOARD = 1

MOUSEEVENTF_MOVE = 0x0001
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_RIGHTDOWN = 0x0008
MOUSEEVENTF_RIGHTUP = 0x0010
MOUSEEVENTF_MIDDLEDOWN = 0x0020
MOUSEEVENTF_MIDDLEUP = 0x0040
MOUSEEVENTF_WHEEL = 0x0800
MOUSEEVENTF_HWHEEL = 0x1000
MOUSEEVENTF_ABSOLUTE = 0x8000

KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_UNICODE = 0x0004

user32 = ctypes.windll.user32


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", wintypes.LONG),
        ("dy", wintypes.LONG),
        ("mouseData", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", wintypes.WORD),
        ("wScan", wintypes.WORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class _INPUT_UNION(ctypes.Union):
    _fields_ = [("mi", MOUSEINPUT), ("ki", KEYBDINPUT)]


class INPUT(ctypes.Structure):
    _fields_ = [("type", wintypes.DWORD), ("u", _INPUT_UNION)]


user32.SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(INPUT), ctypes.c_int]
user32.SendInput.restype = wintypes.UINT
user32.GetSystemMetrics.argtypes = [ctypes.c_int]
user32.GetSystemMetrics.restype = ctypes.c_int
user32.GetAsyncKeyState.argtypes = [ctypes.c_int]
user32.GetAsyncKeyState.restype = ctypes.c_short

_KEY_MAP = {
    "control": VK_CONTROL, "ctrl": VK_CONTROL,
    "alt": VK_MENU, "menu": VK_MENU,
    "shift": VK_SHIFT,
    "win": VK_LWIN, "super": VK_LWIN, "meta": VK_LWIN, "windows": VK_LWIN,
    "enter": VK_RETURN, "return": VK_RETURN,
    "tab": VK_TAB,
    "escape": VK_ESCAPE, "esc": VK_ESCAPE,
    "backspace": VK_BACK, "back": VK_BACK,
    "delete": VK_DELETE, "del": VK_DELETE,
    "space": VK_SPACE, " ": VK_SPACE,
    "home": VK_HOME, "end": VK_END,
    "pageup": VK_PRIOR, "page_up": VK_PRIOR, "pgup": VK_PRIOR,
    "pagedown": VK_NEXT, "page_down": VK_NEXT, "pgdn": VK_NEXT,
    "left": VK_LEFT, "arrowleft": VK_LEFT,
    "right": VK_RIGHT, "arrowright": VK_RIGHT,
    "up": VK_UP, "arrowup": VK_UP,
    "down": VK_DOWN, "arrowdown": VK_DOWN,
    "minus": 0xBD, "-": 0xBD,
    "plus": 0xBB, "+": 0xBB, "=": 0xBB, "equal": 0xBB, "equals": 0xBB,
    "slash": 0xBF, "/": 0xBF,
    "period": 0xBE, ".": 0xBE,
    "comma": 0xBC, ",": 0xBC,
}
for _i in range(1, 13):
    _KEY_MAP[f"f{_i}"] = 0x6F + _i


def _safe_int(val: Any, default: int = 0) -> int:
    if val is None:
        return default
    try:
        return int(round(float(val)))
    except (TypeError, ValueError):
        return default


def _safe_float(val: Any, default: float = 0.0) -> float:
    if val is None:
        return default
    try:
        return float(val)
    except (TypeError, ValueError):
        return default


def denormalize_coords(x: float, y: float, screen_w: int, screen_h: int) -> tuple[int, int]:
    """Преобразует координаты Gemini (0..1000) в пиксели экрана."""
    fx = _safe_float(x, 0.0)
    fy = _safe_float(y, 0.0)
    px = max(0, min(screen_w - 1, int(round((fx / 1000.0) * screen_w))))
    py = max(0, min(screen_h - 1, int(round((fy / 1000.0) * screen_h))))
    return px, py


def _to_abs(px: int, py: int, screen_w: int, screen_h: int) -> tuple[int, int]:
    ax = int(round(px * 65535 / max(1, screen_w - 1)))
    ay = int(round(py * 65535 / max(1, screen_h - 1)))
    return ax, ay


def _send_mouse(dx: int, dy: int, flags: int, mouse_data: int = 0) -> None:
    inp = INPUT(type=INPUT_MOUSE)
    inp.u.mi = MOUSEINPUT(dx=dx, dy=dy, mouseData=mouse_data, dwFlags=flags, time=0, dwExtraInfo=0)
    user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(INPUT))


def _move_mouse(px: int, py: int, screen_w: int, screen_h: int) -> None:
    ax, ay = _to_abs(px, py, screen_w, screen_h)
    _send_mouse(ax, ay, MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE)


def _click(px: int, py: int, screen_w: int, screen_h: int, button: str = "left", clicks: int = 1) -> None:
    _move_mouse(px, py, screen_w, screen_h)
    time.sleep(0.03)
    if button == "right":
        down, up = MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP
    elif button == "middle":
        down, up = MOUSEEVENTF_MIDDLEDOWN, MOUSEEVENTF_MIDDLEUP
    else:
        down, up = MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP
    for _ in range(clicks):
        _send_mouse(0, 0, down)
        time.sleep(0.025)
        _send_mouse(0, 0, up)
        if clicks > 1:
            time.sleep(0.06)


def _drag(x1: int, y1: int, x2: int, y2: int, screen_w: int, screen_h: int) -> None:
    _move_mouse(x1, y1, screen_w, screen_h)
    time.sleep(0.04)
    _send_mouse(0, 0, MOUSEEVENTF_LEFTDOWN)
    time.sleep(0.05)
    steps = 12
    for i in range(1, steps + 1):
        ix = int(x1 + (x2 - x1) * i / steps)
        iy = int(y1 + (y2 - y1) * i / steps)
        _move_mouse(ix, iy, screen_w, screen_h)
        time.sleep(0.015)
    _send_mouse(0, 0, MOUSEEVENTF_LEFTUP)


def build_unicode_inputs(text: str) -> list[INPUT]:
    """Строит Win32 INPUT-события KEYEVENTF_UNICODE через UTF-16LE code units (вкл. кириллицу и эмодзи)."""
    events: list[INPUT] = []
    for ch in text:
        if ch == "\n":
            for flag in (0, KEYEVENTF_KEYUP):
                inp = INPUT(type=INPUT_KEYBOARD)
                inp.u.ki = KEYBDINPUT(wVk=VK_RETURN, wScan=0, dwFlags=flag, time=0, dwExtraInfo=0)
                events.append(inp)
            continue
        raw = ch.encode("utf-16-le")
        for idx in range(0, len(raw), 2):
            code_unit = struct.unpack("<H", raw[idx:idx + 2])[0]
            for flag in (KEYEVENTF_UNICODE, KEYEVENTF_UNICODE | KEYEVENTF_KEYUP):
                inp = INPUT(type=INPUT_KEYBOARD)
                inp.u.ki = KEYBDINPUT(wVk=0, wScan=code_unit, dwFlags=flag, time=0, dwExtraInfo=0)
                events.append(inp)
    return events


def type_unicode_text(text: str) -> None:
    events = build_unicode_inputs(text)
    if not events:
        return
    arr = (INPUT * len(events))(*events)
    user32.SendInput(len(events), arr, ctypes.sizeof(INPUT))


def _resolve_vk(token: str) -> int | None:
    t = token.strip().lower()
    if t in _KEY_MAP:
        return _KEY_MAP[t]
    if len(t) == 1 and t.isascii() and t.isalnum():
        return ord(t.upper())
    return None


def _split_key_combo(combo: str) -> list[str]:
    """Разбивает 'Control+c', 'Control+-', 'Control++', 'Alt-Left' не теряя '+' и '-'."""
    s = combo.strip()
    if not s:
        return []
    if s in ("+", "-"):
        return [s]
    if "+" in s:
        tokens: list[str] = []
        raw_parts = s.split("+")
        i = 0
        while i < len(raw_parts):
            p = raw_parts[i].strip()
            if p == "" and i + 1 < len(raw_parts) and raw_parts[i + 1].strip() == "":
                tokens.append("+")
                i += 2
                continue
            if p:
                tokens.append(p)
            i += 1
        return tokens
    if "-" in s and len(s) > 1:
        parts = [p.strip() for p in s.split("-") if p.strip()]
        if len(parts) >= 2 and all(_resolve_vk(p) is not None for p in parts):
            return parts
    return [s]


def _press_key_combo(keys: str | list[str]) -> bool:
    if isinstance(keys, str):
        parts = _split_key_combo(keys)
    else:
        parts = [str(p).strip() for p in keys if str(p).strip()]
    vks = [vk for p in parts if (vk := _resolve_vk(p)) is not None]
    if not vks:
        return False
    events: list[INPUT] = []
    for vk in vks:
        inp = INPUT(type=INPUT_KEYBOARD)
        inp.u.ki = KEYBDINPUT(wVk=vk, wScan=0, dwFlags=0, time=0, dwExtraInfo=0)
        events.append(inp)
    for vk in reversed(vks):
        inp = INPUT(type=INPUT_KEYBOARD)
        inp.u.ki = KEYBDINPUT(wVk=vk, wScan=0, dwFlags=KEYEVENTF_KEYUP, time=0, dwExtraInfo=0)
        events.append(inp)
    arr = (INPUT * len(events))(*events)
    user32.SendInput(len(events), arr, ctypes.sizeof(INPUT))
    return True


def _scroll(direction: str, magnitude: int = 400) -> None:
    d = direction.strip().lower()
    delta = max(120, min(1200, int(magnitude or 400)))
    if d == "down":
        _send_mouse(0, 0, MOUSEEVENTF_WHEEL, mouse_data=(-delta) & 0xFFFFFFFF)
    elif d == "up":
        _send_mouse(0, 0, MOUSEEVENTF_WHEEL, mouse_data=delta & 0xFFFFFFFF)
    elif d == "right":
        _send_mouse(0, 0, MOUSEEVENTF_HWHEEL, mouse_data=delta & 0xFFFFFFFF)
    elif d == "left":
        _send_mouse(0, 0, MOUSEEVENTF_HWHEEL, mouse_data=(-delta) & 0xFFFFFFFF)


def capture_screen_png(osd: OsdOverlay | None = None, max_w: int = SCREENSHOT_MAX_W) -> tuple[bytes, int, int]:
    """Снимает основной монитор (пряча OSD) и возвращает (png_bytes, real_w, real_h)."""
    def _grab() -> tuple[bytes, int, int]:
        with mss.MSS() as sct:
            mon = sct.monitors[1]
            raw = sct.grab(mon)
            real_w, real_h = raw.size
            img = Image.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX")
        if real_w > max_w:
            scale = max_w / float(real_w)
            img = img.resize((max_w, max(1, int(round(real_h * scale)))), Image.LANCZOS)
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        return buf.getvalue(), real_w, real_h

    if osd is not None:
        with osd.temporarily_hidden():
            return _grab()
    return _grab()


def _extract_calls_from_interaction(inter) -> list[dict]:
    """Извлекает function_call / tool calls из ответа Interactions API."""
    calls: list[dict] = []
    steps = getattr(inter, "steps", None) or []
    for step in steps:
        stype = str(getattr(step, "type", "") or "").lower()
        name = getattr(step, "name", None)
        if stype == "function_call" or (name and hasattr(step, "arguments")):
            args = getattr(step, "arguments", None) or getattr(step, "args", None) or {}
            if not isinstance(args, dict):
                args = {}
            call_id = getattr(step, "id", None) or getattr(step, "call_id", None) or ""
            calls.append({"id": str(call_id), "name": str(name), "args": args})
    return calls


class ComputerUseRunner:
    """Цикл визуального управления Windows через Gemini Helium Computer Use."""

    def __init__(
        self,
        client_factory: Callable[[], object],
        osd: OsdOverlay | None = None,
        model: str = CU_MODEL,
        max_steps: int = MAX_STEPS,
    ) -> None:
        self._client_factory = client_factory
        self._osd = osd
        self._model = model
        self._max_steps = max_steps
        self._cancel_event = threading.Event()
        self._running = False

    @property
    def is_running(self) -> bool:
        return self._running

    def cancel(self) -> None:
        self._cancel_event.set()

    def _start_esc_watcher(self) -> threading.Thread:
        def _watch() -> None:
            while self._running and not self._cancel_event.is_set():
                if user32.GetAsyncKeyState(VK_ESCAPE) & 0x8000:
                    logger.info("Computer Use: нажата клавиша Esc – отмена")
                    self._cancel_event.set()
                    if self._osd:
                        self._osd.show("Останавливаю...", "Нажата клавиша Esc", "error", 1800)
                    return
                time.sleep(0.04)

        t = threading.Thread(target=_watch, name="ComputerUseEscWatch", daemon=True)
        t.start()
        return t

    def _execute_action(self, name: str, args: dict, screen_w: int, screen_h: int) -> tuple[bool, str]:
        """Выполняет одно действие модели. Возвращает (continue_loop, описание)."""
        safety = args.get("safety_decision")
        if isinstance(safety, dict) and safety.get("decision") == "require_confirmation":
            expl = str(safety.get("explanation") or "Действие требует подтверждения")
            logger.warning("Computer Use остановлен safety_decision: %s", expl)
            return False, f"Нужно подтверждение: {expl}"

        n = name.lower().strip()
        if n in ("click_at", "left_click", "click", "left_click_at"):
            px, py = denormalize_coords(args.get("x", 0), args.get("y", 0), screen_w, screen_h)
            _click(px, py, screen_w, screen_h, "left", 1)
            return True, f"Клик ({px}, {py})"
        if n in ("right_click_at", "right_click"):
            px, py = denormalize_coords(args.get("x", 0), args.get("y", 0), screen_w, screen_h)
            _click(px, py, screen_w, screen_h, "right", 1)
            return True, f"ПКМ ({px}, {py})"
        if n in ("double_click_at", "double_click"):
            px, py = denormalize_coords(args.get("x", 0), args.get("y", 0), screen_w, screen_h)
            _click(px, py, screen_w, screen_h, "left", 2)
            return True, f"Двойной клик ({px}, {py})"
        if n in ("triple_click_at", "triple_click"):
            px, py = denormalize_coords(args.get("x", 0), args.get("y", 0), screen_w, screen_h)
            _click(px, py, screen_w, screen_h, "left", 3)
            return True, f"Тройной клик ({px}, {py})"
        if n in ("middle_click_at", "middle_click"):
            px, py = denormalize_coords(args.get("x", 0), args.get("y", 0), screen_w, screen_h)
            _click(px, py, screen_w, screen_h, "middle", 1)
            return True, f"СКМ ({px}, {py})"
        if n in ("hover_at", "mouse_move", "move_cursor"):
            px, py = denormalize_coords(args.get("x", 0), args.get("y", 0), screen_w, screen_h)
            _move_mouse(px, py, screen_w, screen_h)
            return True, f"Наведение ({px}, {py})"
        if n in ("drag_and_drop", "left_click_drag"):
            x1, y1 = denormalize_coords(args.get("x", args.get("start_x", 0)), args.get("y", args.get("start_y", 0)), screen_w, screen_h)
            x2, y2 = denormalize_coords(args.get("destination_x", args.get("end_x", 0)), args.get("destination_y", args.get("end_y", 0)), screen_w, screen_h)
            _drag(x1, y1, x2, y2, screen_w, screen_h)
            return True, f"Перетаскивание ({x1},{y1})->({x2},{y2})"
        if n in ("type_text_at", "type_text", "type"):
            text = str(args.get("text", ""))
            if "x" in args and "y" in args:
                px, py = denormalize_coords(args["x"], args["y"], screen_w, screen_h)
                _click(px, py, screen_w, screen_h, "left", 1)
                time.sleep(0.08)
            if args.get("clear_before_typing", False):
                _press_key_combo("Control+a")
                time.sleep(0.04)
                _press_key_combo("Backspace")
                time.sleep(0.04)
            type_unicode_text(text)
            if args.get("press_enter", False):
                time.sleep(0.05)
                _press_key_combo("Enter")
            return True, f"Ввод: {text[:40]}"
        if n in ("key_combination", "press_key", "hotkey"):
            keys = args.get("keys") or args.get("key") or ""
            ok = _press_key_combo(keys)
            return True, f"Клавиши: {keys}" if ok else f"Неизвестные клавиши: {keys}"
        if n in ("scroll_document", "scroll_at", "scroll"):
            if "x" in args and "y" in args:
                px, py = denormalize_coords(args.get("x"), args.get("y"), screen_w, screen_h)
                _move_mouse(px, py, screen_w, screen_h)
            direction = str(args.get("direction", "down") or "down")
            magnitude = _safe_int(args.get("magnitude"), 400)
            _scroll(direction, magnitude)
            return True, f"Прокрутка {direction}"
        if n in ("wait_5_seconds", "wait"):
            secs = _safe_float(args.get("seconds"), 5.0)
            secs = max(0.2, min(10.0, secs))
            self._cancel_event.wait(secs)
            return True, f"Ожидание {secs:.1f} с"
        if n == "open_web_browser":
            open_url("https://www.google.com")
            return True, "Открыт браузер"
        if n == "navigate":
            url = str(args.get("url", ""))
            ok = open_url(url)
            return True, f"Переход: {url[:45]}" if ok else f"Отклонён URL: {url[:45]}"
        if n == "search":
            _press_key_combo("Control+l")
            return True, "Фокус адресной строки"
        if n == "go_back":
            _press_key_combo("Alt+Left")
            return True, "Назад"
        if n == "go_forward":
            _press_key_combo("Alt+Right")
            return True, "Вперёд"
        if n in ("screenshot", "take_screenshot"):
            return True, "Скриншот"
        return True, f"Пропущено действие: {name}"

    def run(self, task: str) -> str:
        """Выполняет визуальную задачу на Windows через Gemini Computer Use. Возвращает короткий итог."""
        self._cancel_event.clear()
        self._running = True
        self._start_esc_watcher()
        try:
            client = self._client_factory()
            png_bytes, screen_w, screen_h = capture_screen_png(self._osd)
            b64_png = base64.b64encode(png_bytes).decode("ascii")

            if self._osd:
                self._osd.show("Computer Use · шаг 1/" + str(self._max_steps), f"{task[:60]} · Esc – стоп", "working", None)

            inter = client.interactions.create(
                model=self._model,
                input=[
                    {
                        "type": "text",
                        "text": (
                            f"Задача на Windows ({screen_w}x{screen_h}): {task}\n"
                            "Действуй точно и минимальным числом шагов. Когда задача выполнена, коротко ответь на русском."
                        ),
                    },
                    {"type": "image", "data": b64_png, "mime_type": "image/png"},
                ],
                tools=[{"type": "computer_use", "environment": "desktop"}],
            )

            prev_id = getattr(inter, "id", None)
            for step_num in range(1, self._max_steps + 1):
                if self._cancel_event.is_set():
                    return "Computer Use остановлен (Esc)"

                calls = _extract_calls_from_interaction(inter)
                if not calls:
                    text = (getattr(inter, "output_text", None) or "").strip()
                    return text[:220] if text else "Задача выполнена"

                results = []
                for call in calls:
                    if self._cancel_event.is_set():
                        return "Computer Use остановлен (Esc)"
                    desc_hint = str(call["args"].get("intent") or call["name"])
                    if self._osd:
                        self._osd.show(
                            f"Computer Use · шаг {step_num}/{self._max_steps}",
                            f"{desc_hint[:70]} · Esc – стоп",
                            "working",
                            None,
                        )
                    cont, desc = self._execute_action(call["name"], call["args"], screen_w, screen_h)
                    logger.info("CU step %d: %s -> %s", step_num, call["name"], desc)
                    if not cont:
                        return desc
                    results.append((call, desc))

                if self._cancel_event.wait(ACTION_SETTLE_SEC):
                    return "Computer Use остановлен (Esc)"

                png_bytes, screen_w, screen_h = capture_screen_png(self._osd)
                b64_png = base64.b64encode(png_bytes).decode("ascii")
                next_input = []
                last_idx = len(results) - 1
                for idx, (call, desc) in enumerate(results):
                    if idx == last_idx:
                        res_payload: Any = [
                            {"type": "text", "text": desc},
                            {"type": "image", "data": b64_png, "mime_type": "image/png"},
                        ]
                    else:
                        res_payload = [{"type": "text", "text": desc}]
                    next_input.append({
                        "type": "function_result",
                        "call_id": call["id"],
                        "name": call["name"],
                        "result": res_payload,
                    })

                inter = client.interactions.create(
                    model=self._model,
                    previous_interaction_id=prev_id,
                    input=next_input,
                    tools=[{"type": "computer_use", "environment": "desktop"}],
                )
                prev_id = getattr(inter, "id", prev_id)

            return f"Достигнут лимит шагов ({self._max_steps})"
        except Exception as exc:
            logger.exception("Ошибка в Computer Use")
            return f"Ошибка Computer Use: {type(exc).__name__}"
        finally:
            self._running = False
