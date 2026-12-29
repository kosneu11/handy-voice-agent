"""Автотесты умного голосового ассистента, VoiceTrigger (assistant mode) и ComputerUseRunner."""
from __future__ import annotations

import io
import json
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
import wave

SCRIPT_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPT_DIR))

import computer_use_agent as cu  # noqa: E402
import pc_commands  # noqa: E402
from voice_assistant import VoiceAssistant  # noqa: E402
from voice_trigger import VoiceTrigger  # noqa: E402


class FakeRecognizer:
    def __init__(self) -> None:
        self._queue: list[tuple[bool, str]] = []

    def push_final(self, text: str) -> None:
        self._queue.append((True, text))

    def push_partial(self, text: str) -> None:
        self._queue.append((False, text))

    def AcceptWaveform(self, _pcm: bytes) -> bool:
        return bool(self._queue) and self._queue[0][0]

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


def _make_assistant_trigger():
    wavs: list[bytes] = []
    states: list[str] = []
    starts: list[str] = []
    cmds: list[tuple[str, str]] = []
    vt = VoiceTrigger(
        on_start=starts.append,
        on_stop=lambda _w: None,
        on_command=lambda a, p: cmds.append((a, p)),
        on_assistant_audio=wavs.append,
        on_assistant_state=states.append,
        enabled=True,
        commands_path=SCRIPT_DIR / "commands.example.json",
    )
    rec = FakeRecognizer()
    vt._rec = rec
    return vt, rec, wavs, states, starts, cmds


def test_1_assistant_separated_capture() -> None:
    """Раздельно: 'помощник' -> listening -> речь -> пауза 1.3 с -> валидный WAV."""
    vt, rec, wavs, states, starts, cmds = _make_assistant_trigger()
    pcm = b"\x01\x00" * 1280  # 80 ms @ 16 kHz

    with patch("voice_trigger.ctypes.windll.user32.GetAsyncKeyState", return_value=0):
        vt._process_chunk(pcm, rms=400.0, state="idle", now=10.0)
        rec.push_final("помощник")
        vt._process_chunk(pcm, rms=20.0, state="idle", now=10.2)
        assert states == ["listening"], f"Ожидался listening, получено {states}"

        # Речь длительностью 0.5 с
        vt._process_chunk(pcm, rms=400.0, state="idle", now=10.6)
        vt._process_chunk(pcm, rms=400.0, state="idle", now=11.1)
        # Пауза тишины 1.3 с
        vt._process_chunk(pcm, rms=15.0, state="idle", now=12.4)

    assert starts == [] and cmds == []
    assert "captured" in states
    assert len(wavs) == 1
    with wave.open(io.BytesIO(wavs[0]), "rb") as wf:
        assert wf.getframerate() == 16000
        assert wf.getnchannels() == 1
        assert wf.getnframes() > 0
    print("PASSED: test_1_assistant_separated_capture")


def test_2_assistant_continuous_capture_with_preroll() -> None:
    """Слитно: 'помощник сделай яркость' -> мгновенный захват с preroll."""
    vt, rec, wavs, states, starts, cmds = _make_assistant_trigger()
    pcm = b"\x02\x00" * 1280

    with patch("voice_trigger.ctypes.windll.user32.GetAsyncKeyState", return_value=0):
        vt._process_chunk(pcm, rms=400.0, state="idle", now=10.0)
        rec.push_partial("помощник сделай")
        vt._process_chunk(pcm, rms=400.0, state="idle", now=10.1)
        assert states == ["listening"], f"Ожидался listening, получено {states}"
        vt._process_chunk(pcm, rms=400.0, state="idle", now=10.5)
        vt._process_chunk(pcm, rms=15.0, state="idle", now=11.8)

    assert starts == [] and cmds == []
    assert len(wavs) == 1
    with wave.open(io.BytesIO(wavs[0]), "rb") as wf:
        # Должен включать preroll (минимум 3+ чанка)
        assert wf.getnframes() >= 1280 * 3
    print("PASSED: test_2_assistant_continuous_capture_with_preroll")


