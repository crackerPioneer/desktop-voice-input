import ctypes
import ctypes.wintypes as wt
import math
import threading
import time
import numpy as np

WAVE_FORMAT_PCM = 1
WAVE_MAPPER = 0xFFFFFFFF
CALLBACK_NULL = 0
WHDR_DONE = 0x00000001


class WAVEFORMATEX(ctypes.Structure):
    _pack_ = 1
    _fields_ = [
        ("wFormatTag", ctypes.c_ushort),
        ("nChannels", ctypes.c_ushort),
        ("nSamplesPerSec", ctypes.c_uint32),
        ("nAvgBytesPerSec", ctypes.c_uint32),
        ("nBlockAlign", ctypes.c_ushort),
        ("wBitsPerSample", ctypes.c_ushort),
        ("cbSize", ctypes.c_ushort),
    ]


class WAVEHDR(ctypes.Structure):
    _fields_ = [
        ("lpData", ctypes.c_void_p),
        ("dwBufferLength", ctypes.c_uint32),
        ("dwBytesRecorded", ctypes.c_uint32),
        ("dwUser", ctypes.c_size_t),
        ("dwFlags", ctypes.c_uint32),
        ("dwLoops", ctypes.c_uint32),
        ("lpNext", ctypes.c_void_p),
        ("reserved", ctypes.c_size_t),
    ]


def _setup_winmm():
    winmm = ctypes.windll.winmm
    winmm.waveInOpen.argtypes = [
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.c_uint,
        ctypes.POINTER(WAVEFORMATEX),
        ctypes.c_size_t,
        ctypes.c_size_t,
        ctypes.c_uint,
    ]
    winmm.waveInOpen.restype = ctypes.c_uint
    winmm.waveInPrepareHeader.argtypes = [ctypes.c_void_p, ctypes.POINTER(WAVEHDR), ctypes.c_uint]
    winmm.waveInPrepareHeader.restype = ctypes.c_uint
    winmm.waveInAddBuffer.argtypes = [ctypes.c_void_p, ctypes.POINTER(WAVEHDR), ctypes.c_uint]
    winmm.waveInAddBuffer.restype = ctypes.c_uint
    winmm.waveInStart.argtypes = [ctypes.c_void_p]
    winmm.waveInStart.restype = ctypes.c_uint
    winmm.waveInStop.argtypes = [ctypes.c_void_p]
    winmm.waveInStop.restype = ctypes.c_uint
    winmm.waveInReset.argtypes = [ctypes.c_void_p]
    winmm.waveInReset.restype = ctypes.c_uint
    winmm.waveInUnprepareHeader.argtypes = [ctypes.c_void_p, ctypes.POINTER(WAVEHDR), ctypes.c_uint]
    winmm.waveInUnprepareHeader.restype = ctypes.c_uint
    winmm.waveInClose.argtypes = [ctypes.c_void_p]
    winmm.waveInClose.restype = ctypes.c_uint
    return winmm


def rms_dbfs(x: np.ndarray) -> float:
    if x.size == 0:
        return -120.0
    v = float(np.sqrt(np.mean(x.astype(np.float64) ** 2)))
    return 20.0 * math.log10(max(v, 1e-6))


