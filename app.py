import ctypes
import json
import logging
import os
import queue
import subprocess
import sys
import threading
import time
from pathlib import Path

os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")
os.environ.setdefault("HF_HUB_DISABLE_PROGRESS_BARS", "1")
os.environ.setdefault("TRANSFORMERS_VERBOSITY", "error")

# Ensure pythonw.exe (where stdout/stderr are None) never crashes tqdm/transformers/print
if sys.stdout is None:
    sys.stdout = open(os.devnull, "w", encoding="utf-8")
if sys.stderr is None:
    sys.stderr = open(os.devnull, "w", encoding="utf-8")

APP_DIR = Path(__file__).resolve().parent
CONFIG_PATH = APP_DIR / "config.json"
GLOSSARY_PATH = APP_DIR / "glossary.json"
LOG_PATH = APP_DIR / "voice_input.log"
STARTUP_VBS_NAME = "VoiceInputTray.vbs"

_handlers = [logging.FileHandler(LOG_PATH, encoding="utf-8")]
if sys.stdout is not None and sys.stdout.name != os.devnull:
    _handlers.append(logging.StreamHandler(sys.stdout))

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=_handlers,
)
log = logging.getLogger("voice_input")

from audio_engine import MicStatusMonitor, StreamingWASAPIRecorder, StreamingWinMMRecorder, preprocess_audio
from asr_backends import GpuGameMonitor, create_backend
from clipboard_paste import paste_text_to_cursor, send_menu_mask_key
from overlay import FloatingPillOverlay
from postprocess import TextPostProcessor

HOTKEY_VKS = {
    "shift_r": (0xA1, "右 Shift"),
    "ctrl_r": (0xA3, "右 Ctrl"),
    "f8": (0x77, "F8"),
    "f9": (0x78, "F9"),
    "f13": (0x7C, "F13 (宏键)"),
    "scroll_lock": (0x91, "ScrollLock"),
    "alt_r": (0xA5, "右 Alt"),
    "caps_lock": (0x14, "CapsLock"),
}

SECONDARY_HOTKEYS = {
    "alt_l+q": (0xA4, 0x51, "左 Alt + Q"),
    "alt_l+space": (0xA4, 0x20, "左 Alt + 空格"),
    "alt_l+grave": (0xA4, 0xC0, "左 Alt + `"),
    "": (0, 0, "关闭左手热键"),
}

LOCAL_MODELS = [
    ("Qwen/Qwen3-ASR-0.6B", "Qwen3-ASR-0.6B（轻快 · ~1.5G 显存）"),
    ("Qwen/Qwen3-ASR-1.7B", "Qwen3-ASR-1.7B（高精度/外语强 · ~4G 显存）"),
]

LANGUAGE_OPTIONS = [
    (None, "自动检测（中英混说默认）"),
    ("Chinese", "中文 (Chinese)"),
    ("Cantonese", "粤语 (Cantonese)"),
    ("English", "英语 (English)"),
    ("Spanish", "西班牙语 (Spanish)"),
    ("Portuguese", "葡萄牙语 (Portuguese)"),
    ("Japanese", "日语 (Japanese)"),
    ("Korean", "韩语 (Korean)"),
    ("Russian", "俄语 (Russian)"),
    ("Arabic", "阿拉伯语 (Arabic)"),
    ("Hindi", "印地语 (Hindi)"),
    ("Indonesian", "印尼语 (Indonesian)"),
]

OVERLAY_MODES = {
    "hide_on_paste": "发送后立即消失（默认）",
    "hidden": "完全隐藏悬浮窗",
    "preview": "发送后短暂预览 1.5s",
}

MAX_DURATION_OPTIONS = [30, 45, 60, 120]
AUTO_UNLOAD_OPTIONS = [
    (10, "10 分钟"),
    (30, "30 分钟（默认）"),
    (60, "60 分钟"),
    (0, "永不触发"),
]

IDLE_POLICY_OPTIONS = [
    ("keep_small", "大模型闲置降级保底 0.6B（推荐 · 随时秒出）"),
    ("unload_all", "闲置彻底腾空显存（0 MB）"),
]

GAME_MODE_OPTIONS = [
    ("gpu_06b", "策略1：游戏常驻 0.6B GPU，显存告急才腾空（默认）"),
    ("cpu_06b", "策略2：游戏严格 0 显存，常驻 28 核 CPU 跑 0.6B"),
    ("off", "关闭自动检测"),
]

WM_KEYDOWN = 0x0100
WM_KEYUP = 0x0101
WM_SYSKEYDOWN = 0x0104
WM_SYSKEYUP = 0x0105
LLKHF_INJECTED = 0x10
VK_ESCAPE = 0x1B


def beep_async(freq: int, dur_ms: int):
    def _play():
        try:
            import winsound
            winsound.Beep(freq, dur_ms)
        except Exception:
            pass
    threading.Thread(target=_play, daemon=True).start()


def make_tray_icon_image(color_hex: str, badge: str | None = None):
    from PIL import Image, ImageDraw

    size = 64
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.ellipse([4, 4, 60, 60], fill="#18181b", outline=color_hex, width=5)
    mic_color = "#71717a" if badge == "no_mic" else color_hex
    d.rounded_rectangle([24, 15, 40, 38], radius=8, fill=mic_color)
    d.arc([18, 24, 46, 46], start=0, end=180, fill=mic_color, width=4)
    d.line([32, 46, 32, 53], fill=mic_color, width=4)
    d.line([23, 53, 41, 53], fill=mic_color, width=4)
    if badge == "muted":
        # Bold red diagonal slash across microphone
        d.line([14, 14, 50, 50], fill="#ef4444", width=6)
    elif badge == "no_mic":
        # Bold X across microphone
        d.line([15, 15, 49, 49], fill="#e11d48", width=6)
        d.line([49, 15, 15, 49], fill="#e11d48", width=6)
    return img


def get_startup_vbs_path() -> Path:
    appdata = os.environ.get("APPDATA", "")
    return Path(appdata) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup" / STARTUP_VBS_NAME


def is_autostart_enabled() -> bool:
    return get_startup_vbs_path().exists()


def toggle_autostart() -> bool:
    p = get_startup_vbs_path()
    if p.exists():
        p.unlink(missing_ok=True)
        return False
    pyw = APP_DIR / ".venv" / "Scripts" / "pythonw.exe"
    exe = str(pyw) if pyw.exists() else "pythonw.exe"
    vbs = (
        'Set WshShell = CreateObject("WScript.Shell")\r\n'
        f'WshShell.CurrentDirectory = "{APP_DIR}"\r\n'
        f'WshShell.Run """{exe}"" ""{APP_DIR / "app.py"}""", 0, False\r\n'
    )
    p.write_text(vbs, encoding="utf-8")
    return True


