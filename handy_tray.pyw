"""Handy Tray — иконка в системном трее для запуска и остановки диктовки Handy кликом мыши.

Управление:
  - ЛКМ по иконке: вернуть фокус последнему активному окну и переключить запись Handy
    (--toggle-transcription).
  - СКМ по иконке: отменить текущую запись (--cancel).
  - ПКМ по иконке: контекстное меню (Начать/Остановить, Отменить, Настройки Handy, Выход).
"""
from __future__ import annotations

import ctypes
from ctypes import wintypes
import json
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import subprocess
import sys
import threading
import time

from osd_overlay import OsdOverlay
from pc_commands import (
    COMMANDS_FILE,
    CommandStore,
    PCCommandExecutor,
    WindowHistory,
    bring_to_foreground,
    is_valid_target_window,
    open_file_in_editor,
)
from voice_assistant import VoiceAssistant
from voice_trigger import VoiceTrigger

# ---------------------------------------------------------------------------
# Конфигурация и пути
# ---------------------------------------------------------------------------
APP_DIR = Path(__file__).resolve().parent
ICONS_DIR = APP_DIR / "icons"
LOG_FILE = APP_DIR / "handy_tray.log"
CONFIG_FILE = APP_DIR / "config.json"

LOCAL_APPDATA = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
HANDY_EXE = LOCAL_APPDATA / "Handy" / "handy.exe"
HANDY_LOG = LOCAL_APPDATA / "com.pais.handy" / "logs" / "handy.log"
AUTO_ENTER_FLAG = LOCAL_APPDATA / "HandyTray" / "auto_enter.flag"

MUTEX_NAME = "Local\\HandyTrayToggleSingleInstanceMutex"
WINDOW_CLASS = "HandyTrayToggleMsgWindow"

DEBOUNCE_SEC = 0.25
FOCUS_SETTLE_SEC = 0.035
POLL_INTERVAL_MS = 100
TRANSCRIBING_WATCHDOG_SEC = 45.0

TIPS = {
    "idle": "Handy: нажми для записи (СКМ — отмена)",
    "recording": "Handy: идёт запись — нажми чтобы остановить",
    "transcribing": "Handy: распознавание речи...",
}

# ---------------------------------------------------------------------------
# Логирование
# ---------------------------------------------------------------------------
logger = logging.getLogger("handy_tray")
logger.setLevel(logging.INFO)
_handler = RotatingFileHandler(LOG_FILE, maxBytes=200_000, backupCount=1, encoding="utf-8")
_handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))
logger.addHandler(_handler)

# ---------------------------------------------------------------------------
# Win32 константы и типы
# ---------------------------------------------------------------------------
user32 = ctypes.windll.user32
kernel32 = ctypes.windll.kernel32
shell32 = ctypes.windll.shell32

LRESULT = ctypes.c_ssize_t
WPARAM = ctypes.c_size_t
LPARAM = ctypes.c_ssize_t

WM_DESTROY = 0x0002
WM_COMMAND = 0x0111
WM_TIMER = 0x0113
WM_APP = 0x8000
WM_TRAYICON = WM_APP + 1
WM_ENTER_SEND = WM_APP + 2

WH_KEYBOARD_LL = 13
WM_KEYDOWN = 0x0100
WM_KEYUP = 0x0101
WM_SYSKEYDOWN = 0x0104
WM_SYSKEYUP = 0x0105
VK_RETURN = 0x0D
VK_SHIFT = 0x10
VK_CONTROL = 0x11
VK_MENU = 0x12
VK_LWIN = 0x5B
VK_RWIN = 0x5C
LLKHF_INJECTED = 0x00000010

WM_LBUTTONUP = 0x0202
WM_RBUTTONUP = 0x0205
WM_MBUTTONUP = 0x0208
WM_NULL = 0x0000

NIM_ADD = 0x00000000
NIM_MODIFY = 0x00000001
NIM_DELETE = 0x00000002

NIF_MESSAGE = 0x00000001
NIF_ICON = 0x00000002
NIF_TIP = 0x00000004

