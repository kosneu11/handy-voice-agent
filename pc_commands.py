"""Win32 helpers, история окон и исполнитель голосовых команд ПК для Handy Tray."""
from __future__ import annotations

import asyncio
import ctypes
from ctypes import wintypes
from dataclasses import dataclass, field
import json
import logging
import os
from pathlib import Path
import socket
import threading
import time
from typing import Iterable

logger = logging.getLogger("handy_tray.commands")

APP_DIR = Path(__file__).resolve().parent
COMMANDS_FILE = APP_DIR / "commands.json"

IGNORED_CLASSES = frozenset({
    "Shell_TrayWnd",
    "Shell_SecondaryTrayWnd",
    "NotifyIconOverflowWindow",
    "TopLevelWindowForOverflowXamlIsland",
    "TrayNotifyWnd",
    "ToolbarWindow32",
    "MSTaskSwWClass",
    "TaskListThumbnailWnd",
    "Progman",
    "WorkerW",
    "Windows.UI.Core.CoreWindow",
})

# Win32 константы
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
GW_OWNER = 4
SW_RESTORE = 9
SW_SHOWNORMAL = 1
INPUT_KEYBOARD = 1
KEYEVENTF_KEYUP = 0x0002
VK_MENU = 0x12
VK_TAB = 0x09
VK_MEDIA_PLAY_PAUSE = 0xB3
VK_MEDIA_NEXT_TRACK = 0xB0
VK_MEDIA_PREV_TRACK = 0xB1
VK_VOLUME_MUTE = 0xAD
VK_VOLUME_DOWN = 0xAE
VK_VOLUME_UP = 0xAF
SW_MINIMIZE = 6

# SMTC playback status values
SMTC_STATUS_PLAYING = 4
SMTC_STATUS_PAUSED = 5

# Optional local IPC adapter for an elevated Bluetooth helper daemon
BT_IPC_HOST = os.environ.get("BT_IPC_HOST", "127.0.0.1")
BT_IPC_PORT = int(os.environ.get("BT_IPC_PORT", "18845"))
BT_IPC_ENABLED = os.environ.get("BT_IPC_ENABLED", "1").strip().lower() not in ("0", "false", "no", "off")
BT_IPC_TIMEOUT_SEC = 2.0
_BT_ACTION_MAP = {
    "bt:on": "bt_on",
    "bt:off": "bt_off",
    "bt:toggle": "bt_toggle",
    "headphones:connect": "hp_connect",
    "headphones:disconnect": "hp_disconnect",
    "headphones:toggle": "hp_toggle",
}

user32 = ctypes.windll.user32
kernel32 = ctypes.windll.kernel32
shell32 = ctypes.windll.shell32

WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)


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


# Сигнатуры Win32 API
kernel32.GetCurrentThreadId.argtypes = []
kernel32.GetCurrentThreadId.restype = wintypes.DWORD
kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
kernel32.OpenProcess.restype = wintypes.HANDLE
kernel32.QueryFullProcessImageNameW.argtypes = [
    wintypes.HANDLE,
    wintypes.DWORD,
    wintypes.LPWSTR,
    ctypes.POINTER(wintypes.DWORD),
]
kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
kernel32.CloseHandle.restype = wintypes.BOOL

