"""Фоновый офлайн-детектор голосовых команд для Handy Tray на базе Vosk.

Режимы работы (синхронизируются с состоянием Handy):
  - idle: слушает ключевое слово «запись» (полный словарь Vosk + адаптивный фильтр тишины) -> on_start()
  - recording: слушает стоп-слова «остановись» и «отправить» с проверкой паузы тишины
    (~0.45 с) или финализации фразы, чтобы не обрывать запись в середине предложения -> on_stop(word)
  - transcribing: игнорирует звук до возврата в idle
"""
from __future__ import annotations

from array import array
from collections import deque
import ctypes
from ctypes import wintypes
import io
import json
import logging
import math
import os
from pathlib import Path
import threading
import time
from typing import Any, Callable
import wave

import sounddevice as sd

from pc_commands import COMMANDS_FILE, CommandStore, normalize_token

logger = logging.getLogger("handy_tray.voice")

APP_DIR = Path(__file__).resolve().parent
LOCAL_APPDATA = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
DEFAULT_MODEL_DIR = LOCAL_APPDATA / "HandyTray" / "models" / "vosk-model-small-ru-0.22"
APPDATA = Path(os.environ.get("APPDATA") or (Path.home() / "AppData" / "Roaming"))
HANDY_SETTINGS = APPDATA / "com.pais.handy" / "settings_store.json"

TARGET_SR = 16000
CHUNK_SEC = 0.08
MIN_SILENCE_RMS = 120.0
NOISE_FLOOR_MULT = 2.2
IDLE_SILENCE_SLEEP_SEC = 2.0
IDLE_PREROLL_CHUNKS = 5
WAKE_NON_WAKE_GUARD_SEC = 0.45
WAKE_CONFIRM_PAUSE_SEC = 0.22
WAKE_HOLD_NO_NEW_WORD_SEC = 0.32
STOP_PAUSE_SEC = 0.35
STOP_HOLD_NO_NEW_WORD_SEC = 0.70
STOP_FINAL_PAUSE_SEC = 0.22
START_COOLDOWN_SEC = 1.2
CMD_COOLDOWN_SEC = 0.6
REC_ENTRY_COOLDOWN_SEC = 0.20
STOP_COOLDOWN_SEC = 0.5
IDLE_ENTRY_COOLDOWN_SEC = 0.15
DEVICE_RECHECK_SEC = 5.0

ASSISTANT_PREROLL_CHUNKS = 32  # ~2.56 с для слитного "помощник сделай..."
ASSISTANT_SILENCE_END_SEC = 1.25
ASSISTANT_MIN_SPEECH_SEC = 0.25
ASSISTANT_NO_SPEECH_TIMEOUT_SEC = 4.5
ASSISTANT_MAX_SEC = 18.0
VK_ESCAPE = 0x1B

_user32 = ctypes.windll.user32
_user32.GetAsyncKeyState.argtypes = [ctypes.c_int]
_user32.GetAsyncKeyState.restype = ctypes.c_short

IDLE_NOISE_TOKENS = frozenset({"а", "в", "с", "к", "и", "о", "у", "э", "х"})
STOP_WORDS = frozenset({"остановись", "отправить"})


def _is_noise_only(tokens: list[str]) -> bool:
    return len(tokens) == 1 and normalize_token(tokens[0]) in IDLE_NOISE_TOKENS

HOSTAPI_PRIORITY = {
    "MME": 0,
    "Windows WASAPI": 1,
    "Windows DirectSound": 2,
}


def read_handy_microphone_name() -> str | None:
    try:
        if not HANDY_SETTINGS.exists():
            return None
        data = json.loads(HANDY_SETTINGS.read_text(encoding="utf-8"))
        mic = data.get("settings", {}).get("selected_microphone")
        if isinstance(mic, str) and mic.strip():
            return mic.strip()
    except Exception as exc:
        logger.debug("Не удалось прочитать selected_microphone из Handy: %s", exc)
    return None