def ensure_default_files():
    import shutil

    for target, example in [
        (CONFIG_PATH, APP_DIR / "config.example.json"),
        (GLOSSARY_PATH, APP_DIR / "glossary.example.json"),
    ]:
        if not target.exists() and example.exists():
            shutil.copy2(example, target)


class VoiceInputApp:
    def __init__(self):
        ensure_default_files()
        self.cfg = self._load_config()
        self.post = TextPostProcessor(GLOSSARY_PATH)
        self.recorder = self._create_recorder()
        self.backend = create_backend(self.cfg)
        self.overlay = FloatingPillOverlay(mode=self.cfg.get("overlay_mode", "hide_on_paste"))
        self.mic_monitor = MicStatusMonitor(poll_interval_sec=1.0, on_change=self._on_mic_status_changed)
        self.gpu_monitor = GpuGameMonitor()
        self._game_tier = "normal"  # "normal" | "game_light" | "game_critical"
        self._idle_downgraded = False
        self._game_calm_since: float | None = None
        self._critical_recover_since: float | None = None

        # Recording state is completely decoupled from background ASR loading/inference!
        self._recording = False
        self._rec_lock = threading.Lock()
        self._active_hotkey: str | None = None  # None | "primary" | "secondary"
        self._pressed_vks: set[int] = set()
        self._swallow_secondary_until_up = False

        self._event_q: queue.Queue = queue.Queue()
        self._asr_q: queue.Queue = queue.Queue()
        self._asr_busy = False

        self._last_latency = 0.0
        self._last_text = ""
        self._stop_all = threading.Event()
        self._listener = None
        self._tray = None

    def _create_recorder(self):
        if self.cfg.get("audio", {}).get("use_wasapi_aec", True):
            return StreamingWASAPIRecorder(communications_aec=True, chunk_ms=60)
        return StreamingWinMMRecorder(
            sample_rate=int(self.cfg["audio"].get("sample_rate", 48000)),
            chunk_ms=60,
        )

    def _load_config(self) -> dict:
        return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))

    def _save_config(self):
        CONFIG_PATH.write_text(json.dumps(self.cfg, ensure_ascii=False, indent=2), encoding="utf-8")

    def _target_vk(self) -> int:
        hk = self.cfg.get("hotkey", "shift_r")
        return HOTKEY_VKS.get(hk, HOTKEY_VKS["shift_r"])[0]

    def _secondary_vks(self) -> tuple[int, int]:
        sk = self.cfg.get("secondary_hotkey", "alt_l+q") or ""
        info = SECONDARY_HOTKEYS.get(sk)
        if not info:
            return (0, 0)
        return (info[0], info[1])

    def _hotkey_label(self) -> str:
        hk = self.cfg.get("hotkey", "shift_r")
        primary = HOTKEY_VKS.get(hk, (0xA1, hk))[1]
        sk = self.cfg.get("secondary_hotkey", "alt_l+q") or ""
        if sk and sk in SECONDARY_HOTKEYS:
            return f"{primary} / {SECONDARY_HOTKEYS[sk][2]}"
        return primary

    def _lang_short_label(self) -> str:
        lang = self.cfg.get("local_qwen", {}).get("language")
        for val, lbl in LANGUAGE_OPTIONS:
            if val == lang:
                return "自动" if val is None else lbl.split(" ")[0]
        return str(lang)

    def _on_mic_status_changed(self, new_status: str):
        log.info("Microphone status changed -> %s (muted=%s, vol=%.1f%%)", new_status, self.mic_monitor.is_muted, self.mic_monitor.volume_pct)
        self._refresh_tray_visual()

    def _set_tray_icon(self, color: str, badge: str | None = None, title: str | None = None):
        if self._tray is not None:
            try:
                self._tray.icon = make_tray_icon_image(color, badge=badge)
                if title is not None:
                    self._tray.title = title
            except Exception:
                pass

    def _refresh_tray_visual(self):
        mic_st = self.mic_monitor.status
        if self._recording:
            self._set_tray_icon("#ef4444", None, "正在录音…")
        elif mic_st == "no_mic":
            self._set_tray_icon("#e11d48", "no_mic", "⚠ 未检测到可用麦克风")
        elif mic_st == "muted":
            self._set_tray_icon("#f97316", "muted", "⚠ 麦克风已静音")
        elif self._asr_busy or self.backend.is_loading:
            self._set_tray_icon("#38bdf8", None, f"正在处理 ({self.backend.short_name})…")
        elif self.backend.is_loaded:
            self._set_tray_icon("#22c55e", None, f"语音输入就绪 ({self.backend.short_name})")
        else:
            self._set_tray_icon("#a1a1aa", None, "语音输入待命（显存已释放）")
        if self._tray is not None:
            try:
                self._tray.update_menu()
            except Exception:
                pass

    # --- FIFO Hotkey Event Worker (strict ordering, never blocks on ASR!) ---
    def _event_worker_loop(self):
        while not self._stop_all.is_set():
            try:
                ev = self._event_q.get(timeout=0.5)
            except queue.Empty:
                continue
            if ev == "quit":
                break
            try:
                if ev == "down":
                    self._handle_hotkey_down()
                elif ev == "up":
                    self._handle_hotkey_up()
                elif ev == "stop":
                    self._finish_recording_and_enqueue()
                elif ev == "cancel":
                    self._cancel_recording()
            except Exception:
                log.exception("Error handling hotkey event %r", ev)

    def _handle_hotkey_down(self):
        # Proactive mic availability / mute guard (reads pre-cached CoreAudio state in 0ms)
        mic_st = self.mic_monitor.status
        if not self._recording and mic_st in ("no_mic", "muted"):
            if self.cfg["audio"].get("beep_cues", True):
                beep_async(330 if mic_st == "no_mic" else 390, 110)
            if mic_st == "no_mic":
                self.overlay.show_info("未检测到可用麦克风，请检查连接", "#e11d48", 2.0, force=True)
            else:
                self.overlay.show_info("麦克风已静音，请先取消静音", "#f97316", 2.0, force=True)
            log.warning("Blocked recording start because mic_status=%s", mic_st)
            return

        mode = self.cfg.get("mode", "hold")
        with self._rec_lock:
            if mode == "toggle_vad":
                if self._recording:
                    stop_now = True
                else:
                    self._recording = True
                    stop_now = False
            else:
                if self._recording:
                    return
                if self._active_hotkey is None:
                    return
                self._recording = True
                stop_now = False

        if stop_now:
            self._finish_recording_and_enqueue()
        else:
            self._start_recording()

    def _handle_hotkey_up(self):
        if self.cfg.get("mode", "hold") != "hold":
            return
        with self._rec_lock:
            if not self._recording:
                return
        self._finish_recording_and_enqueue()

    def _cancel_recording(self):
        with self._rec_lock:
            if not self._recording:
                return
            self._recording = False
        try:
            self._active_hotkey = None
            self._swallow_secondary_until_up = False
            self.recorder.stop()
            log.info("Recording cancelled by user")
            self.overlay.show_info("已取消录音", "#a1a1aa", 0.9)
        except Exception:
            log.exception("Failed cancelling recording")
        finally:
            self._refresh_tray_visual()

    def _start_recording(self):
        mode = self.cfg.get("mode", "hold")
        max_sec = float(self.cfg.get("max_record_sec", 45.0))
        sil_timeout = float(self.cfg.get("hold_silence_timeout_sec", 8.0))
        loading_note = "模型加载中·录完即转" if self.backend.is_loading else f"上限{int(max_sec)}s · Esc取消"

        if self.cfg["audio"].get("beep_cues", True):
            beep_async(880, 55)
        self._refresh_tray_visual()
        self.overlay.show_recording(-55.0, 0.0, loading_note)

        heard_sound = {"yes": False}

        def on_level(db: float, elapsed: float):
            if not self._recording:
                return
            if db > -68.0:
                heard_sound["yes"] = True
            if not heard_sound["yes"] and elapsed >= 1.8:
                self.overlay.show_recording(
                    db,
                    elapsed,
                    color="#f97316",
                    custom_label=f"暂无声音 · 请检查麦顶红灯 ({elapsed:.1f}s)",
                )
            else:
                hint = "模型加载中·录完即转" if self.backend.is_loading else f"上限{int(max_sec)}s · Esc取消"
                self.overlay.show_recording(db, elapsed, hint)

        vad_cfg = None
        if mode == "toggle_vad":
            vad_cfg = {
                "threshold_db": float(self.cfg.get("vad_threshold_db", -38.0)),
                "silence_sec": float(self.cfg.get("vad_silence_sec", 1.3)),
                "on_auto_stop": lambda: self._event_q.put("stop"),
            }

        def on_timeout_stop():
            self._active_hotkey = None
            self._event_q.put("stop")

        try:
            self.recorder.start(
                on_level=on_level,
                max_sec=max_sec,
                vad_auto_stop=vad_cfg,
                on_max_sec=on_timeout_stop,
                silence_timeout_sec=sil_timeout if mode == "hold" else 0.0,
                on_silence_timeout=on_timeout_stop,
            )
            log.info("Recording started (mode=%s, max=%.0fs)", mode, max_sec)
        except Exception as e:
            log.exception("Failed to start recording")
            with self._rec_lock:
                self._recording = False
            self._active_hotkey = None
            self._refresh_tray_visual()
            self.overlay.show_info(f"录音启动失败: {e}", "#ef4444", 2.0)

    def _finish_recording_and_enqueue(self):
        with self._rec_lock:
            if not self._recording:
                return
            self._recording = False

        try:
            samples, dur = self.recorder.stop()
            if self.cfg["audio"].get("beep_cues", True):
                beep_async(660, 55)

            min_dur = float(self.cfg.get("min_record_sec", 0.35))
            if dur < min_dur:
                log.info("Ignored short tap (%.2fs < %.2fs)", dur, min_dur)
                self.overlay.hide()
                return

            audio_cfg = self.cfg["audio"]
            actual_sr = int(getattr(self.recorder, "sample_rate", audio_cfg.get("sample_rate", 48000)))
            audio_16k, ameta = preprocess_audio(
                samples,
                orig_sr=actual_sr,
                target_sr=int(audio_cfg.get("target_asr_rate", 16000)),
                target_rms_dbfs=float(audio_cfg.get("target_rms_dbfs", -16.0)),
                max_gain_db=float(audio_cfg.get("max_gain_db", 18.0)),
                trim_silence=bool(audio_cfg.get("trim_silence", True)),
            )
            if ameta.get("empty") or audio_16k.size < 1600:
                log.info("No speech detected in %.2fs clip (meta=%s)", dur, ameta)
                if dur >= 1.0 and float(ameta.get("raw_rms_dbfs", 0.0)) <= -80.0:
                    self.overlay.show_info("未收到声音（请检查麦顶是否静音）", "#f97316", 1.8, force=True)
                else:
                    self.overlay.show_info("未检测到有效人声", "#a1a1aa", 1.1)
                return

            if self.backend.is_loading or not self.backend.is_loaded:
                self.overlay.show_loading(f"已收音，正加载 {self.backend.short_name}…")
            else:
                self.overlay.show_transcribing()
            self._asr_q.put((audio_16k, ameta, dur))
        except Exception as e:
            log.exception("Error finalizing recorded audio")
            self.overlay.show_info(f"录音处理出错: {str(e)[:28]}", "#ef4444", 2.0)
        finally:
            self._refresh_tray_visual()

    # --- Dedicated Background ASR Worker (never blocks new recordings!) ---
    def _asr_worker_loop(self):
        while not self._stop_all.is_set():
            try:
                item = self._asr_q.get(timeout=0.5)
            except queue.Empty:
                continue
            if item is None:
                break

            audio_16k, ameta, dur = item
            self._asr_busy = True
            self._refresh_tray_visual()
            try:
                def on_status(st: str):
                    if self._recording:
                        return
                    if st == "loading":
                        self.overlay.show_loading(f"正在加载 {self.backend.short_name}…")
                    elif st == "transcribing":
                        self.overlay.show_transcribing()

                locked_lang = self.cfg.get("local_qwen", {}).get("language")
                is_foreign = locked_lang not in (None, "Chinese", "English", "Cantonese")
                ctx = (
                    self.post.get_context_prompt(foreign_only=is_foreign)
                    if self.cfg["postprocess"].get("use_glossary", True)
                    else ""
                )
                raw_text, meta = self.backend.transcribe(
                    audio_16k,
                    sample_rate=int(self.cfg["audio"].get("target_asr_rate", 16000)),
                    context=ctx,
                    on_status=on_status,
                )
                final_text = self.post.process(raw_text, self.cfg["postprocess"])
                lat = float(meta.get("latency_sec", 0.0))
                log.info(
                    "ASR [%s] done in %.2fs | audio=%.2fs gain=%+.1fdB | raw=%r -> final=%r",
                    self.backend.short_name,
                    lat,
                    ameta.get("duration_sec", dur),
                    ameta.get("gain_applied_db", 0.0),
                    raw_text,
                    final_text,
                )

                if not final_text:
                    if not self._recording:
                        self.overlay.show_info("识别结果为空", "#a1a1aa", 1.1)
                    continue

                self._last_latency = lat
                self._last_text = final_text
                paste_cfg = self.cfg.get("paste") or {}
                ok = paste_text_to_cursor(
                    final_text,
                    restore_clipboard=bool(paste_cfg.get("restore_clipboard", True)),
                    paste_delay_ms=int(paste_cfg.get("paste_delay_ms", 60)),
                    restore_delay_ms=int(paste_cfg.get("restore_delay_ms", 220)),
                )
                if not self._recording:
                    if ok:
                        self.overlay.show_done(final_text, lat)
                    else:
                        self.overlay.show_info("剪贴板写入失败", "#ef4444", 1.8)

                # If we served this first utterance quickly via idle-downgraded 0.6B, silently warm 1.7B back
                if self._idle_downgraded and self._game_tier == "normal" and self._asr_q.empty():
                    self._idle_downgraded = False

                    def _restore_preferred():
                        if self._game_tier != "normal" or self._recording:
                            return
                        self.backend.set_runtime_override(None, None)
                        try:
                            self.backend.load()
                            log.info("Silently restored preferred model %s after wake-up", self.backend.short_name)
                        except Exception:
                            log.exception("Failed restoring preferred model after wake-up")
                        self._refresh_tray_visual()

                    threading.Thread(target=_restore_preferred, daemon=True).start()
            except Exception as e:
                log.exception("Transcription pipeline error")
                if not self._recording:
                    self.overlay.show_info(f"转写出错: {str(e)[:32]}", "#ef4444", 2.5)
            finally:
                self._asr_busy = False
                self._refresh_tray_visual()

    def _start_keyboard_hook(self):
        from pynput import keyboard

        user32 = ctypes.windll.user32
        user32.GetAsyncKeyState.argtypes = [ctypes.c_int]
        user32.GetAsyncKeyState.restype = ctypes.c_short

        def win32_event_filter(msg, data):
            if data.flags & LLKHF_INJECTED:
                return True

            vk = data.vkCode
            is_down = msg in (WM_KEYDOWN, WM_SYSKEYDOWN)
            is_up = msg in (WM_KEYUP, WM_SYSKEYUP)
            if not is_down and not is_up:
                return True

            if vk == VK_ESCAPE and is_down and self._recording:
                self._active_hotkey = None
                self._swallow_secondary_until_up = False
                self._event_q.put("cancel")
                if self._listener is not None:
                    self._listener.suppress_event()
                return True

            primary_vk = self._target_vk()
            sec_mod, sec_key = self._secondary_vks()

            if sec_mod and vk == sec_mod:
                if is_down:
                    self._pressed_vks.add(vk)
                elif is_up:
                    self._pressed_vks.discard(vk)
                    if self._active_hotkey == "secondary":
                        self._active_hotkey = None
                        self._swallow_secondary_until_up = True
                        self._event_q.put("up")
                return True

            if vk == primary_vk:
                if is_down:
                    if self._active_hotkey is None:
                        self._active_hotkey = "primary"
                        self._event_q.put("down")
                    if self._listener is not None:
                        self._listener.suppress_event()
                elif is_up:
                    if self._active_hotkey == "primary":
                        self._active_hotkey = None
                        self._event_q.put("up")
                    elif self._recording:
                        self._event_q.put("stop")
                    if self._listener is not None:
                        self._listener.suppress_event()
                return True

            if sec_mod and sec_key and vk == sec_key:
                if self._swallow_secondary_until_up:
                    if is_up:
                        self._swallow_secondary_until_up = False
                    if self._listener is not None:
                        self._listener.suppress_event()
                    return True

                mod_held = (sec_mod in self._pressed_vks) or bool(user32.GetAsyncKeyState(sec_mod) & 0x8000)
                if is_down and (mod_held or self._active_hotkey == "secondary"):
                    if self._active_hotkey is None:
                        self._active_hotkey = "secondary"
                        threading.Thread(target=send_menu_mask_key, daemon=True).start()
                        self._event_q.put("down")
                    if self._listener is not None:
                        self._listener.suppress_event()
                    return True
                if is_up and self._active_hotkey == "secondary":
                    self._active_hotkey = None
                    self._event_q.put("up")
                    if self._listener is not None:
                        self._listener.suppress_event()
                    return True

            return True

        self._listener = keyboard.Listener(win32_event_filter=win32_event_filter)
        self._listener.daemon = True
        self._listener.start()
        log.info(
            "Global hotkey listener started (primary=%s, secondary=%s)",
            self.cfg.get("hotkey"),
            self.cfg.get("secondary_hotkey"),
        )

    def _transition_game_tier(self, target_tier: str, preload: bool = True):
        strategy = (self.cfg.get("game_mode") or {}).get("strategy", "gpu_06b")
        if strategy == "off" or self.cfg.get("backend") != "local_qwen":
            target_tier = "normal"

        if target_tier == "normal":
            if self._game_tier != "normal":
                self._game_tier = "normal"
                self._idle_downgraded = False
                self._game_calm_since = None
                self._critical_recover_since = None
                self.backend.set_runtime_override(None, None)
                log.info("Game tier -> normal (restored saved model config)")
                self._refresh_tray_visual()
                if preload and self.cfg["local_qwen"].get("preload_on_startup", True):
                    threading.Thread(target=self._preload_worker, args=(False,), daemon=True).start()
            return

        if target_tier == "game_light":
            target_dev = "cpu" if strategy == "cpu_06b" else "cuda"
            prev = self._game_tier
            self._game_tier = "game_light"
            self._idle_downgraded = False
            self._game_calm_since = None
            self._critical_recover_since = None
            self.backend.set_runtime_override("Qwen/Qwen3-ASR-0.6B", target_dev)
            if prev != "game_light":
                log.info("Game tier: %s -> game_light (keeping 0.6B warm on %s)", prev, target_dev)
                self._refresh_tray_visual()
                if preload:
                    def _bg_load_light():
                        try:
                            self.backend.load()
                            log.info("Preloaded lightweight 0.6B on %s for Game Mode", target_dev)
                        except Exception:
                            log.exception("Failed preloading 0.6B for Game Mode")
                        self._refresh_tray_visual()
                    threading.Thread(target=_bg_load_light, daemon=True).start()
            return

        if target_tier == "game_critical":
            prev = self._game_tier
            self._game_tier = "game_critical"
            self._idle_downgraded = False
            self._game_calm_since = None
            self._critical_recover_since = None
            # Release GPU 0.6B completely (0 MB VRAM); fallback to CPU 0.6B only if user speaks
            self.backend.set_runtime_override("Qwen/Qwen3-ASR-0.6B", "cpu")
            self.backend.unload()
            if prev != "game_critical":
                log.info("Game tier: %s -> game_critical (VRAM critically low -> 0 MB GPU VRAM, CPU fallback)", prev)
                self._refresh_tray_visual()

    def _watchdog_loop(self):
        while not self._stop_all.wait(timeout=5.0):
            gm_cfg = self.cfg.get("game_mode") or {}
            strategy = gm_cfg.get("strategy", "gpu_06b")

            # 1. Three-tier automatic Game / VRAM scaling (zero CUDA overhead via NVML)
            if self.cfg.get("backend") == "local_qwen" and strategy != "off":
                gpu = self.gpu_monitor.query()
                if gpu.get("ok") or gpu.get("fullscreen_game"):
                    our_gb = self.backend.our_vram_gb()
                    other_gb = max(0.0, gpu.get("used_gb", 0.0) - our_gb)
                    free_gb = gpu.get("free_gb", 99.0)
                    trig_other = float(gm_cfg.get("other_vram_trigger_gb", 6.0))
                    rel_other = float(gm_cfg.get("other_vram_release_gb", 4.0))
                    trig_free = float(gm_cfg.get("free_vram_trigger_gb", 3.0))
                    crit_free = float(gm_cfg.get("critical_free_vram_gb", 1.8))
                    crit_rec_free = float(gm_cfg.get("critical_recover_free_gb", 3.8))
                    recover_sec = float(gm_cfg.get("recover_delay_sec", 30.0))

                    busy = self._recording or self._asr_busy or self.backend.is_loading
                    high_load = (
                        bool(gpu.get("fullscreen_game"))
                        or (gpu.get("ok") and other_gb >= trig_other)
                        or (gpu.get("ok") and free_gb <= trig_free)
                    )
                    crit_load = gpu.get("ok") and free_gb <= crit_free
                    calm = (
                        not gpu.get("fullscreen_game")
                        and (not gpu.get("ok") or (other_gb <= rel_other and free_gb >= trig_free + 3.0))
                    )

                    if not busy:
                        if self._game_tier == "normal":
                            if crit_load:
                                log.info("Critical VRAM (free=%.2fGB, other=%.2fGB) -> game_critical", free_gb, other_gb)
                                self._transition_game_tier("game_critical", preload=False)
                            elif high_load:
                                log.info(
                                    "Game/high VRAM (fullscreen=%s, other=%.2fGB, free=%.2fGB) -> game_light",
                                    gpu.get("fullscreen_game"),
                                    other_gb,
                                    free_gb,
                                )
                                self._transition_game_tier("game_light", preload=True)
                        elif self._game_tier == "game_light":
                            if crit_load and strategy == "gpu_06b":
                                log.info("VRAM tight under game_light (free=%.2fGB) -> releasing 0.6B to game_critical", free_gb)
                                self._transition_game_tier("game_critical", preload=False)
                            elif calm:
                                if self._game_calm_since is None:
                                    self._game_calm_since = time.monotonic()
                                elif (time.monotonic() - self._game_calm_since) >= recover_sec:
                                    self._transition_game_tier("normal", preload=True)
                            else:
                                self._game_calm_since = None
                        elif self._game_tier == "game_critical":
                            if calm:
                                if self._game_calm_since is None:
                                    self._game_calm_since = time.monotonic()
                                elif (time.monotonic() - self._game_calm_since) >= recover_sec:
                                    self._transition_game_tier("normal", preload=True)
                            else:
                                self._game_calm_since = None
                                if gpu.get("ok") and free_gb >= crit_rec_free:
                                    if self._critical_recover_since is None:
                                        self._critical_recover_since = time.monotonic()
                                    elif (time.monotonic() - self._critical_recover_since) >= 20.0:
                                        log.info("VRAM eased (free=%.2fGB >= %.2fGB) -> restoring game_light 0.6B", free_gb, crit_rec_free)
                                        self._transition_game_tier("game_light", preload=True)
                                else:
                                    self._critical_recover_since = None
            elif self._game_tier != "normal":
                self._transition_game_tier("normal", preload=False)

            # 2. Idle policy: default "keep_small" steps down large model (1.7B) -> keeps 0.6B permanently warm!
            idle_policy = (self.cfg.get("local_qwen") or {}).get("idle_policy", "keep_small")
            if not self._recording and not self._asr_busy and not self.backend.is_loading:
                if idle_policy == "keep_small":
                    if self._game_tier == "normal" and self.cfg.get("backend") == "local_qwen":
                        mins = float((self.cfg.get("local_qwen") or {}).get("auto_unload_minutes", 30) or 0)
                        if (
                            mins > 0
                            and self.backend.is_loaded
                            and self.backend.loaded_model_id != "Qwen/Qwen3-ASR-0.6B"
                            and self.backend.idle_seconds() >= mins * 60.0
                        ):
                            self._idle_downgraded = True
                            self.backend.set_runtime_override("Qwen/Qwen3-ASR-0.6B", "cuda")
                            log.info(
                                "Idle >= %.0fm on large model -> stepping down to keep lightweight 0.6B warm",
                                mins,
                            )
                            try:
                                self.backend.load()
                            except Exception:
                                log.exception("Failed warming lightweight 0.6B during idle step-down")
                            self._refresh_tray_visual()
                else:
                    # Legacy "unload_all" policy: release VRAM completely to 0 MB after timeout
                    idle_override = float(gm_cfg.get("idle_unload_minutes", 15.0)) if self._game_tier != "normal" else None
                    if self.backend.maybe_unload_idle(override_minutes=idle_override):
                        log.info("Auto-released local model due to idle timeout (tier=%s)", self._game_tier)
                        self._refresh_tray_visual()

    def _preload_worker(self, show_banner: bool = True):
        if self.cfg.get("backend") == "local_qwen" and self.cfg["local_qwen"].get("preload_on_startup", True):
            gm_cfg = self.cfg.get("game_mode") or {}
            if gm_cfg.get("strategy", "gpu_06b") != "off":
                gpu = self.gpu_monitor.query()
                crit_free = float(gm_cfg.get("critical_free_vram_gb", 1.8))
                trig_other = float(gm_cfg.get("other_vram_trigger_gb", 6.0))
                trig_free = float(gm_cfg.get("free_vram_trigger_gb", 3.0))
                if gpu.get("ok") and gpu.get("free_gb", 99.0) <= crit_free:
                    log.info("Startup detected critical VRAM -> starting in game_critical (0 VRAM)")
                    self._transition_game_tier("game_critical", preload=False)
                    if show_banner and not self._recording:
                        self.overlay.show_info(
                            f"显存紧张，已0显存待命 · [{self._hotkey_label()}]",
                            "#22c55e",
                            2.0,
                        )
                    return
                if (
                    gpu.get("fullscreen_game")
                    or (gpu.get("ok") and gpu.get("used_gb", 0.0) >= trig_other)
                    or (gpu.get("ok") and gpu.get("free_gb", 99.0) <= trig_free)
                ):
                    log.info("Startup detected Game/high VRAM -> preloading lightweight 0.6B directly")
                    self._transition_game_tier("game_light", preload=False)
                    # Fall through to load 0.6B cleanly on target device!
            if show_banner and not self._recording:
                self.overlay.show_loading(f"正在预热 {self.backend.short_name}…")
            try:
                t0 = time.perf_counter()
                self.backend.load()
                log.info("Preloaded %s cleanly in %.2fs", self.backend.short_name, time.perf_counter() - t0)
                self._refresh_tray_visual()
                if show_banner and not self._recording:
                    self.overlay.show_info(
                        f"{self.backend.short_name} 已就绪 · [{self._hotkey_label()}]",
                        "#22c55e",
                        2.0,
                    )
            except Exception as e:
                log.exception("Model preload failed")
                self._refresh_tray_visual()
                if not self._recording:
                    self.overlay.show_info(f"模型加载失败: {str(e)[:32]}", "#ef4444", 3.0)
        elif show_banner and not self._recording:
            self.overlay.show_info(
                f"语音输入就绪 · [{self._hotkey_label()}]",
                "#22c55e",
                1.8,
            )

    def _build_tray(self):
        import pystray
        from pystray import Menu, MenuItem

        def select_local_model(model_id):
            def _cb(icon, item):
                if (
                    self.cfg.get("backend") == "local_qwen"
                    and self.cfg["local_qwen"].get("model_id") == model_id
                    and self.backend.is_loaded
                    and not self._idle_downgraded
                ):
                    return
                self._idle_downgraded = False
                self.cfg["backend"] = "local_qwen"
                self.cfg["local_qwen"]["model_id"] = model_id
                self._save_config()

                def _swap():
                    self.backend.unload()
                    self.backend = create_backend(self.cfg)
                    self._refresh_tray_visual()
                    self._preload_worker(show_banner=True)

                threading.Thread(target=_swap, daemon=True).start()
            return _cb

        def select_cloud_api(icon, item):
            if self.cfg.get("backend") == "openai_api":
                return
            self.backend.unload()
            self.cfg["backend"] = "openai_api"
            self._save_config()
            self.backend = create_backend(self.cfg)
            self._refresh_tray_visual()
            self.overlay.show_info("已切换至云端 API 模式", "#38bdf8", 1.6)

        def set_language(lang_val, label):
            def _cb(icon, item):
                self.cfg["local_qwen"]["language"] = lang_val
                self._save_config()
                icon.update_menu()
                self.overlay.show_info(f"识别语言：{label}", "#38bdf8", 1.4)
            return _cb

        def set_mode(mode_val):
            def _cb(icon, item):
                self.cfg["mode"] = mode_val
                self._save_config()
                icon.update_menu()
                label = "按住说话" if mode_val == "hold" else "单击开始 + VAD 自动停"
                self.overlay.show_info(f"录音模式：{label}", "#38bdf8", 1.5)
            return _cb

        def set_hotkey(hk_key):
            def _cb(icon, item):
                self.cfg["hotkey"] = hk_key
                self._active_hotkey = None
                self._save_config()
                icon.update_menu()
                self.overlay.show_info(f"快捷键：[{self._hotkey_label()}]", "#38bdf8", 1.5)
            return _cb

        def set_secondary_hotkey(sk_key):
            def _cb(icon, item):
                self.cfg["secondary_hotkey"] = sk_key
                self._active_hotkey = None
                self._swallow_secondary_until_up = False
                self._save_config()
                icon.update_menu()
                self.overlay.show_info(f"快捷键：[{self._hotkey_label()}]", "#38bdf8", 1.5)
            return _cb

        def set_max_duration(sec_val):
            def _cb(icon, item):
                self.cfg["max_record_sec"] = float(sec_val)
                self._save_config()
                icon.update_menu()
                self.overlay.show_info(f"录音上限：{sec_val} 秒", "#38bdf8", 1.4)
            return _cb

        def set_auto_unload(mins_val, lbl):
            def _cb(icon, item):
                self.cfg["local_qwen"]["auto_unload_minutes"] = mins_val
                self._save_config()
                icon.update_menu()
                self.overlay.show_info(f"闲置触发时间：{lbl}", "#38bdf8", 1.4)
            return _cb

        def set_idle_policy(pol_val, lbl):
            def _cb(icon, item):
                self.cfg["local_qwen"]["idle_policy"] = pol_val
                self._save_config()
                icon.update_menu()
                self.overlay.show_info(f"闲置策略：{lbl.split('（')[0]}", "#38bdf8", 1.5)
            return _cb

        def set_game_mode(strat_val, lbl):
            def _cb(icon, item):
                self.cfg.setdefault("game_mode", {})["strategy"] = strat_val
                self._save_config()
                if strat_val == "off":
                    self._transition_game_tier("normal", preload=True)
                elif self._game_tier != "normal":
                    self._transition_game_tier(self._game_tier, preload=True)
                icon.update_menu()
                self.overlay.show_info(f"游戏省显存：{lbl.split('：')[0]}", "#38bdf8", 1.5)
            return _cb

        def set_overlay_mode(om_key):
            def _cb(icon, item):
                self.cfg["overlay_mode"] = om_key
                self.overlay.set_mode(om_key)
                self._save_config()
                icon.update_menu()
                if om_key != "hidden":
                    self.overlay.show_info(f"悬浮窗：{OVERLAY_MODES[om_key]}", "#38bdf8", 1.4)
            return _cb

        def toggle_glossary_group(gkey, glabel):
            def _cb(icon, item):
                nv = self.post.toggle_group(gkey)
                icon.update_menu()
                if nv is not None:
                    self.overlay.show_info(f"词库「{glabel}」：{'已启用' if nv else '已停用'}", "#38bdf8", 1.4)
            return _cb

        def toggle_post(key, label):
            def _cb(icon, item):
                cur = bool(self.cfg["postprocess"].get(key, True))
                self.cfg["postprocess"][key] = not cur
                self._save_config()
                icon.update_menu()
                self.overlay.show_info(f"{label}：{'已开启' if not cur else '已关闭'}", "#38bdf8", 1.3)
            return _cb

        def toggle_wasapi_aec(icon, item):
            cur = bool(self.cfg["audio"].get("use_wasapi_aec", True))
            self.cfg["audio"]["use_wasapi_aec"] = not cur
            self._save_config()
            if not self._recording:
                self.recorder = self._create_recorder()
            icon.update_menu()
            self.overlay.show_info(
                f"回声消除 (WASAPI 通信模式)：{'已开启' if not cur else '已关闭'}",
                "#38bdf8",
                1.5,
            )

        def toggle_beep(icon, item):
            cur = bool(self.cfg["audio"].get("beep_cues", True))
            self.cfg["audio"]["beep_cues"] = not cur
            self._save_config()
            icon.update_menu()

        def unload_vram(icon, item):
            self._idle_downgraded = False
            self.backend.unload()
            self._refresh_tray_visual()
            self.overlay.show_info("显存已释放（下次说话自动恢复）", "#a1a1aa", 1.6)

        def preload_now(icon, item):
            threading.Thread(target=self._preload_worker, args=(True,), daemon=True).start()

        def open_file(path: Path):
            def _cb(icon, item):
                try:
                    os.startfile(str(path))
                except Exception:
                    subprocess.Popen(["notepad.exe", str(path)])
            return _cb

        def reload_cfg(icon, item):
            try:
                self.cfg = self._load_config()
                self.overlay.set_mode(self.cfg.get("overlay_mode", "hide_on_paste"))
                self.post._mtime = 0.0
                self.post._reload_if_needed()
                icon.update_menu()
                self.overlay.show_info("配置与词库已热重载", "#22c55e", 1.4)
            except Exception as e:
                self.overlay.show_info(f"配置格式错误: {e}", "#ef4444", 2.2)

        def on_autostart(icon, item):
            enabled = toggle_autostart()
            icon.update_menu()
            self.overlay.show_info(f"开机自启：{'已开启' if enabled else '已关闭'}", "#38bdf8", 1.4)

        def _shutdown_resources():
            self._stop_all.set()
            self.mic_monitor.stop()
            self.gpu_monitor.close()
            self._event_q.put("quit")
            self._asr_q.put(None)
            try:
                if self._listener:
                    self._listener.stop()
            except Exception:
                pass
            self.backend.unload()
            self.overlay.close()

        def on_restart(icon, item):
            log.info("Restarting VoiceInputApp via tray menu")
            self.overlay.show_info("正在重启语音输入…", "#38bdf8", 1.2, force=True)
            _shutdown_resources()
            release_single_instance()
            pyw = APP_DIR / ".venv" / "Scripts" / "pythonw.exe"
            exe = str(pyw) if pyw.exists() else sys.executable
            creationflags = getattr(subprocess, "DETACHED_PROCESS", 0x00000008) | getattr(
                subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200
            )
            subprocess.Popen(
                [exe, str(APP_DIR / "app.py"), "--restart"],
                cwd=str(APP_DIR),
                creationflags=creationflags,
                close_fds=True,
            )
            icon.stop()

        def on_quit(icon, item):
            log.info("Shutting down VoiceInputApp")
            _shutdown_resources()
            icon.stop()

        def status_label(_):
            mic_st = self.mic_monitor.status
            if mic_st == "no_mic":
                return "⚠ 未检测到可用麦克风"
            if mic_st == "muted":
                return "⚠ 麦克风已静音（请取消静音）"
            tier_tag = {
                "game_light": "[游戏轻量] ",
                "game_critical": "[显存告急·0显存] ",
            }.get(self._game_tier, "[闲置保底] " if self._idle_downgraded else "")
            st = "加载中" if self.backend.is_loading else ("已就绪" if self.backend.is_loaded else "已腾空显存")
            lat = f" · {self._last_latency:.2f}s" if self._last_latency > 0 else ""
            return f"{tier_tag}{self.backend.short_name} ({st}) · {self._lang_short_label()}{lat}"

        def glossary_groups_submenu():
            items = []
            for gkey, glabel, enabled, count in self.post.get_groups_info():
                items.append(
                    MenuItem(
                        f"{glabel} ({count}词)",
                        toggle_glossary_group(gkey, glabel),
                        checked=lambda _, k=gkey: any(gk == k and en for gk, _, en, _ in self.post.get_groups_info()),
                    )
                )
            return Menu(*items) if items else Menu(MenuItem("暂无分组", None, enabled=False))

        advanced_menu = Menu(
            MenuItem(
                "录音模式",
                Menu(
                    MenuItem("按住说话，松手转写（默认）", set_mode("hold"), checked=lambda _: self.cfg.get("mode") == "hold", radio=True),
                    MenuItem("单击开始，停顿自动结束 (VAD)", set_mode("toggle_vad"), checked=lambda _: self.cfg.get("mode") == "toggle_vad", radio=True),
                ),
            ),
            MenuItem(
                "右手快捷键（单键）",
                Menu(
                    *[
                        MenuItem(lbl, set_hotkey(k), checked=lambda _, key=k: self.cfg.get("hotkey") == key, radio=True)
                        for k, (_, lbl) in HOTKEY_VKS.items()
                    ]
                ),
            ),
            MenuItem(
                "左手快捷键（组合键）",
                Menu(
                    *[
                        MenuItem(lbl, set_secondary_hotkey(k), checked=lambda _, key=k: (self.cfg.get("secondary_hotkey") or "") == key, radio=True)
                        for k, (_, _, lbl) in SECONDARY_HOTKEYS.items()
                    ]
                ),
            ),
            MenuItem(
                "单次录音时长上限",
                Menu(
                    *[
                        MenuItem(
                            f"{sec} 秒" + ("（默认）" if sec == 45 else ""),
                            set_max_duration(sec),
                            checked=lambda _, s=sec: int(round(float(self.cfg.get("max_record_sec", 45)))) == s,
                            radio=True,
                        )
                        for sec in MAX_DURATION_OPTIONS
                    ]
                ),
            ),
            MenuItem(
                "闲置显存管理",
                Menu(
                    *[
                        MenuItem(
                            lbl,
                            set_idle_policy(pv, lbl),
                            checked=lambda _, p=pv: (self.cfg.get("local_qwen") or {}).get("idle_policy", "keep_small") == p,
                            radio=True,
                        )
                        for pv, lbl in IDLE_POLICY_OPTIONS
                    ],
                    Menu.SEPARATOR,
                    *[
                        MenuItem(
                            f"触发时间：{lbl}",
                            set_auto_unload(mins, lbl),
                            checked=lambda _, m=mins: int(self.cfg.get("local_qwen", {}).get("auto_unload_minutes", 30)) == m,
                            radio=True,
                        )
                        for mins, lbl in AUTO_UNLOAD_OPTIONS
                    ],
                ),
            ),
            MenuItem(
                "游戏省显存模式",
                Menu(
                    *[
                        MenuItem(
                            lbl,
                            set_game_mode(sv, lbl),
                            checked=lambda _, s=sv: (self.cfg.get("game_mode") or {}).get("strategy", "gpu_06b") == s,
                            radio=True,
                        )
                        for sv, lbl in GAME_MODE_OPTIONS
                    ]
                ),
            ),
            MenuItem(
                "悬浮提示窗模式",
                Menu(
                    *[
                        MenuItem(lbl, set_overlay_mode(k), checked=lambda _, key=k: self.cfg.get("overlay_mode", "hide_on_paste") == key, radio=True)
                        for k, lbl in OVERLAY_MODES.items()
                    ]
                ),
            ),
            MenuItem("词库场景分组", glossary_groups_submenu()),
            Menu.SEPARATOR,
            MenuItem("自动去除口癖（呃/嗯/那个）", toggle_post("remove_fillers", "去口癖"), checked=lambda _: bool(self.cfg["postprocess"].get("remove_fillers", True))),
            MenuItem("启用专业词库纠偏", toggle_post("use_glossary", "专业词库"), checked=lambda _: bool(self.cfg["postprocess"].get("use_glossary", True))),
            MenuItem("回声消除 (WASAPI 通信模式)", toggle_wasapi_aec, checked=lambda _: bool(self.cfg["audio"].get("use_wasapi_aec", True))),
            MenuItem("录音提示音", toggle_beep, checked=lambda _: bool(self.cfg["audio"].get("beep_cues", True))),
            MenuItem("开机自动启动", on_autostart, checked=lambda _: is_autostart_enabled()),
            Menu.SEPARATOR,
            MenuItem("编辑配置文件 (config.json)", open_file(CONFIG_PATH)),
            MenuItem("重载配置与词库", reload_cfg),
            MenuItem("打开程序与日志目录", open_file(APP_DIR)),
        )

        # Clean, scannable top-level menu (only high-frequency controls!)
        menu = Menu(
            MenuItem(status_label, None, enabled=False),
            MenuItem("停止/取消当前录音", lambda icon, item: self._event_q.put("cancel"), visible=lambda _: self._recording),
            Menu.SEPARATOR,
            MenuItem(
                "模型切换",
                Menu(
                    *[
                        MenuItem(
                            lbl,
                            select_local_model(mid),
                            checked=lambda _, m=mid: self.cfg.get("backend") == "local_qwen" and self.cfg["local_qwen"].get("model_id") == m,
                            radio=True,
                        )
                        for mid, lbl in LOCAL_MODELS
                    ],
                    Menu.SEPARATOR,
                    MenuItem(
                        "云端 OpenAI 兼容 API",
                        select_cloud_api,
                        checked=lambda _: self.cfg.get("backend") == "openai_api",
                        radio=True,
                    ),
                ),
            ),
            MenuItem(
                "识别语言",
                Menu(
                    *[
                        MenuItem(
                            lbl,
                            set_language(val, lbl),
                            checked=lambda _, v=val: self.cfg.get("local_qwen", {}).get("language") == v,
                            radio=True,
                        )
                        for val, lbl in LANGUAGE_OPTIONS
                    ]
                ),
            ),
            MenuItem("编辑专业词库 (glossary.json)", open_file(GLOSSARY_PATH)),
            MenuItem("立即释放 GPU 显存", unload_vram, visible=lambda _: self.cfg.get("backend") == "local_qwen" and self.backend.is_loaded),
            MenuItem("预加载本地模型", preload_now, visible=lambda _: self.cfg.get("backend") == "local_qwen" and not self.backend.is_loaded and not self.backend.is_loading),
            Menu.SEPARATOR,
            MenuItem("高级设置", advanced_menu),
            MenuItem("重启语音输入", on_restart),
            MenuItem("退出语音输入", on_quit),
        )

        self._tray = pystray.Icon(
            "VoiceInput",
            make_tray_icon_image("#f59e0b"),
            "桌面极速语音输入 (Qwen3-ASR)",
            menu,
        )

    def run(self):
        self._build_tray()
        self.mic_monitor.start()
        threading.Thread(target=self._event_worker_loop, daemon=True).start()
        threading.Thread(target=self._asr_worker_loop, daemon=True).start()
        self._start_keyboard_hook()
        threading.Thread(target=self._watchdog_loop, daemon=True).start()
        threading.Thread(target=self._preload_worker, args=(True,), daemon=True).start()
        self._tray.run()