IMAGE_ICON = 1
LR_LOADFROMFILE = 0x00000010
LR_DEFAULTSIZE = 0x00000040

MF_STRING = 0x00000000
MF_GRAYED = 0x00000001
MF_CHECKED = 0x00000008
MF_SEPARATOR = 0x00000800
TPM_RIGHTBUTTON = 0x0002
TPM_BOTTOMALIGN = 0x0020

EVENT_SYSTEM_FOREGROUND = 0x0003
WINEVENT_OUTOFCONTEXT = 0x0000
WINEVENT_SKIPOWNPROCESS = 0x0002

ERROR_ALREADY_EXISTS = 183

ID_MENU_TOGGLE = 1001
ID_MENU_CANCEL = 1002
ID_MENU_OPEN_HANDY = 1003
ID_MENU_EXIT = 1004
ID_MENU_VOICE_TOGGLE = 1005
ID_MENU_OPEN_COMMANDS = 1006
ID_MENU_CANCEL_ASSISTANT = 1007

TIMER_POLL_LOG = 1

WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wintypes.HWND, wintypes.UINT, WPARAM, LPARAM)
LOWLEVELKEYBOARDPROC = ctypes.WINFUNCTYPE(LRESULT, ctypes.c_int, WPARAM, LPARAM)
WINEVENTPROC = ctypes.WINFUNCTYPE(
    None,
    wintypes.HANDLE,
    wintypes.DWORD,
    wintypes.HWND,
    wintypes.LONG,
    wintypes.LONG,
    wintypes.DWORD,
    wintypes.DWORD,
)


class KBDLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [
        ("vkCode", wintypes.DWORD),
        ("scanCode", wintypes.DWORD),
        ("flags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class WNDCLASSEXW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.UINT),
        ("style", wintypes.UINT),
        ("lpfnWndProc", WNDPROC),
        ("cbClsExtra", ctypes.c_int),
        ("cbWndExtra", ctypes.c_int),
        ("hInstance", wintypes.HINSTANCE),
        ("hIcon", wintypes.HICON),
        ("hCursor", wintypes.HANDLE),
        ("hbrBackground", wintypes.HBRUSH),
        ("lpszMenuName", wintypes.LPCWSTR),
        ("lpszClassName", wintypes.LPCWSTR),
        ("hIconSm", wintypes.HICON),
    ]


class NOTIFYICONDATAW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("hWnd", wintypes.HWND),
        ("uID", wintypes.UINT),
        ("uFlags", wintypes.UINT),
        ("uCallbackMessage", wintypes.UINT),
        ("hIcon", wintypes.HICON),
        ("szTip", ctypes.c_wchar * 128),
        ("dwState", wintypes.DWORD),
        ("dwStateMask", wintypes.DWORD),
        ("szInfo", ctypes.c_wchar * 256),
        ("uTimeoutOrVersion", wintypes.UINT),
        ("szInfoTitle", ctypes.c_wchar * 64),
        ("dwInfoFlags", wintypes.DWORD),
        ("guidItem", ctypes.c_byte * 16),
        ("hBalloonIcon", wintypes.HICON),
    ]


# Сигнатуры Win32 API
kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
kernel32.GetModuleHandleW.restype = wintypes.HMODULE
kernel32.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
kernel32.CreateMutexW.restype = wintypes.HANDLE
kernel32.GetLastError.argtypes = []
kernel32.GetLastError.restype = wintypes.DWORD