user32.GetForegroundWindow.argtypes = []
user32.GetForegroundWindow.restype = wintypes.HWND
user32.SetForegroundWindow.argtypes = [wintypes.HWND]
user32.SetForegroundWindow.restype = wintypes.BOOL
user32.BringWindowToTop.argtypes = [wintypes.HWND]
user32.BringWindowToTop.restype = wintypes.BOOL
user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
user32.ShowWindow.restype = wintypes.BOOL
user32.IsWindow.argtypes = [wintypes.HWND]
user32.IsWindow.restype = wintypes.BOOL
user32.IsWindowVisible.argtypes = [wintypes.HWND]
user32.IsWindowVisible.restype = wintypes.BOOL
user32.IsIconic.argtypes = [wintypes.HWND]
user32.IsIconic.restype = wintypes.BOOL
user32.GetWindow.argtypes = [wintypes.HWND, wintypes.UINT]
user32.GetWindow.restype = wintypes.HWND
user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
user32.GetWindowTextLengthW.restype = ctypes.c_int
user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
user32.GetWindowTextW.restype = ctypes.c_int
user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
user32.GetClassNameW.restype = ctypes.c_int
user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
user32.GetWindowThreadProcessId.restype = wintypes.DWORD
user32.AttachThreadInput.argtypes = [wintypes.DWORD, wintypes.DWORD, wintypes.BOOL]
user32.AttachThreadInput.restype = wintypes.BOOL
user32.EnumWindows.argtypes = [WNDENUMPROC, wintypes.LPARAM]
user32.EnumWindows.restype = wintypes.BOOL
user32.SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(INPUT), ctypes.c_int]
user32.SendInput.restype = wintypes.UINT

shell32.ShellExecuteW.argtypes = [
    wintypes.HWND,
    wintypes.LPCWSTR,
    wintypes.LPCWSTR,
    wintypes.LPCWSTR,
    wintypes.LPCWSTR,
    ctypes.c_int,
]
shell32.ShellExecuteW.restype = wintypes.HINSTANCE


# ---------------------------------------------------------------------------
# Нормализация фраз и загрузка commands.json
# ---------------------------------------------------------------------------
DEFAULT_APPDATA = Path(os.environ.get("APPDATA") or (Path.home() / "AppData" / "Roaming"))
DEFAULT_LOCAL_APPDATA = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))

DEFAULT_COMMANDS: dict = {
    "wake": ["запись"],
    "assistant_wake": ["помощник", "послушник", "ассистент", "джарвис"],
    "apps": {
        "chrome": {
            "exe": "chrome.exe",
            "launch": r"C:\Program Files\Google\Chrome\Application\chrome.exe",
            "phrases": ["открой хром", "открыть хром", "открой браузер", "открыть браузер", "открой гугл", "открыть гугл"],
        },
        "telegram": {
            "exe": "Telegram.exe",
            "launch": str(DEFAULT_APPDATA / "Telegram Desktop" / "Telegram.exe"),
            "phrases": [
                "открой телеграм", "открыть телеграм",
                "открой телеграмм", "открыть телеграмм",
                "открой телеграммы", "открыть телеграммы",
                "открой телегу", "открыть телегу",
            ],
        },
        "antigravity": {
            "exe": "Antigravity.exe",
            "launch": str(DEFAULT_LOCAL_APPDATA / "Programs" / "antigravity" / "Antigravity.exe"),
            "phrases": [
                "открой анти гравити", "открыть анти гравити",
                "открой антигравити", "открыть антигравити",
                "открой анти гравитация", "открой анти гравитацию",
                "открой анти графити", "открой агент", "открой редактор",
            ],
        },
    },
    "actions": {
        "window:alt_tab": [
            "альт таб", "альтабнись", "альт табнись", "альта боюсь", "альта бьюсь",
            "альта бис", "альта вниз", "альт ап", "альт аб", "переключись", "переключи окно",
            "переключи окна",
        ],
        "media:toggle": ["пауза", "паузу"],
        "media:play": ["запустить видео", "запусти видео", "включи видео", "продолжи видео"],
        "media:pause": ["остановить видео", "останови видео", "стоп видео"],
        "brightness:0": ["яркость на минимум", "яркость минимум", "минимальная яркость"],
        "brightness:100": ["яркость на максимум", "яркость максимум", "максимальная яркость"],
        "brightness:50": ["яркость на половину", "яркость половина", "яркость на пятьдесят", "яркость пятьдесят"],
        "bt:on": [
            "включи блютуз", "включить блютуз", "подключи блютуз", "подключить блютуз",
            "включи блютус", "включить блютус", "подключи блютус", "подключить блютус",
            "включи бт", "подключи бт",
            "включи плиту с", "подключи плиту с",
        ],
        "bt:off": [
            "выключи блютуз", "выключить блютуз", "отключи блютуз", "отключить блютуз",
            "выключи блютус", "выключить блютус", "отключи блютус", "отключить блютус",
            "выключи бт", "отключи бт",
            "выключи плиту с", "отключи плиту с",
        ],
        "headphones:connect": [
            "подключи наушники", "подключить наушники", "включи наушники", "включить наушники",
            "подключи уши", "подключить уши",
        ],
        "headphones:disconnect": [
            "отключи наушники", "отключить наушники", "выключи наушники", "выключить наушники",
            "отключи уши", "отключить уши",
        ],
    },
}