def reinit_portaudio() -> None:
    """Переинициализирует PortAudio, чтобы подхватить новые/переподключённые аудиоустройства."""
    try:
        sd._terminate()
        sd._initialize()
    except Exception as exc:
        logger.debug("Ошибка реинициализации PortAudio: %s", exc)


def find_input_device(preferred_name: str | None) -> tuple[int, int, str]:
    """Возвращает (device_index, default_samplerate, device_name)."""
    devices = sd.query_devices()
    hostapis = sd.query_hostapis()

    def api_rank(dev: dict) -> int:
        api_name = hostapis[dev["hostapi"]]["name"]
        return HOSTAPI_PRIORITY.get(api_name, 10)

    if preferred_name:
        pref_low = preferred_name.lower()
        candidates: list[tuple[int, int, int, dict]] = []
        for idx, dev in enumerate(devices):
            if dev["max_input_channels"] <= 0:
                continue
            name_low = dev["name"].lower()
            if name_low == pref_low:
                candidates.append((api_rank(dev), 0, idx, dev))
            elif pref_low.startswith(name_low) or name_low.startswith(pref_low):
                candidates.append((api_rank(dev), 1, idx, dev))
        if candidates:
            candidates.sort(key=lambda item: (item[0], item[1]))
            _, _, best_idx, best_dev = candidates[0]
            return best_idx, int(best_dev["default_samplerate"]), best_dev["name"]

    default_in = sd.default.device[0]
    if default_in is not None and default_in >= 0:
        dev = devices[default_in]
        if dev["max_input_channels"] > 0:
            return int(default_in), int(dev["default_samplerate"]), dev["name"]

    for idx, dev in enumerate(devices):
        if dev["max_input_channels"] > 0:
            return idx, int(dev["default_samplerate"]), dev["name"]

    raise RuntimeError("Не найдено ни одного доступного микрофона")


def pcm16_rms(pcm16: bytes) -> float:
    """Вычисляет RMS для mono int16 PCM без numpy (чтобы не грузить OpenBLAS)."""
    n = len(pcm16) // 2
    if n <= 0:
        return 0.0
    samples = array("h")
    samples.frombytes(pcm16[: n * 2])
    return math.sqrt(sum(s * s for s in samples) / n)


def resample_int16(pcm16: bytes, src_sr: int, dst_sr: int = TARGET_SR) -> bytes:
    """Линейный ресемплинг mono int16 PCM без numpy."""
    if src_sr == dst_sr:
        return bytes(pcm16)
    n = len(pcm16) // 2
    if n <= 0:
        return b""
    dst_len = int(round(n * dst_sr / src_sr))
    if dst_len <= 0:
        return b""
    src = array("h")
    src.frombytes(pcm16[: n * 2])
    out = array("h", [0] * dst_len)
    if n == 1:
        val = src[0]
        for i in range(dst_len):
            out[i] = val
        return out.tobytes()
    step = (n - 1) / max(1, dst_len - 1) if dst_len > 1 else 0.0
    for i in range(dst_len):
        pos = i * step
        idx = int(pos)
        frac = pos - idx
        if idx + 1 < n:
            v = src[idx] + (src[idx + 1] - src[idx]) * frac
        else:
            v = src[idx]
        iv = int(round(v))
        if iv < -32768:
            iv = -32768
        elif iv > 32767:
            iv = 32767
        out[i] = iv
    return out.tobytes()


