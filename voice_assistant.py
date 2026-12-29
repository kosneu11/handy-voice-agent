"""Умный голосовой ассистент: Gemini (thinking_level=LOW) роутер + Gemini Computer Use."""
from __future__ import annotations

import ctypes
import datetime
import json
import logging
import os
from pathlib import Path
import threading
import time
from typing import Any
from urllib.parse import quote_plus
import winsound

from computer_use_agent import CU_MODEL, ComputerUseRunner, VK_ESCAPE, _press_key_combo, _safe_int, type_unicode_text
from osd_overlay import OsdOverlay
from pc_commands import (
    PCCommandExecutor,
    bring_to_foreground,
    enumerate_top_level_windows,
    execute_bluetooth_action,
    execute_brightness,
    execute_media_action,
    find_window_by_query,
    get_window_exe_name,
    get_window_title,
    media_next_prev,
    minimize_active_window,
    open_url,
    user32 as pc_user32,
    volume_control,
)

logger = logging.getLogger("handy_tray.assistant")

LOCAL_APPDATA = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
SECRETS_FILE = LOCAL_APPDATA / "HandyTray" / "secrets.json"
ROUTER_MODEL = os.getenv("GEMINI_MODEL", "gemini-2.5-flash")

SYSTEM_PROMPT = (
    "Ты умный голосовой помощник для управления ноутбуком Windows 10. "
    "Пользователь говорит по-русски. Выполняй просьбы через доступные инструменты. "
    "Отвечай строго 'NOOP' ТОЛЬКО если в аудио абсолютная тишина без человеческой речи. "
    "На любые вопросы, расчёты и проверку связи ('100 минус 90', 'ты меня слышишь?') ВСЕГДА отвечай коротким текстом на русском (1–2 фразы) – ответ покажется в плашке на экране. "
    "Если пользователь просит написать/напечатать текст в текущем чате или поле ('напиши привет', 'введи ...') – вызывай type_text(text=..., press_enter=...). "
    "Если просят 'другой профиль Chrome', 'второе окно', 'окно с YouTube' или конкретное открытое окно – найди нужный НЕАКТИВНЫЙ hwnd в списке открытых окон и вызови focus_window(hwnd). "
    "Для простых действий (приложения, окна, яркость, громкость, медиа, Bluetooth, наушники, сайты, поиск, таймер, хоткеи) ВСЕГДА вызывай прямые инструменты (можно несколько сразу). "
    "Вызывай run_computer_use ТОЛЬКО если нужно кликать по кнопкам/элементам на экране или выполнить визуальную задачу, которую нельзя сделать прямыми инструментами. "
    "Отвечай коротко и понятно на русском."
)

_BUILTIN_APPS = {
    "проводник": "explorer.exe",
    "explorer": "explorer.exe",
    "блокнот": "notepad.exe",
    "notepad": "notepad.exe",
    "калькулятор": "calc.exe",
    "calc": "calc.exe",
    "терминал": "wt.exe",
    "настройки": "ms-settings:",
    "settings": "ms-settings:",
}


def load_gemini_api_key() -> str | None:
    env_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if env_key:
        return env_key
    try:
        if SECRETS_FILE.exists():
            data = json.loads(SECRETS_FILE.read_text(encoding="utf-8"))
            key = str(data.get("gemini_api_key", "")).strip()
            if key:
                return key
    except Exception as exc:
        logger.warning("Не удалось прочитать secrets.json: %s", exc)
    return None


