import argparse
import ctypes
from ctypes import wintypes
import json
import os
import shutil
import subprocess
import sys
import threading
import time
import tkinter as tk
import winreg
import winsound
import zipfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from queue import Empty, Queue
from tkinter import filedialog, messagebox, ttk

try:
    from tkinterdnd2 import DND_FILES, TkinterDnD

    HAS_DND = True
except ImportError:
    DND_FILES = None
    TkinterDnD = None
    HAS_DND = False

# Windows Process Priority & Clipboard Constants
BELOW_NORMAL_PRIORITY_CLASS = 0x00004000
NORMAL_PRIORITY_CLASS = 0x00000020
ABOVE_NORMAL_PRIORITY_CLASS = 0x00008000
CF_HDROP = 15
PROGRESS_CONTINUE = 0
PROGRESS_CANCEL = 1
COPY_FILE_NO_BUFFERING = 0x00001000

COPY_PROGRESS_CALLBACK = ctypes.WINFUNCTYPE(
    wintypes.DWORD,
    ctypes.c_int64,
    ctypes.c_int64,
    ctypes.c_int64,
    ctypes.c_int64,
    wintypes.DWORD,
    wintypes.DWORD,
    wintypes.HANDLE,
    wintypes.HANDLE,
    ctypes.c_void_p,
)

_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
_kernel32.CopyFileExW.argtypes = [
    wintypes.LPCWSTR,
    wintypes.LPCWSTR,
    COPY_PROGRESS_CALLBACK,
    ctypes.c_void_p,
    ctypes.POINTER(wintypes.BOOL),
    wintypes.DWORD,
]
_kernel32.CopyFileExW.restype = wintypes.BOOL


def get_clipboard_paths() -> list[str]:
    """Read copied file/folder paths (CF_HDROP) from the Windows clipboard."""
    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32
    shell32 = ctypes.windll.shell32

    user32.OpenClipboard.argtypes = [wintypes.HWND]
    user32.OpenClipboard.restype = wintypes.BOOL
    user32.IsClipboardFormatAvailable.argtypes = [wintypes.UINT]
    user32.IsClipboardFormatAvailable.restype = wintypes.BOOL
    user32.GetClipboardData.argtypes = [wintypes.UINT]
    user32.GetClipboardData.restype = wintypes.HANDLE
    user32.CloseClipboard.argtypes = []
    user32.CloseClipboard.restype = wintypes.BOOL

    kernel32.GlobalLock.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalUnlock.restype = wintypes.BOOL

    shell32.DragQueryFileW.argtypes = [
        wintypes.HANDLE,
        wintypes.UINT,
        wintypes.LPWSTR,
        wintypes.UINT,
    ]
    shell32.DragQueryFileW.restype = wintypes.UINT

    if not user32.IsClipboardFormatAvailable(CF_HDROP):
        return []

    if not user32.OpenClipboard(None):
        return []

    paths: list[str] = []
    try:
        hdrop = user32.GetClipboardData(CF_HDROP)
        if not hdrop:
            return []

        locked = kernel32.GlobalLock(hdrop)
        if not locked:
            return []
        try:
            count = shell32.DragQueryFileW(hdrop, 0xFFFFFFFF, None, 0)
            for i in range(count):
                length = shell32.DragQueryFileW(hdrop, i, None, 0)
                if length <= 0:
                    continue
                buf = ctypes.create_unicode_buffer(length + 1)
                shell32.DragQueryFileW(hdrop, i, buf, length + 1)
                p = os.path.normpath(buf.value)
                if os.path.exists(p):
                    paths.append(p)
        finally:
            kernel32.GlobalUnlock(hdrop)
    finally:
        user32.CloseClipboard()

    return paths


def _app_data_dir() -> Path:
    base = Path(os.environ.get("LOCALAPPDATA") or Path.home())
    return base / "TurboCopy"


def load_settings() -> dict:
    cfg = _app_data_dir() / "settings.json"
    try:
        if cfg.exists():
            return json.loads(cfg.read_text(encoding="utf-8"))
    except Exception:
        pass
    return {}


def save_settings(data: dict):
    try:
        d = _app_data_dir()
        d.mkdir(parents=True, exist_ok=True)
        (d / "settings.json").write_text(json.dumps(data, indent=2), encoding="utf-8")
    except OSError:
        pass


def write_error_log(failures: list[tuple[str, str]]) -> Path | None:
    try:
        d = _app_data_dir()
        d.mkdir(parents=True, exist_ok=True)
        log_path = d / "last_error_log.txt"
        lines = [f"TurboCopy Error Log ({time.strftime('%Y-%m-%d %H:%M:%S')})", "=" * 60]
        lines.extend(f"{p} -> {err}" for p, err in failures)
        log_path.write_text("\n".join(lines), encoding="utf-8")
        return log_path
    except OSError:
        return None


def _unique_path(base_path: Path) -> Path:
    """Return a non-colliding path (e.g. name (2).ext) if base_path already exists."""
    if not base_path.exists():
        return base_path
    stem = base_path.stem
    suffix = base_path.suffix
    parent = base_path.parent
    idx = 2
    while True:
        candidate = parent / f"{stem} ({idx}){suffix}"
        if not candidate.exists():
            return candidate
        idx += 1


class TokenBucketLimiter:
    """Thread-safe rate limiter to prevent disk I/O saturation."""

    def __init__(self, max_mb_per_sec: float):
        self.rate = max_mb_per_sec * 1024 * 1024 if max_mb_per_sec > 0 else 0
        self.tokens = self.rate
        self.last_check = time.perf_counter()
        self.lock = threading.Lock()

    def consume(self, num_bytes: int, cancel_event: threading.Event, pause_event: threading.Event):
        while pause_event.is_set() and not cancel_event.is_set():
            time.sleep(0.05)

        if self.rate <= 0 or cancel_event.is_set():
            return

        while not cancel_event.is_set():
            with self.lock:
                now = time.perf_counter()
                elapsed = now - self.last_check
                self.last_check = now
                self.tokens = min(self.rate, self.tokens + elapsed * self.rate)
                if self.tokens >= num_bytes:
                    self.tokens -= num_bytes
                    return
                wait_time = (num_bytes - self.tokens) / self.rate
            time.sleep(min(wait_time, 0.05))


