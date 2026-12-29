# Handy Voice Agent

Hybrid Windows voice assistant and desktop Computer Use agent combining zero-token offline command spotting (**Vosk**), multimodal **Gemini** function calling (15 native Win32/WinRT tools), and a vision-action **Computer Use** loop (`SendInput`, hardware `Esc` kill-switch) inside a pure-`ctypes` system tray daemon.

## Architecture

```mermaid
flowchart LR
    Mic["16 kHz PCM Stream\n(sounddevice MME)"] --> L0["Tier 0: Offline Vosk\n(0 tokens, 344 MB RAM)"]
    L0 -->|"Local command"| PC["Win32 / WinRT Executor\n(Windows, Media SMTC, Brightness, Optional BT IPC)"]
    L0 -->|"Dictation wake"| Dict["Handy Dictation CLI\n(Focus restore + WH_KEYBOARD_LL Enter)"]
    L0 -->|"Assistant wake + WAV capture"| L1["Tier 1: Gemini Router\n(Native WAV + 15 Tool Declarations)"]
    L1 -->|"Direct tool call"| PC
    L1 -->|"Short answer"| OSD["OLED Dark OSD Overlay\n(No focus steal)"]
    L1 -->|"Visual UI task"| L2["Tier 2: Computer Use Agent\n(mss 1280px -> Interactions API -> Win32 SendInput)"]
    L2 -->|"Esc key"| Stop["Immediate Abort"]
```

### Three Execution Tiers

1. **Tier 0 – Offline Wake & Command Spotter (`voice_trigger.py`, `pc_commands.py`):**
   - Runs continuously on 16 kHz mono PCM with adaptive noise-floor gating and pre-roll buffering.
   - Executes deterministic desktop commands (app focus/launch, Alt+Tab history, WinRT SMTC media controls, display brightness, optional local Bluetooth IPC adapter) with **0 API tokens** and minimal latency.
2. **Tier 1 – Multimodal Tool-Calling Router (`voice_assistant.py`):**
   - Captures raw WAV audio after the assistant wake phrase (supporting both separated and continuous speech with pre-roll) and sends it alongside the live list of top-level window handles (`hwnd`) to Gemini.
   - Supports **15 declarative tools**: `open_app`, `focus_window`, `type_text` (Unicode UTF-16LE), `press_hotkey`, `switch_window`, `minimize_active_window`, `set_brightness`, `adjust_brightness`, `volume_control`, `media_control`, `bluetooth_control`, `open_url`, `web_search`, `set_timer`, and `run_computer_use`.
   - Renders status and concise answers in a frameless, non-focus-stealing OLED overlay (`osd_overlay.py`).
3. **Tier 2 – Vision-Action Desktop Computer Use (`computer_use_agent.py`):**
   - Triggered only when direct tools are insufficient. Captures 1280 px screenshots via `mss`, queries Gemini Interactions API (`environment="desktop"`), and executes mouse/keyboard/scroll actions via low-level Win32 `SendInput`.
   - Monitored by a background `GetAsyncKeyState(VK_ESCAPE)` watcher so pressing `Esc` halts execution at any step.

## Memory Optimization Benchmark (-79% Private RAM)

Profiling the background Python + Vosk daemon on Windows revealed ~1.63 GB of private committed memory caused by `numpy` (`libscipy_openblas64_.dll`) and multi-threaded OpenBLAS arena pre-allocation inside `libvosk.dll`:

| Configuration | Private RAM | Key Engineering Changes |
|---|---:|---|
| Baseline (`numpy` + default `vosk` + 2 recognizers) | **~1 632 MB** | Default OpenBLAS thread arenas (8 x 128 MB) + SciPy/NumPy DLL |
| Optimized (`voice_trigger.py`) | **~344 MB (-79%)** | Removed `numpy` (replaced with stdlib `sd.RawInputStream`, `pcm16_rms`, `resample_int16`); lazy-imported `vosk` under temporary single-core `SetProcessAffinityMask` + `OPENBLAS_NUM_THREADS=1` via `msvcrt._putenv` during `Model()` load & 1-chunk warmup, then restored affinity; shared a single `KaldiRecognizer` with `Reset()`. |

## Repository Layout

- `handy_tray.pyw` – Pure Win32 `ctypes` system tray daemon (`Shell_NotifyIconW`, `SetWinEventHook`, `WH_KEYBOARD_LL`).
- `voice_trigger.py` – Offline Vosk audio stream, noise-floor VAD, dictation triggers, and WAV pre-roll capture.
- `voice_assistant.py` – Gemini audio router, 15 tool declarations, and timer/dispatcher logic.
- `computer_use_agent.py` – Screenshot-action Computer Use loop with Win32 `SendInput` and `Esc` abort.
- `pc_commands.py` – Win32 window enumeration/focus, WinRT SMTC media control, brightness, and optional Bluetooth IPC adapter.
- `osd_overlay.py` – Non-focus-stealing OLED Dark status pill overlay.
- `scripts/generate_icons.py` – 4x supersampled tray icon generator (`icons/*.ico`).
- `tests/` – 24 mocked unit tests covering VAD/wake state machine, assistant WAV capture, tool dispatch, and Computer Use actions.

## Quick Start (Windows 10/11, Python 3.11+)

```powershell
python -m venv .venv
.\.venv\Scripts\activate
pip install -r requirements.txt
```

1. Download a Vosk model (e.g. `vosk-model-small-ru-0.22`) into `%LOCALAPPDATA%\HandyTray\models\vosk-model-small-ru-0.22`.
2. Copy `commands.example.json` to `commands.json` and customize app paths / phrases.
3. Configure your API key via `.env` / environment variable `GEMINI_API_KEY` (or `%LOCALAPPDATA%\HandyTray\secrets.json`):
   ```powershell
   copy .env.example .env
   ```
4. Launch in the system tray:
   ```powershell
   pythonw handy_tray.pyw
   ```

## Running Tests

All 24 unit tests run completely offline with mocked audio recognizers and Win32 hooks:

```powershell
pytest -v
```

## License

MIT License – see [LICENSE](LICENSE).