def _tool_declarations() -> list[dict]:
    return [
        {
            "name": "open_app",
            "description": "Открыть или переключить фокус на приложение (Chrome, Telegram, Antigravity, проводник, блокнот, калькулятор, терминал, настройки). Если нужно конкретное из нескольких окон (например другой профиль Chrome) – используй focus_window(hwnd).",
            "parameters": {
                "type": "OBJECT",
                "properties": {"target": {"type": "STRING", "description": "Название приложения или окна"}},
                "required": ["target"],
            },
        },
        {
            "name": "focus_window",
            "description": "Переключить фокус на конкретное открытое окно по его hwnd из контекста (идеально для выбора нужного окна/профиля Chrome, Telegram, Antigravity).",
            "parameters": {
                "type": "OBJECT",
                "properties": {"hwnd": {"type": "INTEGER", "description": "Идентификатор hwnd окна из списка"}},
                "required": ["hwnd"],
            },
        },
        {
            "name": "type_text",
            "description": "Напечатать текст (включая кириллицу) в текущее активное поле ввода (например, написать сообщение в Telegram).",
            "parameters": {
                "type": "OBJECT",
                "properties": {
                    "text": {"type": "STRING", "description": "Текст для ввода"},
                    "press_enter": {"type": "BOOLEAN", "description": "Нажать Enter после ввода (по умолчанию false)"},
                },
                "required": ["text"],
            },
        },
        {
            "name": "press_hotkey",
            "description": "Нажать сочетание клавиш в активном окне (например Control+t, Control+w, Control+Tab, Alt+Left).",
            "parameters": {
                "type": "OBJECT",
                "properties": {"keys": {"type": "STRING", "description": "Комбинация клавиш"}},
                "required": ["keys"],
            },
        },
        {
            "name": "switch_window",
            "description": "Переключиться между двумя последними активными окнами (Alt+Tab).",
            "parameters": {"type": "OBJECT", "properties": {}},
        },
        {
            "name": "minimize_active_window",
            "description": "Свернуть текущее активное окно.",
            "parameters": {"type": "OBJECT", "properties": {}},
        },
        {
            "name": "set_brightness",
            "description": "Установить яркость экрана от 0 до 100 процентов.",
            "parameters": {
                "type": "OBJECT",
                "properties": {"level": {"type": "INTEGER", "description": "Яркость 0..100"}},
                "required": ["level"],
            },
        },
        {
            "name": "adjust_brightness",
            "description": "Изменить яркость экрана относительно текущей (например +20 или -20).",
            "parameters": {
                "type": "OBJECT",
                "properties": {"delta": {"type": "INTEGER", "description": "Смещение от -100 до +100"}},
                "required": ["delta"],
            },
        },
        {
            "name": "volume_control",
            "description": "Управление громкостью Windows: up (громче), down (тише), mute (выключить/включить звук).",
            "parameters": {
                "type": "OBJECT",
                "properties": {
                    "action": {"type": "STRING", "enum": ["up", "down", "mute"]},
                    "steps": {"type": "INTEGER", "description": "Количество шагов (1..15, по умолчанию 4)"},
                },
                "required": ["action"],
            },
        },
        {
            "name": "media_control",
            "description": "Управление видео/музыкой: play, pause, toggle, next, prev.",
            "parameters": {
                "type": "OBJECT",
                "properties": {"action": {"type": "STRING", "enum": ["play", "pause", "toggle", "next", "prev"]}},
                "required": ["action"],
            },
        },
        {
            "name": "bluetooth_control",
            "description": "Управление Bluetooth и наушниками JBL: bt_on, bt_off, hp_connect, hp_disconnect.",
            "parameters": {
                "type": "OBJECT",
                "properties": {"action": {"type": "STRING", "enum": ["bt_on", "bt_off", "hp_connect", "hp_disconnect"]}},
                "required": ["action"],
            },
        },
        {
            "name": "open_url",
            "description": "Открыть сайт по ссылке (http:// или https://) в браузере.",
            "parameters": {
                "type": "OBJECT",
                "properties": {"url": {"type": "STRING"}},
                "required": ["url"],
            },
        },
        {
            "name": "web_search",
            "description": "Найти что-то в Google или на YouTube.",
            "parameters": {
                "type": "OBJECT",
                "properties": {
                    "query": {"type": "STRING"},
                    "site": {"type": "STRING", "enum": ["google", "youtube"]},
                },
                "required": ["query"],
            },
        },
        {
            "name": "set_timer",
            "description": "Поставить таймер с уведомлением на экране и звуком.",
            "parameters": {
                "type": "OBJECT",
                "properties": {
                    "seconds": {"type": "INTEGER", "description": "Длительность в секундах"},
                    "label": {"type": "STRING", "description": "Короткое название таймера"},
                },
                "required": ["seconds"],
            },
        },
        {
            "name": "run_computer_use",
            "description": "Визуальный агент Gemini Helium Computer Use — кликает и печатает в реальных окнах Windows. Вызывать ТОЛЬКО если задачу нельзя решить прямыми инструментами.",
            "parameters": {
                "type": "OBJECT",
                "properties": {"task": {"type": "STRING", "description": "Понятная пошаговая цель для агента"}},
                "required": ["task"],
            },
        },
    ]