class StreamingWinMMRecorder:
    """Low-latency continuous microphone recorder using native Windows winmm.dll."""

    def __init__(self, sample_rate: int = 48000, chunk_ms: int = 60, num_ring_buffers: int = 12):
        self.sample_rate = sample_rate
        self.chunk_ms = chunk_ms
        self.num_ring_buffers = num_ring_buffers
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._chunks: list[bytes] = []
        self._lock = threading.Lock()
        self._start_ts = 0.0
        self._error: Exception | None = None

    @property
    def is_recording(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(
        self,
        on_level=None,
        max_sec: float = 45.0,
        vad_auto_stop: dict | None = None,
        on_max_sec=None,
        silence_timeout_sec: float = 0.0,
        on_silence_timeout=None,
    ):
        if self.is_recording:
            return
        self._stop_event.clear()
        self._chunks = []
        self._error = None
        self._start_ts = time.monotonic()
        self._thread = threading.Thread(
            target=self._record_loop,
            args=(on_level, max_sec, vad_auto_stop, on_max_sec, silence_timeout_sec, on_silence_timeout),
            daemon=True,
        )
        self._thread.start()

    def stop(self) -> tuple[np.ndarray, float]:
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=3.0)
            self._thread = None
        if self._error is not None:
            err = self._error
            self._error = None
            raise err
        with self._lock:
            raw = b"".join(self._chunks)
            self._chunks = []
        if not raw:
            return np.zeros(0, dtype=np.float32), 0.0
        samples = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
        dur = len(samples) / float(self.sample_rate)
        return samples, dur

    def _record_loop(
        self,
        on_level,
        max_sec: float,
        vad_auto_stop: dict | None,
        on_max_sec=None,
        silence_timeout_sec: float = 0.0,
        on_silence_timeout=None,
    ):
        winmm = _setup_winmm()
        channels = 1
        bits = 16
        block_align = channels * (bits // 8)
        wfx = WAVEFORMATEX(
            wFormatTag=WAVE_FORMAT_PCM,
            nChannels=channels,
            nSamplesPerSec=self.sample_rate,
            nAvgBytesPerSec=self.sample_rate * block_align,
            nBlockAlign=block_align,
            wBitsPerSample=bits,
            cbSize=0,
        )
        hwi = ctypes.c_void_p()
        rc = winmm.waveInOpen(ctypes.byref(hwi), WAVE_MAPPER, ctypes.byref(wfx), 0, 0, CALLBACK_NULL)
        if rc != 0:
            self._error = RuntimeError(f"waveInOpen failed (MMRESULT={rc})")
            return

        chunk_samples = int(self.sample_rate * self.chunk_ms / 1000)
        chunk_bytes = chunk_samples * block_align
        buffers = []
        headers = []
        try:
            for _ in range(self.num_ring_buffers):
                buf = ctypes.create_string_buffer(chunk_bytes)
                hdr = WAVEHDR()
                hdr.lpData = ctypes.addressof(buf)
                hdr.dwBufferLength = chunk_bytes
                hdr.dwFlags = 0
                if winmm.waveInPrepareHeader(hwi, ctypes.byref(hdr), ctypes.sizeof(WAVEHDR)) != 0:
                    raise RuntimeError("waveInPrepareHeader failed")
                if winmm.waveInAddBuffer(hwi, ctypes.byref(hdr), ctypes.sizeof(WAVEHDR)) != 0:
                    raise RuntimeError("waveInAddBuffer failed")
                buffers.append(buf)
                headers.append(hdr)

            if winmm.waveInStart(hwi) != 0:
                raise RuntimeError("waveInStart failed")

            speech_detected = False
            last_speech_ts = time.monotonic()
            last_sound_ts = time.monotonic()
            vad_thresh = (vad_auto_stop or {}).get("threshold_db", -38.0)
            vad_sil_sec = (vad_auto_stop or {}).get("silence_sec", 1.3)
            on_auto_stop = (vad_auto_stop or {}).get("on_auto_stop")

            idx = 0
            while not self._stop_event.is_set():
                now = time.monotonic()
                elapsed = now - self._start_ts
                if elapsed >= max_sec:
                    cb = on_max_sec or on_auto_stop
                    if cb:
                        threading.Thread(target=cb, daemon=True).start()
                    break

                hdr = headers[idx]
                if hdr.dwFlags & WHDR_DONE:
                    data = bytes(buffers[idx][: hdr.dwBytesRecorded])
                    if data:
                        with self._lock:
                            self._chunks.append(data)
                        arr = np.frombuffer(data, dtype=np.int16).astype(np.float32) / 32768.0
                        db = rms_dbfs(arr)
                        if db >= -55.0:
                            last_sound_ts = now
                        if on_level:
                            try:
                                on_level(db, elapsed)
                            except Exception:
                                pass
                        if vad_auto_stop is not None:
                            if db >= vad_thresh:
                                speech_detected = True
                                last_speech_ts = now
                            elif speech_detected and (now - last_speech_ts) >= vad_sil_sec:
                                if on_auto_stop:
                                    threading.Thread(target=on_auto_stop, daemon=True).start()
                                break
                        elif silence_timeout_sec > 0 and (now - last_sound_ts) >= silence_timeout_sec:
                            cb = on_silence_timeout or on_max_sec
                            if cb:
                                threading.Thread(target=cb, daemon=True).start()
                            break
                    # Re-queue buffer into ring
                    hdr.dwFlags &= ~WHDR_DONE
                    hdr.dwBytesRecorded = 0
                    winmm.waveInAddBuffer(hwi, ctypes.byref(hdr), ctypes.sizeof(WAVEHDR))
                    idx = (idx + 1) % self.num_ring_buffers
                else:
                    time.sleep(0.008)

            winmm.waveInStop(hwi)
            winmm.waveInReset(hwi)
            # Drain any partially filled in-flight buffer up to current ring position
            for i in range(self.num_ring_buffers):
                h = headers[(idx + i) % self.num_ring_buffers]
                if (h.dwFlags & WHDR_DONE) and h.dwBytesRecorded > 0:
                    data = bytes(buffers[(idx + i) % self.num_ring_buffers][: h.dwBytesRecorded])
                    with self._lock:
                        self._chunks.append(data)
                    h.dwBytesRecorded = 0
        except Exception as e:
            self._error = e
        finally:
            try:
                winmm.waveInReset(hwi)
            except Exception:
                pass
            for hdr in headers:
                try:
                    winmm.waveInUnprepareHeader(hwi, ctypes.byref(hdr), ctypes.sizeof(WAVEHDR))
                except Exception:
                    pass
            try:
                winmm.waveInClose(hwi)
            except Exception:
                pass


def preprocess_audio(
    samples: np.ndarray,
    orig_sr: int = 48000,
    target_sr: int = 16000,
    target_rms_dbfs: float = -16.0,
    max_gain_db: float = 18.0,
    trim_silence: bool = True,
) -> tuple[np.ndarray, dict]:
    """
    Phone-grade utterance preprocessing:
    1. DC removal
    2. Leading/trailing silence trimming with safe consonant padding (200ms)
    3. Utterance-level AGC normalization + soft-knee peak limiting (lifts quiet sentence tails)
    4. Clean anti-aliased polyphase resampling (48kHz -> 16kHz)
    """
    if samples.size == 0:
        return np.zeros(0, dtype=np.float32), {"empty": True}

    x = samples.astype(np.float32)
    x = x - float(np.mean(x))
    raw_rms = rms_dbfs(x)

    # 1. Trim leading / trailing silence using 30ms energy frames
    frame_len = max(1, int(orig_sr * 0.03))
    n_frames = len(x) // frame_len
    trimmed = x
    has_speech = False
    if n_frames >= 3:
        frames = x[: n_frames * frame_len].reshape(n_frames, frame_len)
        f_rms = np.sqrt(np.mean(frames.astype(np.float64) ** 2, axis=1))
        f_db = 20.0 * np.log10(np.maximum(f_rms, 1e-6))
        noise_est = float(np.percentile(f_db, 10))
        peak_frame_db = float(np.max(f_db))
        thresh = max(noise_est + 10.0, -45.0)
        active_idx = np.where(f_db >= thresh)[0]
        if active_idx.size > 0 and peak_frame_db > -45.0:
            has_speech = True
            if trim_silence:
                pad_frames = int(math.ceil(0.20 / 0.03))  # 200ms safe consonant margin
                s_idx = max(0, int(active_idx[0]) - pad_frames) * frame_len
                e_idx = min(len(x), (int(active_idx[-1]) + 1 + pad_frames) * frame_len)
                trimmed = x[s_idx:e_idx]
    else:
        has_speech = raw_rms > -45.0

    if not has_speech:
        return np.zeros(0, dtype=np.float32), {
            "empty": True,
            "raw_rms_dbfs": round(raw_rms, 2),
        }

    # 2. Compute active speech RMS and apply AGC + gentle dynamic leveling
    f_len2 = max(1, int(orig_sr * 0.05))
    nf2 = len(trimmed) // f_len2
    if nf2 >= 1:
        f2 = trimmed[: nf2 * f_len2].reshape(nf2, f_len2)
        f2_rms = np.sqrt(np.mean(f2.astype(np.float64) ** 2, axis=1))
        f2_db = 20.0 * np.log10(np.maximum(f2_rms, 1e-6))
        act = f2_rms[f2_db > -42.0]
        active_rms_db = (
            20.0 * math.log10(max(float(np.sqrt(np.mean(act ** 2))), 1e-6))
            if act.size > 0
            else rms_dbfs(trimmed)
        )
    else:
        active_rms_db = rms_dbfs(trimmed)

    gain_db = max(-6.0, min(max_gain_db, target_rms_dbfs - active_rms_db))
    gain_lin = 10.0 ** (gain_db / 20.0)
    y = trimmed * gain_lin

    # Soft-knee limiter above -3 dBFS (0.707) -> ceiling ~ -1.0 dBFS (0.89)
    knee = 0.707
    ceiling = 0.891
    abs_y = np.abs(y)
    over = abs_y > knee
    if np.any(over):
        excess = abs_y[over] - knee
        span = ceiling - knee
        compressed = knee + span * np.tanh(excess / span)
        y = y.copy()
        y[over] = np.sign(y[over]) * compressed

    # 3. Clean anti-aliased resampling to 16 kHz
    if orig_sr != target_sr:
        try:
            from scipy.signal import resample_poly
            g = math.gcd(orig_sr, target_sr)
            y = resample_poly(y, target_sr // g, orig_sr // g).astype(np.float32)
        except Exception:
            # Fallback to linear interpolation if scipy unavailable
            new_len = int(round(len(y) * target_sr / orig_sr))
            old_idx = np.linspace(0, len(y) - 1, num=len(y))
            new_idx = np.linspace(0, len(y) - 1, num=new_len)
            y = np.interp(new_idx, old_idx, y).astype(np.float32)

    y = np.clip(y, -1.0, 1.0).astype(np.float32)
    meta = {
        "empty": False,
        "raw_rms_dbfs": round(raw_rms, 2),
        "active_rms_before": round(active_rms_db, 2),
        "gain_applied_db": round(gain_db, 2),
        "rms_after": round(rms_dbfs(y), 2),
        "peak_after": round(20.0 * math.log10(max(float(np.max(np.abs(y))), 1e-6)), 2),
        "duration_sec": round(len(y) / float(target_sr), 2),
    }
    return y, meta


class _GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", ctypes.c_ulong),
        ("Data2", ctypes.c_ushort),
        ("Data3", ctypes.c_ushort),
        ("Data4", ctypes.c_ubyte * 8),
    ]

    @classmethod
    def from_str(cls, s: str):
        parts = s.strip("{}").split("-")
        d4_hex = parts[3] + parts[4]
        d4 = (ctypes.c_ubyte * 8)(*[int(d4_hex[i : i + 2], 16) for i in range(0, 16, 2)])
        return cls(int(parts[0], 16), int(parts[1], 16), int(parts[2], 16), d4)


def _vtbl_call(ptr, index, restype, argtypes, *args):
    vtbl = ctypes.cast(ptr, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p)))[0]
    fn = ctypes.WINFUNCTYPE(restype, ctypes.c_void_p, *argtypes)(vtbl[index])
    return fn(ptr, *args)