class FastCopierApp:
    REG_ENTRIES = [
        (r"Software\Classes\Directory\shell\TurboCopy", "Copy with TurboCopy", '--src "%1"'),
        (r"Software\Classes\Directory\Background\shell\TurboCopyPaste", "Paste with TurboCopy", '--paste "%V"'),
        (r"Software\Classes\Directory\shell\TurboCopyPaste", "Paste with TurboCopy", '--paste "%1"'),
        (r"Software\Classes\Directory\shell\TurboCopyZip", "Zip with TurboCopy", '--zip "%1"'),
        (r"Software\Classes\*\shell\TurboCopyZip", "Zip with TurboCopy", '--zip "%1"'),
        (r"Software\Classes\Directory\Background\shell\TurboCopyZipPaste", "Zip Clipboard Here with TurboCopy", '--zip-paste "%V"'),
        (r"Software\Classes\SystemFileAssociations\.zip\shell\TurboCopyExtract", "Extract with TurboCopy", '--extract "%1"'),
    ]

    CONFLICT_POLICIES = ["Overwrite", "Skip", "Keep Both"]

    MODES = {
        "Low Impact (Background)": (8, BELOW_NORMAL_PRIORITY_CLASS),
        "Balanced (Recommended)": (16, BELOW_NORMAL_PRIORITY_CLASS),
        "Max Speed (Full Disk)": (32, ABOVE_NORMAL_PRIORITY_CLASS),
    }

    def __init__(
        self,
        root: tk.Tk,
        initial_src: str = "",
        initial_dst: str = "",
        initial_sources: list[str] | None = None,
        auto_start: bool = False,
        auto_zip_path: str = "",
        auto_extract_zip: str = "",
        paste_empty_warning: bool = False,
    ):
        self.root = root
        self.root.title("TurboCopy - Fast & Low-Impact File Transfer")
        self.root.geometry("650x475")
        self.root.resizable(False, False)

        saved = load_settings()
        saved_mode = saved.get("mode", "Balanced (Recommended)")
        if saved_mode not in self.MODES:
            saved_mode = "Balanced (Recommended)"
        saved_conflict = saved.get("conflict_policy", "Overwrite")
        if saved_conflict not in self.CONFLICT_POLICIES:
            saved_conflict = "Overwrite"

        self._multi_sources: list[str] = []
        self._multi_display: str = ""
        self._is_auto_job = bool(auto_start or auto_zip_path or auto_extract_zip)
        self.src_var = tk.StringVar(value=initial_src)
        self.dst_var = tk.StringVar(value=initial_dst)
        self.mode_var = tk.StringVar(value=saved_mode)
        self.speed_limit_var = tk.StringVar(value=str(saved.get("speed_cap", "0")))
        self.conflict_var = tk.StringVar(value=saved_conflict)
        self.sync_var = tk.BooleanVar(value=bool(saved.get("sync", True)))
        self.verify_var = tk.BooleanVar(value=bool(saved.get("verify", False)))
        self.zip_compress_var = tk.BooleanVar(value=bool(saved.get("zip_compress", False)))
        self.move_var = tk.BooleanVar(value=bool(saved.get("move_mode", False)))
        self.auto_close_var = tk.BooleanVar(value=bool(saved.get("auto_close", False)))

        if initial_sources:
            self._set_source_paths(initial_sources)

        self.cancel_event = threading.Event()
        self.pause_event = threading.Event()
        self._win_cancel = wintypes.BOOL(0)
        self._stats_lock = threading.Lock()
        self.is_running = False
        self.is_scanning = False
        self.scanned_files = 0
        self.copied_files = 0
        self.skipped_files = 0
        self.failed_files: list[tuple[str, str]] = []
        self.total_files = 0
        self.copied_bytes = 0
        self.total_bytes = 0
        self.start_time = 0.0

        self._build_ui()
        self._update_reg_button_state()

        if paste_empty_warning:
            self.root.after(
                100,
                lambda: messagebox.showwarning(
                    "TurboCopy",
                    "No files or folders found on the clipboard.\n\n"
                    "Copy files or folders in Explorer (Ctrl+C) first, then right-click and choose 'Paste with TurboCopy' or 'Zip Clipboard Here with TurboCopy'.",
                ),
            )
        elif auto_extract_zip and os.path.isfile(auto_extract_zip):
            self.root.after(
                100,
                lambda zp=auto_extract_zip: self._launch_extract(Path(zp), Path(initial_dst)),
            )
        elif auto_zip_path and self._get_source_paths():
            self.root.after(100, lambda zp=auto_zip_path: self._launch_zip(self._get_source_paths(), Path(zp)))
        elif auto_start and self._get_source_paths() and self.dst_var.get().strip():
            self.root.after(100, self._start_transfer)

    def _save_current_settings(self):
        save_settings(
            {
                "mode": self.mode_var.get(),
                "speed_cap": self.speed_limit_var.get().strip() or "0",
                "conflict_policy": self.conflict_var.get(),
                "sync": self.sync_var.get(),
                "verify": self.verify_var.get(),
                "zip_compress": self.zip_compress_var.get(),
                "move_mode": self.move_var.get(),
                "auto_close": self.auto_close_var.get(),
            }
        )

    def _set_source_paths(self, paths: list[str]):
        cleaned = [os.path.normpath(p) for p in paths if os.path.exists(p)]
        if len(cleaned) == 1:
            self._multi_sources = []
            self._multi_display = ""
            self.src_var.set(cleaned[0])
        elif len(cleaned) > 1:
            self._multi_sources = cleaned
            self._multi_display = "; ".join(cleaned)
            self.src_var.set(self._multi_display)
        else:
            self._multi_sources = []
            self._multi_display = ""
            self.src_var.set("")

    def _get_source_paths(self) -> list[Path]:
        raw = self.src_var.get().strip()
        if not raw:
            return []
        if self._multi_sources and raw == self._multi_display:
            return [Path(p) for p in self._multi_sources if os.path.exists(p)]
        if os.path.exists(raw):
            return [Path(os.path.normpath(raw))]
        parts = [p.strip() for p in raw.split(";") if p.strip()]
        if parts and all(os.path.exists(p) for p in parts):
            return [Path(os.path.normpath(p)) for p in parts]
        return []

    def _build_ui(self):
        pad = {"padx": 12, "pady": 6}
        frame = ttk.Frame(self.root, padding=10)
        frame.pack(fill="both", expand=True)

        # Source Row
        ttk.Label(frame, text="Source:").grid(row=0, column=0, sticky="w", **pad)
        self.src_entry = ttk.Entry(frame, textvariable=self.src_var, width=49)
        self.src_entry.grid(row=0, column=1, **pad)
        if HAS_DND:
            self.src_entry.drop_target_register(DND_FILES)
            self.src_entry.dnd_bind("<<Drop>>", lambda e: self._on_drop(e, allow_files=True))
        ttk.Button(frame, text="Browse", command=self._browse_src).grid(row=0, column=2, **pad)

        # Destination Row
        ttk.Label(frame, text="Destination Folder:").grid(row=1, column=0, sticky="w", **pad)
        self.dst_entry = ttk.Entry(frame, textvariable=self.dst_var, width=49)
        self.dst_entry.grid(row=1, column=1, **pad)
        if HAS_DND:
            self.dst_entry.drop_target_register(DND_FILES)
            self.dst_entry.dnd_bind("<<Drop>>", lambda e: self._on_drop(e, allow_files=False))
        ttk.Button(frame, text="Browse", command=self._browse_dst).grid(row=1, column=2, **pad)

        tip_text = (
            "Tip: Drag & drop files/folders above, or Ctrl+C in Explorer -> Right-click -> 'Paste with TurboCopy'."
            if HAS_DND
            else "Tip: Ctrl+C files/folders in Explorer -> Right-click destination -> 'Paste with TurboCopy'."
        )
        ttk.Label(
            frame,
            text=tip_text,
            foreground="#555555",
            font=("Segoe UI", 8),
        ).grid(row=2, column=0, columnspan=3, sticky="w", padx=12, pady=(0, 6))

        # System Impact & Sync Settings
        settings_frame = ttk.LabelFrame(frame, text="Performance & Sync Options", padding=8)
        settings_frame.grid(row=3, column=0, columnspan=3, sticky="ew", padx=12, pady=4)

        ttk.Label(settings_frame, text="Mode:").grid(row=0, column=0, sticky="w", padx=(4, 4))
        mode_combo = ttk.Combobox(
            settings_frame,
            textvariable=self.mode_var,
            values=list(self.MODES.keys()),
            state="readonly",
            width=23,
        )
        mode_combo.grid(row=0, column=1, padx=(0, 14))

        ttk.Label(settings_frame, text="Speed Cap (MB/s, 0=Auto):").grid(row=0, column=2, sticky="w", padx=(4, 4))
        ttk.Entry(settings_frame, textvariable=self.speed_limit_var, width=7).grid(row=0, column=3, padx=(0, 6))

        row1_frame = ttk.Frame(settings_frame)
        row1_frame.grid(row=1, column=0, columnspan=4, sticky="w", padx=4, pady=(8, 0))

        ttk.Label(row1_frame, text="If Exists:").pack(side="left", padx=(0, 4))
        ttk.Combobox(
            row1_frame,
            textvariable=self.conflict_var,
            values=self.CONFLICT_POLICIES,
            state="readonly",
            width=11,
        ).pack(side="left", padx=(0, 14))

        ttk.Checkbutton(
            row1_frame,
            text="Move (Delete source after copy)",
            variable=self.move_var,
        ).pack(side="left", padx=(0, 14))

        ttk.Checkbutton(
            row1_frame,
            text="Auto-close right-click jobs",
            variable=self.auto_close_var,
        ).pack(side="left")

        checks_frame = ttk.Frame(settings_frame)
        checks_frame.grid(row=2, column=0, columnspan=4, sticky="w", padx=4, pady=(6, 0))

        ttk.Checkbutton(
            checks_frame,
            text="Incremental Sync",
            variable=self.sync_var,
        ).pack(side="left", padx=(0, 14))

        ttk.Checkbutton(
            checks_frame,
            text="Verify Sizes",
            variable=self.verify_var,
        ).pack(side="left", padx=(0, 14))

        ttk.Checkbutton(
            checks_frame,
            text="Compress Zip (smaller, slower)",
            variable=self.zip_compress_var,
        ).pack(side="left")

        # Progress Bar
        self.progress = ttk.Progressbar(frame, orient="horizontal", length=600, mode="determinate")
        self.progress.grid(row=4, column=0, columnspan=3, padx=12, pady=(14, 4))

        # Status Labels
        self.status_label = ttk.Label(frame, text="Ready", font=("Segoe UI", 9, "bold"))
        self.status_label.grid(row=5, column=0, columnspan=3, sticky="w", padx=12)

        self.stats_label = ttk.Label(frame, text="Copied: 0 / 0  |  Skipped: 0  |  Speed: 0.00 MB/s")
        self.stats_label.grid(row=6, column=0, columnspan=3, sticky="w", padx=12, pady=(2, 12))

        # Action Buttons
        btn_frame = ttk.Frame(frame)
        btn_frame.grid(row=7, column=0, columnspan=3, pady=6)

        self.start_btn = ttk.Button(btn_frame, text="Start Copy", command=self._start_transfer, width=10)
        self.start_btn.pack(side="left", padx=3)

        self.zip_btn = ttk.Button(btn_frame, text="Fast Zip", command=self._start_zip, width=9)
        self.zip_btn.pack(side="left", padx=3)

        self.extract_btn = ttk.Button(btn_frame, text="Extract Zip", command=self._start_extract, width=10)
        self.extract_btn.pack(side="left", padx=3)

        self.pause_btn = ttk.Button(btn_frame, text="Pause", command=self._toggle_pause, width=7, state="disabled")
        self.pause_btn.pack(side="left", padx=3)

        self.cancel_btn = ttk.Button(btn_frame, text="Cancel", command=self._cancel_transfer, width=7, state="disabled")
        self.cancel_btn.pack(side="left", padx=3)

        self.reg_btn = ttk.Button(btn_frame, text="Add to Right-Click Menu", command=self._toggle_context_menu, width=22)
        self.reg_btn.pack(side="left", padx=3)

    def _set_process_priority(self, priority_class: int):
        try:
            handle = ctypes.windll.kernel32.GetCurrentProcess()
            ctypes.windll.kernel32.SetPriorityClass(handle, priority_class)
        except Exception:
            pass

    def _on_drop(self, event, allow_files: bool):
        dropped = list(self.root.tk.splitlist(event.data))
        if allow_files:
            valid = [os.path.normpath(p) for p in dropped if os.path.exists(p)]
            if valid:
                self._set_source_paths(valid)
            else:
                messagebox.showwarning("Invalid Drop", "Please drop existing files or folders.")
        else:
            raw_path = os.path.normpath(dropped[0]) if dropped else ""
            if raw_path and os.path.isdir(raw_path):
                self.dst_var.set(raw_path)
            else:
                messagebox.showwarning("Invalid Drop", "Destination must be a folder, not a file.")

    def _get_launch_command(self, args_template: str) -> str:
        if getattr(sys, "frozen", False):
            return f'"{sys.executable}" {args_template}'
        pythonw = sys.executable.replace("python.exe", "pythonw.exe")
        return f'"{pythonw}" "{os.path.abspath(__file__)}" {args_template}'

    def _is_context_menu_registered(self) -> bool:
        for reg_path, _, _ in self.REG_ENTRIES:
            try:
                with winreg.OpenKey(winreg.HKEY_CURRENT_USER, reg_path):
                    continue
            except FileNotFoundError:
                return False
        return True

    def _update_reg_button_state(self):
        self.reg_btn.config(
            text="Remove Right-Click Menu" if self._is_context_menu_registered() else "Add to Right-Click Menu"
        )

    def _toggle_context_menu(self):
        try:
            if self._is_context_menu_registered():
                for reg_path, _, _ in self.REG_ENTRIES:
                    for subkey in (rf"{reg_path}\command", reg_path):
                        try:
                            winreg.DeleteKey(winreg.HKEY_CURRENT_USER, subkey)
                        except FileNotFoundError:
                            pass
                messagebox.showinfo(
                    "Context Menu Removed",
                    "TurboCopy Copy, Paste, Zip, and Extract options removed from right-click menu.",
                )
            else:
                icon_target = sys.executable if getattr(sys, "frozen", False) else "shell32.dll,46"
                for reg_path, label, args_template in self.REG_ENTRIES:
                    cmd = self._get_launch_command(args_template)
                    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, reg_path) as key:
                        winreg.SetValueEx(key, "", 0, winreg.REG_SZ, label)
                        winreg.SetValueEx(key, "Icon", 0, winreg.REG_SZ, icon_target)
                    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, rf"{reg_path}\command") as cmd_key:
                        winreg.SetValueEx(cmd_key, "", 0, winreg.REG_SZ, cmd)
                messagebox.showinfo(
                    "Context Menu Added",
                    "Right-click menu enabled!\n\n"
                    "• Copy files/folders (Ctrl+C) -> right-click in any folder -> 'Paste with TurboCopy' or 'Zip Clipboard Here with TurboCopy'.\n"
                    "• Right-click any file or folder -> 'Zip with TurboCopy'.\n"
                    "• Right-click any .zip file -> 'Extract with TurboCopy'.\n"
                    "• Right-click any folder -> 'Copy with TurboCopy'.",
                )
        except OSError as exc:
            messagebox.showerror("Registry Error", f"Failed to update Windows registry:\n{exc}")
        finally:
            self._update_reg_button_state()

    def _browse_src(self):
        folder = filedialog.askdirectory()
        if folder:
            self._set_source_paths([folder])

    def _browse_dst(self):
        folder = filedialog.askdirectory()
        if folder:
            self.dst_var.set(os.path.normpath(folder))

    def _toggle_pause(self):
        if self.pause_event.is_set():
            self.pause_event.clear()
            self.pause_btn.config(text="Pause")
            self.status_label.config(text="Copying files...")
        else:
            self.pause_event.set()
            self.pause_btn.config(text="Resume")
            self.status_label.config(text="Paused (System resources released)")

    @staticmethod
    def _is_unchanged(src_stat: os.stat_result, dst: Path) -> bool:
        try:
            dst_stat = dst.stat()
            same_size = src_stat.st_size == dst_stat.st_size
            # 2.0-second tolerance accounts for FAT32/exFAT timestamp precision
            same_mtime = abs(src_stat.st_mtime - dst_stat.st_mtime) <= 2.0
            return same_size and same_mtime
        except OSError:
            return False

    def _prepare_job_state(self, status_text: str):
        self._save_current_settings()
        self.cancel_event.clear()
        self.pause_event.clear()
        self._win_cancel.value = 0
        self.is_running = True
        self.is_scanning = True
        self.scanned_files = 0
        self.copied_files = 0
        self.skipped_files = 0
        self.failed_files = []
        self.total_files = 0
        self.copied_bytes = 0
        self.total_bytes = 0
        self.start_time = time.perf_counter()
        self.progress["value"] = 0
        self.start_btn.config(state="disabled")
        self.zip_btn.config(state="disabled")
        self.extract_btn.config(state="disabled")
        self.pause_btn.config(state="normal", text="Pause")
        self.cancel_btn.config(state="normal")
        self.status_label.config(text=status_text)

    def _finish_job_ui(self):
        self.is_scanning = False
        self._set_process_priority(NORMAL_PRIORITY_CLASS)
        self.is_running = False
        self.root.after(0, lambda: self.start_btn.config(state="normal"))
        self.root.after(0, lambda: self.zip_btn.config(state="normal"))
        self.root.after(0, lambda: self.extract_btn.config(state="normal"))
        self.root.after(0, lambda: self.pause_btn.config(state="disabled", text="Pause"))
        self.root.after(0, lambda: self.cancel_btn.config(state="disabled"))

        if not self.cancel_event.is_set():
            try:
                winsound.MessageBeep(winsound.MB_OK)
            except Exception:
                pass
            if self._is_auto_job and self.auto_close_var.get() and not self.failed_files:
                self.root.after(500, self.root.destroy)

    def _start_transfer(self):
        src_paths = self._get_source_paths()
        dst = self.dst_var.get().strip()

        if not src_paths:
            messagebox.showerror("Error", "Select or drop a valid source file or folder.")
            return
        if not dst:
            messagebox.showerror("Error", "Select or drop a valid destination folder.")
            return

        try:
            speed_cap = float(self.speed_limit_var.get().strip() or "0")
            if speed_cap < 0:
                raise ValueError
        except ValueError:
            messagebox.showerror("Error", "Speed Cap must be 0 or a positive number (e.g., 150).")
            return

        workers, priority = self.MODES[self.mode_var.get()]
        self._set_process_priority(priority)
        limiter = TokenBucketLimiter(speed_cap)

        dst_dir = Path(dst)
        self._prepare_job_state("Scanning files...")

        threading.Thread(
            target=self._run_copy_job,
            args=(src_paths, dst_dir, workers, limiter),
            daemon=True,
        ).start()
        self._poll_ui()

    def _launch_zip(self, src_paths: list[Path], zip_path: Path):
        if not src_paths:
            messagebox.showerror("Error", "Select or drop a valid source file or folder to zip.")
            return

        zip_resolved = zip_path.resolve()
        for s in src_paths:
            s_resolved = s.resolve()
            if zip_resolved == s_resolved or (s.is_dir() and zip_resolved.is_relative_to(s_resolved)):
                messagebox.showerror("Error", f"Cannot save zip file inside source '{s.name}'.")
                return

        workers, priority = self.MODES[self.mode_var.get()]
        self._set_process_priority(priority)
        compress = self.zip_compress_var.get()
        self._prepare_job_state("Zipping files...")

        threading.Thread(
            target=self._run_zip_job,
            args=(src_paths, zip_path, workers, compress),
            daemon=True,
        ).start()
        self._poll_ui()

    def _start_zip(self):
        src_paths = self._get_source_paths()
        if not src_paths:
            messagebox.showerror("Error", "Select or drop a valid source file or folder to zip.")
            return

        dst = self.dst_var.get().strip()
        initial_dir = dst if dst and os.path.isdir(dst) else str(src_paths[0].parent)
        default_name = f"{src_paths[0].stem if len(src_paths) == 1 else 'archive'}.zip"

        zip_file = filedialog.asksaveasfilename(
            title="Save Fast Zip As",
            initialdir=initial_dir,
            initialfile=default_name,
            defaultextension=".zip",
            filetypes=[("ZIP Archive", "*.zip")],
        )
        if not zip_file:
            return

        self._launch_zip(src_paths, Path(zip_file))

    def _launch_extract(self, zip_path: Path, dst_dir: Path):
        if not zip_path.is_file():
            messagebox.showerror("Error", "Select a valid .zip file to extract.")
            return

        workers, priority = self.MODES[self.mode_var.get()]
        self._set_process_priority(priority)
        self._prepare_job_state("Extracting zip...")

        threading.Thread(
            target=self._run_extract_job,
            args=(zip_path, dst_dir, workers),
            daemon=True,
        ).start()
        self._poll_ui()

    def _start_extract(self):
        src_paths = self._get_source_paths()
        if len(src_paths) == 1 and src_paths[0].is_file() and src_paths[0].suffix.lower() == ".zip":
            zip_path = src_paths[0]
        else:
            picked = filedialog.askopenfilename(
                title="Select ZIP Archive to Extract",
                filetypes=[("ZIP Archive", "*.zip")],
            )
            if not picked:
                return
            zip_path = Path(picked)

        dst = self.dst_var.get().strip()
        if dst and os.path.isdir(dst):
            dst_dir = Path(dst) / zip_path.stem
        else:
            picked_dir = filedialog.askdirectory(
                title="Select Destination Folder",
                initialdir=str(zip_path.parent),
            )
            if not picked_dir:
                return
            dst_dir = Path(picked_dir) / zip_path.stem

        self._launch_extract(zip_path, dst_dir)

    def _cancel_transfer(self):
        self.cancel_event.set()
        self._win_cancel.value = 1
        self.pause_event.clear()
        self.status_label.config(text="Cancelling...")
        self.cancel_btn.config(state="disabled")
        self.pause_btn.config(state="disabled")

    def _copy_worker(
        self, src: str, dst: str, size: int, verify: bool, limiter: TokenBucketLimiter, move_mode: bool = False
    ) -> int:
        if self.cancel_event.is_set():
            return 0

        # Fast native Windows CopyFileExW path when uncapped (supports SMB server-side copy & live progress)
        if limiter.rate <= 0:
            while self.pause_event.is_set() and not self.cancel_event.is_set():
                time.sleep(0.05)
            if self.cancel_event.is_set():
                return 0

            reported_bytes = 0

            def _progress_cb(
                total_size,
                transferred,
                _stream_size,
                _stream_transferred,
                _stream_num,
                _reason,
                _hsrc,
                _hdst,
                _data,
            ):
                nonlocal reported_bytes
                while self.pause_event.is_set() and not self.cancel_event.is_set():
                    time.sleep(0.05)
                if self.cancel_event.is_set():
                    return PROGRESS_CANCEL
                delta = transferred - reported_bytes
                if delta >= 1048576 or (delta > 0 and transferred >= total_size):
                    reported_bytes = transferred
                    with self._stats_lock:
                        self.copied_bytes += delta
                return PROGRESS_CONTINUE

            cb = COPY_PROGRESS_CALLBACK(_progress_cb)
            # Use unbuffered I/O (like robocopy /J) for large files >= 8 MB to avoid RAM cache thrashing
            flags = COPY_FILE_NO_BUFFERING if size >= 8 * 1024 * 1024 else 0
            ok = _kernel32.CopyFileExW(src, dst, cb, None, ctypes.byref(self._win_cancel), flags)
            if not ok and flags != 0 and not self.cancel_event.is_set():
                # Fallback to standard buffered CopyFileExW if drive/share rejects unbuffered I/O
                if reported_bytes > 0:
                    with self._stats_lock:
                        self.copied_bytes = max(0, self.copied_bytes - reported_bytes)
                    reported_bytes = 0
                ok = _kernel32.CopyFileExW(src, dst, cb, None, ctypes.byref(self._win_cancel), 0)
            if not ok:
                err = ctypes.get_last_error()
                if reported_bytes > 0:
                    with self._stats_lock:
                        self.copied_bytes = max(0, self.copied_bytes - reported_bytes)
                if self.cancel_event.is_set():
                    return 0
                raise ctypes.WinError(err)
            if verify and os.path.getsize(dst) != size:
                raise IOError(f"Size mismatch on {os.path.basename(src)}")
            if move_mode:
                os.unlink(src)
            return max(0, size - reported_bytes)

        chunk_size = 512 * 1024
        copied = 0
        completed = False
        try:
            with open(src, "rb") as fsrc, open(dst, "wb") as fdst:
                while not self.cancel_event.is_set():
                    buf = fsrc.read(chunk_size)
                    if not buf:
                        break
                    limiter.consume(len(buf), self.cancel_event, self.pause_event)
                    if self.cancel_event.is_set():
                        return copied
                    fdst.write(buf)
                    copied += len(buf)

            if not self.cancel_event.is_set():
                shutil.copystat(src, dst)
                if verify and os.path.getsize(dst) != size:
                    raise IOError(f"Size mismatch on {os.path.basename(src)}")
                completed = True
        finally:
            if not completed:
                try:
                    os.unlink(dst)
                except OSError:
                    pass
        if completed and move_mode:
            os.unlink(src)
        return copied

    @staticmethod
    def _stats_match(src_stat: os.stat_result, dst_stat: os.stat_result) -> bool:
        same_size = src_stat.st_size == dst_stat.st_size
        # 2.0-second tolerance accounts for FAT32/exFAT timestamp precision
        same_mtime = abs(src_stat.st_mtime - dst_stat.st_mtime) <= 2.0
        return same_size and same_mtime

    @staticmethod
    def _format_eta(seconds: float) -> str:
        secs = max(0, int(seconds))
        if secs < 60:
            return f"{secs}s"
        mins, secs = divmod(secs, 60)
        if mins < 60:
            return f"{mins}m {secs:02d}s"
        hours, mins = divmod(mins, 60)
        return f"{hours}h {mins:02d}m"

    @staticmethod
    def _format_bytes(num_bytes: int) -> str:
        val = float(max(0, num_bytes))
        for unit in ("B", "KB", "MB", "GB", "TB"):
            if val < 1024.0 or unit == "TB":
                return f"{val:.2f} {unit}" if unit in ("GB", "TB") else f"{val:.1f} {unit}"
            val /= 1024.0
        return f"{val:.2f} TB"

    def _run_copy_job(self, src_paths: list[Path], dst_dir: Path, workers: int, limiter: TokenBucketLimiter):
        try:
            use_sync = self.sync_var.get()
            verify = self.verify_var.get()
            move_mode = self.move_var.get()
            conflict_policy = self.conflict_var.get()
            dst_dir.mkdir(parents=True, exist_ok=True)
            self.start_time = time.perf_counter()
            self.is_scanning = True

            all_done = threading.Event()
            scan_done = threading.Event()
            pending_count = 0
            scan_pending = 0

            def _record_failure(path_str: str, reason: str):
                with self._stats_lock:
                    self.failed_files.append((path_str, reason))

            with ThreadPoolExecutor(max_workers=workers) as copy_pool, ThreadPoolExecutor(max_workers=4) as scan_pool:

                def _submit(s_path: str, d_path: str, size: int):
                    nonlocal pending_count
                    if self.cancel_event.is_set():
                        return

                    with self._stats_lock:
                        self.total_files += 1
                        self.total_bytes += size
                        pending_count += 1

                    def _on_done(fut, src_label=s_path):
                        nonlocal pending_count
                        try:
                            if not fut.cancelled():
                                exc = fut.exception()
                                if exc is not None:
                                    _record_failure(src_label, str(exc))
                                else:
                                    b = fut.result()
                                    with self._stats_lock:
                                        self.copied_files += 1
                                        self.copied_bytes += b
                        finally:
                            with self._stats_lock:
                                pending_count -= 1
                                if pending_count == 0 and not self.is_scanning:
                                    all_done.set()

                    try:
                        fut = copy_pool.submit(self._copy_worker, s_path, d_path, size, verify, limiter, move_mode)
                        fut.add_done_callback(_on_done)
                    except Exception as exc:
                        with self._stats_lock:
                            pending_count -= 1
                            if pending_count == 0 and not self.is_scanning:
                                all_done.set()
                        _record_failure(s_path, str(exc))

                def _scan_dir(cur_src: str, cur_dst: str):
                    nonlocal scan_pending
                    try:
                        if self.cancel_event.is_set():
                            return
                        dst_stats: dict[str, os.stat_result] = {}
                        if use_sync and os.path.exists(cur_dst):
                            try:
                                with os.scandir(cur_dst) as d_it:
                                    for d_entry in d_it:
                                        if d_entry.is_file(follow_symlinks=False):
                                            dst_stats[d_entry.name] = d_entry.stat(follow_symlinks=False)
                            except OSError:
                                pass
                        else:
                            try:
                                os.makedirs(cur_dst, exist_ok=True)
                            except OSError as exc:
                                _record_failure(cur_dst, str(exc))
                                return

                        try:
                            with os.scandir(cur_src) as s_it:
                                entries = list(s_it)
                        except OSError as exc:
                            _record_failure(cur_src, str(exc))
                            return

                        for s_entry in entries:
                            if self.cancel_event.is_set():
                                return
                            try:
                                if s_entry.is_dir(follow_symlinks=False):
                                    _enqueue_dir(s_entry.path, os.path.join(cur_dst, s_entry.name))
                                elif s_entry.is_file(follow_symlinks=False):
                                    with self._stats_lock:
                                        self.scanned_files += 1
                                    s_stat = s_entry.stat(follow_symlinks=False)
                                    dst_file = os.path.join(cur_dst, s_entry.name)
                                    d_stat = dst_stats.get(s_entry.name)
                                    if d_stat is not None:
                                        if conflict_policy == "Skip":
                                            with self._stats_lock:
                                                self.skipped_files += 1
                                            continue
                                        elif conflict_policy == "Keep Both":
                                            dst_file = str(_unique_path(Path(dst_file)))
                                        elif use_sync and self._stats_match(s_stat, d_stat):
                                            with self._stats_lock:
                                                self.skipped_files += 1
                                            continue
                                    _submit(s_entry.path, dst_file, s_stat.st_size)
                            except OSError as exc:
                                _record_failure(s_entry.path, str(exc))
                    finally:
                        with self._stats_lock:
                            scan_pending -= 1
                            if scan_pending == 0:
                                scan_done.set()

                def _enqueue_dir(src_d: str, dst_d: str):
                    nonlocal scan_pending
                    if self.cancel_event.is_set():
                        return
                    with self._stats_lock:
                        scan_pending += 1
                    try:
                        scan_pool.submit(_scan_dir, src_d, dst_d)
                    except Exception as exc:
                        with self._stats_lock:
                            scan_pending -= 1
                            if scan_pending == 0:
                                scan_done.set()
                        _record_failure(src_d, str(exc))

                for src_item in src_paths:
                    if self.cancel_event.is_set():
                        break
                    if src_item.is_file():
                        with self._stats_lock:
                            self.scanned_files += 1
                        try:
                            s_stat = src_item.stat()
                        except OSError as exc:
                            _record_failure(str(src_item), str(exc))
                            continue
                        d_file = dst_dir / src_item.name
                        if src_item.resolve() == d_file.resolve():
                            raise ValueError(f"Cannot copy '{src_item.name}' onto itself.")
                        if d_file.exists():
                            if conflict_policy == "Skip":
                                with self._stats_lock:
                                    self.skipped_files += 1
                                continue
                            elif conflict_policy == "Keep Both":
                                d_file = _unique_path(d_file)
                            elif use_sync and self._is_unchanged(s_stat, d_file):
                                with self._stats_lock:
                                    self.skipped_files += 1
                                continue
                        _submit(str(src_item), str(d_file), s_stat.st_size)
                    elif src_item.is_dir():
                        src_resolved = src_item.resolve()
                        target_root = dst_dir / src_item.name
                        target_resolved = target_root.resolve()
                        if target_resolved == src_resolved or target_resolved.is_relative_to(src_resolved):
                            raise ValueError(f"Cannot copy folder '{src_item.name}' into itself.")
                        _enqueue_dir(str(src_item), str(target_root))

                with self._stats_lock:
                    if scan_pending == 0:
                        scan_done.set()

                while not scan_done.is_set() and not self.cancel_event.is_set():
                    scan_done.wait(timeout=0.1)

                with self._stats_lock:
                    self.is_scanning = False
                    if pending_count == 0:
                        all_done.set()

                while not all_done.is_set() and not self.cancel_event.is_set():
                    all_done.wait(timeout=0.1)

                if self.cancel_event.is_set():
                    scan_pool.shutdown(wait=False, cancel_futures=True)
                    copy_pool.shutdown(wait=False, cancel_futures=True)

            if self.total_files == 0 and not self.failed_files and not self.cancel_event.is_set():
                self.root.after(0, lambda: self.progress.configure(value=100))
                self.root.after(
                    0,
                    lambda: self.status_label.config(
                        text=f"Already up to date! ({self.skipped_files:,} unchanged files skipped)"
                    ),
                )
                return

            elapsed = max(time.perf_counter() - self.start_time, 0.001)
            speed = (self.copied_bytes / (1024 * 1024)) / elapsed

            if self.cancel_event.is_set():
                self.root.after(0, lambda: self.status_label.config(text="Transfer cancelled."))
            elif self.failed_files:
                fail_count = len(self.failed_files)
                log_path = write_error_log(self.failed_files)
                preview = "\n".join(f"• {p}: {err}" for p, err in self.failed_files[:10])
                if fail_count > 10:
                    preview += f"\n...and {fail_count - 10} more."
                if log_path:
                    preview += f"\n\nFull log saved to:\n{log_path}"
                self.root.after(0, lambda: self.progress.configure(value=100))
                self.root.after(
                    0,
                    lambda: self.status_label.config(
                        text=f"Completed in {elapsed:.2f}s ({speed:.2f} MB/s) — {self.skipped_files:,} skipped, {fail_count:,} failed"
                    ),
                )
                self.root.after(
                    0,
                    lambda msg=preview, fc=fail_count: messagebox.showwarning(
                        "Completed with Skipped Errors",
                        f"{fc} file(s) could not be copied and were skipped:\n\n{msg}",
                    ),
                )
            else:
                if move_mode:
                    for src_item in src_paths:
                        if src_item.is_dir():
                            for root_d, _, _ in os.walk(src_item, topdown=False):
                                try:
                                    os.rmdir(root_d)
                                except OSError:
                                    pass
                action_word = "Moved" if move_mode else "Completed"
                self.root.after(0, lambda: self.progress.configure(value=100))
                self.root.after(
                    0,
                    lambda aw=action_word: self.status_label.config(
                        text=f"{aw} in {elapsed:.2f}s ({speed:.2f} MB/s) — {self.skipped_files:,} skipped"
                    ),
                )
        except Exception as exc:
            err_msg = str(exc)
            self.root.after(0, lambda msg=err_msg: messagebox.showerror("Transfer Failed", msg))
            self.root.after(0, lambda: self.status_label.config(text="Error occurred."))
        finally:
            self._finish_job_ui()

    def _run_zip_job(self, src_paths: list[Path], zip_path: Path, workers: int, compress: bool):
        completed_zip = False
        try:
            zip_path.parent.mkdir(parents=True, exist_ok=True)
            self.start_time = time.perf_counter()
            self.is_scanning = True

            compression = zipfile.ZIP_DEFLATED if compress else zipfile.ZIP_STORED
            compresslevel = 1 if compress else None
            small_limit = 8 * 1024 * 1024  # 8 MB: parallel pre-read; larger files stream in chunks

            write_queue: Queue = Queue(maxsize=128)
            scan_done = threading.Event()
            scan_pending = 0
            read_pending = 0
            readers_done = threading.Event()

            def _record_failure(path_str: str, reason: str):
                with self._stats_lock:
                    self.failed_files.append((path_str, reason))

            def _make_zinfo(arcname: str, mtime: float) -> zipfile.ZipInfo:
                lt = time.localtime(max(mtime, 315532800))  # clamp >= 1980-01-01 for ZIP spec
                zinfo = zipfile.ZipInfo(arcname, date_time=lt[:6])
                zinfo.compress_type = compression
                return zinfo

            def _put_queue(item):
                while not self.cancel_event.is_set():
                    try:
                        write_queue.put(item, timeout=0.1)
                        return True
                    except Exception:
                        continue
                return False

            with ThreadPoolExecutor(max_workers=4) as scan_pool, ThreadPoolExecutor(max_workers=workers) as read_pool:

                def _read_small(abs_path: str, arcname: str, size: int, mtime: float):
                    nonlocal read_pending
                    try:
                        while self.pause_event.is_set() and not self.cancel_event.is_set():
                            time.sleep(0.05)
                        if self.cancel_event.is_set():
                            return
                        with open(abs_path, "rb") as f:
                            data = f.read()
                        zinfo = _make_zinfo(arcname, mtime)
                        _put_queue((zinfo, data, None, size))
                    except OSError as exc:
                        _record_failure(abs_path, str(exc))
                    finally:
                        with self._stats_lock:
                            read_pending -= 1
                            if read_pending == 0 and not self.is_scanning:
                                readers_done.set()

                def _enqueue_file(abs_path: str, arcname: str, size: int, mtime: float):
                    nonlocal read_pending
                    if self.cancel_event.is_set():
                        return
                    with self._stats_lock:
                        self.total_files += 1
                        self.total_bytes += size
                    if size <= small_limit:
                        with self._stats_lock:
                            read_pending += 1
                        read_pool.submit(_read_small, abs_path, arcname, size, mtime)
                    else:
                        zinfo = _make_zinfo(arcname, mtime)
                        _put_queue((zinfo, None, abs_path, size))

                def _scan_zip_dir(cur_src: str, rel_prefix: str):
                    nonlocal scan_pending
                    try:
                        if self.cancel_event.is_set():
                            return
                        try:
                            with os.scandir(cur_src) as s_it:
                                entries = list(s_it)
                        except OSError as exc:
                            _record_failure(cur_src, str(exc))
                            return

                        for s_entry in entries:
                            if self.cancel_event.is_set():
                                return
                            try:
                                arc = f"{rel_prefix}/{s_entry.name}" if rel_prefix else s_entry.name
                                if s_entry.is_dir(follow_symlinks=False):
                                    _enqueue_zip_dir(s_entry.path, arc)
                                elif s_entry.is_file(follow_symlinks=False):
                                    with self._stats_lock:
                                        self.scanned_files += 1
                                    s_stat = s_entry.stat(follow_symlinks=False)
                                    _enqueue_file(s_entry.path, arc, s_stat.st_size, s_stat.st_mtime)
                            except OSError as exc:
                                _record_failure(s_entry.path, str(exc))
                    finally:
                        with self._stats_lock:
                            scan_pending -= 1
                            if scan_pending == 0:
                                scan_done.set()

                def _enqueue_zip_dir(src_d: str, rel_prefix: str):
                    nonlocal scan_pending
                    if self.cancel_event.is_set():
                        return
                    with self._stats_lock:
                        scan_pending += 1
                    scan_pool.submit(_scan_zip_dir, src_d, rel_prefix)

                def _producer():
                    try:
                        for src_item in src_paths:
                            if self.cancel_event.is_set():
                                break
                            if src_item.is_file():
                                with self._stats_lock:
                                    self.scanned_files += 1
                                try:
                                    s_stat = src_item.stat()
                                    _enqueue_file(str(src_item), src_item.name, s_stat.st_size, s_stat.st_mtime)
                                except OSError as exc:
                                    _record_failure(str(src_item), str(exc))
                            elif src_item.is_dir():
                                _enqueue_zip_dir(str(src_item), src_item.name)

                        with self._stats_lock:
                            if scan_pending == 0:
                                scan_done.set()
                        while not scan_done.is_set() and not self.cancel_event.is_set():
                            scan_done.wait(timeout=0.1)

                        with self._stats_lock:
                            self.is_scanning = False
                            if read_pending == 0:
                                readers_done.set()
                        while not readers_done.is_set() and not self.cancel_event.is_set():
                            readers_done.wait(timeout=0.1)
                    finally:
                        write_queue.put(None)

                threading.Thread(target=_producer, daemon=True).start()

                zf_kwargs = {"mode": "w", "compression": compression, "allowZip64": True}
                if compresslevel is not None:
                    zf_kwargs["compresslevel"] = compresslevel

                with zipfile.ZipFile(zip_path, **zf_kwargs) as zf:
                    while True:
                        if self.cancel_event.is_set():
                            break
                        try:
                            item = write_queue.get(timeout=0.1)
                        except Empty:
                            continue
                        if item is None:
                            break

                        zinfo, data, large_path, size = item
                        while self.pause_event.is_set() and not self.cancel_event.is_set():
                            time.sleep(0.05)
                        if self.cancel_event.is_set():
                            break

                        if data is not None:
                            zf.writestr(zinfo, data)
                            with self._stats_lock:
                                self.copied_files += 1
                                self.copied_bytes += size
                        else:
                            try:
                                with open(large_path, "rb") as fsrc, zf.open(zinfo, "w", force_zip64=True) as zdst:
                                    while not self.cancel_event.is_set():
                                        while self.pause_event.is_set() and not self.cancel_event.is_set():
                                            time.sleep(0.05)
                                        if self.cancel_event.is_set():
                                            break
                                        buf = fsrc.read(2 * 1024 * 1024)
                                        if not buf:
                                            break
                                        zdst.write(buf)
                                        with self._stats_lock:
                                            self.copied_bytes += len(buf)
                                if not self.cancel_event.is_set():
                                    with self._stats_lock:
                                        self.copied_files += 1
                            except OSError as exc:
                                _record_failure(large_path, str(exc))

                if self.cancel_event.is_set():
                    scan_pool.shutdown(wait=False, cancel_futures=True)
                    read_pool.shutdown(wait=False, cancel_futures=True)

            if not self.cancel_event.is_set():
                completed_zip = True

            elapsed = max(time.perf_counter() - self.start_time, 0.001)
            speed = (self.copied_bytes / (1024 * 1024)) / elapsed

            if self.cancel_event.is_set():
                self.root.after(0, lambda: self.status_label.config(text="Zip cancelled."))
            else:
                out_size = self._format_bytes(zip_path.stat().st_size) if zip_path.exists() else "0 B"
                fail_note = f" — {len(self.failed_files):,} failed" if self.failed_files else ""
                self.root.after(0, lambda: self.progress.configure(value=100))
                self.root.after(
                    0,
                    lambda s=out_size, fn=fail_note: self.status_label.config(
                        text=f"Zipped in {elapsed:.2f}s ({speed:.2f} MB/s) — {zip_path.name} ({s}){fn}"
                    ),
                )
        except Exception as exc:
            err_msg = str(exc)
            self.root.after(0, lambda msg=err_msg: messagebox.showerror("Zip Failed", msg))
            self.root.after(0, lambda: self.status_label.config(text="Error occurred."))
        finally:
            if not completed_zip:
                try:
                    zip_path.unlink(missing_ok=True)
                except OSError:
                    pass
            self._finish_job_ui()

    def _run_extract_job(self, zip_path: Path, dst_dir: Path, workers: int):
        thread_local = threading.local()
        opened_zips: list[zipfile.ZipFile] = []
        zips_lock = threading.Lock()
        try:
            dst_dir.mkdir(parents=True, exist_ok=True)
            dst_resolved = dst_dir.resolve()
            conflict_policy = self.conflict_var.get()
            self.start_time = time.perf_counter()

            with zipfile.ZipFile(zip_path, "r") as zf:
                infos = [info for info in zf.infolist() if not info.is_dir()]

            self.total_files = len(infos)
            self.total_bytes = sum(max(0, info.file_size) for info in infos)
            self.is_scanning = False

            if self.total_files == 0:
                self.root.after(0, lambda: self.progress.configure(value=100))
                self.root.after(0, lambda: self.status_label.config(text="Archive is empty."))
                return

            # Pre-create directories once before parallel extraction
            created_dirs: set[Path] = set()
            valid_tasks: list[tuple[zipfile.ZipInfo, Path]] = []
            for info in infos:
                if self.cancel_event.is_set():
                    break
                target = (dst_dir / info.filename).resolve()
                if not target.is_relative_to(dst_resolved):
                    with self._stats_lock:
                        self.failed_files.append((info.filename, "Blocked unsafe path outside destination"))
                    continue
                if target.parent not in created_dirs:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    created_dirs.add(target.parent)
                if target.exists():
                    if conflict_policy == "Skip":
                        with self._stats_lock:
                            self.skipped_files += 1
                        continue
                    elif conflict_policy == "Keep Both":
                        target = _unique_path(target)
                valid_tasks.append((info, target))

            def _get_thread_zip() -> zipfile.ZipFile:
                tz = getattr(thread_local, "zf", None)
                if tz is None:
                    tz = zipfile.ZipFile(zip_path, "r")
                    thread_local.zf = tz
                    with zips_lock:
                        opened_zips.append(tz)
                return tz

            def _extract_one(info: zipfile.ZipInfo, target: Path):
                while self.pause_event.is_set() and not self.cancel_event.is_set():
                    time.sleep(0.05)
                if self.cancel_event.is_set():
                    return
                tz = _get_thread_zip()
                completed = False
                try:
                    with tz.open(info, "r") as zsrc, open(target, "wb") as fdst:
                        while not self.cancel_event.is_set():
                            while self.pause_event.is_set() and not self.cancel_event.is_set():
                                time.sleep(0.05)
                            if self.cancel_event.is_set():
                                break
                            buf = zsrc.read(1024 * 1024)
                            if not buf:
                                break
                            fdst.write(buf)
                            with self._stats_lock:
                                self.copied_bytes += len(buf)
                    if not self.cancel_event.is_set():
                        completed = True
                        with self._stats_lock:
                            self.copied_files += 1
                finally:
                    if not completed:
                        try:
                            target.unlink(missing_ok=True)
                        except OSError:
                            pass

            with ThreadPoolExecutor(max_workers=workers) as pool:
                futures = [pool.submit(_extract_one, info, target) for info, target in valid_tasks]
                for fut in as_completed(futures):
                    if self.cancel_event.is_set():
                        pool.shutdown(wait=False, cancel_futures=True)
                        break
                    try:
                        fut.result()
                    except Exception as exc:
                        with self._stats_lock:
                            self.failed_files.append((str(zip_path), str(exc)))

            elapsed = max(time.perf_counter() - self.start_time, 0.001)
            speed = (self.copied_bytes / (1024 * 1024)) / elapsed

            if self.cancel_event.is_set():
                self.root.after(0, lambda: self.status_label.config(text="Extraction cancelled."))
            elif self.failed_files:
                fail_count = len(self.failed_files)
                log_path = write_error_log(self.failed_files)
                preview = "\n".join(f"• {p}: {err}" for p, err in self.failed_files[:10])
                if log_path:
                    preview += f"\n\nFull log saved to:\n{log_path}"
                self.root.after(0, lambda: self.progress.configure(value=100))
                self.root.after(
                    0,
                    lambda: self.status_label.config(
                        text=f"Extracted in {elapsed:.2f}s ({speed:.2f} MB/s) — {self.skipped_files:,} skipped, {fail_count:,} failed"
                    ),
                )
                self.root.after(
                    0,
                    lambda msg=preview, fc=fail_count: messagebox.showwarning(
                        "Extraction Completed with Errors",
                        f"{fc} item(s) could not be extracted:\n\n{msg}",
                    ),
                )
            else:
                self.root.after(0, lambda: self.progress.configure(value=100))
                self.root.after(
                    0,
                    lambda: self.status_label.config(
                        text=f"Extracted in {elapsed:.2f}s ({speed:.2f} MB/s) — {self.skipped_files:,} skipped"
                    ),
                )
        except Exception as exc:
            err_msg = str(exc)
            self.root.after(0, lambda msg=err_msg: messagebox.showerror("Extract Failed", msg))
            self.root.after(0, lambda: self.status_label.config(text="Error occurred."))
        finally:
            for tz in opened_zips:
                try:
                    tz.close()
                except Exception:
                    pass
            self._finish_job_ui()

    def _poll_ui(self):
        elapsed = max(time.perf_counter() - self.start_time, 0.001)
        bytes_per_sec = self.copied_bytes / elapsed
        speed = bytes_per_sec / (1024 * 1024)
        fail_part = f"  |  Failed: {len(self.failed_files):,}" if self.failed_files else ""

        if not self.is_scanning and self.total_files > 0:
            if self.total_bytes > 0:
                pct = min((self.copied_bytes / self.total_bytes) * 100, 100.0)
            else:
                pct = min((self.copied_files / self.total_files) * 100, 100.0)
            self.progress["value"] = pct

            eta_part = ""
            remaining_bytes = max(0, self.total_bytes - self.copied_bytes)
            if bytes_per_sec > 0 and remaining_bytes > 0:
                eta_part = f"  |  ETA: {self._format_eta(remaining_bytes / bytes_per_sec)}"

            skip_part = f"  |  Skipped: {self.skipped_files:,}" if self.skipped_files else ""
            data_part = (
                f"  |  Data: {self._format_bytes(self.copied_bytes)} / {self._format_bytes(self.total_bytes)} ({pct:.1f}%)"
                if self.total_bytes > 0
                else f" ({pct:.1f}%)"
            )
            self.stats_label.config(
                text=(
                    f"Files: {self.copied_files:,} / {self.total_files:,}{data_part}"
                    f"{skip_part}{fail_part}  |  {speed:.2f} MB/s{eta_part}"
                )
            )
            if self.is_running and not self.pause_event.is_set():
                self.status_label.config(text="Copying files...")
        elif self.is_running:
            self.progress["value"] = 0
            self.stats_label.config(
                text=(
                    f"Copied: {self.copied_files:,}  |  Skipped: {self.skipped_files:,}{fail_part}  |  "
                    f"Found: {self.scanned_files:,}+  |  {speed:.2f} MB/s"
                )
            )
            if not self.pause_event.is_set():
                self.status_label.config(text=f"Scanning & copying... ({self.scanned_files:,}+ files found)")

        if self.is_running:
            self.root.after(100, self._poll_ui)