class VoiceAssistant:
    """Умный голосовой ассистент с прямыми инструментами и Computer Use."""

    def __init__(
        self,
        pc_executor: PCCommandExecutor,
        osd: OsdOverlay,
        router_model: str = ROUTER_MODEL,
        cu_model: str = CU_MODEL,
    ) -> None:
        self._pc = pc_executor
        self._osd = osd
        self._router_model = router_model
        self._cu_model = cu_model
        self._busy_lock = threading.Lock()
        self._cancel_event = threading.Event()
        self._client = None
        self._timers_lock = threading.Lock()
        self._timers: list[threading.Timer] = []
        self._cu_runner = ComputerUseRunner(
            client_factory=self._get_client,
            osd=self._osd,
            model=self._cu_model,
        )

    @property
    def is_busy(self) -> bool:
        return self._busy_lock.locked()

    def _get_client(self):
        if self._client is not None:
            return self._client
        key = load_gemini_api_key()
        if not key:
            raise RuntimeError("Не найден Gemini API ключ в secrets.json")
        from google import genai

        self._client = genai.Client(api_key=key)
        return self._client

    def cancel(self) -> None:
        self._cancel_event.set()
        self._cu_runner.cancel()
        if self.is_busy:
            self._osd.show("Останавливаю...", "Отмена задачи ассистента", "error", 1800)

    def shutdown(self) -> None:
        self.cancel()
        with self._timers_lock:
            timers = list(self._timers)
            self._timers.clear()
        for t in timers:
            try:
                t.cancel()
            except Exception:
                pass

    def _start_thinking_esc_watcher(self, stop_flag: threading.Event) -> None:
        u32 = ctypes.windll.user32
        u32.GetAsyncKeyState.argtypes = [ctypes.c_int]
        u32.GetAsyncKeyState.restype = ctypes.c_short

        def _watch() -> None:
            while not stop_flag.is_set() and not self._cancel_event.is_set():
                if u32.GetAsyncKeyState(VK_ESCAPE) & 0x8000:
                    logger.info("VoiceAssistant: нажата Esc в фазе thinking – отмена")
                    self.cancel()
                    return
                time.sleep(0.04)

        threading.Thread(target=_watch, name="AssistantEscWatch", daemon=True).start()

    def handle_audio_async(self, wav_bytes: bytes) -> None:
        if not wav_bytes:
            return
        if not self._busy_lock.acquire(blocking=False):
            self._osd.show("Ассистент занят", "Esc – остановить текущую задачу", "working", 2500)
            return

        def worker() -> None:
            try:
                self._process_wav(wav_bytes)
            except Exception as exc:
                logger.exception("Ошибка в VoiceAssistant")
                self._osd.show("Ошибка ассистента", str(exc)[:100], "error", 4500)
            finally:
                self._busy_lock.release()

        threading.Thread(target=worker, name="VoiceAssistantWorker", daemon=True).start()

    def _build_context_text(self) -> str:
        now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M")
        fg = pc_user32.GetForegroundWindow()
        lines = []
        for hwnd in enumerate_top_level_windows()[:10]:
            title = get_window_title(hwnd).strip()
            if not title:
                continue
            exe = get_window_exe_name(hwnd) or "?"
            tag = " [АКТИВНО]" if hwnd == fg else ""
            lines.append(f"hwnd={hwnd}{tag} ({exe}): {title[:70]}")
        wins_str = "\n".join(lines) if lines else "нет"
        return f"Сейчас {now_str}.\nОткрытые окна:\n{wins_str}"

    def _process_wav(self, wav_bytes: bytes) -> None:
        self._cancel_event.clear()
        self._osd.show("Думаю...", "Esc – отмена", "thinking", None)
        logger.info("Ассистент: отправка WAV %.1f КБ в %s", len(wav_bytes) / 1024.0, self._router_model)
        stop_watch = threading.Event()
        self._start_thinking_esc_watcher(stop_watch)
        try:
            client = self._get_client()
            from google.genai import types

            response = client.models.generate_content(
                model=self._router_model,
                contents=[
                    types.Part.from_text(text=self._build_context_text()),
                    types.Part.from_bytes(data=wav_bytes, mime_type="audio/wav"),
                ],
                config=types.GenerateContentConfig(
                    system_instruction=SYSTEM_PROMPT,
                    tools=[types.Tool(function_declarations=_tool_declarations())],
                    thinking_config=types.ThinkingConfig(thinking_level="LOW"),
                    temperature=0.1,
                ),
            )
        finally:
            stop_watch.set()

        if self._cancel_event.is_set():
            logger.info("VoiceAssistant: задача отменена после ответа роутера")
            self._osd.show("Отменено", "", "error", 1600)
            return

        self._handle_response(response)

    def _handle_response(self, response: Any) -> str:
        if self._cancel_event.is_set():
            self._osd.show("Отменено", "", "error", 1600)
            return "Отменено"

        fcalls = getattr(response, "function_calls", None) or []
        raw_text = (getattr(response, "text", None) or "").strip()
        fc_names = [str(getattr(fc, "name", "") or "") for fc in fcalls]
        logger.info("Ассистент ответ (%s): fcalls=%s text=%r", self._router_model, fc_names, raw_text[:200])

        if not fcalls:
            if not raw_text or raw_text.strip(".'\" \n").upper() == "NOOP":
                self._osd.show("Не расслышал", "Скажите команду чуть громче", "info", 1800)
                return "NOOP"
            dur = max(6000, min(10000, len(raw_text) * 70))
            self._osd.show(raw_text[:240], "Ответ ассистента · клик чтобы закрыть", "success", dur)
            return raw_text

        summaries: list[str] = []
        all_ok = True
        used_cu = False
        focus_changed = False
        for fc in fcalls:
            if self._cancel_event.is_set():
                summaries.append("Отменено (Esc)")
                all_ok = False
                break
            name = str(getattr(fc, "name", "") or "")
            raw_args = getattr(fc, "args", None) or {}
            args = raw_args if isinstance(raw_args, dict) else (dict(raw_args) if hasattr(raw_args, "items") else {})
            if name == "run_computer_use":
                used_cu = True
            if focus_changed and name in ("type_text", "press_hotkey"):
                time.sleep(0.08)
                focus_changed = False
            try:
                ok, summary = self._run_tool(name, args)
            except Exception as exc:
                logger.exception("Ошибка в инструменте %s", name)
                ok, summary = False, f"Ошибка {name}: {type(exc).__name__}"
            if ok and name in ("open_app", "focus_window", "switch_window"):
                focus_changed = True
            logger.info("Tool %s(%s) -> ok=%s %s", name, args, ok, summary)
            if not ok:
                all_ok = False
            if summary:
                summaries.append(summary)

        final_msg = " · ".join(summaries) if summaries else "Готово"
        tone = "success" if all_ok else "error"
        dur = 5500 if used_cu else 3500
        self._osd.show(final_msg[:220], "", tone, dur)
        return final_msg

    def _run_tool(self, name: str, args: dict) -> tuple[bool, str]:
        if name == "open_app":
            target = str(args.get("target") or "").strip()
            t_low = target.lower()
            apps = getattr(getattr(self._pc, "_store", None), "config", None)
            app_keys = set(apps.apps.keys()) if apps is not None else set()
            aliases = {
                "chrome": "chrome", "хром": "chrome", "браузер": "chrome", "гугл": "chrome",
                "telegram": "telegram", "телеграм": "telegram", "телеграмм": "telegram", "телега": "telegram",
                "antigravity": "antigravity", "антигравити": "antigravity", "редактор": "antigravity", "агент": "antigravity",
            }
            resolved = t_low if t_low in app_keys else aliases.get(t_low)
            if resolved and resolved in app_keys:
                ok = self._pc.open_or_focus_app(resolved)
                return ok, f"Открыл {target}" if ok else f"Не удалось открыть {target}"
            if find_window_by_query(target):
                return True, f"Переключил на {target}"
            if t_low in _BUILTIN_APPS:
                res = ctypes.windll.shell32.ShellExecuteW(None, "open", _BUILTIN_APPS[t_low], None, None, 1)
                ok = bool(res and int(res) > 32)
                return ok, f"Открыл {target}" if ok else f"Не удалось открыть {target}"
            return False, f"Не нашёл приложение {target}"

        if name == "switch_window":
            ok = bool(self._pc.switch_previous_window())
            return ok, "Переключил окно" if ok else "Нет другого окна"

        if name == "focus_window":
            hwnd = _safe_int(args.get("hwnd"), 0)
            if not hwnd:
                return False, "Неверный hwnd"
            ok = bring_to_foreground(hwnd, allow_iconic=True)
            if ok and hasattr(self._pc, "_history"):
                self._pc._history.record(hwnd)
            title = get_window_title(hwnd).strip()[:35] if ok else ""
            return ok, (f"Окно: {title}" if title else f"Переключил hwnd={hwnd}") if ok else f"Не удалось открыть hwnd={hwnd}"

        if name == "type_text":
            text = str(args.get("text") or "")
            if not text:
                return False, "Пустой текст"
            type_unicode_text(text)
            if bool(args.get("press_enter", False)):
                time.sleep(0.05)
                _press_key_combo("Enter")
            return True, f"Напечатал: {text[:35]}"

        if name == "press_hotkey":
            keys = str(args.get("keys") or "").strip()
            if not keys:
                return False, "Не заданы клавиши"
            ok = _press_key_combo(keys)
            return ok, f"Клавиши: {keys}" if ok else f"Неизвестные клавиши: {keys}"

        if name == "minimize_active_window":
            ok = minimize_active_window()
            return ok, "Окно свёрнуто" if ok else "Не удалось свернуть"

        if name == "set_brightness":
            level = max(0, min(100, _safe_int(args.get("level"), 50)))
            ok = execute_brightness(level)
            return ok, f"Яркость {level}%" if ok else "Ошибка яркости"

        if name == "adjust_brightness":
            delta = _safe_int(args.get("delta"), 0)
            try:
                import screen_brightness_control as sbc
                cur = sbc.get_brightness(display=0)
                if isinstance(cur, list):
                    if not cur:
                        return False, "Яркость недоступна"
                    val = int(cur[0])
                else:
                    val = int(cur)
            except Exception as exc:
                logger.warning("Не удалось прочитать яркость: %s", exc)
                return False, "Ошибка чтения яркости"
            nxt = max(0, min(100, val + delta))
            ok = execute_brightness(nxt)
            return ok, f"Яркость {nxt}%" if ok else "Ошибка яркости"

        if name == "volume_control":
            action = str(args.get("action") or "mute")
            steps = _safe_int(args.get("steps"), 4)
            ok = volume_control(action, steps=steps)
            labels = {"up": f"Громкость +{steps}", "down": f"Громкость -{steps}", "mute": "Звук вкл/выкл"}
            return ok, labels.get(action, "Громкость") if ok else "Ошибка громкости"

        if name == "media_control":
            action = str(args.get("action") or "toggle")
            if action in ("next", "prev"):
                ok = media_next_prev(action)
                return ok, ("Следующий трек" if action == "next" else "Предыдущий трек") if ok else "Ошибка медиа"
            ok = execute_media_action(action)
            labels = {"play": "Видео включено", "pause": "Пауза", "toggle": "Медиа переключено"}
            return ok, labels.get(action, "Медиа") if ok else "Ошибка медиа"

        if name == "bluetooth_control":
            action = str(args.get("action") or "")
            ok = execute_bluetooth_action(action)
            labels = {
                "bt_on": "Bluetooth вкл",
                "bt_off": "Bluetooth выкл",
                "hp_connect": "Подключаю наушники",
                "hp_disconnect": "Отключаю наушники",
            }
            return ok, labels.get(action, action) if ok else "Bluetooth IPC не ответил"

        if name == "open_url":
            url = str(args.get("url") or "")
            ok = open_url(url)
            return ok, f"Открыл {url[:45]}" if ok else "Отклонён некорректный URL"

        if name == "web_search":
            query = str(args.get("query") or "").strip()
            site = str(args.get("site") or "google").lower()
            if not query:
                return False, "Пустой запрос"
            if site == "youtube":
                url = f"https://www.youtube.com/results?search_query={quote_plus(query)}"
                ok = open_url(url)
                return ok, f"Ищу на YouTube: {query[:35]}" if ok else "Ошибка поиска"
            url = f"https://www.google.com/search?q={quote_plus(query)}"
            ok = open_url(url)
            return ok, f"Ищу в Google: {query[:35]}" if ok else "Ошибка поиска"

        if name == "set_timer":
            seconds = max(1, min(86400, _safe_int(args.get("seconds"), 60)))
            label = str(args.get("label") or "Таймер").strip() or "Таймер"

            timer_ref: list[threading.Timer] = []

            def _ring() -> None:
                if timer_ref:
                    with self._timers_lock:
                        if timer_ref[0] in self._timers:
                            self._timers.remove(timer_ref[0])
                try:
                    winsound.MessageBeep(winsound.MB_ICONASTERISK)
                except Exception:
                    pass
                self._osd.show(f"Таймер: {label}", "Время вышло", "working", 8000)

            timer = threading.Timer(seconds, _ring)
            timer.daemon = True
            timer_ref.append(timer)
            with self._timers_lock:
                self._timers.append(timer)
            timer.start()
            if seconds >= 60:
                mins = seconds // 60
                rem = seconds % 60
                t_str = f"{mins} мин" + (f" {rem} с" if rem else "")
            else:
                t_str = f"{seconds} с"
            return True, f"Таймер «{label}» на {t_str}"

        if name == "run_computer_use":
            task = str(args.get("task") or "").strip()
            if not task:
                return False, "Пустая задача"
            res = self._cu_runner.run(task)
            low = res.lower()
            ok = not any(w in low for w in ("ошибка", "остановлен", "нужно подтверждение", "лимит шагов"))
            return ok, res

        return False, f"Неизвестный инструмент: {name}"