def normalize_token(token: str) -> str:
    return token.strip().lower().replace("ё", "е")


def normalize_phrase(phrase: str) -> tuple[str, ...]:
    parts = [normalize_token(p) for p in phrase.split() if p.strip()]
    return tuple(parts)


@dataclass
class CommandConfig:
    wake_words: frozenset[str] = field(default_factory=lambda: frozenset({"запись"}))
    assistant_wake_words: frozenset[str] = field(default_factory=lambda: frozenset(DEFAULT_COMMANDS["assistant_wake"]))
    apps: dict[str, dict] = field(default_factory=dict)
    phrase_map: dict[tuple[str, ...], str] = field(default_factory=dict)
    valid_prefixes: set[tuple[str, ...]] = field(default_factory=set)
    mtime: float = 0.0


def build_command_config(data: dict, mtime: float = 0.0) -> CommandConfig:
    phrase_map: dict[tuple[str, ...], str] = {}
    valid_prefixes: set[tuple[str, ...]] = set()

    def register(phrase: str, action_id: str) -> None:
        key = normalize_phrase(phrase)
        if not key:
            return
        phrase_map[key] = action_id
        for i in range(1, len(key)):
            valid_prefixes.add(key[:i])

    wake_list = data.get("wake", ["запись"])
    wake_words_set: set[str] = set()
    for w in wake_list:
        if isinstance(w, str) and w.strip():
            norm = normalize_phrase(w)
            if norm:
                wake_words_set.add(" ".join(norm))
                register(w, "wake")

    apps: dict[str, dict] = {}
    raw_apps = data.get("apps", {})
    if isinstance(raw_apps, dict):
        for app_id, spec in raw_apps.items():
            if not isinstance(spec, dict):
                continue
            exe = str(spec.get("exe", "")).strip()
            launch = str(spec.get("launch", "")).strip()
            phrases = spec.get("phrases", [])
            if exe:
                apps[app_id] = {"exe": exe, "launch": launch, "phrases": phrases}
                for p in phrases:
                    if isinstance(p, str):
                        register(p, f"app:{app_id}")

    raw_actions = data.get("actions", {})
    if isinstance(raw_actions, dict):
        for action_id, phrases in raw_actions.items():
            if not isinstance(phrases, list):
                continue
            for p in phrases:
                if isinstance(p, str):
                    register(p, str(action_id))

    if not wake_words_set:
        wake_words_set.add("запись")
        register("запись", "wake")

    assistant_wake_list = data.get("assistant_wake", DEFAULT_COMMANDS["assistant_wake"])
    assistant_wake_set: set[str] = set()
    if isinstance(assistant_wake_list, list):
        for w in assistant_wake_list:
            if isinstance(w, str) and w.strip():
                norm = normalize_phrase(w)
                if norm:
                    assistant_wake_set.add(" ".join(norm))
                    register(w, "assistant:listen")

    return CommandConfig(
        wake_words=frozenset(wake_words_set),
        assistant_wake_words=frozenset(assistant_wake_set),
        apps=apps,
        phrase_map=phrase_map,
        valid_prefixes=valid_prefixes,
        mtime=mtime,
    )