def _init_vosk_single_core(model_dir: Path, sample_rate: int) -> tuple[Any, Any]:
    """Загружает модель Vosk и один общий KaldiRecognizer, временно ограничивая OpenBLAS 1 ядром.

    В Windows статически слинкованный OpenBLAS внутри libvosk.dll смотрит GetProcessAffinityMask()
    и резервирует по 128 МБ MEM_PRIVATE на каждое доступное ядро (до ~1 ГБ на 6–8 ядрах).
    Временный пиннинг на 1 ядро + OPENBLAS_NUM_THREADS=1 в msvcrt снижает Private Memory с ~1.6 ГБ до ~450 МБ,
    после прогрева исходная маска ядер сразу восстанавливается.
    """
    for var in ("OPENBLAS_NUM_THREADS", "GOTO_NUM_THREADS", "OMP_NUM_THREADS"):
        os.environ[var] = "1"
    try:
        msvcrt = ctypes.CDLL("msvcrt")
        for var in ("OPENBLAS_NUM_THREADS", "GOTO_NUM_THREADS", "OMP_NUM_THREADS"):
            msvcrt._putenv(f"{var}=1".encode("ascii"))
    except Exception:
        pass

    k32 = ctypes.windll.kernel32
    k32.GetCurrentProcess.restype = wintypes.HANDLE
    k32.GetProcessAffinityMask.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(ctypes.c_size_t),
        ctypes.POINTER(ctypes.c_size_t),
    ]
    k32.GetProcessAffinityMask.restype = wintypes.BOOL
    k32.SetProcessAffinityMask.argtypes = [wintypes.HANDLE, ctypes.c_size_t]
    k32.SetProcessAffinityMask.restype = wintypes.BOOL

    hproc = k32.GetCurrentProcess()
    proc_mask = ctypes.c_size_t(0)
    sys_mask = ctypes.c_size_t(0)
    orig_mask = 0
    pinned = False
    if k32.GetProcessAffinityMask(hproc, ctypes.byref(proc_mask), ctypes.byref(sys_mask)) and proc_mask.value:
        orig_mask = proc_mask.value
        first_bit = orig_mask & -orig_mask
        if first_bit and first_bit != orig_mask:
            pinned = bool(k32.SetProcessAffinityMask(hproc, first_bit))

    try:
        import vosk

        vosk.SetLogLevel(-1)
        try:
            dll_path = Path(vosk.__file__).resolve().parent / "libvosk.dll"
            if dll_path.exists():
                libvosk = ctypes.CDLL(str(dll_path))
                if hasattr(libvosk, "goto_set_num_threads"):
                    libvosk.goto_set_num_threads.argtypes = [ctypes.c_int]
                    libvosk.goto_set_num_threads(1)
        except Exception:
            pass

        model = vosk.Model(str(model_dir))
        # Один общий KaldiRecognizer на полном словаре с Reset() при смене режима idle <-> recording
        rec = vosk.KaldiRecognizer(model, sample_rate)
        # Прогреваем 1 тихий чанк, пока активна 1-ядерная маска, чтобы OpenBLAS аллоцировал буфер для 1 потока
        rec.AcceptWaveform(b"\x00" * 3200)
        rec.Reset()
        return model, rec
    finally:
        if pinned and orig_mask:
            k32.SetProcessAffinityMask(hproc, orig_mask)


def _pcm16_to_wav_bytes(pcm_chunks: list[bytes], sample_rate: int = TARGET_SR) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(b"".join(pcm_chunks))
    return buf.getvalue()


