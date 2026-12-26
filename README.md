# Desktop Voice Input (Qwen3-ASR for Windows)

A lightweight, ultra-low-latency global voice dictation tool for **Windows 11**, powered by local **Qwen3-ASR (`0.6B` / `1.7B`)** on NVIDIA GPU (with CPU fallback & OpenAI-compatible cloud API switching).

Hold a global hotkey in **any app** (browser, IDE, chat, terminal, LLM UI) → speak → release → transcribed, cleaned, and pasted right at your cursor in **~0.4–0.6s** while preserving your original clipboard.

---

## Key Features

- **Native Windows 11 WASAPI Communications AEC**: Opens the capture stream with `IAudioClient2::SetClientProperties(AudioCategory_Communications)` to activate Windows 11 *Voice Clarity* Acoustic Echo Cancellation (with `WinMM` fallback toggle).
- **Phone-Grade Audio Preprocessing (`audio_engine.py`)**: Automatic leading/trailing silence trimming (VAD), utterance-level AGC loudness normalization (`-16 dBFS`) + soft-knee peak limiter, and anti-aliased 48 kHz → 16 kHz polyphase resampling.
- **Local `Qwen3-ASR` + Switchable Cloud Backend (`asr_backends.py`)**:
  - One-click tray switching between **`Qwen3-ASR-0.6B`** (~1.5 GB VRAM, ~0.4s), **`Qwen3-ASR-1.7B`** (~3.9 GB VRAM, ~0.6s, high accuracy for code-switching & accented foreign speech), and **OpenAI-compatible Cloud API** (Groq / SiliconFlow / OpenAI).
  - Offline-first SSD loading (`local_files_only=True`), **keep-warm idle step-down** (automatically steps `1.7B` down to always-warm `0.6B` when idle, serving wake-up speech instantly then silently restoring `1.7B`), and decoupled background transcription queue — **you can always record even while the model is still loading**.
- **3-Tier Dynamic Game VRAM Saver (Zero CUDA Overhead via `nvml.dll`)**:
  - **Normal**: Keeps your main model (`1.7B`) warm.
  - **Game Light**: Detects fullscreen games or high external GPU VRAM usage → automatically downscales to warm `0.6B` (~1.5 GB) so chatting mid-game stays instant without reloading.
  - **Game Critical**: When total free VRAM drops critically low → releases GPU VRAM completely (`0 MB`) and falls back to multi-core CPU `0.6B`.
  - Also supports strict 0-VRAM CPU Game Mode (`cpu_06b`) or manual off.
- **Dual-Hand Global Hotkeys (`app.py`)**:
  - Default **Right Shift** (single key) + **Left Alt + Q** (combo) simultaneously active, with Win32 low-level hook suppression, `#MenuMaskKey` anti-menu-bar guard, strict FIFO event queue (zero sticky-key race conditions), `Esc` instant cancel, and configurable max duration & silence timeout.
  - Supports both **Push-to-Talk (Hold)** and **Toggle + VAD Auto-Stop** modes.
- **Smart Post-Processing & Pinyin Homophone Matcher (`postprocess.py`)**:
  - Zero-latency Chinese (`呃/嗯/那个/就是说`) & English (`uh/um/erm`) hesitation filler removal.
  - Multi-scene live-reloaded glossary (`glossary.json`), regex replacements, and **`pypinyin` automatic homophone correction** with exclusion whitelist protection.
  - Foreign-language context isolation when locking target languages (`Chinese / Cantonese / English / Spanish / Portuguese / Japanese / Korean / Russian / Arabic / Hindi / Indonesian`).
- **Polished Windows Desktop UX (`overlay.py`, `clipboard_paste.py`)**:
  - Non-focus-stealing bottom-center floating pill (`WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW`) with live audio level bar and 3 modes (`hide_on_paste`, `hidden`, `preview`).
  - Proactive CoreAudio microphone mute/unplugged monitor with color-coded tray badges + 1.8s live no-audio reminder for hardware-muted USB mics.
  - Clipboard save/restore around `Ctrl+V` paste, 1-click tray restart, and 1-click Windows Startup toggle.

---

## Quick Start (Windows 10/11)

### 1. Environment Setup (Python 3.10–3.13)

```powershell
git clone https://github.com/crackerPioneer/desktop-voice-input.git
cd desktop-voice-input

python -m venv .venv
.\.venv\Scripts\activate

# 1) Install PyTorch matching your NVIDIA CUDA version (example: CUDA 12.8 for RTX 50/40/30 series)
pip install torch torchaudio --index-url https://download.pytorch.org/whl/cu128

# 2) Install dependencies
pip install -r requirements.txt
```

### 2. Run

- **Silent background tray launch (recommended)**: double-click `start_silent.vbs`
- **Terminal launch with live logs**: double-click `start_voice_input.bat`

On first launch:
- `config.json` and `glossary.json` are automatically created from `config.example.json` and `glossary.example.json`.
- `Qwen/Qwen3-ASR-0.6B` (~1.5 GB) downloads automatically to the local HuggingFace cache; afterwards startup loads offline directly from disk.

### 3. Usage

- Hold **`Right Shift`** or **`Left Alt + Q`** in any text input box, speak, and release to paste.
- Press **`Esc`** while recording to cancel immediately.
- Right-click the **system tray microphone icon** to switch models (`0.6B` / `1.7B` / Cloud API), lock recognition language, edit `glossary.json`, free VRAM, toggle autostart, or open **高级设置 (Advanced Settings)**.

---

## Project Structure

| File | Description |
| :--- | :--- |
| `app.py` | System tray daemon, low-level dual-hotkey hook, FIFO controller, decoupled ASR queue & 3-tier GPU monitor |
| `audio_engine.py` | Native WASAPI Communications AEC recorder, WinMM fallback, CoreAudio mic mute monitor, AGC/VAD/resampling DSP |
| `asr_backends.py` | Local `Qwen3-ASR` (GPU/CPU) & OpenAI-compatible Cloud API backends + zero-VRAM `nvml.dll` GPU monitor |
| `postprocess.py` | Chinese/English filler removal, grouped glossary hot-reloading, `pypinyin` homophone matcher & optional LLM polish |
| `overlay.py` | Non-focus-stealing bottom-center Tkinter/Win32 floating status pill |
| `clipboard_paste.py` | Native Win32 Unicode clipboard save/restore & safe `SendInput` `Ctrl+V` |
| `config.example.json` | Default configuration template (auto-copied to gitignored `config.json` on first run) |
| `glossary.example.json` | Default multi-scene glossary & Pinyin hotword template (auto-copied to gitignored `glossary.json`) |
| `start_silent.vbs` / `start_voice_input.bat` | Portable silent & console launchers |

---

## License

MIT License © 2026 [crackerPioneer](https://github.com/crackerPioneer)