def load_commands(path: Path = COMMANDS_FILE, *, fallback: CommandConfig | None = None) -> tuple[CommandConfig, bool]:
    """Загружает commands.json. Возвращает (config, ok)."""
    path = Path(path)
    if not path.exists():
        if fallback is not None:
            return fallback, False
        try:
            path.write_text(json.dumps(DEFAULT_COMMANDS, ensure_ascii=False, indent=2), encoding="utf-8")
        except OSError as exc:
            logger.warning("Не удалось создать %s: %s", path, exc)
        return build_command_config(DEFAULT_COMMANDS, 0.0), False

    try:
        mtime = path.stat().st_mtime
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("Корневой JSON должен быть объектом")
        cfg = build_command_config(data, mtime=mtime)
        logger.info(
            "Загружены команды из %s (фраз: %d, префиксов: %d, приложений: %d)",
            path.name,
            len(cfg.phrase_map),
            len(cfg.valid_prefixes),
            len(cfg.apps),
        )
        return cfg, True
    except Exception as exc:
        if fallback is not None:
            logger.warning("Ошибка чтения %s (%s), оставлен прежний конфиг", path, exc)
            return fallback, False
        logger.warning("Ошибка чтения %s (%s), используются значения по умолчанию", path, exc)
        return build_command_config(DEFAULT_COMMANDS, 0.0), False


class CommandStore:
    """Общее потокобезопасное хранилище команд с защитой от спама при битом JSON."""

    def __init__(self, path: Path = COMMANDS_FILE) -> None:
        self._path = Path(path)
        self._lock = threading.Lock()
        cfg, ok = load_commands(self._path)
        self._config = cfg
        self._last_seen_mtime: float = cfg.mtime
        if not ok and self._path.exists():
            try:
                self._last_seen_mtime = self._path.stat().st_mtime
            except OSError:
                pass

    @property
    def path(self) -> Path:
        return self._path

    @property
    def config(self) -> CommandConfig:
        with self._lock:
            return self._config

    def reload_if_changed(self) -> bool:
        with self._lock:
            try:
                if not self._path.exists():
                    return False
                mtime = self._path.stat().st_mtime
            except OSError:
                return False
            if mtime == self._last_seen_mtime:
                return False
            self._last_seen_mtime = mtime
            new_cfg, ok = load_commands(self._path, fallback=self._config)
            if ok:
                self._config = new_cfg
            return ok


def open_file_in_editor(path: Path) -> None:
    path = Path(path)
    npp = Path(r"C:\Program Files\Notepad++\notepad++.exe")
    if npp.exists():
        shell32.ShellExecuteW(None, "open", str(npp), f'"{path}"', None, SW_SHOWNORMAL)
    else:
        shell32.ShellExecuteW(None, "open", str(path), None, str(path.parent), SW_SHOWNORMAL)


# ---------------------------------------------------------------------------
# Win32 работа с окнами и историей фокуса
# ---------------------------------------------------------------------------
def get_window_class(hwnd: int) -> str:
    buf = ctypes.create_unicode_buffer(256)
    n = user32.GetClassNameW(hwnd, buf, 256)
    return buf.value if n > 0 else ""


def get_window_title(hwnd: int) -> str:
    length = user32.GetWindowTextLengthW(hwnd)
    if length <= 0:
        return ""
    buf = ctypes.create_unicode_buffer(length + 1)
    n = user32.GetWindowTextW(hwnd, buf, length + 1)
    return buf.value if n > 0 else ""


