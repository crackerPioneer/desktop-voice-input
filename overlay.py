import ctypes
import queue
import threading
import time
import tkinter as tk

GWL_EXSTYLE = -20
GA_ROOT = 2
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_TOPMOST = 0x00000008
WS_EX_NOACTIVATE = 0x08000000
HWND_TOPMOST = ctypes.c_void_p(-1)
SWP_NOMOVE = 0x0002
SWP_NOSIZE = 0x0001
SWP_NOACTIVATE = 0x0010
SWP_SHOWWINDOW = 0x0040
SWP_HIDEWINDOW = 0x0080


class FloatingPillOverlay:
    """
    Non-focus-stealing bottom-center status pill for Windows.
    Modes:
      - "hide_on_paste" (default): show only while recording/transcribing, vanish immediately on paste.
      - "hidden": never show floating pill at all.
      - "preview": show brief green preview for 1.5s after paste, then hide.
    """

    def __init__(self, mode: str = "hide_on_paste"):
        self._mode = mode
        self._q: queue.Queue = queue.Queue()
        self._ready = threading.Event()
        self._thread = threading.Thread(target=self._run_tk, daemon=True)
        self._thread.start()
        self._ready.wait(timeout=3.0)

    @property
    def mode(self) -> str:
        return self._mode

    def set_mode(self, mode: str):
        self._mode = mode
        if mode == "hidden":
            self.hide()

    def show_loading(self, msg: str = "正在加载本地模型…"):
        if self._mode == "hidden":
            return
        self._q.put(("state", "#f59e0b", msg, None, 0.0))

    def show_recording(
        self,
        db: float = -60.0,
        elapsed: float = 0.0,
        mode_hint: str = "",
        color: str = "#ef4444",
        custom_label: str | None = None,
    ):
        if self._mode == "hidden":
            return
        pct = max(0.0, min(1.0, (db + 55.0) / 50.0))
        label = custom_label if custom_label is not None else (
            f"录音中 {elapsed:.1f}s" + (f" ({mode_hint})" if mode_hint else "")
        )
        self._q.put(("recording", color, label, pct, 0.0))

    def show_transcribing(self):
        if self._mode == "hidden":
            return
        self._q.put(("state", "#38bdf8", "极速转写中…", None, 0.0))

    def show_done(self, text: str, latency_sec: float):
        if self._mode != "preview":
            self.hide()
            return
        preview = text.replace("\n", " ").strip()
        if len(preview) > 26:
            preview = preview[:26] + "…"
        self._q.put(("state", "#22c55e", f"{latency_sec:.2f}s · {preview}", None, 1.5))

    def show_info(self, msg: str, color: str = "#a1a1aa", hide_after: float = 1.5, force: bool = False):
        if self._mode == "hidden" and not force:
            return
        self._q.put(("state", color, msg, None, hide_after))

    def hide(self):
        self._q.put(("hide", None, None, None, 0.0))

    def close(self):
        self._q.put(("quit", None, None, None, 0.0))

    def _get_top_hwnd_and_style(self, root: tk.Tk) -> int:
        user32 = ctypes.windll.user32
        user32.GetAncestor.argtypes = [ctypes.c_void_p, ctypes.c_uint]
        user32.GetAncestor.restype = ctypes.c_void_p
        root.update_idletasks()
        child_hwnd = root.winfo_id()
        top_hwnd = user32.GetAncestor(child_hwnd, GA_ROOT) or child_hwnd
        try:
            get_long = getattr(user32, "GetWindowLongPtrW", user32.GetWindowLongW)
            set_long = getattr(user32, "SetWindowLongPtrW", user32.SetWindowLongW)
            get_long.argtypes = [ctypes.c_void_p, ctypes.c_int]
            get_long.restype = ctypes.c_ssize_t
            set_long.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_ssize_t]
            set_long.restype = ctypes.c_ssize_t
            style = get_long(top_hwnd, GWL_EXSTYLE)
            set_long(top_hwnd, GWL_EXSTYLE, style | WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW | WS_EX_TOPMOST)
        except Exception:
            pass
        return top_hwnd

    def _run_tk(self):
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except Exception:
            pass

        root = tk.Tk()
        root.overrideredirect(True)
        root.attributes("-topmost", True)
        root.attributes("-alpha", 0.94)
        root.configure(bg="#18181b")
        # Place off-screen before initial map so it never flashes at top-left (0, 0)
        root.geometry("1x1+-32000+-32000")

        frame = tk.Frame(root, bg="#18181b", highlightbackground="#3f3f46", highlightthickness=1, padx=14, pady=8)
        frame.pack(fill="both", expand=True)

        row = tk.Frame(frame, bg="#18181b")
        row.pack(fill="x")

        dot_canvas = tk.Canvas(row, width=12, height=12, bg="#18181b", highlightthickness=0)
        dot_oval = dot_canvas.create_oval(2, 2, 10, 10, fill="#22c55e", outline="")
        dot_canvas.pack(side="left", padx=(0, 8))

        text_var = tk.StringVar(value="")
        lbl = tk.Label(
            row,
            textvariable=text_var,
            font=("Microsoft YaHei UI", 10, "bold"),
            fg="#f4f4f5",
            bg="#18181b",
        )
        lbl.pack(side="left")

        meter_canvas = tk.Canvas(frame, width=220, height=5, bg="#27272a", highlightthickness=0)
        meter_rect = meter_canvas.create_rectangle(0, 0, 0, 5, fill="#ef4444", outline="")
        meter_visible = {"on": False}

        top_hwnd = self._get_top_hwnd_and_style(root)
        user32 = ctypes.windll.user32
        user32.SetWindowPos.argtypes = [
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_uint,
        ]
        user32.SetWindowPos.restype = ctypes.c_int

        def position_and_show():
            root.update_idletasks()
            w = max(240, root.winfo_reqwidth())
            h = root.winfo_reqheight()
            sw = root.winfo_screenwidth()
            sh = root.winfo_screenheight()
            x = (sw - w) // 2
            y = sh - h - 76
            root.geometry(f"{w}x{h}+{x}+{y}")
            user32.SetWindowPos(
                top_hwnd,
                HWND_TOPMOST,
                x,
                y,
                w,
                h,
                SWP_NOACTIVATE | SWP_SHOWWINDOW,
            )

        def hide_win():
            user32.SetWindowPos(
                top_hwnd,
                HWND_TOPMOST,
                0,
                0,
                0,
                0,
                SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE | SWP_HIDEWINDOW,
            )

        hide_win()
        self._ready.set()

        hide_deadline = {"ts": 0.0}

        def poll():
            now = time.monotonic()
            if hide_deadline["ts"] > 0.0 and now >= hide_deadline["ts"]:
                hide_deadline["ts"] = 0.0
                hide_win()

            latest = None
            while True:
                try:
                    item = self._q.get_nowait()
                    if item[0] == "quit":
                        root.destroy()
                        return
                    latest = item
                except queue.Empty:
                    break

            if latest is not None:
                kind, color, msg, pct, hide_after = latest
                if kind == "hide":
                    hide_deadline["ts"] = 0.0
                    hide_win()
                elif kind == "recording":
                    hide_deadline["ts"] = 0.0
                    dot_canvas.itemconfig(dot_oval, fill=color)
                    meter_canvas.itemconfig(meter_rect, fill=color)
                    text_var.set(msg)
                    if not meter_visible["on"]:
                        meter_canvas.pack(fill="x", pady=(6, 0))
                        meter_visible["on"] = True
                    bar_w = int(220 * (pct or 0.0))
                    meter_canvas.coords(meter_rect, 0, 0, bar_w, 5)
                    position_and_show()
                elif kind == "state":
                    dot_canvas.itemconfig(dot_oval, fill=color)
                    text_var.set(msg)
                    if meter_visible["on"]:
                        meter_canvas.pack_forget()
                        meter_visible["on"] = False
                    position_and_show()
                    hide_deadline["ts"] = (now + hide_after) if hide_after and hide_after > 0 else 0.0

            root.after(35, poll)

        root.after(35, poll)
        root.mainloop()