def main():
    parser = argparse.ArgumentParser(description="TurboCopy File Transfer")
    parser.add_argument("--src", type=str, default="", help="Initial source folder path")
    parser.add_argument("--paste", type=str, default="", help="Destination folder to paste clipboard items into")
    parser.add_argument("--zip", type=str, default="", help="Source file or folder to zip immediately")
    parser.add_argument("--zip-paste", type=str, default="", help="Destination folder to zip clipboard items into")
    parser.add_argument("--extract", type=str, default="", help="ZIP archive to extract immediately")
    parser.add_argument("--standalone", action="store_true", help=argparse.SUPPRESS)
    args, _ = parser.parse_known_args()

    # Spyder/IPython kernels clash with Tkinter's Tcl event loop on exit;
    # automatically launch in a clean standalone process when run via %runfile.
    if not args.standalone and not getattr(sys, "frozen", False) and "ipykernel" in sys.modules:
        proc = subprocess.Popen([sys.executable, os.path.abspath(__file__), "--standalone", *sys.argv[1:]])
        print(f"TurboCopy launched in a standalone window (PID {proc.pid}).")
        return

    initial_folder = os.path.normpath(args.src) if args.src and os.path.exists(args.src) else ""
    initial_dst = os.path.normpath(args.paste) if args.paste and os.path.isdir(args.paste) else ""
    clipboard_sources: list[str] = []
    auto_start = False
    auto_zip_path = ""
    auto_extract_zip = ""
    paste_empty_warning = False

    if args.extract and os.path.isfile(args.extract):
        zp = Path(os.path.normpath(args.extract))
        initial_folder = str(zp)
        initial_dst = str(zp.parent / zp.stem)
        auto_extract_zip = str(zp)
    elif args.zip and os.path.exists(args.zip):
        src_p = Path(os.path.normpath(args.zip))
        clipboard_sources = [str(src_p)]
        initial_dst = str(src_p.parent)
        auto_zip_path = str(_unique_path(src_p.parent / f"{src_p.stem}.zip"))
    elif args.zip_paste:
        target_dir = Path(os.path.normpath(args.zip_paste))
        if target_dir.is_dir():
            initial_dst = str(target_dir)
            clipboard_sources = get_clipboard_paths()
            if clipboard_sources:
                base_name = Path(clipboard_sources[0]).stem if len(clipboard_sources) == 1 else "archive"
                auto_zip_path = str(_unique_path(target_dir / f"{base_name}.zip"))
            else:
                paste_empty_warning = True
    elif args.paste:
        clipboard_sources = get_clipboard_paths()
        if clipboard_sources and initial_dst:
            auto_start = True
        elif not clipboard_sources:
            paste_empty_warning = True

    root = TkinterDnD.Tk() if HAS_DND else tk.Tk()
    app = FastCopierApp(
        root,
        initial_src=initial_folder,
        initial_dst=initial_dst,
        initial_sources=clipboard_sources,
        auto_start=auto_start,
        auto_zip_path=auto_zip_path,
        auto_extract_zip=auto_extract_zip,
        paste_empty_warning=paste_empty_warning,
    )

    def _on_close():
        app.cancel_event.set()
        app.pause_event.clear()
        root.quit()
        root.destroy()

    root.protocol("WM_DELETE_WINDOW", _on_close)
    root.mainloop()


if __name__ == "__main__":
    main()