def test_3_assistant_timeout_and_esc_cancel() -> None:
    """Таймаут 4.5 с без речи -> timeout; Esc -> cancelled."""
    vt, rec, wavs, states, _, _ = _make_assistant_trigger()
    pcm = b"\x00\x00" * 1280

    with patch("voice_trigger.ctypes.windll.user32.GetAsyncKeyState", return_value=0):
        vt._process_chunk(pcm, rms=400.0, state="idle", now=10.0)
        rec.push_final("джарвис")
        vt._process_chunk(pcm, rms=20.0, state="idle", now=10.2)
        vt._process_chunk(pcm, rms=15.0, state="idle", now=14.8)
    assert states == ["listening", "timeout"] and wavs == []

    vt, rec, wavs, states, _, _ = _make_assistant_trigger()
    with patch("voice_trigger.ctypes.windll.user32.GetAsyncKeyState", return_value=0):
        vt._process_chunk(pcm, rms=400.0, state="idle", now=10.0)
        rec.push_final("ассистент")
        vt._process_chunk(pcm, rms=20.0, state="idle", now=10.2)
    with patch("voice_trigger.ctypes.windll.user32.GetAsyncKeyState", return_value=-32768):
        vt._process_chunk(pcm, rms=400.0, state="idle", now=10.5)
    assert states == ["listening", "cancelled"] and wavs == []
    print("PASSED: test_3_assistant_timeout_and_esc_cancel")


def test_4_voice_assistant_routing() -> None:
    """VoiceAssistant: мульти-вызов, текстовый ответ, NOOP и вызов run_computer_use."""
    mock_pc = MagicMock()
    mock_pc._store.config.apps = {"chrome": {}, "telegram": {}, "antigravity": {}}
    mock_osd = MagicMock()
    va = VoiceAssistant(mock_pc, mock_osd)

    # А: NOOP показывает "Не расслышал" (не молчаливое скрытие)
    res = va._handle_response(SimpleNamespace(function_calls=[], text="NOOP"))
    assert res == "NOOP"
    assert mock_osd.show.call_args[0][0] == "Не расслышал"

    # Б: Текстовый ответ с подзаголовком и длительным показом
    mock_osd.reset_mock()
    res = va._handle_response(SimpleNamespace(function_calls=[], text="10"))
    assert res == "10"
    mock_osd.show.assert_called_once()
    assert mock_osd.show.call_args[0][1] == "Ответ ассистента · клик чтобы закрыть"
    assert mock_osd.show.call_args[0][3] >= 6000

    # В: Мульти-вызов (яркость + медиа + приложение)
    mock_osd.reset_mock()
    mock_pc.open_or_focus_app.return_value = True
    fcs = [
        SimpleNamespace(name="set_brightness", args={"level": 30}),
        SimpleNamespace(name="media_control", args={"action": "pause"}),
        SimpleNamespace(name="open_app", args={"target": "telegram"}),
    ]
    with (
        patch("voice_assistant.execute_brightness", return_value=True) as m_br,
        patch("voice_assistant.execute_media_action", return_value=True) as m_med,
    ):
        res = va._handle_response(SimpleNamespace(function_calls=fcs, text=""))
        m_br.assert_called_once_with(30)
        m_med.assert_called_once_with("pause")
        mock_pc.open_or_focus_app.assert_called_once_with("telegram")
        assert "Яркость 30%" in res and "Пауза" in res

    # 1. Г: Делегирование в run_computer_use
    with patch.object(va._cu_runner, "run", return_value="Кнопка нажата") as m_cu:
        res = va._handle_response(
            SimpleNamespace(function_calls=[SimpleNamespace(name="run_computer_use", args={"task": "Нажми ОК"})], text="")
        )
        m_cu.assert_called_once_with("Нажми ОК")
        assert res == "Кнопка нажата"

    # Д: tone="error" при ошибке open_app / open_url / bluetooth_control
    mock_osd.reset_mock()
    with patch("voice_assistant.open_url", return_value=False):
        res = va._handle_response(
            SimpleNamespace(function_calls=[SimpleNamespace(name="open_url", args={"url": "javascript:x"})], text="")
        )
        assert "Отклонён" in res
        assert mock_osd.show.call_args[0][2] == "error"

    # Е: None/битые числа не роняют VoiceAssistant
    mock_osd.reset_mock()
    with patch("voice_assistant.execute_brightness", return_value=True) as m_br:
        va._handle_response(
            SimpleNamespace(function_calls=[SimpleNamespace(name="set_brightness", args={"level": None})], text="")
        )
        m_br.assert_called_once_with(50)

    # Ж: Отмена Esc в фазе thinking блокирует вызов инструментов
    mock_osd.reset_mock()
    va._cancel_event.set()
    with patch("voice_assistant.execute_brightness") as m_br:
        res = va._handle_response(
            SimpleNamespace(function_calls=[SimpleNamespace(name="set_brightness", args={"level": 10})], text="")
        )
        assert res == "Отменено"
        m_br.assert_not_called()
    va._cancel_event.clear()

    # З: media_next_prev отклоняет неизвестное направление
    assert pc_commands.media_next_prev("sideways") is False

    # И: focus_window, type_text, press_hotkey
    with (
        patch("voice_assistant.bring_to_foreground", return_value=True) as m_focus,
        patch("voice_assistant.get_window_title", return_value="YouTube - Chrome"),
    ):
        ok, msg = va._run_tool("focus_window", {"hwnd": 2033022})
        assert ok is True and "YouTube" in msg
        m_focus.assert_called_once_with(2033022, allow_iconic=True)

    with (
        patch("voice_assistant.type_unicode_text") as m_type,
        patch("voice_assistant._press_key_combo", return_value=True) as m_key,
    ):
        ok, msg = va._run_tool("type_text", {"text": "привет", "press_enter": True})
        assert ok is True and "привет" in msg
        m_type.assert_called_once_with("привет")
        m_key.assert_called_once_with("Enter")

    with patch("voice_assistant._press_key_combo", return_value=True) as m_key:
        ok, msg = va._run_tool("press_hotkey", {"keys": "Control+t"})
        assert ok is True and "Control+t" in msg
        m_key.assert_called_once_with("Control+t")

    # К: _build_context_text помечает [АКТИВНО] и показывает оба окна Chrome
    with (
        patch("voice_assistant.enumerate_top_level_windows", return_value=[111, 222]),
        patch("voice_assistant.pc_user32.GetForegroundWindow", return_value=111),
        patch("voice_assistant.get_window_exe_name", return_value="chrome.exe"),
        patch("voice_assistant.get_window_title", side_effect=["Google AI Studio", "YouTube"]),
    ):
        ctx = va._build_context_text()
        assert "hwnd=111 [АКТИВНО] (chrome.exe): Google AI Studio" in ctx
        assert "hwnd=222 (chrome.exe): YouTube" in ctx

    print("PASSED: test_4_voice_assistant_routing")


