import ctypes
import gc
import io
import os
import threading
import time
import wave
import numpy as np


class _NvmlMemory(ctypes.Structure):
    _fields_ = [
        ("total", ctypes.c_ulonglong),
        ("free", ctypes.c_ulonglong),
        ("used", ctypes.c_ulonglong),
    ]


class GpuGameMonitor:
    """
    Zero-VRAM-overhead GPU memory & Windows fullscreen-game detector using nvml.dll + shell32.
    Never initializes a CUDA context.
    """

    def __init__(self):
        self._nvml = None
        self._handle = ctypes.c_void_p()
        self._init_nvml()

    def _init_nvml(self):
        try:
            nvml = ctypes.WinDLL("nvml.dll")
            if nvml.nvmlInit_v2() == 0:
                h = ctypes.c_void_p()
                if nvml.nvmlDeviceGetHandleByIndex_v2(0, ctypes.byref(h)) == 0 and h.value:
                    self._nvml = nvml
                    self._handle = h
                else:
                    nvml.nvmlShutdown()
        except Exception:
            self._nvml = None

    def query(self) -> dict:
        info = {"ok": False, "total_gb": 0.0, "used_gb": 0.0, "free_gb": 0.0, "fullscreen_game": False}
        if self._nvml is not None and self._handle.value:
            try:
                mem = _NvmlMemory()
                if self._nvml.nvmlDeviceGetMemoryInfo(self._handle, ctypes.byref(mem)) == 0:
                    gib = float(1024 ** 3)
                    info["ok"] = True
                    info["total_gb"] = mem.total / gib
                    info["used_gb"] = mem.used / gib
                    info["free_gb"] = mem.free / gib
            except Exception:
                pass
        try:
            st = ctypes.c_int(0)
            # QUNS_RUNNING_D3D_FULL_SCREEN = 3
            if ctypes.windll.shell32.SHQueryUserNotificationState(ctypes.byref(st)) == 0:
                info["fullscreen_game"] = st.value == 3
        except Exception:
            pass
        return info

    def close(self):
        if self._nvml is not None:
            try:
                self._nvml.nvmlShutdown()
            except Exception:
                pass
            self._nvml = None
            self._handle = ctypes.c_void_p()