_SINGLE_INSTANCE_MUTEX = None


def ensure_single_instance(wait_sec: float = 0.0):
    global _SINGLE_INSTANCE_MUTEX
    deadline = time.monotonic() + max(0.0, wait_sec)
    while True:
        mutex = ctypes.windll.kernel32.CreateMutexW(None, False, "Local\\DesktopVoiceInputMutex")
        if ctypes.windll.kernel32.GetLastError() != 183:
            _SINGLE_INSTANCE_MUTEX = mutex
            return mutex
        if mutex:
            ctypes.windll.kernel32.CloseHandle(mutex)
        if time.monotonic() >= deadline:
            log.warning("Another instance of VoiceInput is already running.")
            sys.exit(0)
        time.sleep(0.15)


def release_single_instance():
    global _SINGLE_INSTANCE_MUTEX
    if _SINGLE_INSTANCE_MUTEX:
        try:
            ctypes.windll.kernel32.CloseHandle(_SINGLE_INSTANCE_MUTEX)
        except Exception:
            pass
        _SINGLE_INSTANCE_MUTEX = None


if __name__ == "__main__":
    try:
        wait_for_restart = 6.0 if "--restart" in sys.argv else 0.0
        ensure_single_instance(wait_sec=wait_for_restart)
        log.info("Starting VoiceInputApp (pid=%s)", os.getpid())
        app = VoiceInputApp()
        app.run()
    except Exception:
        log.exception("Fatal startup error")
        raise