def get_window_exe_name(hwnd: int) -> str:
    pid = wintypes.DWORD(0)
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    if not pid.value:
        return ""
    hproc = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid.value)
    if not hproc:
        return ""
    try:
        buf = ctypes.create_unicode_buffer(512)
        size = wintypes.DWORD(512)
        if kernel32.QueryFullProcessImageNameW(hproc, 0, buf, ctypes.byref(size)):
            return os.path.basename(buf.value).lower()
        return ""
    finally:
        kernel32.CloseHandle(hproc)


def is_valid_target_window(hwnd: int, extra_ignored: Iterable[str] = ()) -> bool:
    if not hwnd or not user32.IsWindow(hwnd) or not user32.IsWindowVisible(hwnd):
        return False
    cls = get_window_class(hwnd)
    if not cls or cls in IGNORED_CLASSES or cls in extra_ignored:
        return False
    if get_window_exe_name(hwnd) == "handy.exe":
        return False
    return True


def is_top_level_app_window(hwnd: int, extra_ignored: Iterable[str] = ()) -> bool:
    if not is_valid_target_window(hwnd, extra_ignored=extra_ignored):
        return False
    if user32.GetWindow(hwnd, GW_OWNER):
        return False
    if user32.GetWindowTextLengthW(hwnd) <= 0:
        return False
    return True


def enumerate_top_level_windows(extra_ignored: Iterable[str] = ()) -> list[int]:
    result: list[int] = []

    def _cb(hwnd: int, _lparam: int) -> bool:
        if is_top_level_app_window(hwnd, extra_ignored=extra_ignored):
            result.append(int(hwnd))
        return True

    user32.EnumWindows(WNDENUMPROC(_cb), 0)
    return result


def find_app_windows(exe_name: str, extra_ignored: Iterable[str] = ()) -> list[int]:
    target = exe_name.lower()
    matched: list[int] = []

    def _cb(hwnd: int, _lparam: int) -> bool:
        if not user32.IsWindowVisible(hwnd):
            return True
        if user32.GetWindow(hwnd, GW_OWNER):
            return True
        if user32.GetWindowTextLengthW(hwnd) <= 0:
            return True
        cls = get_window_class(hwnd)
        if not cls or cls in IGNORED_CLASSES or cls in extra_ignored:
            return True
        if get_window_exe_name(hwnd) == target:
            matched.append(int(hwnd))
        return True

    user32.EnumWindows(WNDENUMPROC(_cb), 0)
    return matched


def bring_to_foreground(hwnd: int, allow_iconic: bool = True) -> bool:
    """Выводит окно на передний план. SW_RESTORE вызывается только если окно свёрнуто (IsIconic)."""
    if not hwnd or not user32.IsWindow(hwnd) or not user32.IsWindowVisible(hwnd):
        return False
    is_iconic = bool(user32.IsIconic(hwnd))
    if is_iconic and not allow_iconic:
        return False
    if is_iconic:
        user32.ShowWindow(hwnd, SW_RESTORE)

    cur_fg = user32.GetForegroundWindow()
    if cur_fg == hwnd:
        return True

    if user32.SetForegroundWindow(hwnd):
        return True

    # Резервный путь через AttachThreadInput
    my_tid = kernel32.GetCurrentThreadId()
    target_tid = user32.GetWindowThreadProcessId(hwnd, None)
    fg_tid = user32.GetWindowThreadProcessId(cur_fg, None) if cur_fg else 0
    attached_fg = False
    attached_target = False
    try:
        if fg_tid and fg_tid != my_tid:
            attached_fg = bool(user32.AttachThreadInput(my_tid, fg_tid, True))
        if target_tid and target_tid != my_tid:
            attached_target = bool(user32.AttachThreadInput(my_tid, target_tid, True))
        user32.BringWindowToTop(hwnd)
        return bool(user32.SetForegroundWindow(hwnd))
    finally:
        if attached_target:
            user32.AttachThreadInput(my_tid, target_tid, False)
        if attached_fg:
            user32.AttachThreadInput(my_tid, fg_tid, False)