class LocalQwenASRBackend:
    """Local Qwen3-ASR backend running natively on PyTorch CUDA (RTX 5080 cu128) or CPU fallback."""

    def __init__(self, cfg: dict):
        self.cfg = cfg
        self._model = None
        self._loaded_model_id: str | None = None
        self._loaded_device: str | None = None
        self._override_model_id: str | None = None
        self._override_device: str | None = None
        self._loading = False
        self._lock = threading.Lock()
        self._last_used = 0.0

    @property
    def is_loaded(self) -> bool:
        return self._model is not None

    @property
    def is_loading(self) -> bool:
        return self._loading

    @property
    def loaded_device(self) -> str | None:
        return self._loaded_device

    @property
    def loaded_model_id(self) -> str | None:
        return self._loaded_model_id

    def idle_seconds(self) -> float:
        if self._model is None or self._last_used <= 0:
            return 0.0
        return max(0.0, time.monotonic() - self._last_used)

    def effective_target(self) -> tuple[str, str]:
        mid = self._override_model_id or self.cfg.get("model_id", "Qwen/Qwen3-ASR-0.6B")
        dev = self._override_device or self.cfg.get("device", "cuda")
        return mid, dev

    @property
    def short_name(self) -> str:
        mid, dev = self.effective_target()
        base = mid.split("/")[-1]
        if dev == "cpu":
            return f"{base}(CPU)"
        return base

    def set_runtime_override(self, model_id: str | None, device: str | None):
        """Temporarily override model/device (e.g. during Game Mode) without modifying saved config."""
        with self._lock:
            changed = (model_id != self._override_model_id) or (device != self._override_device)
            self._override_model_id = model_id
            self._override_device = device
            if changed and self._model is not None:
                target_id, target_dev = self.effective_target()
                if self._loaded_model_id != target_id or self._loaded_device != target_dev:
                    self._unload_unlocked()

    def our_vram_gb(self) -> float:
        """Return VRAM reserved by this process without initializing CUDA when unloaded."""
        if self._model is None or self._loaded_device != "cuda":
            return 0.0
        try:
            import torch
            if torch.cuda.is_available():
                return torch.cuda.memory_reserved() / float(1024 ** 3)
        except Exception:
            pass
        return 0.0

    def load(self, on_status=None):
        with self._lock:
            target_id, target_dev = self.effective_target()
            if (
                self._model is not None
                and self._loaded_model_id == target_id
                and self._loaded_device == target_dev
            ):
                return
            if self._model is not None:
                self._unload_unlocked()

            self._loading = True
            try:
                if on_status:
                    on_status("loading")
                import torch
                from qwen_asr import Qwen3ASRModel

                device = target_dev
                if device == "cuda" and not torch.cuda.is_available():
                    device = "cpu"
                dtype_name = self.cfg.get("dtype", "bfloat16")
                if device == "cpu":
                    # Keep headroom for games on multi-core CPU
                    try:
                        torch.set_num_threads(min(12, max(4, (os.cpu_count() or 8) // 2)))
                    except Exception:
                        pass
                    dtype = torch.float32
                else:
                    dtype = getattr(torch, dtype_name, torch.bfloat16)

                # Prefer instant offline load from local SSD cache (avoids HuggingFace HTTP checks)
                try:
                    self._model = Qwen3ASRModel.from_pretrained(
                        target_id,
                        dtype=dtype,
                        device_map=device,
                        max_inference_batch_size=1,
                        max_new_tokens=512,
                        local_files_only=True,
                    )
                except Exception:
                    self._model = Qwen3ASRModel.from_pretrained(
                        target_id,
                        dtype=dtype,
                        device_map=device,
                        max_inference_batch_size=1,
                        max_new_tokens=512,
                    )

                if device != "cpu":
                    try:
                        dummy = np.zeros(3200, dtype=np.float32)
                        self._model.transcribe(audio=(dummy, 16000), context="", language=None)
                    except Exception:
                        pass

                self._loaded_model_id = target_id
                self._loaded_device = device
                self._last_used = time.monotonic()
            finally:
                self._loading = False

    def _unload_unlocked(self):
        if self._model is None:
            return
        was_cuda = self._loaded_device == "cuda"
        self._model = None
        self._loaded_model_id = None
        self._loaded_device = None
        gc.collect()
        if was_cuda:
            try:
                import torch
                if torch.cuda.is_available():
                    torch.cuda.empty_cache()
            except Exception:
                pass

    def unload(self):
        with self._lock:
            self._unload_unlocked()

    def maybe_unload_idle(self, override_minutes: float | None = None):
        mins = (
            float(override_minutes)
            if override_minutes is not None
            else float(self.cfg.get("auto_unload_minutes", 30) or 0)
        )
        if mins <= 0 or self._model is None or self._loading:
            return False
        if (time.monotonic() - self._last_used) >= mins * 60.0:
            self.unload()
            return True
        return False

    def transcribe(
        self,
        audio_f32: np.ndarray,
        sample_rate: int = 16000,
        context: str = "",
        on_status=None,
    ) -> tuple[str, dict]:
        target_id, target_dev = self.effective_target()
        if (
            not self.is_loaded
            or self._loaded_model_id != target_id
            or self._loaded_device != target_dev
        ):
            self.load(on_status=on_status)
        with self._lock:
            if on_status:
                on_status("transcribing")
            t0 = time.perf_counter()
            lang = self.cfg.get("language") or None
            results = self._model.transcribe(
                audio=(audio_f32, sample_rate),
                context=context or "",
                language=lang,
            )
            dt = time.perf_counter() - t0
            self._last_used = time.monotonic()
            if not results:
                return "", {"latency_sec": round(dt, 3), "backend": "local_qwen"}
            item = results[0]
            text = getattr(item, "text", str(item)) or ""
            detected_lang = getattr(item, "language", None)
            return text.strip(), {
                "latency_sec": round(dt, 3),
                "language": detected_lang,
                "backend": "local_qwen",
                "model_id": self._loaded_model_id,
                "device": self._loaded_device,
            }


class OpenAICompatibleASRBackend:
    """Switchable cloud ASR backend supporting Groq, SiliconFlow, OpenAI, DashScope, etc."""

    def __init__(self, cfg: dict):
        self.cfg = cfg

    @property
    def is_loaded(self) -> bool:
        return True

    @property
    def is_loading(self) -> bool:
        return False

    @property
    def loaded_device(self) -> str | None:
        return "cloud"

    @property
    def loaded_model_id(self) -> str | None:
        return None

    def idle_seconds(self) -> float:
        return 0.0

    @property
    def short_name(self) -> str:
        return "云端 API"

    def set_runtime_override(self, model_id: str | None, device: str | None):
        pass

    def our_vram_gb(self) -> float:
        return 0.0

    def load(self, on_status=None):
        pass

    def unload(self):
        pass

    def maybe_unload_idle(self, override_minutes: float | None = None):
        return False

    def transcribe(
        self,
        audio_f32: np.ndarray,
        sample_rate: int = 16000,
        context: str = "",
        on_status=None,
    ) -> tuple[str, dict]:
        if on_status:
            on_status("transcribing")
        api_key = (self.cfg.get("api_key") or os.environ.get("VOICE_INPUT_API_KEY", "")).strip()
        base_url = (self.cfg.get("base_url") or "https://api.groq.com/openai/v1").strip()
        model = (self.cfg.get("model") or "whisper-large-v3-turbo").strip()
        if not api_key:
            raise RuntimeError("云端 API 模式需要配置 openai_api.api_key 或环境变量 VOICE_INPUT_API_KEY")

        pcm16 = np.clip(audio_f32 * 32767.0, -32768, 32767).astype(np.int16)
        buf = io.BytesIO()
        with wave.open(buf, "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(sample_rate)
            wf.writeframes(pcm16.tobytes())
        buf.seek(0)
        buf.name = "utterance.wav"

        from openai import OpenAI

        t0 = time.perf_counter()
        client = OpenAI(base_url=base_url, api_key=api_key, timeout=20.0)
        kwargs = {"model": model, "file": buf}
        lang = (self.cfg.get("language") or "").strip()
        if lang:
            kwargs["language"] = lang
        if context:
            kwargs["prompt"] = context[:220]
        resp = client.audio.transcriptions.create(**kwargs)
        dt = time.perf_counter() - t0
        text = getattr(resp, "text", str(resp)) or ""
        return text.strip(), {
            "latency_sec": round(dt, 3),
            "backend": "openai_api",
            "model": model,
        }


def create_backend(full_cfg: dict):
    kind = full_cfg.get("backend", "local_qwen")
    if kind == "openai_api":
        return OpenAICompatibleASRBackend(full_cfg.get("openai_api") or {})
    return LocalQwenASRBackend(full_cfg.get("local_qwen") or {})