def test_5_computer_use_unit_guards() -> None:
    """Координаты 0..1000, KEYEVENTF_UNICODE на кириллице, safety_decision и Esc."""
    assert cu.denormalize_coords(500, 500, 1920, 1080) == (960, 540)
    assert cu.denormalize_coords(1000, 1000, 1920, 1080) == (1919, 1079)
    assert cu.denormalize_coords(-5, 0, 1920, 1080) == (0, 0)

    ev = cu.build_unicode_inputs("Привет! 🚀")
    # '🚀' кодируется в 2 UTF-16LE суррогата => 4 события вместо 2
    assert len(ev) == (len("Привет! ") + 2) * 2
    assert ev[0].u.ki.wScan == ord("П")
    assert ev[0].u.ki.dwFlags & cu.KEYEVENTF_UNICODE

    # _split_key_combo не теряет '-' и '+'
    assert cu._split_key_combo("Control+-") == ["Control", "-"]
    assert cu._split_key_combo("Control++") == ["Control", "+"]
    assert cu._split_key_combo("Alt-Left") == ["Alt", "Left"]
    assert cu._resolve_vk("+") == 0xBB
    assert cu._resolve_vk("-") == 0xBD

    # None/битые числа не роняют _execute_action
    assert cu.denormalize_coords(None, "bad", 1920, 1080) == (0, 0)

    # safety_decision == require_confirmation НЕ вызывает клик
    runner = cu.ComputerUseRunner(client_factory=lambda: None)
    with patch.object(cu, "_click") as m_click:
        cont, msg = runner._execute_action(
            "click_at",
            {"x": 500, "y": 500, "safety_decision": {"decision": "require_confirmation", "explanation": "Оплата"}},
            1920,
            1080,
        )
        assert cont is False and "подтверждение" in msg.lower()
        m_click.assert_not_called()

    # Esc прерывает цикл run()
    fake_client = MagicMock()
    fake_inter = SimpleNamespace(
        id="i1",
        steps=[SimpleNamespace(type="function_call", id="c1", name="click_at", arguments={"x": 100, "y": 100})],
        output_text="",
    )
    fake_client.interactions.create.return_value = fake_inter
    runner2 = cu.ComputerUseRunner(client_factory=lambda: fake_client)
    runner2.cancel()
    with (
        patch.object(cu, "capture_screen_png", return_value=(b"\x89PNG", 1920, 1080)),
        patch.object(cu, "_click") as m_click,
        patch.object(cu.user32, "GetAsyncKeyState", return_value=0),
    ):
        # Вызовем run с отменой прямо перед шагом
        def cancel_on_create(**_kw):
            runner2.cancel()
            return fake_inter
        fake_client.interactions.create.side_effect = cancel_on_create
        out = runner2.run("test esc")
        assert "остановлен" in out.lower()
        m_click.assert_not_called()
    print("PASSED: test_5_computer_use_unit_guards")