def _send_vk_combo(vks: list[int]) -> None:
    inputs = (INPUT * (len(vks) * 2))()
    idx = 0
    for vk in vks:
        inputs[idx].type = INPUT_KEYBOARD
        inputs[idx].u.ki.wVk = vk
        inputs[idx].u.ki.dwFlags = 0
        idx += 1
    for vk in reversed(vks):
        inputs[idx].type = INPUT_KEYBOARD
        inputs[idx].u.ki.wVk = vk
        inputs[idx].u.ki.dwFlags = KEYEVENTF_KEYUP
        idx += 1
    user32.SendInput(len(inputs), inputs, ctypes.sizeof(INPUT))


class WindowHistory:
    """Потокобезопасный список последних активных окон (от свежего к старому)."""

    def __init__(self, extra_ignored: Iterable[str] = (), max_items: int = 15) -> None:
        self._lock = threading.Lock()
        self._extra_ignored = frozenset(extra_ignored)
        self._max_items = max_items
        self._history: list[int] = []

    def seed_from_zorder(self) -> None:
        windows = enumerate_top_level_windows(self._extra_ignored)
        with self._lock:
            merged: list[int] = []
            for hwnd in self._history:
                if hwnd not in merged and is_top_level_app_window(hwnd, self._extra_ignored):
                    merged.append(hwnd)
            for hwnd in windows:
                if hwnd not in merged:
                    merged.append(hwnd)
            self._history = merged[: self._max_items]

    def record(self, hwnd: int) -> None:
        if not hwnd or not is_top_level_app_window(hwnd, self._extra_ignored):
            return
        with self._lock:
            if hwnd in self._history:
                self._history.remove(hwnd)
            self._history.insert(0, int(hwnd))
            if len(self._history) > self._max_items:
                self._history = self._history[: self._max_items]

    def last_valid(self, exclude_hwnd: int = 0, allow_iconic: bool = False) -> int:
        with self._lock:
            snapshot = list(self._history)
        for hwnd in snapshot:
            if hwnd == exclude_hwnd:
                continue
            if not is_top_level_app_window(hwnd, self._extra_ignored):
                continue
            if not allow_iconic and user32.IsIconic(hwnd):
                continue
            return hwnd
        return 0

    def prefer_recent(self, candidates: list[int]) -> int:
        if not candidates:
            return 0
        if len(candidates) == 1:
            return candidates[0]
        with self._lock:
            order = {hwnd: idx for idx, hwnd in enumerate(self._history)}
        return min(candidates, key=lambda h: order.get(h, 10_000))


# ---------------------------------------------------------------------------
# Медиа (WinRT SMTC с fallback на VK_MEDIA_PLAY_PAUSE) и яркость
# ---------------------------------------------------------------------------
async def _smtc_action_async(mode: str) -> str:
    from winrt.windows.media.control import GlobalSystemMediaTransportControlsSessionManager as SMTC

    mgr = await SMTC.request_async()
    sess = mgr.get_current_session()
    if sess is None:
        sessions = list(mgr.get_sessions())
        sess = sessions[0] if sessions else None
    if sess is None:
        return "no_session"

    info = sess.get_playback_info()
    status = int(info.playback_status) if info is not None else -1

    if mode == "play":
        if status == SMTC_STATUS_PLAYING:
            return "already_playing"
        return "played" if bool(await sess.try_play_async()) else "failed"
    if mode == "pause":
        if status == SMTC_STATUS_PAUSED:
            return "already_paused"
        return "paused" if bool(await sess.try_pause_async()) else "failed"
    return "toggled" if bool(await sess.try_toggle_play_pause_async()) else "failed"