class VoiceTrigger:
    def __init__(
        self,
        on_start: Callable[[str], None],
        on_stop: Callable[[str], None],
        on_command: Callable[[str, str], None] | None = None,
        on_assistant_audio: Callable[[bytes], None] | None = None,
        on_assistant_state: Callable[[str], None] | None = None,
        enabled: bool = True,
        model_dir: Path = DEFAULT_MODEL_DIR,
        commands_path: Path = COMMANDS_FILE,
        command_store: CommandStore | None = None,
    ) -> None:
        self._on_start = on_start
        self._on_stop = on_stop
        self._on_command = on_command
        self._on_assistant_audio = on_assistant_audio
        self._on_assistant_state = on_assistant_state
        self._model_dir = Path(model_dir)
        self._store = command_store if command_store is not None else CommandStore(commands_path)

        self._lock = threading.Lock()
        self._state: str = "idle"
        self._enabled: bool = enabled
        self._state_changed = False

        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        if enabled:
            self._wake_event.set()

        self._thread: threading.Thread | None = None
        self._model: Any = None
        self._rec: Any = None

        self._cooldown_until: float = 0.0
        self._last_speech_ts: float = 0.0
        self._noise_floor: float = 40.0
        self._idle_active: bool = False
        self._idle_seg_since: float = 0.0
        self._idle_preroll: deque[bytes] = deque(maxlen=IDLE_PREROLL_CHUNKS)

        self._assistant_preroll: deque[bytes] = deque(maxlen=ASSISTANT_PREROLL_CHUNKS)
        self._assistant_capturing: bool = False
        self._assistant_chunks: list[bytes] = []
        self._assistant_started_ts: float = 0.0
        self._assistant_speech_started: bool = False
        self._assistant_speech_since: float = 0.0
        self._assistant_last_speech_ts: float = 0.0

        self._pending_action: str | None = None
        self._pending_phrase: str = ""
        self._pending_wake_since: float = 0.0
        self._pending_wake_from_final: bool = False
        self._last_non_wake_ts: float = 0.0

        self._pending_stop_word: str | None = None
        self._pending_stop_since: float = 0.0
        self._pending_token_count: int = 0
        self._pending_from_final: bool = False
        self._last_alive_log_ts: float = 0.0

    @property
    def enabled(self) -> bool:
        with self._lock:
            return self._enabled

    def set_enabled(self, enabled: bool) -> None:
        with self._lock:
            if self._enabled == enabled:
                return
            self._enabled = enabled
            self._state_changed = True
        if enabled:
            self._wake_event.set()
        else:
            self._wake_event.clear()
        logger.info("Голосовое управление: %s", "включено" if enabled else "выключено")

    def set_state(self, state: str) -> None:
        with self._lock:
            if self._state == state:
                return
            old = self._state
            self._state = state
            self._state_changed = True
        logger.info("VoiceTrigger state: %s -> %s", old, state)

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._run_loop, name="VoiceTrigger", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        self._wake_event.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=2.0)

    def _ensure_model(self) -> bool:
        if self._model is not None and self._rec is not None:
            return True
        if not self._model_dir.exists():
            logger.error("Модель Vosk не найдена: %s", self._model_dir)
            return False
        t0 = time.monotonic()
        self._model, self._rec = _init_vosk_single_core(self._model_dir, TARGET_SR)
        logger.info(
            "Модель Vosk загружена за %.2f с (%s, 1 общий KaldiRecognizer)",
            time.monotonic() - t0,
            self._model_dir.name,
        )
        return True

    def _reset_recognizers(self) -> None:
        if self._rec is not None:
            self._rec.Reset()
        self._idle_active = False
        self._idle_seg_since = 0.0
        self._idle_preroll.clear()
        self._assistant_preroll.clear()
        self._assistant_capturing = False
        self._assistant_chunks.clear()
        self._assistant_started_ts = 0.0
        self._assistant_speech_started = False
        self._assistant_speech_since = 0.0
        self._assistant_last_speech_ts = 0.0
        self._pending_action = None
        self._pending_phrase = ""
        self._pending_wake_since = 0.0
        self._pending_wake_from_final = False
        self._last_non_wake_ts = 0.0
        self._pending_stop_word = None
        self._pending_stop_since = 0.0
        self._pending_token_count = 0
        self._pending_from_final = False

    def _reload_commands_if_changed(self) -> None:
        self._store.reload_if_changed()

    def _is_continuous_assistant_phrase(self, tokens: list[str]) -> bool:
        if self._on_assistant_audio is None or not tokens:
            return False
        norm = [normalize_token(t) for t in tokens if t.strip()]
        if len(norm) >= 2 and norm[0] in IDLE_NOISE_TOKENS:
            norm = norm[1:]
        if len(norm) < 2:
            return False
        norm_t = tuple(norm)
        for wake in self._store.config.assistant_wake_words:
            wp = tuple(wake.split())
            if wp and len(norm_t) > len(wp) and norm_t[:len(wp)] == wp:
                return True
        return False

    def _match_idle_tokens(self, tokens: list[str]) -> tuple[str | None, bool]:
        """Возвращает (action_id | None, is_prefix) для токенов в режиме idle."""
        norm = tuple(normalize_token(t) for t in tokens if t.strip())
        if not norm:
            return None, False
        candidates = [norm]
        if len(norm) >= 2 and norm[0] in IDLE_NOISE_TOKENS:
            candidates.append(norm[1:])
        cfg = self._store.config
        phrase_map = cfg.phrase_map
        prefixes = cfg.valid_prefixes
        for cand in candidates:
            if cand in phrase_map:
                return phrase_map[cand], False
        for cand in candidates:
            if cand in prefixes:
                return None, True
        return None, False

    def _update_noise_floor(self, rms: float) -> float:
        """Скользящая оценка шумовой полки: быстро опускается на тишине, медленно адаптируется к ровному фону."""
        threshold = max(MIN_SILENCE_RMS, self._noise_floor * NOISE_FLOOR_MULT)
        if rms < self._noise_floor:
            self._noise_floor = 0.80 * self._noise_floor + 0.20 * rms
        elif rms < threshold * 1.4:
            self._noise_floor = 0.94 * self._noise_floor + 0.06 * rms
        return max(MIN_SILENCE_RMS, self._noise_floor * NOISE_FLOOR_MULT)

    def _process_chunk(self, pcm16: bytes, rms: float, state: str, now: float) -> None:
        speech_thresh = self._update_noise_floor(rms)
        if rms >= max(350.0, speech_thresh * 1.5) and (now - self._last_alive_log_ts) >= 10.0:
            self._last_alive_log_ts = now
            logger.info(
                "audio alive: state=%s rms=%.0f noise_floor=%.0f thresh=%.0f",
                state,
                rms,
                self._noise_floor,
                speech_thresh,
            )
        if now < self._cooldown_until:
            return

        if state == "idle":
            if self._assistant_capturing:
                self._process_assistant_chunk(pcm16, rms, speech_thresh, now)
                return

            self._assistant_preroll.append(pcm16)

            if rms >= speech_thresh:
                self._last_speech_ts = now
                if not self._idle_active:
                    self._idle_active = True
                    self._idle_seg_since = now
                    # Скармливаем pre-roll буфер, чтобы не откусить первый слог «за-»
                    assert self._rec is not None
                    for prev_pcm in self._idle_preroll:
                        self._rec.AcceptWaveform(prev_pcm)
                    self._idle_preroll.clear()

            if not self._idle_active:
                self._idle_preroll.append(pcm16)
                return

            if now - self._last_speech_ts > IDLE_SILENCE_SLEEP_SEC and self._pending_action is None:
                if self._rec is not None:
                    self._rec.Reset()
                self._idle_active = False
                self._idle_seg_since = 0.0
                self._idle_preroll.clear()
                return

            seg_dur = now - self._idle_seg_since
            is_isolated = (now - self._last_non_wake_ts) >= WAKE_NON_WAKE_GUARD_SEC

            assert self._rec is not None
            if self._rec.AcceptWaveform(pcm16):
                text = json.loads(self._rec.Result()).get("text", "")
                tokens = text.split()
                if is_isolated and self._is_continuous_assistant_phrase(tokens):
                    logger.info("Слитный запуск ассистента (FINAL): tokens=%s", tokens)
                    self._start_assistant_capture(now, use_preroll=True)
                    return
                action_id, _is_prefix = self._match_idle_tokens(tokens)
                if tokens:
                    logger.info(
                        "idle FINAL=%s action=%s isolated=%s seg_dur=%.2f rms=%.0f",
                        tokens,
                        action_id,
                        is_isolated,
                        seg_dur,
                        rms,
                    )
                self._idle_seg_since = now
                if action_id is not None and is_isolated:
                    self._pending_action = action_id
                    self._pending_phrase = " ".join(tokens)
                    self._pending_wake_since = now
                    self._pending_wake_from_final = True
                else:
                    if tokens and action_id is None and not _is_noise_only(tokens):
                        self._last_non_wake_ts = now
                    self._pending_action = None
                    self._pending_phrase = ""
                    self._pending_wake_since = 0.0
                    self._pending_wake_from_final = False
            else:
                partial = json.loads(self._rec.PartialResult()).get("partial", "")
                tokens = partial.split()
                if is_isolated and self._is_continuous_assistant_phrase(tokens):
                    logger.info("Слитный запуск ассистента (PART): tokens=%s", tokens)
                    self._start_assistant_capture(now, use_preroll=True)
                    return
                action_id, is_prefix = self._match_idle_tokens(tokens)
                if action_id is not None:
                    if is_isolated:
                        phrase = " ".join(tokens)
                        if self._pending_action != action_id or self._pending_phrase != phrase:
                            logger.info(
                                "idle PART action=%s tokens=%s seg_dur=%.2f rms=%.0f",
                                action_id,
                                tokens,
                                seg_dur,
                                rms,
                            )
                            self._pending_action = action_id
                            self._pending_phrase = phrase
                            self._pending_wake_since = now
                            self._pending_wake_from_final = False
                elif is_prefix or _is_noise_only(tokens):
                    # Префикс многословной команды или шум клика: не блокируем последующее слово
                    if is_prefix and self._pending_action is not None:
                        self._pending_action = None
                        self._pending_phrase = ""
                        self._pending_wake_since = 0.0
                        self._pending_wake_from_final = False
                elif tokens:
                    # Не обновляем _last_non_wake_ts на нестабильном PartialResult:
                    # Vosk может пересмотреть первый слог ("от" -> "открой хром") в том же сегменте.
                    self._pending_action = None
                    self._pending_phrase = ""
                    self._pending_wake_since = 0.0
                    self._pending_wake_from_final = False

            if self._pending_action is not None:
                silence_dur = now - self._last_speech_ts
                held_dur = now - self._pending_wake_since
                quiet_now = rms < max(MIN_SILENCE_RMS * 2.5, self._noise_floor * 3.0)
                final_ready = self._pending_wake_from_final and (quiet_now or held_dur >= 0.12)
                partial_ready = (
                    (not self._pending_wake_from_final)
                    and (
                        (silence_dur >= WAKE_CONFIRM_PAUSE_SEC and held_dur >= WAKE_CONFIRM_PAUSE_SEC)
                        or (held_dur >= WAKE_HOLD_NO_NEW_WORD_SEC and quiet_now)
                    )
                )
                if final_ready or partial_ready:
                    act = self._pending_action
                    phrase = self._pending_phrase
                    if act == "wake":
                        self._trigger_start(phrase.split() or ["запись"], now)
                    elif act == "assistant:listen" and self._on_assistant_audio is not None:
                        self._start_assistant_capture(now, use_preroll=False)
                    else:
                        self._trigger_command(act, phrase, now)

        elif state == "recording":
            if rms >= speech_thresh:
                self._last_speech_ts = now

            assert self._rec is not None
            if self._rec.AcceptWaveform(pcm16):
                text = json.loads(self._rec.Result()).get("text", "")
                tokens = text.split()
                if tokens:
                    logger.info(
                        "rec FINAL=%s rms=%.0f thresh=%.0f",
                        tokens,
                        rms,
                        speech_thresh,
                    )
                    if tokens[-1] in STOP_WORDS:
                        self._pending_stop_word = tokens[-1]
                        self._pending_stop_since = now
                        self._pending_token_count = len(tokens)
                        self._pending_from_final = True
                    else:
                        self._pending_stop_word = None
                        self._pending_from_final = False
            else:
                partial = json.loads(self._rec.PartialResult()).get("partial", "")
                tokens = partial.split()
                if tokens:
                    if tokens[-1] in STOP_WORDS:
                        if self._pending_stop_word != tokens[-1] or len(tokens) != self._pending_token_count:
                            logger.info(
                                "rec PART stop=%s tokens=%s rms=%.0f thresh=%.0f",
                                tokens[-1],
                                tokens,
                                rms,
                                speech_thresh,
                            )
                            self._pending_stop_word = tokens[-1]
                            self._pending_stop_since = now
                            self._pending_token_count = len(tokens)
                            self._pending_from_final = False
                    else:
                        if self._pending_stop_word is not None:
                            self._pending_stop_word = None
                            self._pending_from_final = False

            if self._pending_stop_word is not None:
                silence_dur = now - self._last_speech_ts
                since_det = now - self._pending_stop_since
                quiet_now = rms < max(MIN_SILENCE_RMS * 2.5, self._noise_floor * 3.0)
                final_ready = self._pending_from_final and since_det >= STOP_FINAL_PAUSE_SEC and quiet_now
                partial_ready = (not self._pending_from_final) and silence_dur >= STOP_PAUSE_SEC
                if final_ready or partial_ready:
                    word = self._pending_stop_word
                    self._reset_recognizers()
                    self._cooldown_until = now + STOP_COOLDOWN_SEC
                    logger.info(
                        "Голосовая команда стоп: '%s' (final=%s, silence=%.2f с, since=%.2f с)",
                        word,
                        final_ready,
                        silence_dur,
                        since_det,
                    )
                    try:
                        self._on_stop(word)
                    except Exception:
                        logger.exception("Ошибка в обработчике on_stop")

    def _trigger_start(self, tokens: list[str], now: float) -> None:
        cleaned = tokens[1:] if len(tokens) >= 2 and normalize_token(tokens[0]) in IDLE_NOISE_TOKENS else tokens
        word = " ".join(cleaned).strip() or "запись"
        self._reset_recognizers()
        self._cooldown_until = now + START_COOLDOWN_SEC
        logger.info("Голосовая команда старт: '%s' (tokens=%s)", word, tokens)
        try:
            self._on_start(word)
        except Exception:
            logger.exception("Ошибка в обработчике on_start")

    def _start_assistant_capture(self, now: float, use_preroll: bool) -> None:
        preroll = list(self._assistant_preroll) if use_preroll else []
        self._reset_recognizers()
        self._assistant_capturing = True
        self._assistant_chunks = preroll
        self._assistant_started_ts = now
        self._assistant_speech_started = use_preroll
        self._assistant_speech_since = now if use_preroll else 0.0
        self._assistant_last_speech_ts = now
        logger.info("Ассистент: слушаю (preroll=%s)", use_preroll)
        if self._on_assistant_state is not None:
            try:
                self._on_assistant_state("listening")
            except Exception:
                logger.exception("Ошибка в on_assistant_state('listening')")

    def _emit_assistant_state(self, status: str) -> None:
        if self._on_assistant_state is not None:
            try:
                self._on_assistant_state(status)
            except Exception:
                logger.exception("Ошибка в on_assistant_state('%s')", status)

    def _process_assistant_chunk(self, pcm16: bytes, rms: float, speech_thresh: float, now: float) -> None:
        # Esc мгновенно отменяет запись запроса ассистенту
        if _user32.GetAsyncKeyState(VK_ESCAPE) & 0x8000:
            logger.info("Ассистент: отменено Esc")
            self._reset_recognizers()
            self._cooldown_until = now + 0.5
            self._emit_assistant_state("cancelled")
            return

        self._assistant_chunks.append(pcm16)
        if rms >= speech_thresh:
            if not self._assistant_speech_started:
                self._assistant_speech_started = True
                self._assistant_speech_since = now
            self._assistant_last_speech_ts = now

        elapsed = now - self._assistant_started_ts
        if not self._assistant_speech_started:
            if elapsed >= ASSISTANT_NO_SPEECH_TIMEOUT_SEC:
                logger.info("Ассистент: таймаут тишины (%.1f с)", elapsed)
                self._reset_recognizers()
                self._cooldown_until = now + 0.4
                self._emit_assistant_state("timeout")
            return

        speech_dur = now - self._assistant_speech_since
        silence_dur = now - self._assistant_last_speech_ts
        if (silence_dur >= ASSISTANT_SILENCE_END_SEC and speech_dur >= ASSISTANT_MIN_SPEECH_SEC) or elapsed >= ASSISTANT_MAX_SEC:
            wav_bytes = _pcm16_to_wav_bytes(self._assistant_chunks, TARGET_SR)
            logger.info("Ассистент: записано %.2f с (%d байт)", elapsed, len(wav_bytes))
            self._reset_recognizers()
            self._cooldown_until = now + 0.6
            self._emit_assistant_state("captured")
            if self._on_assistant_audio is not None:
                try:
                    self._on_assistant_audio(wav_bytes)
                except Exception:
                    logger.exception("Ошибка в on_assistant_audio")

    def _trigger_command(self, action_id: str, phrase: str, now: float) -> None:
        self._reset_recognizers()
        self._cooldown_until = now + CMD_COOLDOWN_SEC
        logger.info("Голосовая команда ПК: %s ('%s')", action_id, phrase)
        if self._on_command is None:
            return
        try:
            self._on_command(action_id, phrase)
        except Exception:
            logger.exception("Ошибка в обработчике on_command")

    def _run_loop(self) -> None:
        while not self._stop_event.is_set():
            if not self.enabled:
                self._wake_event.wait(timeout=0.5)
                continue

            if not self._ensure_model():
                self._stop_event.wait(timeout=5.0)
                continue

            preferred_mic = read_handy_microphone_name()
            try:
                dev_idx, dev_sr, dev_name = find_input_device(preferred_mic)
            except Exception as exc:
                logger.warning("Микрофон не найден: %s; переинициализация PortAudio", exc)
                reinit_portaudio()
                self._stop_event.wait(timeout=2.0)
                continue

            # Пробуем открыть сразу на 16 кГц (Windows MME делает качественный аппаратный ресемплинг без алиасинга)
            stream_sr = TARGET_SR
            try:
                sd.check_input_settings(device=dev_idx, channels=1, dtype="int16", samplerate=TARGET_SR)
            except Exception:
                stream_sr = dev_sr

            blocksize = max(256, int(round(stream_sr * CHUNK_SEC)))
            logger.info("VoiceTrigger слушает микрофон [%d] %s (%d Гц)", dev_idx, dev_name, stream_sr)
            last_dev_check = time.monotonic()

            try:
                with sd.RawInputStream(
                    device=dev_idx,
                    channels=1,
                    samplerate=stream_sr,
                    dtype="int16",
                    blocksize=blocksize,
                ) as stream:
                    while not self._stop_event.is_set():
                        with self._lock:
                            enabled = self._enabled
                            state = self._state
                            changed = self._state_changed
                            self._state_changed = False

                        if not enabled:
                            break

                        now = time.monotonic()
                        if changed:
                            self._reset_recognizers()
                            if state == "recording":
                                # Не отбрасываем начало речи: оставляем только короткий буфер
                                # против хвоста слова «запись»
                                self._cooldown_until = min(self._cooldown_until, now + REC_ENTRY_COOLDOWN_SEC)
                            elif state == "idle":
                                # Как только Handy вернулся в idle, сразу готовы слышать новое «запись»
                                self._cooldown_until = min(self._cooldown_until, now + IDLE_ENTRY_COOLDOWN_SEC)

                        raw_buf, _overflowed = stream.read(blocksize)
                        raw_pcm = bytes(raw_buf)
                        now = time.monotonic()

                        if state in ("idle", "recording"):
                            rms = pcm16_rms(raw_pcm)
                            pcm16 = resample_int16(raw_pcm, stream_sr, TARGET_SR)
                            self._process_chunk(pcm16, rms, state, now)

                        if now - last_dev_check >= DEVICE_RECHECK_SEC:
                            last_dev_check = now
                            self._reload_commands_if_changed()
                            new_pref = read_handy_microphone_name()
                            if new_pref != preferred_mic:
                                logger.info("Сменился микрофон в Handy: %s -> %s", preferred_mic, new_pref)
                                reinit_portaudio()
                                break
                            if new_pref is None:
                                try:
                                    cur_idx, _, cur_name = find_input_device(None)
                                    if cur_idx != dev_idx or cur_name != dev_name:
                                        logger.info("Сменился системный микрофон: %s -> %s", dev_name, cur_name)
                                        break
                                except Exception:
                                    break
            except Exception as exc:
                logger.warning("Сбой аудиопотока (%s): %s; переинициализация через 1.5 с", dev_name, exc)
                reinit_portaudio()
                self._stop_event.wait(timeout=1.5)