def test_6_open_url_validation() -> None:
    """open_url разрешает только http:// и https://."""
    with patch.object(pc_commands.shell32, "ShellExecuteW", return_value=42) as m_sh:
        assert pc_commands.open_url("https://example.com") is True
        assert pc_commands.open_url("http://example.com") is True
        assert m_sh.call_count == 2
        assert pc_commands.open_url("file:///C:/Windows/System32/cmd.exe") is False
        assert pc_commands.open_url("javascript:alert(1)") is False
        assert pc_commands.open_url("cmd.exe") is False
        assert m_sh.call_count == 2
    print("PASSED: test_6_open_url_validation")


def test_7_final_continuous_and_preroll_clear() -> None:
    """Слитный запуск через FINAL ('помощник время') и очистка _assistant_preroll после сброса."""
    vt, rec, wavs, states, starts, cmds = _make_assistant_trigger()
    pcm = b"\x03\x00" * 1280

    with patch("voice_trigger.ctypes.windll.user32.GetAsyncKeyState", return_value=0):
        vt._process_chunk(pcm, rms=400.0, state="idle", now=10.0)
        assert len(vt._assistant_preroll) > 0
        rec.push_final("помощник время")
        vt._process_chunk(pcm, rms=400.0, state="idle", now=10.2)
        assert states == ["listening"], f"Ожидался listening от FINAL, получено {states}"
        assert len(vt._assistant_preroll) == 0, "_assistant_preroll должен очищаться после старта захвата"
        vt._process_chunk(pcm, rms=400.0, state="idle", now=10.6)
        vt._process_chunk(pcm, rms=15.0, state="idle", now=11.9)

    assert starts == [] and cmds == [] and len(wavs) == 1
    print("PASSED: test_7_final_continuous_and_preroll_clear")


def test_8_nested_function_result_payload() -> None:
    """ComputerUseRunner передаёт скриншот внутри result последнего function_result."""
    captured_inputs: list = []
    call_count = [0]

    def fake_create(**kwargs):
        call_count[0] += 1
        captured_inputs.append(kwargs.get("input"))
        if call_count[0] == 1:
            return SimpleNamespace(
                id="inter_1",
                steps=[SimpleNamespace(type="function_call", id="call_1", name="wait_5_seconds", arguments={"seconds": 0.2})],
                output_text="",
            )
        return SimpleNamespace(id="inter_2", steps=[], output_text="Готово")

    fake_client = MagicMock()
    fake_client.interactions.create.side_effect = fake_create
    runner = cu.ComputerUseRunner(client_factory=lambda: fake_client, osd=None, max_steps=3)
    with (
        patch.object(cu, "capture_screen_png", return_value=(b"\x89PNG", 1920, 1080)),
        patch.object(cu.user32, "GetAsyncKeyState", return_value=0),
        patch.object(cu, "ACTION_SETTLE_SEC", 0.01),
    ):
        res = runner.run("test nested result")

    assert res == "Готово"
    assert len(captured_inputs) == 2
    step2 = captured_inputs[1]
    assert len(step2) == 1 and step2[0]["type"] == "function_result"
    assert isinstance(step2[0]["result"], list)
    types_inside = [item["type"] for item in step2[0]["result"]]
    assert types_inside == ["text", "image"], f"Ожидалось ['text', 'image'], получено {types_inside}"
    print("PASSED: test_8_nested_function_result_payload")


def main() -> int:
    test_1_assistant_separated_capture()
    test_2_assistant_continuous_capture_with_preroll()
    test_3_assistant_timeout_and_esc_cancel()
    test_4_voice_assistant_routing()
    test_5_computer_use_unit_guards()
    test_6_open_url_validation()
    test_7_final_continuous_and_preroll_clear()
    test_8_nested_function_result_payload()
    print("ALL 8 ASSISTANT TESTS PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