user32.RegisterClassExW.argtypes = [ctypes.POINTER(WNDCLASSEXW)]
user32.RegisterClassExW.restype = wintypes.ATOM
user32.CreateWindowExW.argtypes = [
    wintypes.DWORD,
    wintypes.LPCWSTR,
    wintypes.LPCWSTR,
    wintypes.DWORD,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    wintypes.HWND,
    wintypes.HMENU,
    wintypes.HINSTANCE,
    wintypes.LPVOID,
]
user32.CreateWindowExW.restype = wintypes.HWND
user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, WPARAM, LPARAM]
user32.DefWindowProcW.restype = LRESULT
user32.DestroyWindow.argtypes = [wintypes.HWND]
user32.DestroyWindow.restype = wintypes.BOOL
user32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
user32.GetMessageW.restype = wintypes.BOOL
user32.TranslateMessage.argtypes = [ctypes.POINTER(wintypes.MSG)]
user32.TranslateMessage.restype = wintypes.BOOL
user32.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
user32.DispatchMessageW.restype = LRESULT
user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, WPARAM, LPARAM]
user32.PostMessageW.restype = wintypes.BOOL
user32.PostQuitMessage.argtypes = [ctypes.c_int]
user32.PostQuitMessage.restype = None
user32.RegisterWindowMessageW.argtypes = [wintypes.LPCWSTR]
user32.RegisterWindowMessageW.restype = wintypes.UINT
user32.SetTimer.argtypes = [wintypes.HWND, ctypes.c_size_t, wintypes.UINT, wintypes.LPVOID]
user32.SetTimer.restype = ctypes.c_size_t
user32.KillTimer.argtypes = [wintypes.HWND, ctypes.c_size_t]
user32.KillTimer.restype = wintypes.BOOL

user32.LoadImageW.argtypes = [
    wintypes.HINSTANCE,
    wintypes.LPCWSTR,
    wintypes.UINT,
    ctypes.c_int,
    ctypes.c_int,
    wintypes.UINT,
]
user32.LoadImageW.restype = wintypes.HANDLE
user32.DestroyIcon.argtypes = [wintypes.HICON]
user32.DestroyIcon.restype = wintypes.BOOL

user32.SetWinEventHook.argtypes = [
    wintypes.DWORD,
    wintypes.DWORD,
    wintypes.HMODULE,
    WINEVENTPROC,
    wintypes.DWORD,
    wintypes.DWORD,
    wintypes.DWORD,
]
user32.SetWinEventHook.restype = wintypes.HANDLE
user32.UnhookWinEvent.argtypes = [wintypes.HANDLE]
user32.UnhookWinEvent.restype = wintypes.BOOL

user32.SetWindowsHookExW.argtypes = [
    ctypes.c_int,
    LOWLEVELKEYBOARDPROC,
    wintypes.HINSTANCE,
    wintypes.DWORD,
]
user32.SetWindowsHookExW.restype = wintypes.HANDLE
user32.UnhookWindowsHookEx.argtypes = [wintypes.HANDLE]
user32.UnhookWindowsHookEx.restype = wintypes.BOOL
user32.CallNextHookEx.argtypes = [wintypes.HANDLE, ctypes.c_int, WPARAM, LPARAM]
user32.CallNextHookEx.restype = LRESULT
user32.GetAsyncKeyState.argtypes = [ctypes.c_int]
user32.GetAsyncKeyState.restype = ctypes.c_short

user32.GetForegroundWindow.argtypes = []
user32.GetForegroundWindow.restype = wintypes.HWND
user32.SetForegroundWindow.argtypes = [wintypes.HWND]
user32.SetForegroundWindow.restype = wintypes.BOOL

user32.CreatePopupMenu.argtypes = []
user32.CreatePopupMenu.restype = wintypes.HMENU
user32.AppendMenuW.argtypes = [wintypes.HMENU, wintypes.UINT, ctypes.c_size_t, wintypes.LPCWSTR]
user32.AppendMenuW.restype = wintypes.BOOL
user32.SetMenuDefaultItem.argtypes = [wintypes.HMENU, wintypes.UINT, wintypes.UINT]
user32.SetMenuDefaultItem.restype = wintypes.BOOL
user32.TrackPopupMenu.argtypes = [
    wintypes.HMENU,
    wintypes.UINT,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    wintypes.HWND,
    wintypes.LPVOID,
]
user32.TrackPopupMenu.restype = wintypes.BOOL
user32.DestroyMenu.argtypes = [wintypes.HMENU]
user32.DestroyMenu.restype = wintypes.BOOL
user32.GetCursorPos.argtypes = [ctypes.POINTER(wintypes.POINT)]
user32.GetCursorPos.restype = wintypes.BOOL