def execute_media_action(mode: str) -> bool:
    try:
        result = asyncio.run(_smtc_action_async(mode))
        logger.info("Медиа '%s' (SMTC): %s", mode, result)
        if result not in ("no_session", "failed"):
            return True
    except Exception as exc:
        logger.warning("SMTC '%s' недоступен (%s), fallback на VK_MEDIA_PLAY_PAUSE", mode, exc)

    _send_vk_combo([VK_MEDIA_PLAY_PAUSE])
    logger.info("Медиа '%s': отправлен VK_MEDIA_PLAY_PAUSE", mode)
    return True


def execute_brightness(level: int) -> bool:
    level = max(0, min(100, int(level)))
    try:
        import screen_brightness_control as sbc

        sbc.set_brightness(level, display=0)
        logger.info("Яркость установлена на %d%%", level)
        return True
    except Exception as exc:
        logger.warning("Не удалось изменить яркость на %d%%: %s", level, exc)
        return False


def minimize_active_window() -> bool:
    hwnd = user32.GetForegroundWindow()
    if not hwnd or not is_valid_target_window(hwnd):
        return False
    user32.ShowWindow(hwnd, SW_MINIMIZE)
    logger.info("Свёрнуто окно hwnd=%s", hwnd)
    return True


def volume_control(action: str, steps: int = 4) -> bool:
    act = action.strip().lower()
    if act == "mute":
        _send_vk_combo([VK_VOLUME_MUTE])
        logger.info("Громкость: mute toggle")
        return True
    vk = VK_VOLUME_UP if act == "up" else (VK_VOLUME_DOWN if act == "down" else 0)
    if not vk:
        return False
    count = max(1, min(15, int(steps or 4)))
    for _ in range(count):
        _send_vk_combo([vk])
        time.sleep(0.02)
    logger.info("Громкость: %s x%d", act, count)
    return True


def media_next_prev(direction: str) -> bool:
    if direction == "next":
        vk = VK_MEDIA_NEXT_TRACK
    elif direction == "prev":
        vk = VK_MEDIA_PREV_TRACK
    else:
        return False
    _send_vk_combo([vk])
    logger.info("Медиа: %s", direction)
    return True


def open_url(url: str) -> bool:
    u = str(url or "").strip()
    if not (u.startswith("http://") or u.startswith("https://")):
        logger.warning("Отклонён небезопасный URL: %r", u[:80])
        return False
    res = shell32.ShellExecuteW(None, "open", u, None, None, SW_SHOWNORMAL)
    ok = bool(res and int(res) > 32)
    logger.info("Открытие URL %s -> %s", u[:80], ok)
    return ok


def find_window_by_query(query: str, extra_ignored: Iterable[str] = ()) -> bool:
    q = str(query or "").strip().lower()
    if not q:
        return False
    for hwnd in enumerate_top_level_windows(extra_ignored):
        title = get_window_title(hwnd).lower()
        exe = get_window_exe_name(hwnd)
        if q in title or q in exe:
            return bring_to_foreground(hwnd, allow_iconic=True)
    return False


def execute_bluetooth_action(
    cmd: str,
    host: str = BT_IPC_HOST,
    port: int = BT_IPC_PORT,
    timeout: float = BT_IPC_TIMEOUT_SEC,
) -> bool:
    if not BT_IPC_ENABLED or port <= 0:
        logger.info("Bluetooth IPC adapter disabled; skipping '%s'", cmd)
        return False
    try:
        with socket.create_connection((host, port), timeout=timeout) as sock:
            sock.settimeout(timeout)
            sock.sendall((cmd + "\n").encode("utf-8"))
            buf = b""
            while b"\n" not in buf and len(buf) < 4096:
                chunk = sock.recv(4096 - len(buf))
                if not chunk:
                    break
                buf += chunk
        raw = buf.split(b"\n", 1)[0].decode("utf-8", errors="ignore").strip()
        resp = json.loads(raw)
        if isinstance(resp, dict) and resp.get("ok"):
            logger.info("Bluetooth IPC '%s' -> ok (%s)", cmd, resp)
            return True
        logger.warning("Bluetooth IPC '%s' -> отказ (%s)", cmd, resp)
        return False
    except (OSError, json.JSONDecodeError) as exc:
        logger.warning("Bluetooth IPC не отвечает на %s:%d (%s)", host, port, exc)
        return False