def _com_release(ptr):
    if ptr and getattr(ptr, "value", ptr):
        try:
            _vtbl_call(ptr, 2, ctypes.c_ulong, [])
        except Exception:
            pass


class MicStatusMonitor:
    """
    Proactively tracks Windows default microphone availability & mute state via CoreAudio.
    Exposes cached `status` ("ok" | "muted" | "no_mic") with zero hotkey-time latency.
    """

    def __init__(self, poll_interval_sec: float = 1.0, on_change=None):
        self.poll_interval_sec = poll_interval_sec
        self._on_change = on_change
        self._status = "ok"
        self._volume_pct = 100.0
        self._muted = False
        self._stop_ev = threading.Event()
        self._thread: threading.Thread | None = None

    @property
    def status(self) -> str:
        return self._status

    @property
    def volume_pct(self) -> float:
        return self._volume_pct

    @property
    def is_muted(self) -> bool:
        return self._muted

    def start(self):
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_ev.clear()
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def stop(self):
        self._stop_ev.set()

    def _query_once(self, enum_ptr, iid_vol) -> tuple[str, bool, float]:
        dev_ptr = ctypes.c_void_p()
        # GetDefaultAudioEndpoint(eCapture=1, eConsole=0, ppEndpoint)
        hr = _vtbl_call(
            enum_ptr,
            4,
            ctypes.c_long,
            [ctypes.c_int, ctypes.c_int, ctypes.POINTER(ctypes.c_void_p)],
            1,
            0,
            ctypes.byref(dev_ptr),
        )
        if hr != 0 or not dev_ptr.value:
            return ("no_mic", False, 0.0)

        vol_ptr = ctypes.c_void_p()
        try:
            st = ctypes.c_uint32()
            if _vtbl_call(dev_ptr, 6, ctypes.c_long, [ctypes.POINTER(ctypes.c_uint32)], ctypes.byref(st)) == 0:
                if st.value != 1:  # DEVICE_STATE_ACTIVE = 1
                    return ("no_mic", False, 0.0)

            h_vol = _vtbl_call(
                dev_ptr,
                3,
                ctypes.c_long,
                [ctypes.POINTER(_GUID), ctypes.c_uint32, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)],
                ctypes.byref(iid_vol),
                23,
                None,
                ctypes.byref(vol_ptr),
            )
            if h_vol != 0 or not vol_ptr.value:
                return ("ok", False, 100.0)

            mute = wt.BOOL()
            scalar = ctypes.c_float(1.0)
            _vtbl_call(vol_ptr, 15, ctypes.c_long, [ctypes.POINTER(wt.BOOL)], ctypes.byref(mute))
            _vtbl_call(vol_ptr, 9, ctypes.c_long, [ctypes.POINTER(ctypes.c_float)], ctypes.byref(scalar))
            vol_pct = round(float(scalar.value) * 100.0, 1)
            is_muted = bool(mute.value) or (vol_pct <= 0.5)
            return ("muted" if is_muted else "ok", is_muted, vol_pct)
        finally:
            _com_release(vol_ptr)
            _com_release(dev_ptr)

    def _loop(self):
        ole32 = ctypes.windll.ole32
        ole32.CoInitializeEx.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
        ole32.CoInitializeEx.restype = ctypes.c_long
        ole32.CoCreateInstance.argtypes = [
            ctypes.POINTER(_GUID),
            ctypes.c_void_p,
            ctypes.c_uint32,
            ctypes.POINTER(_GUID),
            ctypes.POINTER(ctypes.c_void_p),
        ]
        ole32.CoCreateInstance.restype = ctypes.c_long
        ole32.CoUninitialize.argtypes = []

        ole32.CoInitializeEx(None, 0x0)  # COINIT_MULTITHREADED
        clsid_enum = _GUID.from_str("{BCDE0395-E52F-467C-8E3D-C4579291692E}")
        iid_enum = _GUID.from_str("{A95664D2-9614-4F35-A746-DE8DB63617E6}")
        iid_vol = _GUID.from_str("{5CDF2C82-841E-4546-9722-0CF74078229A}")
        enum_ptr = ctypes.c_void_p()

        try:
            hr = ole32.CoCreateInstance(
                ctypes.byref(clsid_enum), None, 23, ctypes.byref(iid_enum), ctypes.byref(enum_ptr)
            )
            if hr != 0 or not enum_ptr.value:
                return

            while not self._stop_ev.is_set():
                try:
                    new_status, new_muted, new_vol = self._query_once(enum_ptr, iid_vol)
                except Exception:
                    new_status, new_muted, new_vol = ("ok", False, 100.0)

                changed = new_status != self._status
                self._status = new_status
                self._muted = new_muted
                self._volume_pct = new_vol
                if changed and self._on_change is not None:
                    try:
                        self._on_change(new_status)
                    except Exception:
                        pass
                self._stop_ev.wait(self.poll_interval_sec)
        finally:
            _com_release(enum_ptr)
            try:
                ole32.CoUninitialize()
            except Exception:
                pass


