"""Автотесты логики VoiceTrigger и PCCommandExecutor (с моками, без микрофона)."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
import sys
from unittest.mock import MagicMock, patch

SCRIPT_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPT_DIR))

import pc_commands  # noqa: E402
from voice_trigger import VoiceTrigger  # noqa: E402


class FakeRecognizer:
    def __init__(self) -> None:
        self._queue: list[tuple[bool, str]] = []
        self.reset_count = 0

    def push_final(self, text: str) -> None:
        self._queue.append((True, text))

    def push_partial(self, text: str) -> None:
        self._queue.append((False, text))

    def AcceptWaveform(self, _pcm: bytes) -> bool:
        if not self._queue:
            return False
        is_final, _text = self._queue[0]
        return is_final

    def Result(self) -> str:
        is_final, text = self._queue.pop(0)
        assert is_final
        return json.dumps({"text": text}, ensure_ascii=False)

    def PartialResult(self) -> str:
        if not self._queue:
            return json.dumps({"partial": ""}, ensure_ascii=False)
        is_final, text = self._queue.pop(0)
        assert not is_final
        return json.dumps({"partial": text}, ensure_ascii=False)

    def Reset(self) -> None:
        self._queue.clear()
        self.reset_count += 1


def make_trigger() -> tuple[VoiceTrigger, FakeRecognizer, FakeRecognizer, list[str], list[str], list[tuple[str, str]]]:
    starts: list[str] = []
    stops: list[str] = []
    cmds: list[tuple[str, str]] = []
    vt = VoiceTrigger(
        on_start=starts.append,
        on_stop=stops.append,
        on_command=lambda a, p: cmds.append((a, p)),
        enabled=True,
        commands_path=SCRIPT_DIR / "commands.example.json",
    )
    rec = FakeRecognizer()
    vt._rec = rec
    return vt, rec, rec, starts, stops, cmds


def test_1_regression_long_active_final_wake() -> None:
    vt, rec_idle, _, starts, _, _ = make_trigger()
    pcm = b"\x00\x00" * 128

    vt._process_chunk(pcm, rms=400.0, state="idle", now=10.0)
    for t in (11.5, 13.0, 14.5):
        vt._process_chunk(pcm, rms=350.0, state="idle", now=t)

    rec_idle.push_final("запись")
    vt._process_chunk(pcm, rms=25.0, state="idle", now=14.8)
    assert starts == ["запись"], f"Ожидался старт на t=14.8, получено: {starts}"

    vt._process_chunk(pcm, rms=25.0, state="idle", now=17.2)
    assert len(starts) == 1, f"Лишний повторный старт: {starts}"
    print("PASSED: test_1_regression_long_active_final_wake")


def test_2_after_regular_phrase() -> None:
    vt, rec_idle, _, starts, _, _ = make_trigger()
    pcm = b"\x00\x00" * 128

    vt._process_chunk(pcm, rms=400.0, state="idle", now=10.0)
    vt._process_chunk(pcm, rms=300.0, state="idle", now=11.6)

    rec_idle.push_final("ну то есть запись")
    vt._process_chunk(pcm, rms=24.0, state="idle", now=13.1)
    assert starts == [], f"Не должно срабатывать на фразу: {starts}"

    vt._process_chunk(pcm, rms=260.0, state="idle", now=14.5)
    rec_idle.push_final("запись")
    vt._process_chunk(pcm, rms=23.0, state="idle", now=15.5)
    assert starts == ["запись"], f"Должно сработать на изолированный FINAL в t=15.5, получено: {starts}"
    print("PASSED: test_2_after_regular_phrase")


def test_3_mouse_click_noise_before_wake() -> None:
    pcm = b"\x00\x00" * 128

    vt, rec_idle, _, starts, _, _ = make_trigger()
    t0 = 10.0
    vt._process_chunk(pcm, rms=450.0, state="idle", now=t0)
    rec_idle.push_final("в")
    vt._process_chunk(pcm, rms=25.0, state="idle", now=t0 + 0.2)
    rec_idle.push_partial("запись")
    vt._process_chunk(pcm, rms=350.0, state="idle", now=t0 + 0.4)
    vt._process_chunk(pcm, rms=25.0, state="idle", now=t0 + 0.65)
    assert starts == ["запись"], f"Вариант А не сработал: {starts}"

    vt, rec_idle, _, starts, _, _ = make_trigger()
    t0 = 10.0
    vt._process_chunk(pcm, rms=450.0, state="idle", now=t0)
    rec_idle.push_partial("в запись")
    vt._process_chunk(pcm, rms=350.0, state="idle", now=t0 + 0.1)
    vt._process_chunk(pcm, rms=25.0, state="idle", now=t0 + 0.35)
    assert starts == ["запись"], f"Вариант Б не сработал: {starts}"
    print("PASSED: test_3_mouse_click_noise_before_wake")


def test_4_false_positive_protection() -> None:
    pcm = b"\x00\x00" * 128

    vt, rec_idle, _, starts, _, _ = make_trigger()
    vt._process_chunk(pcm, rms=400.0, state="idle", now=10.0)
    rec_idle.push_final("я включил запись")
    vt._process_chunk(pcm, rms=25.0, state="idle", now=10.5)
    assert starts == [], f"Сценарий А дал ложное срабатывание: {starts}"

    vt, rec_idle, _, starts, _, _ = make_trigger()
    vt._process_chunk(pcm, rms=400.0, state="idle", now=10.0)
    rec_idle.push_final("я посмотрел")
    vt._process_chunk(pcm, rms=25.0, state="idle", now=11.0)
    rec_idle.push_partial("запись")
    vt._process_chunk(pcm, rms=25.0, state="idle", now=11.15)
    rec_idle.push_partial("запись на")
    vt._process_chunk(pcm, rms=25.0, state="idle", now=11.30)
    vt._process_chunk(pcm, rms=25.0, state="idle", now=11.80)
    assert starts == [], f"Сценарий Б дал ложное срабатывание: {starts}"

    vt, rec_idle, _, starts, _, _ = make_trigger()
    vt._process_chunk(pcm, rms=400.0, state="idle", now=10.0)
    rec_idle.push_partial("запись")
    vt._process_chunk(pcm, rms=400.0, state="idle", now=10.1)
    rec_idle.push_partial("запись идёт")
    vt._process_chunk(pcm, rms=400.0, state="idle", now=10.2)
    vt._process_chunk(pcm, rms=25.0, state="idle", now=10.7)
    assert starts == [], f"Сценарий В дал ложное срабатывание: {starts}"
    print("PASSED: test_4_false_positive_protection")


def test_5_regular_partial_wake() -> None:
    vt, rec_idle, _, starts, _, _ = make_trigger()
    pcm = b"\x00\x00" * 128

    t0 = 10.0
    vt._process_chunk(pcm, rms=500.0, state="idle", now=t0)
    rec_idle.push_partial("запись")
    vt._process_chunk(pcm, rms=25.0, state="idle", now=t0 + 0.25)
    vt._process_chunk(pcm, rms=25.0, state="idle", now=t0 + 0.50)
    assert starts == ["запись"], f"Ожидался старт по PART, получено: {starts}"
    print("PASSED: test_5_regular_partial_wake")


def test_6_recording_stop_send() -> None:
    vt, _, rec_rec, _, stops, _ = make_trigger()
    pcm = b"\x00\x00" * 128

    rec_rec.push_partial("привет отправить")
    vt._process_chunk(pcm, rms=400.0, state="recording", now=11.0)
    vt._process_chunk(pcm, rms=25.0, state="recording", now=11.4)
    assert stops == ["отправить"], f"Ожидался on_stop('отправить'), получено: {stops}"
    print("PASSED: test_6_recording_stop_send")


def test_7_multiword_pc_commands_partial() -> None:
    pcm = b"\x00\x00" * 128

    # открой -> открой анти -> открой анти гравити
    vt, rec_idle, _, starts, _, cmds = make_trigger()
    t0 = 10.0
    vt._process_chunk(pcm, rms=400.0, state="idle", now=t0)
    rec_idle.push_partial("открой")
    vt._process_chunk(pcm, rms=400.0, state="idle", now=t0 + 0.1)
    rec_idle.push_partial("открой анти")
    vt._process_chunk(pcm, rms=400.0, state="idle", now=t0 + 0.25)
    rec_idle.push_partial("открой анти гравити")
    vt._process_chunk(pcm, rms=400.0, state="idle", now=t0 + 0.45)
    vt._process_chunk(pcm, rms=25.0, state="idle", now=t0 + 0.72)
    assert starts == [], f"Не должно запускать диктовку: {starts}"
    assert cmds == [("app:antigravity", "открой анти гравити")], f"Получено: {cmds}"

    # яркость -> яркость на -> яркость на минимум
    vt, rec_idle, _, _, _, cmds = make_trigger()
    t0 = 20.0
    vt._process_chunk(pcm, rms=400.0, state="idle", now=t0)
    rec_idle.push_partial("яркость")
    vt._process_chunk(pcm, rms=400.0, state="idle", now=t0 + 0.1)
    rec_idle.push_partial("яркость на")
    vt._process_chunk(pcm, rms=400.0, state="idle", now=t0 + 0.25)
    rec_idle.push_partial("яркость на минимум")
    vt._process_chunk(pcm, rms=400.0, state="idle", now=t0 + 0.45)
    vt._process_chunk(pcm, rms=25.0, state="idle", now=t0 + 0.72)
    assert cmds == [("brightness:0", "яркость на минимум")], f"Получено: {cmds}"

    # яркость на максимум
    vt, rec_idle, _, _, _, cmds = make_trigger()
    t0 = 30.0
    vt._process_chunk(pcm, rms=400.0, state="idle", now=t0)
    rec_idle.push_partial("яркость на максимум")
    vt._process_chunk(pcm, rms=400.0, state="idle", now=t0 + 0.1)
    vt._process_chunk(pcm, rms=25.0, state="idle", now=t0 + 0.35)
    assert cmds == [("brightness:100", "яркость на максимум")], f"Получено: {cmds}"
    print("PASSED: test_7_multiword_pc_commands_partial")


def test_8_aliases_and_media_final() -> None:
    pcm = b"\x00\x00" * 128
    cases = [
        ("открой хром", "app:chrome"),
        ("открой телеграммы", "app:telegram"),
        ("альта боюсь", "window:alt_tab"),
        ("альт таб", "window:alt_tab"),
        ("переключись", "window:alt_tab"),
        ("пауза", "media:toggle"),
        ("запустить видео", "media:play"),
        ("остановить видео", "media:pause"),
    ]
    for phrase, expected_action in cases:
        vt, rec_idle, _, starts, _, cmds = make_trigger()
        vt._process_chunk(pcm, rms=400.0, state="idle", now=10.0)
        rec_idle.push_final(phrase)
        vt._process_chunk(pcm, rms=25.0, state="idle", now=10.5)
        assert starts == [], f"'{phrase}' не должен запускать диктовку"
        assert cmds == [(expected_action, phrase)], f"Для '{phrase}' ожидалось {expected_action}, получено {cmds}"
    print("PASSED: test_8_aliases_and_media_final")


def test_9_pc_command_false_positives() -> None:
    pcm = b"\x00\x00" * 128
    for phrase in (
        "открой хром и скачай",
        "сделаем паузу в работе",
        "яркость на минимум я поставил",
        "открой",
    ):
        vt, rec_idle, _, starts, _, cmds = make_trigger()
        vt._process_chunk(pcm, rms=400.0, state="idle", now=10.0)
        rec_idle.push_final(phrase)
        vt._process_chunk(pcm, rms=25.0, state="idle", now=10.5)
        assert starts == [] and cmds == [], f"Ложное срабатывание для '{phrase}': starts={starts}, cmds={cmds}"
        if phrase == "открой":
            assert vt._last_non_wake_ts == 10.5, "FINAL незавершённого префикса должен обновлять _last_non_wake_ts"
    print("PASSED: test_9_pc_command_false_positives")


def test_10_pc_executor_unit_mocks() -> None:
    # 1. bring_to_foreground НЕ вызывает SW_RESTORE для maximized (не IsIconic) окна
    with (
        patch.object(pc_commands.user32, "IsWindow", return_value=1),
        patch.object(pc_commands.user32, "IsWindowVisible", return_value=1),
        patch.object(pc_commands.user32, "IsIconic", return_value=0),
        patch.object(pc_commands.user32, "GetForegroundWindow", return_value=100),
        patch.object(pc_commands.user32, "SetForegroundWindow", return_value=1),
        patch.object(pc_commands.user32, "ShowWindow") as mock_show,
    ):
        assert pc_commands.bring_to_foreground(200, allow_iconic=True) is True
        mock_show.assert_not_called()

    # 2. bring_to_foreground вызывает SW_RESTORE если окно свёрнуто (IsIconic == 1)
    with (
        patch.object(pc_commands.user32, "IsWindow", return_value=1),
        patch.object(pc_commands.user32, "IsWindowVisible", return_value=1),
        patch.object(pc_commands.user32, "IsIconic", return_value=1),
        patch.object(pc_commands.user32, "GetForegroundWindow", return_value=100),
        patch.object(pc_commands.user32, "SetForegroundWindow", return_value=1),
        patch.object(pc_commands.user32, "ShowWindow") as mock_show,
    ):
        assert pc_commands.bring_to_foreground(200, allow_iconic=True) is True
        mock_show.assert_called_once_with(200, pc_commands.SW_RESTORE)

    # 3. WindowHistory: prefer_recent и last_valid(exclude_hwnd=...)
    hist = pc_commands.WindowHistory()
    with patch.object(pc_commands, "is_top_level_app_window", return_value=True):
        hist.record(101)
        hist.record(202)
        hist.record(303)
        assert hist.last_valid(exclude_hwnd=303, allow_iconic=True) == 202
        assert hist.prefer_recent([101, 202]) == 202

    # 4. SMTC status guards: play при PLAYING (4) не вызывает try_play_async; pause при PAUSED (5) не вызывает try_pause_async
    fake_sess = MagicMock()
    fake_info = MagicMock()
    fake_info.playback_status = pc_commands.SMTC_STATUS_PLAYING
    fake_sess.get_playback_info.return_value = fake_info

    async def fake_play():
        return True

    async def fake_pause():
        return True

    fake_sess.try_play_async = MagicMock(side_effect=fake_play)
    fake_sess.try_pause_async = MagicMock(side_effect=fake_pause)

    fake_mgr = MagicMock()
    fake_mgr.get_current_session.return_value = fake_sess

    async def fake_request():
        return fake_mgr

    fake_smtc_cls = MagicMock()
    fake_smtc_cls.request_async = fake_request

    fake_module = MagicMock()
    fake_module.GlobalSystemMediaTransportControlsSessionManager = fake_smtc_cls

    with patch.dict(sys.modules, {"winrt.windows.media.control": fake_module}):
        res_play = asyncio.run(pc_commands._smtc_action_async("play"))
        assert res_play == "already_playing"
        fake_sess.try_play_async.assert_not_called()

        fake_info.playback_status = pc_commands.SMTC_STATUS_PAUSED
        res_pause = asyncio.run(pc_commands._smtc_action_async("pause"))
        assert res_pause == "already_paused"
        fake_sess.try_pause_async.assert_not_called()

        # Если SMTC вернул False -> "failed" и execute_media_action делает fallback на VK_MEDIA_PLAY_PAUSE
        async def fake_false():
            return False

        fake_sess.try_play_async = MagicMock(side_effect=fake_false)
        res_failed = asyncio.run(pc_commands._smtc_action_async("play"))
        assert res_failed == "failed"
        with patch.object(pc_commands, "_send_vk_combo") as mock_vk:
            assert pc_commands.execute_media_action("play") is True
            mock_vk.assert_called_once_with([pc_commands.VK_MEDIA_PLAY_PAUSE])

    print("PASSED: test_10_pc_executor_unit_mocks")


def test_11_partial_revision_recovery() -> None:
    """Пересмотр промежуточного PartialResult ('от' -> 'открой хром', 'аль' -> 'альта боюсь') НЕ блокирует команду."""
    pcm = b"\x00\x00" * 128

    vt, rec_idle, _, starts, _, cmds = make_trigger()
    vt._process_chunk(pcm, rms=400.0, state="idle", now=10.00)
    rec_idle.push_partial("от")
    vt._process_chunk(pcm, rms=400.0, state="idle", now=10.08)
    rec_idle.push_partial("открой хром")
    vt._process_chunk(pcm, rms=400.0, state="idle", now=10.24)
    rec_idle.push_final("открой хром")
    vt._process_chunk(pcm, rms=25.0, state="idle", now=10.40)
    assert starts == [] and cmds == [("app:chrome", "открой хром")], f"Получено: {cmds}"

    vt, rec_idle, _, starts, _, cmds = make_trigger()
    vt._process_chunk(pcm, rms=400.0, state="idle", now=20.00)
    rec_idle.push_partial("аль")
    vt._process_chunk(pcm, rms=400.0, state="idle", now=20.08)
    rec_idle.push_partial("альта боюсь")
    vt._process_chunk(pcm, rms=400.0, state="idle", now=20.24)
    rec_idle.push_final("альта боюсь")
    vt._process_chunk(pcm, rms=25.0, state="idle", now=20.40)
    assert starts == [] and cmds == [("window:alt_tab", "альта боюсь")], f"Получено: {cmds}"
    print("PASSED: test_11_partial_revision_recovery")


def test_12_command_store_broken_json_no_spam() -> None:
    """При битом JSON CommandStore сохраняет прежний валидный конфиг и не перечитывает тот же mtime повторно."""
    import os
    import tempfile

    with tempfile.TemporaryDirectory() as tmp:
        cfg_path = Path(tmp) / "commands.json"
        cfg_path.write_text(
            json.dumps({"wake": ["запись"], "apps": {}, "actions": {"media:toggle": ["пауза"]}}, ensure_ascii=False),
            encoding="utf-8",
        )
        store = pc_commands.CommandStore(cfg_path)
        assert ("пауза",) in store.config.phrase_map

        # Портим JSON с новым mtime
        cfg_path.write_text("{broken json", encoding="utf-8")
        new_mtime = cfg_path.stat().st_mtime + 2.0
        os.utime(cfg_path, (new_mtime, new_mtime))

        with patch.object(pc_commands, "load_commands", wraps=pc_commands.load_commands) as mock_load:
            assert store.reload_if_changed() is False
            assert mock_load.call_count == 1
            # Прежний валидный конфиг сохранён
            assert ("пауза",) in store.config.phrase_map
            # Повторный вызов на том же битом mtime не вызывает load_commands (нет спама в лог)
            assert store.reload_if_changed() is False
            assert mock_load.call_count == 1

    print("PASSED: test_12_command_store_broken_json_no_spam")


def test_13_bluetooth_phrases_and_false_positives() -> None:
    """Новые голосовые команды Bluetooth/наушников и 'переключи окна' распознаются, ложных срабатываний нет."""
    pcm = b"\x00\x00" * 128
    cases = [
        ("включи блютуз", "bt:on"),
        ("подключи блютуз", "bt:on"),
        ("отключи блютуз", "bt:off"),
        ("выключи блютус", "bt:off"),
        ("подключи наушники", "headphones:connect"),
        ("отключить наушники", "headphones:disconnect"),
        ("переключи окна", "window:alt_tab"),
        ("выключи плиту с", "bt:off"),
        ("включи плиту с", "bt:on"),
    ]
    for phrase, expected_action in cases:
        vt, rec_idle, _, starts, _, cmds = make_trigger()
        vt._process_chunk(pcm, rms=400.0, state="idle", now=10.0)
        rec_idle.push_final(phrase)
        vt._process_chunk(pcm, rms=25.0, state="idle", now=10.5)
        assert starts == [] and cmds == [(expected_action, phrase)], f"'{phrase}' -> {cmds}"

    # Многословный PART: подключи -> подключи наушники + пауза
    vt, rec_idle, _, starts, _, cmds = make_trigger()
    vt._process_chunk(pcm, rms=400.0, state="idle", now=20.0)
    rec_idle.push_partial("подключи")
    vt._process_chunk(pcm, rms=400.0, state="idle", now=20.1)
    rec_idle.push_partial("подключи наушники")
    vt._process_chunk(pcm, rms=400.0, state="idle", now=20.3)
    vt._process_chunk(pcm, rms=25.0, state="idle", now=20.6)
    assert starts == [] and cmds == [("headphones:connect", "подключи наушники")], f"PART -> {cmds}"

    # Защита от ложного срабатывания
    vt, rec_idle, _, starts, _, cmds = make_trigger()
    vt._process_chunk(pcm, rms=400.0, state="idle", now=30.0)
    rec_idle.push_final("я подключил наушники вчера")
    vt._process_chunk(pcm, rms=25.0, state="idle", now=30.5)
    assert starts == [] and cmds == [], f"Ложное срабатывание: {cmds}"
    print("PASSED: test_13_bluetooth_phrases_and_false_positives")


def test_14_bluetooth_ipc_client() -> None:
    """Проверка execute_bluetooth_action с локальным mock TCP-сервером: ok, busy, connection refused."""
    import socket
    import threading

    responses = {
        "bt_on": {"ok": True, "accepted": "bt_on"},
        "hp_disconnect": {"ok": False, "error": "busy"},
    }
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", 0))
    srv.listen(4)
    port = srv.getsockname()[1]

    stop_flag = threading.Event()

    def serve() -> None:
        srv.settimeout(0.2)
        while not stop_flag.is_set():
            try:
                conn, _ = srv.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            try:
                data = conn.recv(1024).decode("utf-8").strip()
                payload = responses.get(data, {"ok": False, "error": "unknown_command"})
                conn.sendall((json.dumps(payload) + "\n").encode("utf-8"))
            finally:
                conn.close()

    t = threading.Thread(target=serve, daemon=True)
    t.start()
    try:
        assert pc_commands.execute_bluetooth_action("bt_on", host="127.0.0.1", port=port, timeout=1.0) is True
        assert pc_commands.execute_bluetooth_action("hp_disconnect", host="127.0.0.1", port=port, timeout=1.0) is False
    finally:
        stop_flag.set()
        srv.close()
        t.join(timeout=1.0)

    # Закрытый порт -> False без исключения
    assert pc_commands.execute_bluetooth_action("status", host="127.0.0.1", port=port, timeout=0.5) is False

    # Маршрутизация PCCommandExecutor.execute(...) через _BT_ACTION_MAP
    ex = pc_commands.PCCommandExecutor(pc_commands.WindowHistory())
    with patch.object(pc_commands, "execute_bluetooth_action", return_value=True) as mock_bt:
        for action_id, expected_cmd in (
            ("bt:on", "bt_on"),
            ("bt:off", "bt_off"),
            ("headphones:connect", "hp_connect"),
            ("headphones:disconnect", "hp_disconnect"),
        ):
            assert ex.execute(action_id, action_id) is True
            mock_bt.assert_called_with(expected_cmd)
        assert mock_bt.call_count == 4
    print("PASSED: test_14_bluetooth_ipc_client")


def test_15_commands_json_sync_and_integrity() -> None:
    """commands.json синхронен с DEFAULT_COMMANDS, без дублей и пересечений фраз с префиксами."""
    file_data = json.loads((SCRIPT_DIR / "commands.json").read_text(encoding="utf-8"))
    assert file_data["actions"] == pc_commands.DEFAULT_COMMANDS["actions"], "actions расходятся с DEFAULT_COMMANDS"
    assert file_data["assistant_wake"] == pc_commands.DEFAULT_COMMANDS["assistant_wake"], "assistant_wake расходится с DEFAULT_COMMANDS"

    seen: dict[tuple[str, ...], str] = {}
    prefixes: set[tuple[str, ...]] = set()
    for w in file_data.get("wake", []):
        k = pc_commands.normalize_phrase(w)
        assert k not in seen, f"Дубль фразы {k}"
        seen[k] = "wake"
        for i in range(1, len(k)):
            prefixes.add(k[:i])
    for w in file_data.get("assistant_wake", []):
        k = pc_commands.normalize_phrase(w)
        assert k not in seen, f"Дубль фразы {k}"
        seen[k] = "assistant:listen"
        for i in range(1, len(k)):
            prefixes.add(k[:i])
    for app_id, spec in file_data.get("apps", {}).items():
        for p in spec.get("phrases", []):
            k = pc_commands.normalize_phrase(p)
            assert k not in seen, f"Дубль фразы {k} ({seen[k]} vs app:{app_id})"
            seen[k] = f"app:{app_id}"
            for i in range(1, len(k)):
                prefixes.add(k[:i])
    for action_id, phrases in file_data.get("actions", {}).items():
        for p in phrases:
            k = pc_commands.normalize_phrase(p)
            assert k not in seen, f"Дубль фразы {k} ({seen[k]} vs {action_id})"
            seen[k] = action_id
            for i in range(1, len(k)):
                prefixes.add(k[:i])

    overlap = set(seen.keys()) & prefixes
    assert not overlap, f"Коллизия полных фраз с префиксами: {overlap}"
    print("PASSED: test_15_commands_json_sync_and_integrity")


def test_16_pure_python_pcm16_rms_and_resample() -> None:
    from array import array
    import math
    from voice_trigger import pcm16_rms, resample_int16

    assert "numpy" not in sys.modules, "voice_trigger не должен импортировать numpy"
    assert pcm16_rms(b"") == 0.0
    assert pcm16_rms(b"\x01") == 0.0  # нечётный 1 байт не падает

    const_pcm = array("h", [1000] * 1280).tobytes()
    assert abs(pcm16_rms(const_pcm) - 1000.0) < 1e-6
    assert abs(pcm16_rms(const_pcm + b"\xff") - 1000.0) < 1e-6  # лишний нечётный байт игнорируется

    # Синусоида амплитуды 10000 -> RMS ≈ 10000 / sqrt(2)
    sine = array("h", [int(round(10000 * math.sin(2 * math.pi * i / 32))) for i in range(320)]).tobytes()
    assert abs(pcm16_rms(sine) - (10000.0 / math.sqrt(2.0))) < 5.0

    # Пасс-тру 16000 -> 16000
    assert resample_int16(const_pcm, 16000, 16000) == const_pcm
    assert resample_int16(b"", 48000, 16000) == b""

    # Ресемплинг 48000 -> 16000 (480 сэмплов -> 160 сэмплов)
    pcm48 = array("h", [int(round(12000 * math.sin(2 * math.pi * i / 48))) for i in range(480)]).tobytes()
    out16 = resample_int16(pcm48, 48000, 16000)
    assert len(out16) == 160 * 2, f"Ожидалось 320 байт, получено {len(out16)}"
    print("PASSED: test_16_pure_python_pcm16_rms_and_resample")


def main() -> int:
    test_1_regression_long_active_final_wake()
    test_2_after_regular_phrase()
    test_3_mouse_click_noise_before_wake()
    test_4_false_positive_protection()
    test_5_regular_partial_wake()
    test_6_recording_stop_send()
    test_7_multiword_pc_commands_partial()
    test_8_aliases_and_media_final()
    test_9_pc_command_false_positives()
    test_10_pc_executor_unit_mocks()
    test_11_partial_revision_recovery()
    test_12_command_store_broken_json_no_spam()
    test_13_bluetooth_phrases_and_false_positives()
    test_14_bluetooth_ipc_client()
    test_15_commands_json_sync_and_integrity()
    test_16_pure_python_pcm16_rms_and_resample()
    print("ALL 16 TESTS PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