# ---------------------------------------------------------------------------
# Исполнитель команд ПК
# ---------------------------------------------------------------------------
class PCCommandExecutor:
    def __init__(
        self,
        window_history: WindowHistory,
        commands_path: Path = COMMANDS_FILE,
        extra_ignored: Iterable[str] = (),
        command_store: CommandStore | None = None,
    ) -> None:
        self._history = window_history
        self._store = command_store if command_store is not None else CommandStore(commands_path)
        self._extra_ignored = frozenset(extra_ignored)

    def reload_if_changed(self) -> None:
        self._store.reload_if_changed()

    def open_or_focus_app(self, app_id: str) -> bool:
        self.reload_if_changed()
        spec = self._store.config.apps.get(app_id)
        if not spec:
            logger.warning("Неизвестное приложение '%s'", app_id)
            return False

        exe = spec.get("exe", "")
        launch = spec.get("launch", "")
        candidates = find_app_windows(exe, self._extra_ignored) if exe else []
        if candidates:
            target = self._history.prefer_recent(candidates)
            cur_fg = user32.GetForegroundWindow()
            if cur_fg == target:
                logger.info("Приложение '%s' уже в фокусе (hwnd=%s)", app_id, target)
                return True
            ok = bring_to_foreground(target, allow_iconic=True)
            if ok:
                self._history.record(target)
            logger.info("Фокус на '%s' (hwnd=%s, ok=%s)", app_id, target, ok)
            return ok

        if not launch:
            logger.warning("Для '%s' не найдено окно и не задан путь запуска", app_id)
            return False
        work_dir = str(Path(launch).parent) if os.path.sep in launch else None
        res = shell32.ShellExecuteW(None, "open", launch, None, work_dir, SW_SHOWNORMAL)
        ok = bool(res and int(res) > 32)
        logger.info("Запуск '%s' (%s): res=%s ok=%s", app_id, launch, res, ok)
        return ok

    def switch_previous_window(self) -> bool:
        cur_fg = user32.GetForegroundWindow()
        target = self._history.last_valid(exclude_hwnd=cur_fg, allow_iconic=True)
        if not target:
            self._history.seed_from_zorder()
            target = self._history.last_valid(exclude_hwnd=cur_fg, allow_iconic=True)
        if target:
            ok = bring_to_foreground(target, allow_iconic=True)
            if ok:
                self._history.record(target)
            logger.info("Alt+Tab на окно hwnd=%s '%s' (ok=%s)", target, get_window_title(target)[:50], ok)
            return ok
        _send_vk_combo([VK_MENU, VK_TAB])
        logger.info("Alt+Tab fallback через SendInput")
        return True

    def execute(self, action_id: str, phrase: str = "") -> bool:
        t0 = time.monotonic()
        try:
            if action_id.startswith("app:"):
                ok = self.open_or_focus_app(action_id[4:])
            elif action_id == "window:alt_tab":
                ok = self.switch_previous_window()
            elif action_id.startswith("media:"):
                ok = execute_media_action(action_id[6:])
            elif action_id.startswith("brightness:"):
                ok = execute_brightness(int(action_id[11:]))
            elif action_id in _BT_ACTION_MAP:
                ok = execute_bluetooth_action(_BT_ACTION_MAP[action_id])
            else:
                logger.warning("Неизвестная команда '%s' (phrase='%s')", action_id, phrase)
                return False
            logger.info("Выполнено %s ('%s') за %.0f мс -> %s", action_id, phrase, (time.monotonic() - t0) * 1000, ok)
            return ok
        except Exception:
            logger.exception("Ошибка выполнения команды '%s' ('%s')", action_id, phrase)
            return False