class _AudioClientProperties(ctypes.Structure):
    _fields_ = [
        ("cbSize", ctypes.c_uint32),
        ("bIsOffload", wt.BOOL),
        ("eCategory", ctypes.c_int),
        ("Options", ctypes.c_int),
    ]


class StreamingWASAPIRecorder:
    """
    Modern Windows WASAPI shared-mode recorder using IAudioClient2 + AudioCategory_Communications.
    Explicitly activates Windows 11 Voice Clarity Acoustic Echo Cancellation (AEC) reference loopback.
    """

    def __init__(self, communications_aec: bool = True, chunk_ms: int = 60):
        self.communications_aec = communications_aec
        self.chunk_ms = chunk_ms
        self.sample_rate = 48000  # Updated dynamically from WASAPI GetMixFormat
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._chunks: list[np.ndarray] = []
        self._lock = threading.Lock()
        self._start_ts = 0.0
        self._error: Exception | None = None
        self.last_stream_info: dict = {}

    @property
    def is_recording(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(
        self,
        on_level=None,
        max_sec: float = 45.0,
        vad_auto_stop: dict | None = None,
        on_max_sec=None,
        silence_timeout_sec: float = 0.0,
        on_silence_timeout=None,
    ):
        if self.is_recording:
            return
        self._stop_event.clear()
        self._chunks = []
        self._error = None
        self._start_ts = time.monotonic()
        self._thread = threading.Thread(
            target=self._record_loop,
            args=(on_level, max_sec, vad_auto_stop, on_max_sec, silence_timeout_sec, on_silence_timeout),
            daemon=True,
        )
        self._thread.start()

    def stop(self) -> tuple[np.ndarray, float]:
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=3.0)
            self._thread = None
        if self._error is not None:
            err = self._error
            self._error = None
            raise err
        with self._lock:
            if not self._chunks:
                return np.zeros(0, dtype=np.float32), 0.0
            samples = np.concatenate(self._chunks).astype(np.float32, copy=False)
            self._chunks = []
        dur = len(samples) / float(self.sample_rate)
        return samples, dur

    def _decode_frames(
        self,
        data_ptr: int,
        num_frames: int,
        flags: int,
        channels: int,
        bits: int,
        is_float: bool,
    ) -> np.ndarray:
        if num_frames <= 0:
            return np.zeros(0, dtype=np.float32)
        if (flags & 0x2) or not data_ptr:  # AUDCLNT_BUFFERFLAGS_SILENT
            return np.zeros(num_frames, dtype=np.float32)

        nbytes = num_frames * channels * (bits // 8)
        raw = ctypes.string_at(data_ptr, nbytes)
        if is_float and bits == 32:
            arr = np.frombuffer(raw, dtype=np.float32)
        elif bits == 16:
            arr = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
        elif bits == 32:
            arr = np.frombuffer(raw, dtype=np.int32).astype(np.float32) / 2147483648.0
        elif bits == 24:
            b = np.frombuffer(raw, dtype=np.uint8).reshape(-1, 3)
            vals = (b[:, 0].astype(np.int32) | (b[:, 1].astype(np.int32) << 8) | (b[:, 2].astype(np.int32) << 16))
            vals = np.where(vals & 0x800000, vals - 0x1000000, vals)
            arr = vals.astype(np.float32) / 8388608.0
        else:
            return np.zeros(num_frames, dtype=np.float32)

        if channels > 1:
            arr = arr.reshape(-1, channels).mean(axis=1)
        return arr.astype(np.float32, copy=False)

    def _record_loop(
        self,
        on_level,
        max_sec: float,
        vad_auto_stop: dict | None,
        on_max_sec=None,
        silence_timeout_sec: float = 0.0,
        on_silence_timeout=None,
    ):
        ole32 = ctypes.windll.ole32
        ole32.CoInitializeEx.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
        ole32.CoInitializeEx.restype = ctypes.c_long
        ole32.CoCreateInstance.argtypes = [
            ctypes.POINTER(_GUID),
            ctypes.c_void_p,
            ctypes.c_uint32,
            ctypes.POINTER(_GUID),
            ctypes.POINTER(ctypes.c_void_p),
        ]
        ole32.CoCreateInstance.restype = ctypes.c_long
        ole32.CoTaskMemFree.argtypes = [ctypes.c_void_p]
        ole32.CoUninitialize.argtypes = []

        ole32.CoInitializeEx(None, 0x0)  # COINIT_MULTITHREADED
        clsid_enum = _GUID.from_str("{BCDE0395-E52F-467C-8E3D-C4579291692E}")
        iid_enum = _GUID.from_str("{A95664D2-9614-4F35-A746-DE8DB63617E6}")
        iid_client2 = _GUID.from_str("{726778CD-F60A-4eda-82DE-E47610CD78AA}")
        iid_capture = _GUID.from_str("{C8ADBD64-E71E-48a0-A4DE-185C395CD317}")

        enum_ptr = ctypes.c_void_p()
        dev_ptr = ctypes.c_void_p()
        cli_ptr = ctypes.c_void_p()
        cap_ptr = ctypes.c_void_p()
        pwfx = ctypes.c_void_p()
        started = False

        try:
            hr = ole32.CoCreateInstance(
                ctypes.byref(clsid_enum), None, 23, ctypes.byref(iid_enum), ctypes.byref(enum_ptr)
            )
            if hr != 0 or not enum_ptr.value:
                raise RuntimeError(f"CoCreateInstance MMDeviceEnumerator failed: {hex(hr & 0xFFFFFFFF)}")

            role = 2 if self.communications_aec else 0  # eCommunications=2, eConsole=0
            hr = _vtbl_call(
                enum_ptr,
                4,
                ctypes.c_long,
                [ctypes.c_int, ctypes.c_int, ctypes.POINTER(ctypes.c_void_p)],
                1,
                role,
                ctypes.byref(dev_ptr),
            )
            if hr != 0 or not dev_ptr.value:
                raise RuntimeError(f"GetDefaultAudioEndpoint failed: {hex(hr & 0xFFFFFFFF)}")

            hr = _vtbl_call(
                dev_ptr,
                3,
                ctypes.c_long,
                [ctypes.POINTER(_GUID), ctypes.c_uint32, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)],
                ctypes.byref(iid_client2),
                23,
                None,
                ctypes.byref(cli_ptr),
            )
            if hr != 0 or not cli_ptr.value:
                raise RuntimeError(f"Activate IAudioClient2 failed: {hex(hr & 0xFFFFFFFF)}")

            aec_hr = None
            if self.communications_aec:
                props = _AudioClientProperties(
                    cbSize=ctypes.sizeof(_AudioClientProperties),
                    bIsOffload=0,
                    eCategory=3,  # AudioCategory_Communications -> activates Windows 11 Voice Clarity AEC
                    Options=0,    # AUDCLNT_STREAMOPTIONS_NONE
                )
                aec_hr = _vtbl_call(
                    cli_ptr,
                    16,
                    ctypes.c_long,
                    [ctypes.POINTER(_AudioClientProperties)],
                    ctypes.byref(props),
                )

            hr = _vtbl_call(cli_ptr, 8, ctypes.c_long, [ctypes.POINTER(ctypes.c_void_p)], ctypes.byref(pwfx))
            if hr != 0 or not pwfx.value:
                raise RuntimeError(f"GetMixFormat failed: {hex(hr & 0xFFFFFFFF)}")

            wfx = ctypes.cast(pwfx, ctypes.POINTER(WAVEFORMATEX)).contents
            sr = int(wfx.nSamplesPerSec)
            channels = int(wfx.nChannels)
            bits = int(wfx.wBitsPerSample)
            fmt_tag = int(wfx.wFormatTag)
            is_float = fmt_tag == 3
            if fmt_tag == 0xFFFE and wfx.cbSize >= 22:
                raw_ext = ctypes.string_at(pwfx.value, 18 + wfx.cbSize)
                sub_d1 = int.from_bytes(raw_ext[24:28], "little")
                is_float = sub_d1 == 3

            self.sample_rate = sr
            self.last_stream_info = {
                "backend": "wasapi",
                "communications_aec": self.communications_aec,
                "set_props_hr": hex(aec_hr & 0xFFFFFFFF) if aec_hr is not None else None,
                "sample_rate": sr,
                "channels": channels,
                "bits": bits,
                "is_float": is_float,
            }

            # Initialize(AUDCLNT_SHAREMODE_SHARED=0, StreamFlags=0, hnsBufferDuration=500ms, 0, pwfx, NULL)
            hr = _vtbl_call(
                cli_ptr,
                3,
                ctypes.c_long,
                [ctypes.c_int, ctypes.c_uint32, ctypes.c_int64, ctypes.c_int64, ctypes.c_void_p, ctypes.c_void_p],
                0,
                0,
                5_000_000,
                0,
                pwfx,
                None,
            )
            if hr != 0:
                raise RuntimeError(f"IAudioClient::Initialize failed: {hex(hr & 0xFFFFFFFF)}")

            hr = _vtbl_call(
                cli_ptr,
                14,
                ctypes.c_long,
                [ctypes.POINTER(_GUID), ctypes.POINTER(ctypes.c_void_p)],
                ctypes.byref(iid_capture),
                ctypes.byref(cap_ptr),
            )
            if hr != 0 or not cap_ptr.value:
                raise RuntimeError(f"GetService IAudioCaptureClient failed: {hex(hr & 0xFFFFFFFF)}")

            hr = _vtbl_call(cli_ptr, 10, ctypes.c_long, [])
            if hr != 0:
                raise RuntimeError(f"IAudioClient::Start failed: {hex(hr & 0xFFFFFFFF)}")
            started = True

            speech_detected = False
            last_speech_ts = time.monotonic()
            last_sound_ts = time.monotonic()
            vad_thresh = (vad_auto_stop or {}).get("threshold_db", -38.0)
            vad_sil_sec = (vad_auto_stop or {}).get("silence_sec", 1.3)
            on_auto_stop = (vad_auto_stop or {}).get("on_auto_stop")

            level_buf: list[np.ndarray] = []
            level_samples = 0
            level_target = max(1, int(sr * self.chunk_ms / 1000))

            while not self._stop_event.is_set():
                now = time.monotonic()
                elapsed = now - self._start_ts
                if elapsed >= max_sec:
                    cb = on_max_sec or on_auto_stop
                    if cb:
                        threading.Thread(target=cb, daemon=True).start()
                    break

                pkt_len = ctypes.c_uint32(0)
                hr = _vtbl_call(cap_ptr, 5, ctypes.c_long, [ctypes.POINTER(ctypes.c_uint32)], ctypes.byref(pkt_len))
                if hr != 0:
                    raise RuntimeError(f"GetNextPacketSize failed: {hex(hr & 0xFFFFFFFF)}")

                if pkt_len.value == 0:
                    time.sleep(0.01)
                    continue

                while pkt_len.value > 0:
                    data_ptr = ctypes.c_void_p()
                    num_frames = ctypes.c_uint32(0)
                    flags = ctypes.c_uint32(0)
                    hr = _vtbl_call(
                        cap_ptr,
                        3,
                        ctypes.c_long,
                        [
                            ctypes.POINTER(ctypes.c_void_p),
                            ctypes.POINTER(ctypes.c_uint32),
                            ctypes.POINTER(ctypes.c_uint32),
                            ctypes.c_void_p,
                            ctypes.c_void_p,
                        ],
                        ctypes.byref(data_ptr),
                        ctypes.byref(num_frames),
                        ctypes.byref(flags),
                        None,
                        None,
                    )
                    if hr != 0:
                        break
                    arr = self._decode_frames(data_ptr.value or 0, int(num_frames.value), int(flags.value), channels, bits, is_float)
                    _vtbl_call(cap_ptr, 4, ctypes.c_long, [ctypes.c_uint32], num_frames.value)

                    if arr.size > 0:
                        with self._lock:
                            self._chunks.append(arr)
                        level_buf.append(arr)
                        level_samples += arr.size

                    hr = _vtbl_call(cap_ptr, 5, ctypes.c_long, [ctypes.POINTER(ctypes.c_uint32)], ctypes.byref(pkt_len))
                    if hr != 0:
                        break

                if level_samples >= level_target:
                    seg = np.concatenate(level_buf) if len(level_buf) > 1 else level_buf[0]
                    level_buf.clear()
                    level_samples = 0
                    db = rms_dbfs(seg)
                    now2 = time.monotonic()
                    elapsed2 = now2 - self._start_ts
                    if db >= -55.0:
                        last_sound_ts = now2
                    if on_level:
                        try:
                            on_level(db, elapsed2)
                        except Exception:
                            pass
                    if vad_auto_stop is not None:
                        if db >= vad_thresh:
                            speech_detected = True
                            last_speech_ts = now2
                        elif speech_detected and (now2 - last_speech_ts) >= vad_sil_sec:
                            if on_auto_stop:
                                threading.Thread(target=on_auto_stop, daemon=True).start()
                            break
                    elif silence_timeout_sec > 0 and (now2 - last_sound_ts) >= silence_timeout_sec:
                        cb = on_silence_timeout or on_max_sec
                        if cb:
                            threading.Thread(target=cb, daemon=True).start()
                        break

            if started:
                _vtbl_call(cli_ptr, 11, ctypes.c_long, [])  # Stop()
        except Exception as e:
            self._error = e
        finally:
            if pwfx.value:
                ole32.CoTaskMemFree(pwfx)
            _com_release(cap_ptr)
            _com_release(cli_ptr)
            _com_release(dev_ptr)
            _com_release(enum_ptr)
            try:
                ole32.CoUninitialize()
            except Exception:
                pass