shell32.Shell_NotifyIconW.argtypes = [wintypes.DWORD, ctypes.POINTER(NOTIFYICONDATAW)]
shell32.Shell_NotifyIconW.restype = wintypes.BOOL


# ---------------------------------------------------------------------------
# Отслеживание состояния Handy по логу
# ---------------------------------------------------------------------------
class HandyLogWatcher:
    def __init__(self, log_path: Path):
        self.log_path = log_path
        self.offset = 0
        self.state = "idle"
        self._init_from_tail()

    def _parse_chunk(self, text: str) -> str | None:
        new_state = None
        for line in text.splitlines():
            if "tray_recording.png" in line:
                new_state = "recording"
            elif "tray_transcribing.png" in line:
                new_state = "transcribing"
            elif "tray_idle.png" in line or "returned to idle state" in line:
                new_state = "idle"
        return new_state

    def _init_from_tail(self) -> None:
        try:
            if not self.log_path.exists():
                return
            size = self.log_path.stat().st_size
            read_from = max(0, size - 32768)
            with self.log_path.open("rb") as f:
                f.seek(read_from)
                chunk = f.read()
            self.offset = size
            parsed = self._parse_chunk(chunk.decode("utf-8", errors="ignore"))
            if parsed:
                self.state = parsed
        except OSError as exc:
            logger.warning("Не удалось прочитать начальное состояние handy.log: %s", exc)

    def poll(self) -> str | None:
        """Возвращает новое состояние, если оно изменилось, иначе None."""
        try:
            if not self.log_path.exists():
                return None
            size = self.log_path.stat().st_size
            if size == self.offset:
                return None
            if size < self.offset:
                self.offset = 0
            with self.log_path.open("rb") as f:
                f.seek(self.offset)
                chunk = f.read()
            self.offset = size
            parsed = self._parse_chunk(chunk.decode("utf-8", errors="ignore"))
            if parsed and parsed != self.state:
                self.state = parsed
                return parsed
        except OSError:
            return None
        return None


# ---------------------------------------------------------------------------
# Основное приложение трея
# ---------------------------------------------------------------------------
class HandyTrayApp:
    def __init__(self) -> None:
        self.hinstance = kernel32.GetModuleHandleW(None)
        self.hwnd: int = 0
        self.hook: int = 0
        self.kbd_hook: int = 0
        self._enter_swallowed: bool = False
        self.taskbar_created_msg = user32.RegisterWindowMessageW("TaskbarCreated")

        self.icons: dict[str, int] = {}
        self.watcher = HandyLogWatcher(HANDY_LOG)
        self.state: str = self.watcher.state
        self._state_since: float = time.monotonic()

        self.command_store = CommandStore(COMMANDS_FILE)
        self.osd = OsdOverlay()
        self.window_history = WindowHistory(extra_ignored={WINDOW_CLASS})
        self.window_history.seed_from_zorder()
        self.pc_commands = PCCommandExecutor(
            self.window_history,
            commands_path=COMMANDS_FILE,
            extra_ignored={WINDOW_CLASS},
            command_store=self.command_store,
        )
        self.voice_assistant = VoiceAssistant(self.pc_commands, self.osd)

        self.last_target_hwnd: int = 0
        fg = user32.GetForegroundWindow()
        if is_valid_target_window(fg, extra_ignored={WINDOW_CLASS}):
            self.last_target_hwnd = fg
            self.window_history.record(fg)

        self._last_click_ts: float = 0.0
        self._action_lock = threading.Lock()
        self.voice_enabled: bool = self._load_voice_enabled()
        self.voice_trigger = VoiceTrigger(
            on_start=self._on_voice_start,
            on_stop=self._on_voice_stop,
            on_command=self._on_voice_command,
            on_assistant_audio=self.voice_assistant.handle_audio_async,
            on_assistant_state=self._on_assistant_state,
            enabled=self.voice_enabled,
            commands_path=COMMANDS_FILE,
            command_store=self.command_store,
        )

        # Держим ссылки на callback-функции, чтобы GC их не собрал
        self._wndproc_ref = WNDPROC(self._wnd_proc)
        self._event_cb_ref = WINEVENTPROC(self._on_foreground_change)
        self._kbd_hook_cb_ref = LOWLEVELKEYBOARDPROC(self._on_low_level_keyboard)

    def _load_voice_enabled(self) -> bool:
        try:
            if CONFIG_FILE.exists():
                data = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
                return bool(data.get("voice_control_enabled", True))
        except Exception as exc:
            logger.warning("Не удалось прочитать config.json: %s", exc)
        return True

    def _save_voice_enabled(self) -> None:
        try:
            CONFIG_FILE.write_text(
                json.dumps({"voice_control_enabled": self.voice_enabled}, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        except OSError as exc:
            logger.warning("Не удалось сохранить config.json: %s", exc)

    def _on_voice_start(self, word: str) -> None:
        if self.state != "idle":
            return
        logger.info("Старт записи по голосу ('%s')", word)
        self._run_handy_cli(["--toggle-transcription"], restore_target=False)

    def _on_voice_stop(self, word: str) -> None:
        if self.state != "recording":
            return
        logger.info("Остановка записи по голосу ('%s')", word)
        self._run_handy_cli(["--toggle-transcription"], restore_target=False)

    def _on_voice_command(self, action_id: str, phrase: str) -> None:
        def worker() -> None:
            self.pc_commands.execute(action_id, phrase)

        threading.Thread(target=worker, name=f"VoiceCmd-{action_id}", daemon=True).start()

    def _on_assistant_state(self, status: str) -> None:
        if status == "listening":
            self.osd.show("Слушаю...", "Скажите команду или вопрос · Esc – отмена", "listening", None)
        elif status == "timeout":
            self.osd.show("Не услышал команду", "", "info", 1800)
        elif status == "cancelled":
            self.osd.show("Отменено", "", "error", 1600)

    def _open_commands_file(self) -> None:
        open_file_in_editor(COMMANDS_FILE)

    def _toggle_voice_control(self) -> None:
        self.voice_enabled = not self.voice_enabled
        self.voice_trigger.set_enabled(self.voice_enabled)
        self._save_voice_enabled()
        self._update_tray_icon()

    def _load_icons(self) -> None:
        for state_name, fname in (
            ("idle", "mic_idle.ico"),
            ("recording", "mic_recording.ico"),
            ("transcribing", "mic_transcribing.ico"),
        ):
            path = ICONS_DIR / fname
            hicon = user32.LoadImageW(
                None,
                str(path),
                IMAGE_ICON,
                0,
                0,
                LR_LOADFROMFILE | LR_DEFAULTSIZE,
            )
            if not hicon:
                raise RuntimeError(f"Не удалось загрузить иконку {path}")
            self.icons[state_name] = hicon

    def _make_nid(self) -> NOTIFYICONDATAW:
        nid = NOTIFYICONDATAW()
        nid.cbSize = ctypes.sizeof(NOTIFYICONDATAW)
        nid.hWnd = self.hwnd
        nid.uID = 1
        nid.uFlags = NIF_MESSAGE | NIF_ICON | NIF_TIP
        nid.uCallbackMessage = WM_TRAYICON
        nid.hIcon = self.icons.get(self.state, self.icons["idle"])
        base_tip = TIPS.get(self.state, TIPS["idle"])
        voice_tag = " | голос: вкл" if self.voice_enabled else " | голос: выкл"
        nid.szTip = (base_tip + voice_tag)[:127]
        return nid

    def _add_tray_icon(self) -> None:
        nid = self._make_nid()
        ok = shell32.Shell_NotifyIconW(NIM_ADD, ctypes.byref(nid))
        if not ok:
            logger.error("Shell_NotifyIconW(NIM_ADD) вернул False")

    def _update_tray_icon(self) -> None:
        nid = self._make_nid()
        shell32.Shell_NotifyIconW(NIM_MODIFY, ctypes.byref(nid))

    def _remove_tray_icon(self) -> None:
        nid = NOTIFYICONDATAW()
        nid.cbSize = ctypes.sizeof(NOTIFYICONDATAW)
        nid.hWnd = self.hwnd
        nid.uID = 1
        shell32.Shell_NotifyIconW(NIM_DELETE, ctypes.byref(nid))

    def _on_foreground_change(
        self,
        hWinEventHook,
        event,
        hwnd,
        idObject,
        idChild,
        dwEventThread,
        dwmsEventTime,
    ) -> None:
        if is_valid_target_window(hwnd, extra_ignored={WINDOW_CLASS}):
            self.last_target_hwnd = hwnd
            self.window_history.record(hwnd)

    def _run_handy_cli(self, args: list[str], restore_target: bool = True) -> None:
        if not HANDY_EXE.exists():
            logger.error("Не найден handy.exe: %s", HANDY_EXE)
            return

        target = self.last_target_hwnd

        def worker() -> None:
            with self._action_lock:
                if restore_target and target:
                    ok = bring_to_foreground(target, allow_iconic=False)
                    if ok:
                        time.sleep(FOCUS_SETTLE_SEC)
                try:
                    proc = subprocess.Popen(
                        [str(HANDY_EXE), *args],
                        creationflags=subprocess.CREATE_NO_WINDOW,
                        close_fds=True,
                    )
                    if args:
                        try:
                            proc.wait(timeout=3.0)
                        except subprocess.TimeoutExpired:
                            pass
                except OSError as exc:
                    logger.error("Ошибка запуска handy.exe %s: %s", args, exc)

        threading.Thread(target=worker, daemon=True).start()

    def _trigger_toggle(self) -> None:
        now = time.monotonic()
        if now - self._last_click_ts < DEBOUNCE_SEC:
            return
        self._last_click_ts = now
        logger.info("Toggle кликом (state=%s, target_hwnd=%s)", self.state, self.last_target_hwnd)
        self._run_handy_cli(["--toggle-transcription"], restore_target=True)

    @staticmethod
    def _any_modifier_pressed() -> bool:
        for vk in (VK_CONTROL, VK_SHIFT, VK_MENU, VK_LWIN, VK_RWIN):
            if user32.GetAsyncKeyState(vk) & 0x8000:
                return True
        return False

    @staticmethod
    def _write_auto_enter_flag() -> None:
        try:
            AUTO_ENTER_FLAG.parent.mkdir(parents=True, exist_ok=True)
            AUTO_ENTER_FLAG.write_text(str(int(time.time() * 1000)), encoding="utf-8")
        except OSError as exc:
            logger.warning("Не удалось записать auto_enter.flag: %s", exc)

    @staticmethod
    def _clear_auto_enter_flag() -> None:
        try:
            AUTO_ENTER_FLAG.unlink(missing_ok=True)
        except OSError:
            pass

    def _on_low_level_keyboard(self, nCode: int, wParam: int, lParam: int) -> int:
        if nCode >= 0 and lParam:
            kb = ctypes.cast(lParam, ctypes.POINTER(KBDLLHOOKSTRUCT)).contents
            if kb.vkCode == VK_RETURN and (kb.flags & LLKHF_INJECTED) == 0:
                if wParam in (WM_KEYDOWN, WM_SYSKEYDOWN):
                    if self.state in ("recording", "transcribing") and not self._any_modifier_pressed():
                        if not self._enter_swallowed:
                            self._enter_swallowed = True
                            user32.PostMessageW(self.hwnd, WM_ENTER_SEND, 0, 0)
                        return 1
                elif wParam in (WM_KEYUP, WM_SYSKEYUP):
                    if self._enter_swallowed:
                        self._enter_swallowed = False
                        return 1
        return user32.CallNextHookEx(self.kbd_hook, nCode, wParam, lParam)

    def _handle_enter_send(self) -> None:
        if self.state == "recording":
            self._write_auto_enter_flag()
            logger.info("Остановка и отправка по Enter (state=recording)")
            self._run_handy_cli(["--toggle-transcription"], restore_target=False)
        elif self.state == "transcribing":
            self._write_auto_enter_flag()
            logger.info("Автоотправка по Enter во время распознавания (state=transcribing)")

    def _trigger_cancel(self) -> None:
        logger.info("Cancel кликом (state=%s)", self.state)
        self._clear_auto_enter_flag()
        self._run_handy_cli(["--cancel"], restore_target=True)

    def _open_handy_window(self) -> None:
        self._run_handy_cli([], restore_target=False)

    def _show_context_menu(self) -> None:
        menu = user32.CreatePopupMenu()
        if not menu:
            return
        try:
            toggle_label = "Остановить запись" if self.state == "recording" else "Начать запись"
            user32.AppendMenuW(menu, MF_STRING, ID_MENU_TOGGLE, toggle_label)
            user32.SetMenuDefaultItem(menu, ID_MENU_TOGGLE, 0)

            cancel_flags = MF_STRING if self.state in ("recording", "transcribing") else (MF_STRING | MF_GRAYED)
            user32.AppendMenuW(menu, cancel_flags, ID_MENU_CANCEL, "Отменить запись")
            user32.AppendMenuW(menu, MF_SEPARATOR, 0, None)
            voice_flags = MF_STRING | (MF_CHECKED if self.voice_enabled else 0)
            user32.AppendMenuW(
                menu,
                voice_flags,
                ID_MENU_VOICE_TOGGLE,
                "Голосовое управление (диктовка и команды ПК)",
            )
            user32.AppendMenuW(
                menu,
                MF_STRING,
                ID_MENU_OPEN_COMMANDS,
                "Настроить голосовые команды (commands.json)",
            )
            cancel_ai_flags = MF_STRING if self.voice_assistant.is_busy else (MF_STRING | MF_GRAYED)
            user32.AppendMenuW(
                menu,
                cancel_ai_flags,
                ID_MENU_CANCEL_ASSISTANT,
                "Остановить задачу ассистента (Esc)",
            )
            user32.AppendMenuW(menu, MF_SEPARATOR, 0, None)
            user32.AppendMenuW(menu, MF_STRING, ID_MENU_OPEN_HANDY, "Открыть Handy")
            user32.AppendMenuW(menu, MF_SEPARATOR, 0, None)
            user32.AppendMenuW(menu, MF_STRING, ID_MENU_EXIT, "Выход")

            pt = wintypes.POINT()
            user32.GetCursorPos(ctypes.byref(pt))
            user32.SetForegroundWindow(self.hwnd)
            user32.TrackPopupMenu(menu, TPM_RIGHTBUTTON | TPM_BOTTOMALIGN, pt.x, pt.y, 0, self.hwnd, None)
            user32.PostMessageW(self.hwnd, WM_NULL, 0, 0)
        finally:
            user32.DestroyMenu(menu)

    def _wnd_proc(self, hwnd, msg, wparam, lparam):
        if msg == WM_TRAYICON:
            if lparam == WM_LBUTTONUP:
                self._trigger_toggle()
                return 0
            if lparam == WM_MBUTTONUP:
                self._trigger_cancel()
                return 0
            if lparam == WM_RBUTTONUP:
                self._show_context_menu()
                return 0
        elif msg == WM_COMMAND:
            cmd = wparam & 0xFFFF
            if cmd == ID_MENU_TOGGLE:
                self._trigger_toggle()
            elif cmd == ID_MENU_CANCEL:
                self._trigger_cancel()
            elif cmd == ID_MENU_VOICE_TOGGLE:
                self._toggle_voice_control()
            elif cmd == ID_MENU_OPEN_COMMANDS:
                self._open_commands_file()
            elif cmd == ID_MENU_CANCEL_ASSISTANT:
                self.voice_assistant.cancel()
            elif cmd == ID_MENU_OPEN_HANDY:
                self._open_handy_window()
            elif cmd == ID_MENU_EXIT:
                user32.DestroyWindow(self.hwnd)
            return 0
        elif msg == WM_ENTER_SEND:
            self._handle_enter_send()
            return 0
        elif msg == WM_TIMER and wparam == TIMER_POLL_LOG:
            new_state = self.watcher.poll()
            if new_state and new_state != self.state:
                self.state = new_state
                self._state_since = time.monotonic()
                if new_state == "recording":
                    self._clear_auto_enter_flag()
                    self._enter_swallowed = False
                self.voice_trigger.set_state(new_state)
                self._update_tray_icon()
            elif (
                self.state == "transcribing"
                and (time.monotonic() - self._state_since) >= TRANSCRIBING_WATCHDOG_SEC
            ):
                logger.warning(
                    "Watchdog: состояние transcribing зависло >%.0f с, сброс в idle",
                    TRANSCRIBING_WATCHDOG_SEC,
                )
                self.state = "idle"
                self.watcher.state = "idle"
                self._state_since = time.monotonic()
                self.voice_trigger.set_state("idle")
                self._update_tray_icon()
            return 0
        elif msg == self.taskbar_created_msg and self.taskbar_created_msg != 0:
            self._add_tray_icon()
            return 0
        elif msg == WM_DESTROY:
            user32.KillTimer(self.hwnd, TIMER_POLL_LOG)
            self.voice_assistant.shutdown()
            self.voice_trigger.stop()
            self.osd.stop()
            self._remove_tray_icon()
            if self.hook:
                user32.UnhookWinEvent(self.hook)
                self.hook = 0
            if self.kbd_hook:
                user32.UnhookWindowsHookEx(self.kbd_hook)
                self.kbd_hook = 0
            for hicon in self.icons.values():
                user32.DestroyIcon(hicon)
            self.icons.clear()
            user32.PostQuitMessage(0)
            return 0

        return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

    def run(self) -> int:
        self._load_icons()

        wc = WNDCLASSEXW()
        wc.cbSize = ctypes.sizeof(WNDCLASSEXW)
        wc.lpfnWndProc = self._wndproc_ref
        wc.hInstance = self.hinstance
        wc.lpszClassName = WINDOW_CLASS
        if not user32.RegisterClassExW(ctypes.byref(wc)):
            raise RuntimeError(f"RegisterClassExW failed: {kernel32.GetLastError()}")

        self.hwnd = user32.CreateWindowExW(
            0,
            WINDOW_CLASS,
            "Handy Tray",
            0,
            0,
            0,
            0,
            0,
            0,
            0,
            self.hinstance,
            None,
        )
        if not self.hwnd:
            raise RuntimeError(f"CreateWindowExW failed: {kernel32.GetLastError()}")

        self.hook = user32.SetWinEventHook(
            EVENT_SYSTEM_FOREGROUND,
            EVENT_SYSTEM_FOREGROUND,
            0,
            self._event_cb_ref,
            0,
            0,
            WINEVENT_OUTOFCONTEXT | WINEVENT_SKIPOWNPROCESS,
        )
        self.kbd_hook = user32.SetWindowsHookExW(
            WH_KEYBOARD_LL,
            self._kbd_hook_cb_ref,
            None,
            0,
        )
        if not self.kbd_hook:
            logger.error("SetWindowsHookExW(WH_KEYBOARD_LL) failed: %s", kernel32.GetLastError())
        self._add_tray_icon()
        self.voice_trigger.set_state(self.state)
        self.voice_trigger.start()
        user32.SetTimer(self.hwnd, TIMER_POLL_LOG, POLL_INTERVAL_MS, None)
        logger.info("Handy Tray запущен (state=%s, voice=%s)", self.state, self.voice_enabled)

        msg = wintypes.MSG()
        while user32.GetMessageW(ctypes.byref(msg), 0, 0, 0) > 0:
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))
        logger.info("Handy Tray завершён")
        return 0


def _enable_dpi_awareness() -> None:
    try:
        ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
        return
    except Exception:
        pass
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        pass


def main() -> int:
    _enable_dpi_awareness()
    mutex = kernel32.CreateMutexW(None, False, MUTEX_NAME)
    if not mutex:
        return 1
    if kernel32.GetLastError() == ERROR_ALREADY_EXISTS:
        kernel32.CloseHandle(mutex)
        return 0

    try:
        app = HandyTrayApp()
        return app.run()
    except Exception:
        logger.exception("Критическая ошибка в Handy Tray")
        return 1
    finally:
        kernel32.CloseHandle(mutex)


if __name__ == "__main__":
    sys.exit(main())
