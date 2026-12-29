"""
Screen Scanner, Multi-Monitor Manager & 3-Minute Continuous Live Draft Scanner
for Dota 2 Live Draft Assistant.
Supports:
- Per-Monitor DPI-aware screen capture across multiple monitors (PIL.ImageGrab with all_screens=True)
- Automatic detection of the Dota 2 borderless window or selection of any connected monitor
- 3-minute (180s) continuous live draft scanning loop with hard max_step limit
- Incremental draft state merging (persisting locked heroes, mapped players, and enemy picks as they are drafted)
- Zero-dependency Windows Native OCR (Windows.Media.Ocr WinRT API) + optional Tesseract fallback
"""

import atexit
import ctypes
import difflib
import json
import queue
import re
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

import numpy as np
from PIL import Image, ImageDraw, ImageEnhance, ImageFont, ImageGrab, ImageOps

from src.constants import HERO_ALIASES, HERO_NAMES_LOWER
from src.models import DraftState, MappedPlayer, ScanTimings
from src.portrait_matcher import HeroPortraitMatcher, PortraitSlotDetection

# Default normalized horizontal slot boundaries (x_norm in 0.0..1.0) on a 16:9 Dota 2 Top Draft Bar
RADIANT_SLOT_BOUNDS: List[Tuple[float, float]] = [
    (0.062, 0.136),  # Radiant Slot 1
    (0.136, 0.209),  # Radiant Slot 2
    (0.209, 0.282),  # Radiant Slot 3
    (0.282, 0.355),  # Radiant Slot 4
    (0.355, 0.428),  # Radiant Slot 5
]
DIRE_SLOT_BOUNDS: List[Tuple[float, float]] = [
    (0.572, 0.645),  # Dire Slot 1
    (0.645, 0.718),  # Dire Slot 2
    (0.718, 0.791),  # Dire Slot 3
    (0.791, 0.864),  # Dire Slot 4
    (0.864, 0.938),  # Dire Slot 5
]
# Real Dota 2 top-edge parallelogram slot bounds normalized to centered 16:9 HUD (verified on 3440x1440)
REAL_DOTA_RADIANT_TOP_BOUNDS: List[Tuple[float, float]] = [
    (0.1094 + i * 0.06445, 0.1645 + i * 0.06445) for i in range(5)
]
REAL_DOTA_DIRE_TOP_BOUNDS: List[Tuple[float, float]] = [
    (0.5766 + i * 0.06445, 0.6316 + i * 0.06445) for i in range(5)
]

# Enable Per-Monitor DPI Awareness on Windows so multi-monitor coordinates are native physical pixels
try:
    ctypes.windll.shcore.SetProcessDpiAwareness(2)
except Exception:
    try:
        ctypes.windll.user32.SetProcessDPIAware()
    except Exception:
        pass

# 3-Minute Live Scan Constants & Hard Step Limits
LIVE_SCAN_DURATION_SECONDS: float = 180.0
LIVE_SCAN_INTERVAL_SECONDS: float = 0.5
MAX_LIVE_SCAN_STEPS: int = 380  # Hard max_step ceiling for the 3-minute autonomous scan loop


@dataclass
class MonitorInfo:
    """Metadata and bounding box for a connected display monitor."""
    index: int  # 1-based index
    device_name: str
    bbox: Tuple[int, int, int, int]  # (left, top, right, bottom)
    work_area: Tuple[int, int, int, int]
    is_primary: bool

    @property
    def width(self) -> int:
        return self.bbox[2] - self.bbox[0]

    @property
    def height(self) -> int:
        return self.bbox[3] - self.bbox[1]

    @property
    def label(self) -> str:
        role = "Primary" if self.is_primary else "Secondary"
        return f"Monitor {self.index} ({role}: {self.width}x{self.height})"


@dataclass
class OcrWordBox:
    """A single detected text phrase/box with normalized (0..1) screen coordinates."""
    text: str
    x_norm: float
    y_norm: float
    w_norm: float
    h_norm: float
    slot_index: Optional[int] = None
    slot_side: Optional[str] = None
    is_banner_slot: bool = False


@dataclass
class ScanResult:
    """Result returned on each scan tick."""
    success: bool
    detected_side: str
    matched_players: List[Tuple[int, str, str]] = field(default_factory=list)
    detected_allied_heroes: Dict[int, str] = field(default_factory=dict)
    detected_hovered_heroes: Dict[int, str] = field(default_factory=dict)
    detected_enemy_heroes: List[str] = field(default_factory=list)
    detected_banned_heroes: List[str] = field(default_factory=list)
    new_events: List[str] = field(default_factory=list)
    draft_changed: bool = False
    raw_lines: List[str] = field(default_factory=list)
    message: str = ""
    step_index: int = 0
    elapsed_seconds: float = 0.0
    remaining_seconds: float = 0.0
    timings: ScanTimings = field(default_factory=ScanTimings)
    slot_visual_states: Dict[str, Dict[int, Dict[str, Any]]] = field(default_factory=dict)
    draft_screen_detected: bool = False


POWERSHELL_PERSISTENT_WINOCR_SCRIPT = r"""
$ErrorActionPreference = "Stop"
Add-Type -AssemblyName System.Runtime.WindowsRuntime

$null = [Windows.Media.Ocr.OcrEngine, Windows.Foundation, ContentType = WindowsRuntime]
$null = [Windows.Foundation.IAsyncOperation`1, Windows.Foundation, ContentType = WindowsRuntime]
$null = [Windows.Graphics.Imaging.BitmapDecoder, Windows.Graphics, ContentType = WindowsRuntime]

$asTaskGeneric = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
    $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and
    $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1'
})[0]

Function Await($WinRtTask, $ResultType) {
    $asTask = $asTaskGeneric.MakeGenericMethod($ResultType)
    $netTask = $asTask.Invoke($null, @($WinRtTask))
    $netTask.Wait(-1) | Out-Null
    $netTask.Result
}

$engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromUserProfileLanguages()
if ($null -eq $engine) {
    $lang = New-Object Windows.Globalization.Language("en-US")
    $engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromLanguage($lang)
}

[Console]::Out.WriteLine("READY")
[Console]::Out.Flush()

$maxRequests = 2000
for ($req = 0; $req -lt $maxRequests; $req++) {
    $imgPath = [Console]::In.ReadLine()
    if ($null -eq $imgPath -or $imgPath -eq "__EXIT__") {
        break
    }
    $imgPath = $imgPath.Trim()
    if ($imgPath -eq "") {
        [Console]::Out.WriteLine("[]")
        [Console]::Out.Flush()
        continue
    }
    try {
        $fs = [System.IO.File]::OpenRead($imgPath)
        try {
            $stream = [System.IO.WindowsRuntimeStreamExtensions]::AsRandomAccessStream($fs)
            $decoder = Await ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($stream)) ([Windows.Graphics.Imaging.BitmapDecoder])
            $bitmap = Await ($decoder.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap])
            $ocrResult = Await ($engine.RecognizeAsync($bitmap)) ([Windows.Media.Ocr.OcrResult])

            $outWords = @()
            foreach ($line in $ocrResult.Lines) {
                foreach ($word in $line.Words) {
                    $r = $word.BoundingRect
                    $outWords += @{
                        text = $word.Text
                        x = $r.X
                        y = $r.Y
                        w = $r.Width
                        h = $r.Height
                    }
                }
            }
            if ($outWords.Count -eq 0) {
                [Console]::Out.WriteLine("[]")
            } else {
                [Console]::Out.WriteLine((ConvertTo-Json -InputObject $outWords -Compress))
            }
            [Console]::Out.Flush()
        } finally {
            $fs.Dispose()
        }
    } catch {
        [Console]::Out.WriteLine("[]")
        [Console]::Out.Flush()
    }
}
"""


class PersistentWinOcrWorker:
    """Keeps a single warm PowerShell WinRT Windows.Media.Ocr worker alive so subsequent
    OCR passes avoid cold PowerShell startup overhead (~1,500-2,500ms saved per call)."""

    def __init__(
        self,
        script_path: Path,
        max_restarts: int = 3,
        request_timeout: float = 4.0,
    ) -> None:
        self.script_path = script_path
        self.max_restarts = int(max_restarts)
        self.request_timeout = float(request_timeout)
        self._lock = threading.Lock()
        self._proc: Optional[subprocess.Popen] = None
        self._stdout_queue: Optional["queue.Queue[Optional[str]]"] = None
        self._reader_thread: Optional[threading.Thread] = None
        self._restart_count: int = 0
        self._closed: bool = False
        self._ensure_script()
        atexit.register(self.close)

    def _ensure_script(self) -> None:
        self.script_path.parent.mkdir(parents=True, exist_ok=True)
        existing = ""
        if self.script_path.exists():
            try:
                existing = self.script_path.read_text(encoding="utf-8")
            except Exception:
                existing = ""
        if existing != POWERSHELL_PERSISTENT_WINOCR_SCRIPT:
            self.script_path.write_text(POWERSHELL_PERSISTENT_WINOCR_SCRIPT, encoding="utf-8")

    def _stdout_reader(self, pipe, q: "queue.Queue[Optional[str]]") -> None:
        try:
            for line in iter(pipe.readline, ""):
                q.put(line)
        except Exception:
            pass
        finally:
            q.put(None)

    def _start_locked(self) -> bool:
        if self._closed:
            return False
        if self._proc is not None and self._proc.poll() is None:
            return True
        if self._restart_count >= self.max_restarts:
            return False

        self._terminate_locked()
        self._ensure_script()
        self._restart_count += 1

        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            proc = subprocess.Popen(
                [
                    "powershell",
                    "-NoProfile",
                    "-ExecutionPolicy",
                    "Bypass",
                    "-File",
                    str(self.script_path),
                ],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                creationflags=creationflags,
            )
            q: "queue.Queue[Optional[str]]" = queue.Queue()
            t = threading.Thread(target=self._stdout_reader, args=(proc.stdout, q), daemon=True)
            t.start()
            # Wait for READY handshake (slightly longer budget for first cold PowerShell boot)
            ready_line = q.get(timeout=max(8.0, self.request_timeout * 2.0))
            if ready_line is None or ready_line.strip() != "READY":
                self._terminate_proc(proc)
                return False
            self._proc = proc
            self._stdout_queue = q
            self._reader_thread = t
            return True
        except Exception:
            self._terminate_locked()
            return False

    @staticmethod
    def _terminate_proc(proc: Optional[subprocess.Popen]) -> None:
        if proc is None:
            return
        try:
            if proc.poll() is None:
                try:
                    if proc.stdin and not proc.stdin.closed:
                        proc.stdin.write("__EXIT__\n")
                        proc.stdin.flush()
                except Exception:
                    pass
                try:
                    proc.wait(timeout=0.6)
                except Exception:
                    proc.kill()
        except Exception:
            pass
        finally:
            for stream in (proc.stdin, proc.stdout):
                if stream is not None:
                    try:
                        stream.close()
                    except Exception:
                        pass

    def _terminate_locked(self) -> None:
        self._terminate_proc(self._proc)
        self._proc = None
        self._stdout_queue = None
        self._reader_thread = None

    def recognize(self, image_path: str, width: int, height: int) -> Optional[List[OcrWordBox]]:
        """Runs OCR on image_path using the persistent worker.
        Returns None if the worker failed/exhausted restarts so caller can fall back."""
        with self._lock:
            if self._closed:
                return None
            if not self._start_locked():
                return None
            assert self._proc is not None and self._proc.stdin is not None and self._stdout_queue is not None
            try:
                # Drain any stale lines before sending request
                drained = 0
                while drained < 50:
                    try:
                        self._stdout_queue.get_nowait()
                        drained += 1
                    except queue.Empty:
                        break
                self._proc.stdin.write(f"{image_path}\n")
                self._proc.stdin.flush()
                resp_line = self._stdout_queue.get(timeout=self.request_timeout)
                if resp_line is None:
                    self._terminate_locked()
                    return None
                raw_txt = resp_line.strip()
                if not raw_txt:
                    return []
                raw_data = json.loads(raw_txt)
                if isinstance(raw_data, dict):
                    raw_data = [raw_data]
                boxes: List[OcrWordBox] = []
                for item in raw_data:
                    txt = str(item.get("text", "")).strip()
                    if not txt:
                        continue
                    x = float(item.get("x", 0.0)) / max(1, width)
                    y = float(item.get("y", 0.0)) / max(1, height)
                    w = float(item.get("w", 0.0)) / max(1, width)
                    h = float(item.get("h", 0.0)) / max(1, height)
                    boxes.append(OcrWordBox(text=txt, x_norm=x, y_norm=y, w_norm=w, h_norm=h))
                return boxes
            except Exception:
                self._terminate_locked()
                return None

    def close(self) -> None:
        with self._lock:
            self._closed = True
            self._terminate_locked()


POWERSHELL_WINOCR_SCRIPT = r"""
param([string]$ImagePath)
$ErrorActionPreference = "Stop"
Add-Type -AssemblyName System.Runtime.WindowsRuntime

$null = [Windows.Media.Ocr.OcrEngine, Windows.Foundation, ContentType = WindowsRuntime]
$null = [Windows.Foundation.IAsyncOperation`1, Windows.Foundation, ContentType = WindowsRuntime]
$null = [Windows.Graphics.Imaging.BitmapDecoder, Windows.Graphics, ContentType = WindowsRuntime]

$asTaskGeneric = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
    $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and
    $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1'
})[0]

Function Await($WinRtTask, $ResultType) {
    $asTask = $asTaskGeneric.MakeGenericMethod($ResultType)
    $netTask = $asTask.Invoke($null, @($WinRtTask))
    $netTask.Wait(-1) | Out-Null
    $netTask.Result
}

$fs = [System.IO.File]::OpenRead($ImagePath)
try {
    $stream = [System.IO.WindowsRuntimeStreamExtensions]::AsRandomAccessStream($fs)
    $decoder = Await ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($stream)) ([Windows.Graphics.Imaging.BitmapDecoder])
    $bitmap = Await ($decoder.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap])

    $engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromUserProfileLanguages()
    if ($null -eq $engine) {
        $lang = New-Object Windows.Globalization.Language("en-US")
        $engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromLanguage($lang)
    }
    $ocrResult = Await ($engine.RecognizeAsync($bitmap)) ([Windows.Media.Ocr.OcrResult])

    $outWords = @()
    foreach ($line in $ocrResult.Lines) {
        foreach ($word in $line.Words) {
            $r = $word.BoundingRect
            $outWords += @{
                text = $word.Text
                x = $r.X
                y = $r.Y
                w = $r.Width
                h = $r.Height
            }
        }
    }
    ConvertTo-Json -InputObject $outWords -Compress
} finally {
    $fs.Dispose()
}
"""


class ScreenScanner:
    """Captures the Dota 2 draft screen across monitors and matches player names
    (against the 9 mapped users) and picked/hovered heroes."""

    def __init__(self, cache_dir: Optional[Path] = None) -> None:
        self._tesseract_cmd = shutil.which("tesseract")
        base_dir = Path(__file__).resolve().parent.parent
        self.cache_dir = cache_dir or (base_dir / "data" / "cache")
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self._ocr_image_path = self.cache_dir / "ocr_capture.png"
        self._banner_ocr_image_path = self.cache_dir / "ocr_banner.png"
        self._ps_script_path = self.cache_dir / "win_ocr.ps1"
        self._ps_persistent_script_path = self.cache_dir / "win_ocr_persistent.ps1"
        if not self._ps_script_path.exists():
            self._ps_script_path.write_text(POWERSHELL_WINOCR_SCRIPT, encoding="utf-8")
        self._ocr_worker = PersistentWinOcrWorker(
            script_path=self._ps_persistent_script_path,
            max_restarts=3,
            request_timeout=4.0,
        )
        # Roster stabilization / slot-locking state (skips banner OCR once lobby is confirmed)
        self._roster_locked: bool = False
        self._last_roster_signature: Optional[Tuple[Tuple[int, int], ...]] = None
        self._roster_identical_streak: int = 0
        self._ticks_since_roster_check: int = 0
        self.roster_recheck_interval: int = 15
        self.portrait_matcher = HeroPortraitMatcher(cache_dir=self.cache_dir)
        self._last_ban_boxes: List[Tuple[int, int, int, int, str, float]] = []
        self._last_geometry: Optional[Dict[str, Any]] = None
        self._last_ban_card_thumb: Optional[np.ndarray] = None
        self._last_ban_card_hero: Optional[str] = None

    def reset_session_state(self) -> None:
        """Resets roster locking & stabilization state for a new draft session."""
        self._roster_locked = False
        self._last_roster_signature = None
        self._roster_identical_streak = 0
        self._ticks_since_roster_check = 0
        self._last_ban_boxes = []
        self._last_geometry = None
        self._last_ban_card_thumb = None
        self._last_ban_card_hero = None

    def close(self) -> None:
        """Releases persistent background OCR worker cleanly."""
        if getattr(self, "_ocr_worker", None) is not None:
            self._ocr_worker.close()

    @property
    def roster_locked(self) -> bool:
        return self._roster_locked

    @staticmethod
    def get_monitors() -> List[MonitorInfo]:
        """Enumerates all connected display monitors on Windows."""
        monitors: List[MonitorInfo] = []
        try:
            import win32api
            raw_mons = win32api.EnumDisplayMonitors()
            for idx, (hmon, _hdc, rect) in enumerate(raw_mons, start=1):
                info = win32api.GetMonitorInfo(hmon)
                mon_rect = tuple(int(v) for v in info.get("Monitor", rect))
                work_rect = tuple(int(v) for v in info.get("Work", rect))
                is_prim = bool(info.get("Flags", 0) & 1)
                dev = str(info.get("Device", f"DISPLAY{idx}"))
                monitors.append(
                    MonitorInfo(
                        index=idx,
                        device_name=dev,
                        bbox=(mon_rect[0], mon_rect[1], mon_rect[2], mon_rect[3]),
                        work_area=(work_rect[0], work_rect[1], work_rect[2], work_rect[3]),
                        is_primary=is_prim,
                    )
                )
            # Sort so Primary monitor is first, followed by secondary monitors
            monitors.sort(key=lambda m: (not m.is_primary, m.index))
            for new_idx, m in enumerate(monitors, start=1):
                m.index = new_idx
        except Exception:
            monitors = [
                MonitorInfo(
                    index=1,
                    device_name="DISPLAY1",
                    bbox=(0, 0, 1920, 1080),
                    work_area=(0, 0, 1920, 1040),
                    is_primary=True,
                )
            ]
        return monitors

    @staticmethod
    def find_dota2_window_bbox() -> Optional[Tuple[int, int, int, int]]:
        """Attempts to find a running 'Dota 2' window and return its bounding box."""
        try:
            import win32gui
            hwnd = win32gui.FindWindow(None, "Dota 2")
            if hwnd and win32gui.IsWindowVisible(hwnd):
                rect = win32gui.GetWindowRect(hwnd)
                if (rect[2] - rect[0]) > 400 and (rect[3] - rect[1]) > 300:
                    return (int(rect[0]), int(rect[1]), int(rect[2]), int(rect[3]))
        except Exception:
            pass
        return None

    def resolve_capture_bbox(self, monitor_index: Optional[int] = None) -> Optional[Tuple[int, int, int, int]]:
        """Resolves the screen bounding box to capture:
        - If monitor_index is specified (1-based), captures that specific monitor.
        - Otherwise attempts to locate the 'Dota 2' window on any monitor, falling back to Primary monitor."""
        monitors = self.get_monitors()
        if monitor_index is not None:
            for m in monitors:
                if m.index == monitor_index:
                    return m.bbox
        dota_bbox = self.find_dota2_window_bbox()
        if dota_bbox:
            return dota_bbox
        if monitors:
            return monitors[0].bbox
        return None

    @staticmethod
    def _capture_bbox_win32(bbox: Tuple[int, int, int, int]) -> Optional[Image.Image]:
        """Fast Win32 BitBlt capture of a screen rectangle (returns None on any failure)."""
        left, top, right, bottom = bbox
        w = int(right - left)
        h = int(bottom - top)
        if w <= 0 or h <= 0:
            return None
        hwnd = None
        hwnd_dc = None
        mfc_dc = None
        save_dc = None
        save_bitmap = None
        try:
            import win32con
            import win32gui
            import win32ui

            hwnd = win32gui.GetDesktopWindow()
            hwnd_dc = win32gui.GetWindowDC(hwnd)
            mfc_dc = win32ui.CreateDCFromHandle(hwnd_dc)
            save_dc = mfc_dc.CreateCompatibleDC()
            save_bitmap = win32ui.CreateBitmap()
            save_bitmap.CreateCompatibleBitmap(mfc_dc, w, h)
            save_dc.SelectObject(save_bitmap)
            save_dc.BitBlt((0, 0), (w, h), mfc_dc, (int(left), int(top)), win32con.SRCCOPY)
            bmp_str = save_bitmap.GetBitmapBits(True)
            img = Image.frombuffer("RGB", (w, h), bmp_str, "raw", "BGRX", 0, 1)
            # Reject all-black invalid captures so caller can fall back to ImageGrab
            extrema = img.convert("L").getextrema()
            if extrema and extrema[1] == 0:
                return None
            return img
        except Exception:
            return None
        finally:
            try:
                if save_bitmap is not None:
                    import win32gui as _w32g

                    _w32g.DeleteObject(save_bitmap.GetHandle())
            except Exception:
                pass
            try:
                if save_dc is not None:
                    save_dc.DeleteDC()
            except Exception:
                pass
            try:
                if mfc_dc is not None:
                    mfc_dc.DeleteDC()
            except Exception:
                pass
            try:
                if hwnd is not None and hwnd_dc is not None:
                    import win32gui as _w32g

                    _w32g.ReleaseDC(hwnd, hwnd_dc)
            except Exception:
                pass

    def capture_screen(
        self,
        bbox: Optional[Tuple[int, int, int, int]] = None,
        monitor_index: Optional[int] = None,
    ) -> Image.Image:
        """Captures the target monitor or Dota 2 window across multi-monitor setups.
        Uses fast Win32 BitBlt first with PIL.ImageGrab fallback."""
        target_bbox = bbox or self.resolve_capture_bbox(monitor_index=monitor_index)
        if target_bbox is not None:
            fast_img = self._capture_bbox_win32(target_bbox)
            if fast_img is not None:
                return fast_img
        return ImageGrab.grab(bbox=target_bbox, all_screens=True)

    def preprocess_for_ocr(self, image: Image.Image) -> Image.Image:
        """Enhances contrast and sharpness for light text on dark Dota 2 draft UI."""
        rgb = image.convert("RGB")
        w, h = rgb.size
        if w < 1600:
            rgb = rgb.resize((w * 2, h * 2), Image.Resampling.LANCZOS)
        enhancer = ImageEnhance.Contrast(rgb)
        rgb = enhancer.enhance(1.5)
        sharp = ImageEnhance.Sharpness(rgb)
        rgb = sharp.enhance(1.4)
        return rgb

    @staticmethod
    def cluster_words_into_phrases(
        words: List[OcrWordBox],
        max_x_gap_norm: float = 0.009,
        max_y_diff_norm: float = 0.015,
    ) -> List[OcrWordBox]:
        """Groups adjacent OCR words on the same horizontal baseline into multi-word phrases."""
        if not words:
            return []

        sorted_words = sorted(words, key=lambda b: (round(b.y_norm / 0.02), b.x_norm))
        phrases: List[OcrWordBox] = []

        cur = sorted_words[0]
        for nxt in sorted_words[1:]:
            cur_right = cur.x_norm + cur.w_norm
            x_gap = nxt.x_norm - cur_right
            y_diff = abs(nxt.y_norm - cur.y_norm)

            if y_diff <= max_y_diff_norm and -0.005 <= x_gap <= max_x_gap_norm:
                new_left = min(cur.x_norm, nxt.x_norm)
                new_right = max(cur_right, nxt.x_norm + nxt.w_norm)
                new_top = min(cur.y_norm, nxt.y_norm)
                new_bot = max(cur.y_norm + cur.h_norm, nxt.y_norm + nxt.h_norm)
                cur = OcrWordBox(
                    text=f"{cur.text} {nxt.text}",
                    x_norm=new_left,
                    y_norm=new_top,
                    w_norm=new_right - new_left,
                    h_norm=new_bot - new_top,
                )
            else:
                phrases.append(cur)
                cur = nxt
        phrases.append(cur)
        return phrases

    @staticmethod
    def compute_slot_bar_positions(
        image: Image.Image,
        geom: Dict[str, Any],
    ) -> Dict[str, List[str]]:
        """Classifies each of the 10 real Dota 2 top-bar slots as 'TOP' (locked),
        'BOT' (unpicked/hovered), or 'NONE' (loading/fade) in < 0.5 ms."""
        w = int(geom["width"])
        h = int(geom["height"])
        shear_px = float(geom.get("shear_px", 0.0))
        top_y0 = 0
        top_y1 = max(4, int(round(0.0056 * h)))
        bot_y0 = max(top_y1 + 2, int(round(0.0618 * h)))
        bot_y1 = min(h, max(bot_y0 + 4, int(round(0.0667 * h))))

        band_u8 = np.asarray(image.crop((0, top_y0, w, bot_y1)).convert("RGB"), dtype=np.uint8)
        result: Dict[str, List[str]] = {"Radiant": [], "Dire": []}
        rad_top = geom.get("rad_top_bounds", geom["rad_bounds"])
        dire_top = geom.get("dire_top_bounds", geom["dire_bounds"])

        for side, bounds, side_shear in (("Radiant", rad_top, +shear_px), ("Dire", dire_top, -shear_px)):
            for x_lo, x_hi in bounds:
                tx0 = max(0, int(round(w * x_lo)) + 8)
                tx1 = min(w, int(round(w * x_hi)) - 8)
                bx0 = max(0, int(round(w * x_lo + side_shear)) + 8)
                bx1 = min(w, int(round(w * x_hi + side_shear)) - 8)
                if tx1 <= tx0 or bx1 <= bx0:
                    result[side].append("NONE")
                    continue
                t_strip = band_u8[top_y0:top_y1, tx0:tx1, :]
                b_strip = band_u8[bot_y0:bot_y1, bx0:bx1, :]
                t_sat = float((np.maximum(np.maximum(t_strip[:, :, 0], t_strip[:, :, 1]), t_strip[:, :, 2])
                               - np.minimum(np.minimum(t_strip[:, :, 0], t_strip[:, :, 1]), t_strip[:, :, 2])).mean())
                b_sat = float((np.maximum(np.maximum(b_strip[:, :, 0], b_strip[:, :, 1]), b_strip[:, :, 2])
                               - np.minimum(np.minimum(b_strip[:, :, 0], b_strip[:, :, 1]), b_strip[:, :, 2])).mean())
                if t_sat > 45.0:
                    result[side].append("TOP")
                elif b_sat > 40.0:
                    result[side].append("BOT")
                else:
                    result[side].append("NONE")
        return result

    def _detect_real_dota_slanted_geometry(
        self,
        image: Image.Image,
        sat: np.ndarray,
        bright: np.ndarray,
        stride: int,
        w: int,
        h: int,
        hud_w: float,
        hud_x0: float,
        hud_left_min: int,
        l_end: int,
        r_start: int,
    ) -> Optional[Dict[str, Any]]:
        """Detects real Dota 2's slanted dual-row top draft bar (unpicked bars at y~0.061..0.066h,
        locked bars at y~0..0.0055h) so 16:9 / 16:10 / 21:9 / 32:9 live clients de-skew accurately."""
        eff_hud_w = float(sat.shape[1])
        top_r1 = min(sat.shape[0], max(6, int(round(0.0065 * h))))
        bot_r0 = max(top_r1 + 4, int(round(0.058 * h)))
        bot_r1 = min(sat.shape[0], int(round(0.070 * h)))
        if bot_r1 <= bot_r0 + 2:
            return None

        # Dire includes muted player colors (dark green/brown/olive), so use (sat>55 & bright>95)
        bar_mask = (sat > 55) & (bright > 95)
        min_cov = eff_hud_w * 0.14
        top_l = int(bar_mask[:top_r1, :l_end].sum(axis=1).max())
        top_r = int(bar_mask[:top_r1, r_start:].sum(axis=1).max())
        bot_l = int(bar_mask[bot_r0:bot_r1, :l_end].sum(axis=1).max())
        bot_r = int(bar_mask[bot_r0:bot_r1, r_start:].sum(axis=1).max())

        left_ok = (top_l > min_cov) or (bot_l > min_cov)
        right_ok = (top_r > min_cov) or (bot_r > min_cov)
        if not (left_ok and right_ok):
            return None

        has_top_bar = (top_l > min_cov) or (top_r > min_cov)
        is_real_layout = has_top_bar
        if not is_real_layout:
            # All 10 unpicked: distinguish real Dota 2 (bars start >= 0.095*hud_w with slot gaps)
            # from synthetic mock (bars start at 0.062*hud_w, y=78..84 at 1080p).
            row_bot = bar_mask[bot_r0:bot_r1, :l_end].mean(axis=0) > 0.35
            xs_l = np.where(row_bot)[0]
            if len(xs_l) > 20:
                first_hud_norm = (float(xs_l[0]) * stride) / max(1.0, hud_w)
                if first_hud_norm >= 0.095:
                    is_real_layout = True

        if not is_real_layout:
            return None

        shear_px = float(round(0.00903 * h))  # +13 px at 1440p (+9.75 px at 1080p)
        rad_top_bounds = [
            ((hud_x0 + a * hud_w) / float(w), (hud_x0 + b * hud_w) / float(w))
            for a, b in REAL_DOTA_RADIANT_TOP_BOUNDS
        ]
        dire_top_bounds = [
            ((hud_x0 + a * hud_w) / float(w), (hud_x0 + b * hud_w) / float(w))
            for a, b in REAL_DOTA_DIRE_TOP_BOUNDS
        ]
        # Name banners sit below the bottom edge (shifted by +shear for Radiant, -shear for Dire)
        rad_name_bounds = [(a + shear_px / float(w), b + shear_px / float(w)) for a, b in rad_top_bounds]
        dire_name_bounds = [(a - shear_px / float(w), b - shear_px / float(w)) for a, b in dire_top_bounds]

        locked_y0 = int(round(0.0056 * h))
        locked_y1 = int(round(0.0660 * h))
        hover_y0 = 0
        hover_y1 = int(round(0.0604 * h))
        name_y0 = int(round(0.070 * h))
        name_y1 = int(round(0.094 * h))

        geom: Dict[str, Any] = {
            "width": w,
            "height": h,
            "hud_w": hud_w,
            "hud_x0": hud_x0,
            "slanted": True,
            "shear_px": shear_px,
            "first_bar_y": int(round(0.0618 * h)),
            "rad_top_bounds": rad_top_bounds,
            "dire_top_bounds": dire_top_bounds,
            "rad_bounds": rad_name_bounds,
            "dire_bounds": dire_name_bounds,
            "name_y0": name_y0,
            "name_y1": name_y1,
            "portrait_y0": locked_y0,
            "portrait_y1": locked_y1,
            "locked_portrait_y0": locked_y0,
            "locked_portrait_y1": locked_y1,
            "hover_portrait_y0": hover_y0,
            "hover_portrait_y1": hover_y1,
        }
        geom["slot_bar_pos"] = self.compute_slot_bar_positions(image, geom)
        return geom

    def extract_top_bar_geometry(self, image: Image.Image) -> Optional[Dict[str, Any]]:
        """Detects the colored Radiant/Dire player bars and returns shared dynamic ROI bounds
        for Banner OCR, HeroPortraitMatcher, and debug vision overlays across
        16:9, 16:10, 21:9 (3440x1440), 32:9, and cropped banners."""
        try:
            w, h = image.size
            if w < 300 or h < 80:
                return None

            # Crop ONLY the top band inside the centered 16:9 HUD BEFORE RGB/NumPy conversion
            is_full_frame = h >= 600
            top_limit = min(h, max(45, int(h * 0.16))) if is_full_frame else min(h, max(45, int(h * 0.48)))
            hud_w = min(float(w), float(h) * (16.0 / 9.0))
            hud_x0 = (float(w) - hud_w) * 0.5
            hud_left_min = max(0, int(round(hud_x0)))
            hud_right_max = min(w, int(round(hud_x0 + hud_w)))
            left_end_rel = max(1, int(w * 0.48) - hud_left_min)
            right_start_rel = max(0, int(w * 0.52) - hud_left_min)
            hud_px_w = max(1, hud_right_max - hud_left_min)

            # Downsample horizontally 2x for fast bar-row & span detection (< 15ms at 3440x1440)
            top_rgb = image.crop((hud_left_min, 0, hud_right_max, top_limit)).convert("RGB")
            raw_u8 = np.asarray(top_rgb, dtype=np.uint8)
            stride = 2 if hud_px_w >= 1200 else 1
            sub_u8 = raw_u8[:, ::stride, :]
            eff_hud_w = float(sub_u8.shape[1])
            l_end = max(1, left_end_rel // stride)
            r_start = min(sub_u8.shape[1] - 1, right_start_rel // stride)

            ch_r = sub_u8[:, :, 0]
            ch_g = sub_u8[:, :, 1]
            ch_b = sub_u8[:, :, 2]
            c_max = np.maximum(np.maximum(ch_r, ch_g), ch_b)
            c_min = np.minimum(np.minimum(ch_r, ch_g), ch_b)
            sat = c_max - c_min
            bright = c_max

            # First check real Dota 2 slanted dual-row top bar (TOP locked / BOT unpicked bars)
            if is_full_frame:
                real_geom = self._detect_real_dota_slanted_geometry(
                    image=image,
                    sat=sat,
                    bright=bright,
                    stride=stride,
                    w=w,
                    h=h,
                    hud_w=hud_w,
                    hud_x0=hud_x0,
                    hud_left_min=hud_left_min,
                    l_end=l_end,
                    r_start=r_start,
                )
                if real_geom is not None:
                    return real_geom

            colored_mask = (sat > 65) & (bright > 105)
            row_left_col = colored_mask[:, :l_end].sum(axis=1)
            row_right_col = colored_mask[:, r_start:].sum(axis=1)
            if is_full_frame:
                min_half_cov = eff_hud_w * 0.14
                bar_rows = np.where((row_left_col > min_half_cov) & (row_right_col > min_half_cov))[0]
            else:
                bar_rows = np.where((row_left_col + row_right_col) > (eff_hud_w * 0.18))[0]

            if len(bar_rows) == 0:
                return None

            # Group contiguous rows into clusters in the upper header region
            clusters: List[List[int]] = []
            cur_cluster: List[int] = [int(bar_rows[0])]
            for r in bar_rows[1:]:
                ri = int(r)
                if ri - cur_cluster[-1] <= 2:
                    cur_cluster.append(ri)
                else:
                    clusters.append(cur_cluster)
                    cur_cluster = [ri]
            clusters.append(cur_cluster)

            header_limit = min(top_limit, max(120, int(h * 0.16)))
            header_clusters = [c for c in clusters if c[0] < header_limit] or clusters

            best_bar_y: Optional[int] = None
            best_bar_score: float = -1.0

            # Vectorized solid player-slot bar check (only evaluate candidate rows!)
            solid_mask = (sat > 110) & (bright > 140)
            min_solid_cov = eff_hud_w * 0.16
            s_left = solid_mask[: max(1, header_limit - 1), :l_end].sum(axis=1)
            s_right = solid_mask[: max(1, header_limit - 1), r_start:].sum(axis=1)
            cand_ys = np.where((s_left > min_solid_cov) & (s_right > min_solid_cov))[0]
            for y_np in cand_ys:
                y = int(y_np)
                r0 = sub_u8[y, :, :].astype(np.int16)
                r1 = sub_u8[y + 1, :, :].astype(np.int16)
                dy = float(np.mean(np.abs(r1 - r0)))
                cov = float(s_left[y] + s_right[y]) / max(1.0, eff_hud_w)
                sc = cov * 100.0 - dy * 1.5
                if sc > best_bar_score:
                    best_bar_score = sc
                    best_bar_y = y

            if best_bar_y is not None:
                first_bar_y = best_bar_y
                for r in range(best_bar_y - 1, max(0, best_bar_y - 12) - 1, -1):
                    r0 = sub_u8[r, :, :].astype(np.int16)
                    r1 = sub_u8[r + 1, :, :].astype(np.int16)
                    if (
                        int(s_left[r]) > eff_hud_w * 0.14
                        and int(s_right[r]) > eff_hud_w * 0.14
                        and float(np.mean(np.abs(r1 - r0))) < 18.0
                    ):
                        first_bar_y = r
                    else:
                        break
            else:
                if is_full_frame:
                    # On full-screen non-draft UIs (Lobby/Menu/Loading), require a crisp dual-sided bar
                    return None
                colored_row_counts = row_left_col + row_right_col
                chosen = max(header_clusters, key=lambda c: max(int(colored_row_counts[r]) for r in c))
                if len(chosen) > 16:
                    c_peak = max(int(colored_row_counts[r]) for r in chosen)
                    p_rows = [r for r in chosen if colored_row_counts[r] >= c_peak * 0.85]
                    first_bar_y = max(chosen[0], int(p_rows[-1]) - 6)
                else:
                    first_bar_y = int(chosen[0])

            # Vertically scale ALL offsets by h (never w) so 16:9 / 16:10 / 21:9 / 32:9 align identically
            band_end = min(top_limit, first_bar_y + max(10, int(0.026 * h)))
            col_mask = (
                (sat[max(0, first_bar_y - 1) : band_end, :] > 60)
                & (bright[max(0, first_bar_y - 1) : band_end, :] > 105)
            ).any(axis=0)
            left_xs = (np.where(col_mask[:l_end])[0] * stride) + hud_left_min
            right_xs = ((np.where(col_mask[r_start:])[0] + r_start) * stride) + hud_left_min

            def _centered_fallback_bounds() -> Tuple[List[Tuple[float, float]], List[Tuple[float, float]]]:
                r_fb = [((hud_x0 + x_lo * hud_w) / float(w), (hud_x0 + x_hi * hud_w) / float(w)) for x_lo, x_hi in RADIANT_SLOT_BOUNDS]
                d_fb = [((hud_x0 + x_lo * hud_w) / float(w), (hud_x0 + x_hi * hud_w) / float(w)) for x_lo, x_hi in DIRE_SLOT_BOUNDS]
                return r_fb, d_fb

            if len(left_xs) > 10 and len(right_xs) > 10:
                rad_span_px = float(left_xs[-1] - left_xs[0])
                dire_span_px = float(right_xs[-1] - right_xs[0])
                full_5_span_hud = max(rad_span_px, dire_span_px) / max(1.0, hud_w)
                if 0.26 <= full_5_span_hud <= 0.45:
                    pitch_px = max(rad_span_px, dire_span_px) / 5.0
                    rad_start_px = float(left_xs[-1]) - 5.0 * pitch_px
                    dire_start_px = float(right_xs[-1]) - 5.0 * pitch_px
                    pad = 0.003 * hud_w
                    rad_bounds = [
                        (
                            max(0.0, (rad_start_px + i * pitch_px - pad) / float(w)),
                            min(0.49, (rad_start_px + (i + 1) * pitch_px + pad) / float(w)),
                        )
                        for i in range(5)
                    ]
                    dire_bounds = [
                        (
                            max(0.51, (dire_start_px + i * pitch_px - pad) / float(w)),
                            min(1.0, (dire_start_px + (i + 1) * pitch_px + pad) / float(w)),
                        )
                        for i in range(5)
                    ]
                else:
                    rad_bounds, dire_bounds = _centered_fallback_bounds()
            else:
                rad_bounds, dire_bounds = _centered_fallback_bounds()

            # Locate vertical strip name_y0..name_y1 containing player name characters (scaled by h)
            search_top = min(top_limit - 4, first_bar_y + max(3, int(0.007 * h)))
            search_bot = min(top_limit, first_bar_y + max(18, int(0.050 * h)))
            if search_bot <= search_top + 4:
                return None

            min_ch_full = c_min[search_top:search_bot, :]
            sat_sub = sat[search_top:search_bot, :]
            white_counts = ((min_ch_full > 120) & (sat_sub < 70)).sum(axis=1)
            if len(white_counts) > 0 and white_counts.max() >= 10:
                active_rows = np.where(white_counts >= max(8, white_counts.max() * 0.30))[0]
                y_center = search_top + int(round(float(np.mean(active_rows))))
                name_y0 = max(0, y_center - max(6, int(0.018 * h)))
                name_y1 = min(h, y_center + max(6, int(0.012 * h)))
            else:
                name_y0 = max(0, first_bar_y + int(0.009 * h))
                name_y1 = min(h, first_bar_y + int(0.041 * h))

            # Portrait box sits immediately above the colored slot bar (scaled by h)
            portrait_h = max(24, int(round(0.056 * h)))
            portrait_y1 = max(2, first_bar_y - 1)
            portrait_y0 = max(0, portrait_y1 - portrait_h)

            return {
                "width": w,
                "height": h,
                "hud_w": hud_w,
                "hud_x0": hud_x0,
                "first_bar_y": first_bar_y,
                "rad_bounds": rad_bounds,
                "dire_bounds": dire_bounds,
                "name_y0": name_y0,
                "name_y1": name_y1,
                "portrait_y0": portrait_y0,
                "portrait_y1": portrait_y1,
            }
        except Exception:
            return None

    def _extract_top_banner_boxes(
        self,
        image: Image.Image,
        geometry: Optional[Dict[str, Any]] = None,
    ) -> List[OcrWordBox]:
        """Dedicated high-accuracy 10-slot isolated cell OCR pass for the Dota 2 top player name bar.
        - Reuses dynamically computed top-bar geometry across 1080p/1440p/4K/crops.
        - Crops each of the 10 player name slots individually, applies per-slot contrast stretching on
          BOTH the minimum-RGB-channel (white-text isolation) and grayscale representations, and places
          all 10 slots into an isolated 5x4 cell grid so adjacent slots never merge and every box knows
          its exact team side ('Radiant' | 'Dire') and slot index (0..4).
        """
        try:
            geom = geometry or self.extract_top_bar_geometry(image)
            if not geom:
                return []

            arr = np.array(image.convert("RGB"))
            w = geom["width"]
            h = geom["height"]
            rad_bounds = geom["rad_bounds"]
            dire_bounds = geom["dire_bounds"]
            y0 = geom["name_y0"]
            y1 = geom["name_y1"]
            if y1 - y0 < 6:
                return []

            # Build a 10-slot isolated cell canvas (5 cols x 4 rows):
            # Row 0: Radiant Slots 1..5 (MIN_CH per-slot contrast stretched)
            # Row 1: Radiant Slots 1..5 (Standard Grayscale)
            # Row 2: Dire Slots 1..5    (MIN_CH per-slot contrast stretched)
            # Row 3: Dire Slots 1..5    (Standard Grayscale)
            cell_w, cell_h = 440, 110
            canvas_w = 5 * cell_w
            canvas_h = 4 * cell_h
            canvas = Image.new("L", (canvas_w, canvas_h), color=0)

            all_side_bounds = [("Radiant", rad_bounds, 0), ("Dire", dire_bounds, 2)]
            for _side_name, b_list, row_base in all_side_bounds:
                for s_idx, (x_lo, x_hi) in enumerate(b_list):
                    px0 = max(0, min(w - 2, int(w * x_lo)))
                    px1 = max(px0 + 2, min(w, int(w * x_hi)))
                    slot_rgb = arr[y0:y1, px0:px1, :]

                    s_min = np.min(slot_rgb, axis=2)
                    pl = float(np.percentile(s_min, 20))
                    ph = float(np.percentile(s_min, 99.5))
                    s_norm = np.clip((s_min.astype(float) - pl) / max(1.0, ph - pl) * 255.0, 0, 255).astype(np.uint8)

                    im_min = Image.fromarray(s_norm)
                    im_gray = ImageOps.grayscale(Image.fromarray(slot_rgb))

                    # Multi-scale inside same cell grid (0ms extra OCR overhead):
                    # Row 0/2 (MIN_CH) at target_h=64; Row 1/3 (Grayscale) at target_h=48.
                    # Complementary scales improve WinRT recall on bracketed guild tags (e.g. KAAAAHN![AOM]).
                    target_h_min = 64
                    scale_min = float(target_h_min) / max(1.0, float(im_min.height))
                    tw_min = max(40, min(cell_w - 60, int(round(im_min.width * scale_min))))
                    im_min_up = im_min.resize((tw_min, target_h_min), Image.Resampling.LANCZOS)

                    target_h_gray = 48
                    scale_gray = float(target_h_gray) / max(1.0, float(im_gray.height))
                    tw_gray = max(40, min(cell_w - 60, int(round(im_gray.width * scale_gray))))
                    im_gray_up = im_gray.resize((tw_gray, target_h_gray), Image.Resampling.LANCZOS)

                    canvas.paste(im_min_up, (s_idx * cell_w + 30, row_base * cell_h + 22))
                    canvas.paste(im_gray_up, (s_idx * cell_w + 30, (row_base + 1) * cell_h + 30))

            banner_path_str = str(self._banner_ocr_image_path)
            canvas.save(banner_path_str, format="PNG")
            raw_words = self._run_windows_native_ocr(banner_path_str, canvas_w, canvas_h)
            if not raw_words and self._tesseract_cmd:
                raw_words = self._run_tesseract_ocr(banner_path_str, canvas_w, canvas_h)

            if not raw_words:
                return []

            out_boxes: List[OcrWordBox] = []
            for side_name, b_list, row_base in all_side_bounds:
                for s_idx in range(5):
                    x_lo, x_hi = b_list[s_idx]
                    for r_off in (0, 1):
                        r_idx = row_base + r_off
                        cell_words = [
                            bw
                            for bw in raw_words
                            if (s_idx * cell_w) <= ((bw.x_norm + bw.w_norm / 2.0) * canvas_w) < ((s_idx + 1) * cell_w)
                            and (r_idx * cell_h) <= ((bw.y_norm + bw.h_norm / 2.0) * canvas_h) < ((r_idx + 1) * cell_h)
                        ]
                        if not cell_words:
                            continue
                        cell_words.sort(key=lambda b: b.x_norm)
                        joined_txt = " ".join(b.text for b in cell_words).strip()
                        if joined_txt:
                            out_boxes.append(
                                OcrWordBox(
                                    text=joined_txt,
                                    x_norm=x_lo,
                                    y_norm=0.08 if r_off == 0 else 0.09,
                                    w_norm=x_hi - x_lo,
                                    h_norm=0.02,
                                    slot_index=s_idx,
                                    slot_side=side_name,
                                    is_banner_slot=True,
                                )
                            )
                        # Also emit individual words in this cell in case a trailing guild tag was separated
                        if len(cell_words) > 1:
                            for cw in cell_words:
                                if len(cw.text.strip()) >= 3:
                                    out_boxes.append(
                                        OcrWordBox(
                                            text=cw.text.strip(),
                                            x_norm=x_lo,
                                            y_norm=0.085 if r_off == 0 else 0.095,
                                            w_norm=x_hi - x_lo,
                                            h_norm=0.02,
                                            slot_index=s_idx,
                                            slot_side=side_name,
                                            is_banner_slot=True,
                                        )
                                    )

            # Fast fallback mini-canvas for any empty slot on an active team side (1..4 slots detected)
            # that clearly contains bright text pixels — avoids 0ms extra cost once roster_locked=True.
            for side_name, b_list, _row_base in all_side_bounds:
                matched_slots = {b.slot_index for b in out_boxes if b.slot_side == side_name}
                if not (1 <= len(matched_slots) <= 4):
                    continue
                for s_idx in range(5):
                    if s_idx in matched_slots:
                        continue
                    x_lo, x_hi = b_list[s_idx]
                    px0 = max(0, min(w - 2, int(w * x_lo)))
                    px1 = max(px0 + 2, min(w, int(w * x_hi)))
                    slot_rgb = arr[y0:y1, px0:px1, :]
                    s_min = np.min(slot_rgb, axis=2)
                    if int((s_min > 120).sum()) < 12:
                        continue
                    im_1x = ImageOps.grayscale(Image.fromarray(slot_rgb))
                    mini_w = im_1x.width + 80
                    mini_h = im_1x.height + 60
                    mini = Image.new("L", (mini_w, mini_h), color=0)
                    mini.paste(im_1x, (40, 30))
                    mini_path = str(self.cache_dir / "ocr_banner_fallback.png")
                    mini.save(mini_path, format="PNG")
                    fb_words = self._run_windows_native_ocr(mini_path, mini_w, mini_h)
                    if not fb_words and self._tesseract_cmd:
                        fb_words = self._run_tesseract_ocr(mini_path, mini_w, mini_h)
                    if fb_words:
                        fb_words.sort(key=lambda b: b.x_norm)
                        joined = " ".join(b.text for b in fb_words).strip()
                        if joined:
                            out_boxes.append(
                                OcrWordBox(
                                    text=joined,
                                    x_norm=x_lo,
                                    y_norm=0.082,
                                    w_norm=x_hi - x_lo,
                                    h_norm=0.02,
                                    slot_index=s_idx,
                                    slot_side=side_name,
                                    is_banner_slot=True,
                                )
                            )
            return out_boxes
        except Exception:
            return []

    def run_ocr(self, image: Image.Image, run_full: bool = True, geometry: Optional[Dict[str, Any]] = None) -> List[OcrWordBox]:
        """Runs Windows Native OCR (via PersistentWinOcrWorker with one-shot/Tesseract fallback)
        combining the dedicated 10-slot isolated cell Top Player Banner OCR pass with an optional
        top-26% cropped OCR pass (avoids wasting time on the hero selection grid)."""
        banner_boxes = self._extract_top_banner_boxes(image, geometry=geometry)
        if not run_full:
            return banner_boxes

        w_orig, h_orig = image.size
        crop_h = max(1, int(h_orig * 0.26))
        top_crop = image.crop((0, 0, w_orig, crop_h))
        proc_img = self.preprocess_for_ocr(top_crop)
        width, height = proc_img.size

        img_path_str = str(self._ocr_image_path)
        proc_img.save(img_path_str, format="PNG")
        word_boxes = self._run_windows_native_ocr(img_path_str, width, height)
        if not word_boxes and self._tesseract_cmd:
            word_boxes = self._run_tesseract_ocr(img_path_str, width, height)
        # Re-normalize y_norm & h_norm from the 26% top crop back to full image coordinates
        scale_y = float(crop_h) / max(1.0, float(h_orig))
        for wb in word_boxes:
            wb.y_norm *= scale_y
            wb.h_norm *= scale_y
        clustered_full = self.cluster_words_into_phrases(word_boxes)
        return banner_boxes + clustered_full

    def _run_windows_native_ocr(self, image_path: str, width: int, height: int) -> List[OcrWordBox]:
        """Runs OCR via the warm PersistentWinOcrWorker, falling back to one-shot PowerShell if needed."""
        boxes = self._ocr_worker.recognize(image_path, width, height)
        if boxes is not None:
            return boxes
        return self._run_windows_native_ocr_oneshot(image_path, width, height)

    def _run_windows_native_ocr_oneshot(self, image_path: str, width: int, height: int) -> List[OcrWordBox]:
        """Fallback one-shot built-in Windows.Media.Ocr via PowerShell."""
        try:
            creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            completed = subprocess.run(
                [
                    "powershell",
                    "-NoProfile",
                    "-ExecutionPolicy",
                    "Bypass",
                    "-File",
                    str(self._ps_script_path),
                    "-ImagePath",
                    image_path,
                ],
                capture_output=True,
                text=True,
                timeout=10,
                creationflags=creationflags,
            )

            stdout = (completed.stdout or "").strip()
            if not stdout:
                return []

            raw_data = json.loads(stdout)
            if isinstance(raw_data, dict):
                raw_data = [raw_data]

            boxes: List[OcrWordBox] = []
            for item in raw_data:
                txt = str(item.get("text", "")).strip()
                if not txt:
                    continue
                x = float(item.get("x", 0.0)) / max(1, width)
                y = float(item.get("y", 0.0)) / max(1, height)
                w = float(item.get("w", 0.0)) / max(1, width)
                h = float(item.get("h", 0.0)) / max(1, height)
                boxes.append(OcrWordBox(text=txt, x_norm=x, y_norm=y, w_norm=w, h_norm=h))
            return boxes
        except Exception:
            return []

    def _run_tesseract_ocr(self, image_path: str, width: int, height: int) -> List[OcrWordBox]:
        """Fallback OCR using tesseract TSV output if installed."""
        if not self._tesseract_cmd:
            return []
        try:
            completed = subprocess.run(
                [self._tesseract_cmd, image_path, "stdout", "tsv"],
                capture_output=True,
                text=True,
                timeout=10,
            )
            lines = (completed.stdout or "").splitlines()
            boxes: List[OcrWordBox] = []
            for row in lines[1:]:
                parts = row.split("\t")
                if len(parts) >= 12 and parts[11].strip():
                    txt = parts[11].strip()
                    x = float(parts[6]) / max(1, width)
                    y = float(parts[7]) / max(1, height)
                    w = float(parts[8]) / max(1, width)
                    h = float(parts[9]) / max(1, height)
                    boxes.append(OcrWordBox(text=txt, x_norm=x, y_norm=y, w_norm=w, h_norm=h))
            return boxes
        except Exception:
            return []

    @staticmethod
    def clean_player_ocr_text(ocr_text: str) -> str:
        """Cleans OCR text from the Dota 2 player banner by stripping guild tags (e.g. [AOM], IAOMJ),
        in-game truncation ellipsis (...), and OCR punctuation noise."""
        if not ocr_text:
            return ""
        text = str(ocr_text).strip()
        # Strip explicit bracketed/parenthesized guild tags e.g. KAAAAHN![AOM], jeremytodd1[A...
        text = re.sub(r"[\[\(].*$", "", text)
        # Strip OCR-mangled [AOM] guild tags attached to the end of a name (e.g. KAAAAHN!IAOMJ, !p.0MJ, 1A0'.q)
        text = re.sub(r"[!\|iIl1tp\.]{1,3}a[o0][mniw0-9].*$", "", text, flags=re.IGNORECASE)
        text = re.sub(r"[!\|iIl1t]{1,2}a[o0\-\'\.]*$", "", text, flags=re.IGNORECASE)
        # Strip trailing ellipsis from Dota 2 name truncation (e.g. Dominos Deliv..., Gorter Kombat...)
        text = re.sub(r"\.{2,}.*$", "", text)
        # Remove internal hyphens/apostrophes inside single words (e.g. KAAA-AHN -> KAAAAHN)
        text = re.sub(r"(?<=[a-zA-Z])[\-\'\.](?=[a-zA-Z])", "", text)
        cleaned = re.sub(r"[^a-zA-Z0-9\s]", " ", text)
        cleaned = re.sub(r"\s+", " ", cleaned).strip().lower()
        return cleaned

    @classmethod
    def match_player_name(
        cls,
        ocr_text: str,
        mapped_players: List[MappedPlayer],
        threshold: float = 0.72,
    ) -> Optional[Tuple[MappedPlayer, float]]:
        """Fuzzy-matches an OCR text string against the 9 mapped players and their aliases.
        Handles attached guild tags ([AOM]), Dota 2 top-bar truncation (Dominos Deliv...),
        and in-game persona variations (e.g. Gorter Kombat / Corter Kombat)."""
        cleaned = cls.clean_player_ocr_text(ocr_text)
        if len(cleaned) < 2:
            return None
        # Reject short numeric OCR noise (e.g. '34' from glyphs) so it never matches Steam32 IDs
        if cleaned.isdigit() and len(cleaned) < 6:
            return None

        best_player: Optional[MappedPlayer] = None
        best_score: float = 0.0
        cleaned_tokens = [tok for tok in cleaned.split() if len(tok) >= 3]

        for player in mapped_players:
            for candidate in player.all_match_names():
                cand_clean = cls.clean_player_ocr_text(candidate)
                if not cand_clean:
                    continue
                if cand_clean == cleaned:
                    return player, 1.0

                score = 0.0
                # 1. Truncated prefix match (e.g. 'dominos deliv' -> 'dominos delivery service')
                #    When candidate is shorter than OCR text, require word boundary or len >= 6
                #    so short aliases like 'rand' don't false-match unrelated names like 'RandomPubGuy99'.
                if len(cleaned) >= 5 and cand_clean.startswith(cleaned):
                    score = 0.95
                elif len(cand_clean) >= 5 and cleaned.startswith(cand_clean):
                    next_ch = cleaned[len(cand_clean) : len(cand_clean) + 1]
                    if len(cand_clean) >= 6 or next_ch == "" or next_ch == " ":
                        score = 0.95
                # 2. Substring containment for distinct names (both sides guarded at >= 5 chars)
                elif (len(cand_clean) >= 5 and cand_clean in cleaned) or (len(cleaned) >= 5 and cleaned in cand_clean):
                    score = 0.92
                # 3. Distinct token match (e.g. 'cannibal', 'dominos', 'gorter', 'corter', 'kombat', 'jeremytodd', 'gir')
                else:
                    cand_tokens = [tok for tok in cand_clean.split() if len(tok) >= 3]
                    for c_tok in cand_tokens:
                        if (len(c_tok) >= 4 or c_tok == "gir") and c_tok in cleaned_tokens:
                            score = max(score, 0.91)
                    if score < threshold:
                        # Avoid short anagram false positives (e.g. 'andr' -> 'rand' = 0.75)
                        eff_thr = 0.86 if (len(cleaned) <= 4 or len(cand_clean) <= 4) else threshold
                        ratio = difflib.SequenceMatcher(None, cleaned, cand_clean).ratio()
                        if ratio >= eff_thr:
                            score = max(score, ratio)

                if score > best_score and score >= threshold:
                    best_score = score
                    best_player = player

        if best_player:
            return best_player, best_score
        return None

    @staticmethod
    def match_hero_name(ocr_text: str, threshold: float = 0.80) -> Optional[str]:
        """Matches an OCR text string against canonical Dota 2 hero names or aliases."""
        cleaned = re.sub(r"[^a-zA-Z\-\'\s]", "", ocr_text).strip().lower()
        if len(cleaned) < 2:
            return None

        if cleaned in HERO_NAMES_LOWER:
            return HERO_NAMES_LOWER[cleaned]
        if cleaned in HERO_ALIASES and len(cleaned) >= 3:
            return HERO_ALIASES[cleaned]

        for lower_name, canonical in HERO_NAMES_LOWER.items():
            if len(lower_name) >= 5 and lower_name in cleaned:
                return canonical
            if len(cleaned) >= 7 and lower_name.startswith(cleaned):
                return canonical

        best_hero = None
        best_ratio = 0.0
        for lower_name, canonical in HERO_NAMES_LOWER.items():
            ratio = difflib.SequenceMatcher(None, cleaned, lower_name).ratio()
            if ratio > best_ratio and ratio >= threshold:
                best_ratio = ratio
                best_hero = canonical
        return best_hero

    def analyze_ocr_boxes(
        self,
        boxes: List[OcrWordBox],
        mapped_players: List[MappedPlayer],
        current_draft: Optional[DraftState] = None,
        incremental: bool = True,
    ) -> Tuple[DraftState, ScanResult]:
        """Maps OCR bounding boxes from the Dota 2 draft screen into a populated DraftState.
        - Maps every detected player directly to their exact geometric slot (Slot 1..5) on the
          Dota 2 top bar so players never shift into the wrong slot or duplicate across slots.
        - Restricts top-bar hero pick & ban OCR matching to the draft banner region (above the
          'CHOOSE YOUR HERO' / attribute hero grid) so grid icons never trigger phantom picks."""
        draft = current_draft or DraftState()
        raw_lines = [b.text for b in boxes]
        new_events: List[str] = []
        draft_changed = False

        # Find the vertical boundary of the Hero Selection Grid ('CHOOSE YOUR HERO', 'STRENGTH', 'AGILITY', etc.)
        # so we never mistake text on the hero grid for top-bar player names or locked picks.
        grid_top_y_norm = 0.30
        for box in boxes:
            up_txt = box.text.upper()
            if any(k in up_txt for k in ("CHOOSE YOUR HERO", "STRENGTH", "AGILITY", "INTELLIGENCE", "UNIVERSAL")):
                if box.y_norm > 0.18:
                    grid_top_y_norm = min(grid_top_y_norm, max(0.22, box.y_norm - 0.02))

        # 1. Match mapped player names in the top banner region and record their exact slot positions
        banner_slot_boxes = [b for b in boxes if b.is_banner_slot]
        raw_player_candidates: List[Tuple[MappedPlayer, float, OcrWordBox]] = []

        if banner_slot_boxes:
            for box in banner_slot_boxes:
                matched = self.match_player_name(box.text, mapped_players)
                if matched:
                    player, score = matched
                    raw_player_candidates.append((player, score, box))

        if not raw_player_candidates:
            for box in boxes:
                if box.is_banner_slot or box.y_norm > grid_top_y_norm:
                    continue
                matched = self.match_player_name(box.text, mapped_players)
                if matched:
                    player, score = matched
                    raw_player_candidates.append((player, score, box))

        # Vote on Radiant vs Dire side from unique matched players
        player_side_votes: Dict[int, str] = {}
        for player, _score, b in raw_player_candidates:
            if b.slot_side in ("Radiant", "Dire"):
                player_side_votes[player.slot_id] = b.slot_side
            else:
                cx = b.x_norm + (b.w_norm / 2.0)
                player_side_votes[player.slot_id] = "Radiant" if cx < 0.50 else "Dire"

        radiant_votes = sum(1 for side in player_side_votes.values() if side == "Radiant")
        dire_votes = sum(1 for side in player_side_votes.values() if side == "Dire")

        if radiant_votes > 0 or dire_votes > 0:
            detected_side = "Radiant" if radiant_votes >= dire_votes else "Dire"
            if draft.team_side != detected_side:
                draft.team_side = detected_side
                draft_changed = True
        else:
            detected_side = draft.team_side

        # Filter candidates on the allied side and map each directly to its exact slot 0..4
        allied_candidates = [
            (p, s, b)
            for p, s, b in raw_player_candidates
            if (
                (b.slot_side == detected_side)
                if b.slot_side in ("Radiant", "Dire")
                else ((b.x_norm + b.w_norm / 2.0) < 0.50 if detected_side == "Radiant" else (b.x_norm + b.w_norm / 2.0) >= 0.50)
            )
        ]
        if not allied_candidates and raw_player_candidates:
            allied_candidates = raw_player_candidates

        # Sort candidates by (score DESC, banner pass priority y_norm ASC) so the best match wins each slot
        allied_candidates.sort(key=lambda item: (-item[1], item[2].y_norm))

        slot_to_detection: Dict[int, Tuple[MappedPlayer, float, OcrWordBox]] = {}
        assigned_player_ids: Set[int] = set()

        for player, score, box in allied_candidates:
            if box.slot_index is not None and 0 <= box.slot_index <= 4:
                s_idx = box.slot_index
            else:
                cx = box.x_norm + (box.w_norm / 2.0)
                s_idx = self._infer_slot_index(cx, detected_side)
            if s_idx not in slot_to_detection and player.slot_id not in assigned_player_ids:
                slot_to_detection[s_idx] = (player, score, box)
                assigned_player_ids.add(player.slot_id)

        matched_summary: List[Tuple[int, str, str]] = []
        for s_idx in sorted(slot_to_detection.keys()):
            player, _score, box = slot_to_detection[s_idx]
            slot = draft.allied_slots[s_idx]
            if slot.player_slot_id != player.slot_id or slot.detected_name != player.name:
                slot.player_slot_id = player.slot_id
                slot.detected_name = player.name
                new_events.append(f"Detected {player.name} in Slot {s_idx + 1}")
                draft_changed = True
            matched_summary.append((s_idx, player.name, box.text))

        # Deduplicate & clean up stale startup-default players in any slot that was NOT matched:
        if slot_to_detection:
            for s_idx in range(5):
                if s_idx in slot_to_detection:
                    continue
                slot = draft.allied_slots[s_idx]
                if slot.player_slot_id in assigned_player_ids or len(slot_to_detection) >= 2:
                    if slot.player_slot_id is not None:
                        slot.player_slot_id = None
                        slot.detected_name = f"Teammate {s_idx + 1}"
                        draft_changed = True

        allied_player_boxes = [slot_to_detection[k] for k in sorted(slot_to_detection.keys())]

        # 2. Match Hero Names on Screen (strictly in top portrait region y_norm <= 0.065 or explicit Ban/Hover tags)
        detected_allied_heroes: Dict[int, str] = {}
        detected_hovered_heroes: Dict[int, str] = {}
        detected_enemy_heroes: List[str] = list(draft.enemy_heroes) if incremental else []
        detected_banned_heroes: List[str] = list(draft.banned_heroes) if incremental else []

        # Detect any allied slots that explicitly contain a 'Hover' label on this scan tick
        hover_slots: Set[int] = set()
        for box in boxes:
            if not box.is_banner_slot and box.y_norm <= grid_top_y_norm and "hover" in box.text.lower():
                cx = box.x_norm + (box.w_norm / 2.0)
                is_left = cx < 0.50
                if (is_left and detected_side == "Radiant") or (not is_left and detected_side == "Dire"):
                    hover_slots.add(self._infer_slot_index(cx, detected_side, allied_player_boxes))

        for box in boxes:
            if box.is_banner_slot or box.y_norm > grid_top_y_norm:
                continue

            is_ban = bool(re.search(r"\bban(?:ned)?\b", box.text, re.IGNORECASE))
            has_hover_word = "hover" in box.text.lower()

            # Prevent OCR noise on player names or the hero selection grid from triggering phantom hero picks:
            # Only allow hero text matching in the top portrait row (y_norm <= 0.068) or explicit Ban/Hover labels.
            if not is_ban and not has_hover_word and box.y_norm > 0.068:
                continue

            # Skip boxes that match one of our mapped player names
            if self.match_player_name(box.text, mapped_players, threshold=0.80):
                continue

            hero_name = self.match_hero_name(box.text, threshold=0.86)
            if not hero_name:
                continue

            if is_ban:
                if hero_name not in detected_banned_heroes:
                    detected_banned_heroes.append(hero_name)
                    new_events.append(f"Banned: {hero_name}")
                    draft_changed = True
                continue

            center_x = box.x_norm + (box.w_norm / 2.0)
            is_left_half = center_x < 0.50
            is_allied_side = (is_left_half and detected_side == "Radiant") or (
                not is_left_half and detected_side == "Dire"
            )

            if is_allied_side:
                slot_idx = self._infer_slot_index(center_x, detected_side, allied_player_boxes)
                is_hover = ("hover" in box.text.lower()) or (slot_idx in hover_slots)
                target_slot = draft.allied_slots[slot_idx]
                p_label = target_slot.detected_name or f"Slot {slot_idx + 1}"
                if is_hover:
                    if target_slot.hovered_hero != hero_name and not target_slot.locked_hero:
                        target_slot.hovered_hero = hero_name
                        new_events.append(f"{p_label} hovering {hero_name}")
                        draft_changed = True
                    detected_hovered_heroes[slot_idx] = hero_name
                else:
                    if target_slot.locked_hero != hero_name:
                        target_slot.locked_hero = hero_name
                        target_slot.hovered_hero = None
                        new_events.append(f"Allied Pick: {p_label} locked {hero_name}")
                        draft_changed = True
                    detected_allied_heroes[slot_idx] = hero_name
            else:
                if hero_name not in detected_enemy_heroes and len(detected_enemy_heroes) < 5:
                    if hero_name not in draft.locked_allied_heroes() and hero_name not in detected_banned_heroes:
                        detected_enemy_heroes.append(hero_name)
                        new_events.append(f"Enemy Pick: {hero_name}")
                        draft_changed = True

        draft.enemy_heroes = detected_enemy_heroes[:5]
        draft.banned_heroes = detected_banned_heroes
        total_allied_locked = len(draft.locked_allied_heroes())

        # Update roster stabilization / lock streak
        if matched_summary:
            sig = tuple(sorted((s_idx, draft.allied_slots[s_idx].player_slot_id or 0) for s_idx, _, _ in matched_summary))
            if sig == self._last_roster_signature:
                self._roster_identical_streak += 1
            else:
                self._last_roster_signature = sig
                self._roster_identical_streak = 1
            if len(matched_summary) >= 5 or self._roster_identical_streak >= 2:
                self._roster_locked = True
                self._ticks_since_roster_check = 0

        msg = (
            f"Scanned ({detected_side}): {len(matched_summary)}/5 mapped friends | "
            f"{total_allied_locked}/5 allied | {len(draft.enemy_heroes)}/5 enemy | "
            f"{len(draft.banned_heroes)} banned."
        )
        return draft, ScanResult(
            success=True,
            detected_side=detected_side,
            matched_players=matched_summary,
            detected_allied_heroes=detected_allied_heroes,
            detected_hovered_heroes=detected_hovered_heroes,
            detected_enemy_heroes=draft.enemy_heroes,
            detected_banned_heroes=list(draft.banned_heroes),
            new_events=new_events,
            draft_changed=draft_changed,
            raw_lines=raw_lines,
            message=msg,
        )

    @staticmethod
    def _infer_slot_index(
        center_x: float,
        side: str,
        allied_player_boxes: Optional[List[Tuple[MappedPlayer, float, OcrWordBox]]] = None,
    ) -> int:
        """Maps a horizontal coordinate (0..1) on the Radiant or Dire top bar to exact slot index 0..4."""
        bounds_list = RADIANT_SLOT_BOUNDS if side == "Radiant" else DIRE_SLOT_BOUNDS
        for idx, (x_lo, x_hi) in enumerate(bounds_list):
            if x_lo <= center_x < x_hi:
                return idx

        # Check closest slot center
        best_idx = 0
        best_dist = 999.0
        for idx, (x_lo, x_hi) in enumerate(bounds_list):
            slot_center = (x_lo + x_hi) / 2.0
            dist = abs(center_x - slot_center)
            if dist < best_dist:
                best_dist = dist
                best_idx = idx
        return best_idx

    def scan_live_screen(
        self,
        mapped_players: List[MappedPlayer],
        current_draft: Optional[DraftState] = None,
        monitor_index: Optional[int] = None,
        incremental: bool = True,
    ) -> Tuple[DraftState, ScanResult]:
        """Captures the target screen/monitor, runs OCR, and returns the updated DraftState & ScanResult."""
        t0 = time.perf_counter()
        img = self.capture_screen(monitor_index=monitor_index)
        capture_ms = (time.perf_counter() - t0) * 1000.0
        draft, res = self.scan_image(
            img, mapped_players, current_draft=current_draft, incremental=incremental
        )
        res.timings.capture_ms = capture_ms
        res.timings.total_tick_ms = (time.perf_counter() - t0) * 1000.0
        return draft, res

    def _detect_hero_card_ban(
        self,
        image: Image.Image,
    ) -> Optional[Tuple[str, Tuple[int, int, int, int], float]]:
        """Detects Dota 2's pre-draft 'Hero Banned' orange-red circle-slash stamp on the right
        hero card and reads the hero name (autocontrast for dimmed gray text + card thumbnail cache)."""
        w, h = image.size
        if w < 1000 or h < 600:
            return None

        hud_w = min(float(w), float(h) * (16.0 / 9.0))
        hud_x0 = (float(w) - hud_w) * 0.5
        sx0 = int(round(hud_x0 + 0.745 * hud_w))
        sx1 = int(round(hud_x0 + 0.855 * hud_w))
        sy0 = int(round(0.395 * h))
        sy1 = int(round(0.560 * h))
        if sx1 <= sx0 + 10 or sy1 <= sy0 + 10:
            return None

        stamp_arr = np.asarray(image.crop((sx0, sy0, sx1, sy1)).convert("RGB"), dtype=np.int16)
        r = stamp_arr[:, :, 0]
        g = stamp_arr[:, :, 1]
        b = stamp_arr[:, :, 2]
        ring = (r > 165) & ((r - b) > 110) & (g < 95)
        ring_frac = float(ring.mean())
        if ring_frac <= 0.06:
            return None

        hh, ww = ring.shape
        min_quad = min(
            float(ring[: hh // 2, : ww // 2].mean()),
            float(ring[: hh // 2, ww // 2 :].mean()),
            float(ring[hh // 2 :, : ww // 2].mean()),
            float(ring[hh // 2 :, ww // 2 :].mean()),
        )
        if min_quad <= 0.04:
            return None

        # Hero Card title box (with thumbnail cache so consecutive identical ban frames cost ~0ms OCR)
        tx0 = int(round(hud_x0 + 0.708 * hud_w))
        tx1 = int(round(hud_x0 + 0.885 * hud_w))
        ty0 = int(round(0.165 * h))
        ty1 = int(round(0.218 * h))
        title_crop = image.crop((tx0, ty0, tx1, ty1)).convert("L")
        thumb = np.asarray(title_crop.resize((64, 16), Image.Resampling.BILINEAR), dtype=np.float32)
        if (
            self._last_ban_card_thumb is not None
            and self._last_ban_card_hero is not None
            and float(np.mean(np.abs(thumb - self._last_ban_card_thumb))) < 2.5
        ):
            return self._last_ban_card_hero, (sx0, sy0, sx1, sy1), ring_frac

        # Autocontrast dimmed gray hero name text + invert + upscale 3x with padding for WinRT OCR
        hero_name: Optional[str] = None
        for invert in (True, False):
            gray = ImageOps.autocontrast(title_crop, cutoff=1)
            if invert:
                gray = ImageOps.invert(gray)
            up = gray.resize((gray.width * 3, gray.height * 3), Image.Resampling.BICUBIC)
            pad_val = 255 if invert else 0
            padded = ImageOps.expand(up, border=24, fill=pad_val)
            out_path = str(self.cache_dir / "ocr_ban_card.png")
            padded.save(out_path, format="PNG")
            wbs = self._run_windows_native_ocr(out_path, padded.width, padded.height)
            txt = " ".join(wb.text for wb in wbs).strip()
            if txt:
                cand = self.match_hero_name(txt)
                if cand:
                    hero_name = cand
                    break

        if hero_name is not None:
            self._last_ban_card_thumb = thumb
            self._last_ban_card_hero = hero_name
            return hero_name, (sx0, sy0, sx1, sy1), ring_frac
        return None

    def _detect_visual_bans(
        self,
        image: Image.Image,
        geometry: Optional[Dict[str, Any]] = None,
    ) -> Tuple[List[str], List[Tuple[int, int, int, int, str, float]]]:
        """Scans for both:
        1. Real Dota 2 pre-draft 'Hero Banned' orange-red circle-slash card stamp.
        2. Turbo ban strip red-slashed portrait tiles below the top player banners."""
        try:
            w, h = image.size
            if w < 300 or h < 200:
                return [], []

            banned_names: List[str] = []
            ban_boxes: List[Tuple[int, int, int, int, str, float]] = []

            # 1. Real Dota 2 'Hero Banned' stamp on the right hero preview card
            card_ban = self._detect_hero_card_ban(image)
            if card_ban is not None:
                b_hero, (bx0, by0, bx1, by1), b_conf = card_ban
                banned_names.append(b_hero)
                ban_boxes.append((bx0, by0, bx1, by1, b_hero, b_conf))

            # On real Dota 2 slanted drafts, the hero grid sits right below the top banners
            # (skipping the synthetic mock ban-strip tile matcher prevents false hero-grid bans!)
            if geometry and geometry.get("slanted", False):
                return banned_names, ban_boxes

            if geometry and geometry.get("name_y1"):
                strip_y0 = min(h - 20, max(int(h * 0.125), int(geometry["name_y1"]) + int(0.025 * h)))
                strip_y1 = min(h, max(strip_y0 + 36, int(h * 0.235)))
            else:
                strip_y0 = int(h * 0.145)
                strip_y1 = int(h * 0.235)
            if strip_y1 - strip_y0 < 20:
                return banned_names, ban_boxes

            rgb_strip = image.crop((0, strip_y0, w, strip_y1)).convert("RGB")
            strip = np.asarray(rgb_strip, dtype=np.int16)
            r = strip[:, :, 0]
            max_gb = np.maximum(strip[:, :, 1], strip[:, :, 2])
            red_mask = (r > 135) & ((r - max_gb) > 50)
            col_counts = red_mask.sum(axis=0)
            active_cols = np.where(col_counts >= 4)[0]
            if len(active_cols) == 0:
                return banned_names, ban_boxes

            # Split contiguous horizontal runs separated by gaps > 10 px
            segments: List[Tuple[int, int]] = []
            seg_start = int(active_cols[0])
            prev_x = seg_start
            for x in active_cols[1:]:
                xi = int(x)
                if xi - prev_x > 10:
                    if prev_x - seg_start >= 36:
                        segments.append((seg_start, prev_x))
                    seg_start = xi
                prev_x = xi
            if prev_x - seg_start >= 36:
                segments.append((seg_start, prev_x))

            for x0, x1 in segments[:12]:
                sub_red = red_mask[:, x0 : x1 + 1]
                row_counts = sub_red.sum(axis=1)
                active_rows = np.where(row_counts >= 4)[0]
                if len(active_rows) == 0:
                    continue
                y0 = strip_y0 + int(active_rows[0])
                y1 = strip_y0 + int(active_rows[-1])
                if y1 - y0 < 18:
                    continue
                crop = rgb_strip.crop((x0, y0 - strip_y0, x1 + 1, y1 - strip_y0 + 1))
                matched = self.portrait_matcher.match_banned_crop(crop)
                if matched:
                    h_name, conf = matched
                    if h_name not in banned_names:
                        banned_names.append(h_name)
                    ban_boxes.append((x0, y0, x1 + 1, y1 + 1, h_name, conf))
            return banned_names, ban_boxes
        except Exception:
            return [], []

    @staticmethod
    def _apply_ban_with_rollback(
        draft: DraftState,
        hero_name: str,
        new_events: List[str],
    ) -> bool:
        """Records a banned hero and executes Turbo Double-Pick Ban rollback if that hero
        was previously locked/hovered in an allied slot or listed in enemy picks."""
        changed = False
        if hero_name not in draft.banned_heroes:
            draft.banned_heroes.append(hero_name)
            changed = True

        rolled_back = False
        for slot in draft.allied_slots:
            if slot.locked_hero == hero_name or slot.hovered_hero == hero_name:
                p_label = slot.detected_name or f"Slot {slot.slot_index + 1}"
                was_locked = slot.locked_hero == hero_name
                slot.locked_hero = None
                slot.hovered_hero = None
                if was_locked:
                    slot.assigned_position = None
                new_events.append(
                    f"Double-Pick Ban: {hero_name} banned — {p_label} unlocked for re-pick!"
                )
                rolled_back = True
                changed = True

        if hero_name in draft.enemy_heroes:
            draft.enemy_heroes = [e for e in draft.enemy_heroes if e != hero_name]
            if not rolled_back:
                new_events.append(
                    f"Double-Pick Ban: {hero_name} banned — removed from enemy picks"
                )
            rolled_back = True
            changed = True

        if changed and not rolled_back:
            new_events.append(f"Banned: {hero_name}")
        return changed

    def _update_roster_lock(
        self,
        draft: DraftState,
        matched_summary: List[Tuple[int, str, str]],
    ) -> None:
        if not matched_summary:
            return
        sig = tuple(
            sorted((s_idx, draft.allied_slots[s_idx].player_slot_id or 0) for s_idx, _, _ in matched_summary)
        )
        if sig == self._last_roster_signature:
            self._roster_identical_streak += 1
        else:
            self._last_roster_signature = sig
            self._roster_identical_streak = 1
        if len(matched_summary) >= 5 or self._roster_identical_streak >= 2:
            self._roster_locked = True
            self._ticks_since_roster_check = 0

    def scan_image(
        self,
        image: Image.Image,
        mapped_players: List[MappedPlayer],
        current_draft: Optional[DraftState] = None,
        incremental: bool = True,
    ) -> Tuple[DraftState, ScanResult]:
        """Scans a PIL Image using:
        1. Shared dynamic top-bar geometry extraction.
        2. Slot-locked Banner OCR (skipped on steady-state ticks once roster is confirmed).
        3. Vectorized HeroPortraitMatcher (all 10 Radiant/Dire portrait slots in 1 matmul).
        4. Visual Turbo ban-strip detection + Double-Pick Ban rollback.
        5. Hover-to-empty clearing & hover change detection.
        Falls back to top-26% text OCR only if top-bar geometry cannot be detected."""
        t_start = time.perf_counter()
        timings = ScanTimings()
        draft = current_draft or DraftState()

        should_run_banner_ocr = True
        if incremental and self._roster_locked:
            self._ticks_since_roster_check += 1
            if self._ticks_since_roster_check < self.roster_recheck_interval:
                should_run_banner_ocr = False
            else:
                self._ticks_since_roster_check = 0

        # Reuse cached top-bar geometry on steady-state ticks (same resolution & roster locked)
        w_img, h_img = image.size
        t_geo = time.perf_counter()
        if (
            not should_run_banner_ocr
            and self._last_geometry is not None
            and self._last_geometry.get("width") == w_img
            and self._last_geometry.get("height") == h_img
        ):
            geom = self._last_geometry
            if geom.get("slanted", False):
                geom["slot_bar_pos"] = self.compute_slot_bar_positions(image, geom)
        else:
            geom = self.extract_top_bar_geometry(image)
            self._last_geometry = geom
        timings.geometry_ms = (time.perf_counter() - t_geo) * 1000.0

        # Non-draft full-screen gate: on Lobby/Main Menu/Loading screens, skip OCR & avoid false matches
        if geom is None and w_img >= 1000 and h_img >= 600:
            timings.full_ocr_ms = 0.0
            timings.banner_ocr_ms = 0.0
            timings.roster_locked = self._roster_locked
            timings.total_tick_ms = (time.perf_counter() - t_start) * 1000.0
            return draft, ScanResult(
                success=True,
                detected_side=draft.team_side,
                draft_changed=False,
                draft_screen_detected=False,
                message="Waiting for Dota 2 Hero Selection / Draft screen (top bar not detected).",
                timings=timings,
            )

        banner_boxes: List[OcrWordBox] = []
        if should_run_banner_ocr:
            t_b = time.perf_counter()
            banner_boxes = self._extract_top_banner_boxes(image, geometry=geom)
            timings.banner_ocr_ms = (time.perf_counter() - t_b) * 1000.0

        # If geometry is missing on smaller/cropped images, fall back to top-26% OCR
        if geom is None:
            t_f = time.perf_counter()
            w_orig, h_orig = image.size
            crop_h = max(1, int(h_orig * 0.26))
            top_crop = image.crop((0, 0, w_orig, crop_h))
            proc_img = self.preprocess_for_ocr(top_crop)
            width, height = proc_img.size
            img_path_str = str(self._ocr_image_path)
            proc_img.save(img_path_str, format="PNG")
            word_boxes = self._run_windows_native_ocr(img_path_str, width, height)
            if not word_boxes and self._tesseract_cmd:
                word_boxes = self._run_tesseract_ocr(img_path_str, width, height)
            scale_y = float(crop_h) / max(1.0, float(h_orig))
            for wb in word_boxes:
                wb.y_norm *= scale_y
                wb.h_norm *= scale_y
            clustered_full = self.cluster_words_into_phrases(word_boxes)
            timings.full_ocr_ms = (time.perf_counter() - t_f) * 1000.0

            t_a = time.perf_counter()
            draft, res = self.analyze_ocr_boxes(
                banner_boxes + clustered_full,
                mapped_players,
                current_draft=draft,
                incremental=incremental,
            )
            timings.analyze_ms = (time.perf_counter() - t_a) * 1000.0
            timings.roster_locked = self._roster_locked
            timings.total_tick_ms = (time.perf_counter() - t_start) * 1000.0
            res.timings = timings
            res.draft_screen_detected = False
            return draft, res

        # Fast visual path: skip full-screen OCR completely!
        timings.full_ocr_ms = 0.0

        t_p = time.perf_counter()
        portrait_detections = self.portrait_matcher.match_top_bar(image, geom)
        timings.portrait_match_ms = (time.perf_counter() - t_p) * 1000.0

        t_ban = time.perf_counter()
        visual_bans, ban_boxes = self._detect_visual_bans(image, geometry=geom)
        self._last_ban_boxes = ban_boxes
        timings.ban_detect_ms = (time.perf_counter() - t_ban) * 1000.0

        t_a = time.perf_counter()
        new_events: List[str] = []
        draft_changed = False
        matched_summary: List[Tuple[int, str, str]] = []
        raw_lines = [b.text for b in banner_boxes]

        # A. Apply banner OCR player-to-slot assignments when banner OCR ran this tick
        if banner_boxes:
            draft, ocr_res = self.analyze_ocr_boxes(
                banner_boxes,
                mapped_players,
                current_draft=draft,
                incremental=incremental,
            )
            matched_summary = list(ocr_res.matched_players)
            new_events.extend(ocr_res.new_events)
            draft_changed = draft_changed or ocr_res.draft_changed
            detected_side = ocr_res.detected_side
        else:
            detected_side = draft.team_side
            for slot in draft.allied_slots:
                if slot.player_slot_id is not None:
                    matched_summary.append((slot.slot_index, slot.detected_name, "[locked]"))

        # B. Apply visual ban detections FIRST (so Double-Pick Ban rollback runs before re-locking)
        if not incremental:
            draft.banned_heroes = []
            draft.enemy_heroes = []
        for b_hero in visual_bans:
            if self._apply_ban_with_rollback(draft, b_hero, new_events):
                draft_changed = True

        banned_set = set(draft.banned_heroes)
        enemy_side = "Dire" if detected_side == "Radiant" else "Radiant"

        detected_allied_heroes: Dict[int, str] = {}
        detected_hovered_heroes: Dict[int, str] = {}
        slot_visual_states: Dict[str, Dict[int, Dict[str, Any]]] = {"Radiant": {}, "Dire": {}}

        for s_name in ("Radiant", "Dire"):
            for det in portrait_detections.get(s_name, []):
                slot_visual_states[s_name][det.slot_index] = det.to_dict()

        # C. Update allied slots from portrait detections (LOCKED / HOVERED / EMPTY hover-clear)
        for det in portrait_detections.get(detected_side, []):
            s_idx = det.slot_index
            target_slot = draft.allied_slots[s_idx]
            p_label = target_slot.detected_name or f"Slot {s_idx + 1}"

            if det.state == "LOCKED" and det.hero_name and det.hero_name not in banned_set:
                if target_slot.locked_hero != det.hero_name:
                    target_slot.locked_hero = det.hero_name
                    target_slot.hovered_hero = None
                    new_events.append(f"Allied Pick: {p_label} locked {det.hero_name}")
                    draft_changed = True
                elif target_slot.hovered_hero is not None:
                    target_slot.hovered_hero = None
                    draft_changed = True
                detected_allied_heroes[s_idx] = det.hero_name
            elif det.state == "HOVERED" and det.hero_name and det.hero_name not in banned_set:
                if not target_slot.locked_hero:
                    if target_slot.hovered_hero != det.hero_name:
                        target_slot.hovered_hero = det.hero_name
                        new_events.append(f"{p_label} hovering {det.hero_name}")
                        draft_changed = True
                    detected_hovered_heroes[s_idx] = det.hero_name
            elif det.state == "EMPTY":
                # Hover-to-empty lifecycle clearing
                if not target_slot.locked_hero and target_slot.hovered_hero is not None:
                    prev_hover = target_slot.hovered_hero
                    target_slot.hovered_hero = None
                    new_events.append(f"{p_label} cleared hover ({prev_hover})")
                    draft_changed = True

        # D. Update enemy picks from enemy-side portrait detections
        allied_locked = set(draft.locked_allied_heroes())
        for det in portrait_detections.get(enemy_side, []):
            if det.state == "LOCKED" and det.hero_name:
                h_name = det.hero_name
                if (
                    h_name not in draft.enemy_heroes
                    and h_name not in allied_locked
                    and h_name not in banned_set
                    and len(draft.enemy_heroes) < 5
                ):
                    draft.enemy_heroes.append(h_name)
                    new_events.append(f"Enemy Pick: {h_name}")
                    draft_changed = True

        timings.analyze_ms = (time.perf_counter() - t_a) * 1000.0
        timings.roster_locked = self._roster_locked
        timings.total_tick_ms = (time.perf_counter() - t_start) * 1000.0

        total_allied_locked = len(draft.locked_allied_heroes())
        msg = (
            f"Scanned ({detected_side}): {len(matched_summary)}/5 mapped friends | "
            f"{total_allied_locked}/5 allied | {len(draft.enemy_heroes)}/5 enemy | "
            f"{len(draft.banned_heroes)} banned."
        )
        return draft, ScanResult(
            success=True,
            detected_side=detected_side,
            matched_players=matched_summary,
            detected_allied_heroes=detected_allied_heroes,
            detected_hovered_heroes=detected_hovered_heroes,
            detected_enemy_heroes=list(draft.enemy_heroes),
            detected_banned_heroes=list(draft.banned_heroes),
            new_events=new_events,
            draft_changed=draft_changed,
            raw_lines=raw_lines,
            message=msg,
            timings=timings,
            slot_visual_states=slot_visual_states,
            draft_screen_detected=True,
        )

    @staticmethod
    def _clip_text_to_width(
        draw: ImageDraw.ImageDraw,
        text: str,
        font: Any,
        max_px: int,
    ) -> str:
        """Clips text with ellipsis so long display names never bleed into adjacent player slots."""
        if not text or max_px <= 12:
            return ""
        try:
            if draw.textlength(text, font=font) <= max_px:
                return text
        except Exception:
            return text
        trimmed = text
        while len(trimmed) > 3:
            trimmed = trimmed[:-1].rstrip()
            cand = trimmed + "..."
            try:
                if draw.textlength(cand, font=font) <= max_px:
                    return cand
            except Exception:
                return cand
        return trimmed

    def create_mock_draft_screenshot(
        self,
        mapped_players: List[MappedPlayer],
        side: str = "Radiant",
        locked_heroes_by_slot: Optional[Dict[int, str]] = None,
        hovered_heroes_by_slot: Optional[Dict[int, str]] = None,
        enemy_heroes: Optional[List[str]] = None,
        banned_heroes: Optional[List[str]] = None,
        player_names_override: Optional[List[str]] = None,
        portrait_matcher: Optional[HeroPortraitMatcher] = None,
        ban_notification_hero: Optional[str] = None,
        canvas_size: Tuple[int, int] = (1920, 1080),
    ) -> Image.Image:
        """Generates a realistic Dota 2 Turbo Draft screen image (supports 16:9 and 21:9 ultrawide):
        - Actual cached/procedural hero portrait thumbnails using self.portrait_matcher by default.
        - Colored player slot bars + width-clipped player names (matching real Dota 2 truncation).
        - Turbo ban strip with red-tinted, red-slashed portrait tiles."""
        w, h = int(canvas_size[0]), int(canvas_size[1])
        img = Image.new("RGB", (w, h), color=(18, 22, 28))
        draw = ImageDraw.Draw(img)
        matcher = portrait_matcher or self.portrait_matcher

        hud_w = min(float(w), float(h) * (16.0 / 9.0))
        hud_x0 = (float(w) - hud_w) * 0.5
        scale_y = float(h) / 1080.0

        try:
            font_med = ImageFont.truetype("arial.ttf", max(12, int(round(16 * scale_y))))
            font_banner = ImageFont.truetype("arial.ttf", max(14, int(round(22 * scale_y))))
        except Exception:
            font_med = ImageFont.load_default()
            font_banner = ImageFont.load_default()

        if locked_heroes_by_slot is None:
            locked_heroes_by_slot = {0: "Juggernaut", 2: "Axe"}
        if hovered_heroes_by_slot is None:
            hovered_heroes_by_slot = {}
        if enemy_heroes is None:
            enemy_heroes = ["Sniper", "Phantom Lancer", "Huskar"]
        if banned_heroes is None:
            banned_heroes = []

        if player_names_override is not None:
            display_names = list(player_names_override[:5])
        else:
            display_names = [p.name for p in mapped_players[:5]]

        slot_colors = [
            (55, 125, 255),
            (90, 230, 195),
            (185, 45, 195),
            (235, 215, 35),
            (245, 125, 30),
        ]

        def _paste_portrait(x: int, y: int, pw: int, ph: int, hero_name: str, mode: str) -> None:
            port = matcher.get_hero_portrait_image(hero_name, size=(pw, ph))
            if mode == "hovered":
                port = ImageEnhance.Color(port).enhance(0.20)
                port = ImageEnhance.Brightness(port).enhance(0.55)
                img.paste(port, (x, y))
                draw.rectangle([x, y, x + pw - 1, y + ph - 1], outline=(230, 195, 70), width=2)
            elif mode == "banned":
                # Realistic translucent crimson ban tint (avoids channel clipping) + diagonal slash
                arr_p = np.asarray(port, dtype=np.float32)
                arr_p = np.clip(arr_p * 0.75 + np.array([215.0, 28.0, 28.0]) * 0.25, 0, 255)
                img.paste(Image.fromarray(arr_p.astype(np.uint8)), (x, y))
                draw.line([(x + 3, y + ph - 4), (x + pw - 4, y + 3)], fill=(230, 42, 42), width=3)
                draw.rectangle([x, y, x + pw - 1, y + ph - 1], outline=(205, 45, 45), width=2)
            else:
                img.paste(port, (x, y))
                draw.rectangle([x, y, x + pw - 1, y + ph - 1], outline=(70, 82, 95), width=1)

        for i in range(5):
            r_lo, r_hi = RADIANT_SLOT_BOUNDS[i]
            d_lo, d_hi = DIRE_SLOT_BOUNDS[i]
            rad_x = int(round(hud_x0 + hud_w * r_lo)) + 4
            rad_w = int(round(hud_w * (r_hi - r_lo))) - 8
            dire_x = int(round(hud_x0 + hud_w * d_lo)) + 4
            dire_w = int(round(hud_w * (d_hi - d_lo))) - 8
            py = int(round(18 * scale_y))
            ph = int(round(59 * scale_y))
            bar_y0 = int(round(78 * scale_y))
            bar_y1 = int(round(84 * scale_y))
            name_y = int(round(92 * scale_y))

            # Empty slot backgrounds + colored player bar
            draw.rectangle([rad_x, py, rad_x + rad_w, py + ph], fill=(32, 38, 46), outline=(55, 62, 70), width=1)
            draw.rectangle([rad_x, bar_y0, rad_x + rad_w, bar_y1], fill=slot_colors[i])

            draw.rectangle([dire_x, py, dire_x + dire_w, py + ph], fill=(32, 38, 46), outline=(55, 62, 70), width=1)
            draw.rectangle([dire_x, bar_y0, dire_x + dire_w, bar_y1], fill=slot_colors[i])

            if side == "Radiant":
                if i < len(display_names):
                    clipped = self._clip_text_to_width(draw, display_names[i], font_med, rad_w - 8)
                    draw.text((rad_x + 4, name_y), clipped, fill=(240, 245, 250), font=font_med)
                if i in locked_heroes_by_slot:
                    _paste_portrait(rad_x, py, rad_w, ph, locked_heroes_by_slot[i], "locked")
                elif i in hovered_heroes_by_slot:
                    _paste_portrait(rad_x, py, rad_w, ph, hovered_heroes_by_slot[i], "hovered")
                if i < len(enemy_heroes):
                    _paste_portrait(dire_x, py, dire_w, ph, enemy_heroes[i], "locked")
            else:
                if i < len(display_names):
                    clipped = self._clip_text_to_width(draw, display_names[i], font_med, dire_w - 8)
                    draw.text((dire_x + 4, name_y), clipped, fill=(240, 245, 250), font=font_med)
                if i in locked_heroes_by_slot:
                    _paste_portrait(dire_x, py, dire_w, ph, locked_heroes_by_slot[i], "locked")
                elif i in hovered_heroes_by_slot:
                    _paste_portrait(dire_x, py, dire_w, ph, hovered_heroes_by_slot[i], "hovered")
                if i < len(enemy_heroes):
                    _paste_portrait(rad_x, py, rad_w, ph, enemy_heroes[i], "locked")

        # Optional center ban notification banner
        if ban_notification_hero:
            bn_x0 = int(round(hud_x0 + hud_w * (660.0 / 1920.0)))
            bn_x1 = int(round(hud_x0 + hud_w * (1260.0 / 1920.0)))
            bn_y0 = int(round(122 * scale_y))
            bn_y1 = int(round(156 * scale_y))
            draw.rectangle([bn_x0, bn_y0, bn_x1, bn_y1], fill=(55, 18, 22), outline=(210, 55, 55), width=2)
            draw.text(
                (bn_x0 + 30, int(round(127 * scale_y))),
                f"{ban_notification_hero.upper()} HAS BEEN BANNED",
                fill=(255, 160, 160),
                font=font_banner,
            )

        # Render banned heroes in the Turbo ban strip below top banners
        ban_y = int(round(172 * scale_y))
        ban_w = int(round(112 * scale_y))
        ban_h = int(round(50 * scale_y))
        for b_idx, b_hero in enumerate(banned_heroes[:10]):
            bx = int(round(hud_x0 + (120 + b_idx * 168) * (hud_w / 1920.0)))
            _paste_portrait(bx, ban_y, ban_w, ban_h, b_hero, "banned")

        return img

    def render_debug_overlay(
        self,
        image: Image.Image,
        draft_state: DraftState,
        scan_result: ScanResult,
        geometry: Optional[Dict[str, Any]] = None,
    ) -> Image.Image:
        """Annotates a draft frame with color-coded bounding boxes for:
        - Radiant & Dire Hero Portrait ROIs (green=LOCKED, yellow=HOVERED, gray=EMPTY)
        - Radiant & Dire Player Name Banner ROIs (cyan=matched friend, muted=unmatched)
        - Detected Ban ROIs (red border + hero name + confidence)
        - Bottom timing breakdown watermark bar."""
        canvas = image.convert("RGB").copy()
        draw = ImageDraw.Draw(canvas)
        geom = geometry or self._last_geometry or self.extract_top_bar_geometry(image)
        w, h = canvas.size

        try:
            font_sm = ImageFont.truetype("arial.ttf", 13)
            font_md = ImageFont.truetype("arial.ttf", 16)
        except Exception:
            font_sm = ImageFont.load_default()
            font_md = ImageFont.load_default()

        if geom:
            py0 = int(geom["portrait_y0"])
            py1 = int(geom["portrait_y1"])
            ny0 = int(geom["name_y0"])
            ny1 = int(geom["name_y1"])
            svs = scan_result.slot_visual_states or {}

            for side, bounds in (("Radiant", geom["rad_bounds"]), ("Dire", geom["dire_bounds"])):
                for s_idx, (x_lo, x_hi) in enumerate(bounds):
                    px0 = max(0, int(w * x_lo) + 4)
                    px1 = min(w - 1, int(w * x_hi) - 4)
                    det = svs.get(side, {}).get(s_idx, {})
                    state = det.get("state", "EMPTY")
                    h_name = det.get("hero_name") or ""
                    conf = float(det.get("confidence", 0.0))

                    d_bbox = det.get("bbox")
                    if d_bbox and len(d_bbox) == 4:
                        r_x0, r_y0, r_x1, r_y1 = [int(v) for v in d_bbox]
                    else:
                        r_x0, r_y0, r_x1, r_y1 = px0, py0, px1, py1

                    if state == "LOCKED":
                        color = (60, 225, 110)
                        label = f"{h_name} ({conf:.2f})"
                    elif state == "HOVERED":
                        color = (240, 205, 65)
                        label = f"HOV:{h_name} ({conf:.2f})"
                    else:
                        color = (120, 130, 145)
                        label = "EMPTY"

                    draw.rectangle([r_x0, r_y0, r_x1, r_y1], outline=color, width=2)
                    lbl_y = max(0, r_y0 - 16) if r_y0 >= 16 else r_y1 + 1
                    draw.rectangle([r_x0, lbl_y, r_x1, lbl_y + 15], fill=(12, 16, 22))
                    draw.text((r_x0 + 3, lbl_y + 1), label[:20], fill=color, font=font_sm)

                    # Player name banner ROI
                    is_allied = side == draft_state.team_side
                    slot_obj = draft_state.allied_slots[s_idx] if is_allied else None
                    is_matched = bool(slot_obj and slot_obj.player_slot_id is not None)
                    n_color = (70, 220, 240) if is_matched else (95, 105, 120)
                    draw.rectangle([px0, ny0, px1, ny1], outline=n_color, width=2 if is_matched else 1)
                    if is_matched and slot_obj:
                        tag = f"#{slot_obj.player_slot_id} {slot_obj.detected_name}"[:19]
                        draw.rectangle([px0, ny1 + 1, px1, min(h - 1, ny1 + 16)], fill=(12, 22, 28))
                        draw.text((px0 + 2, ny1 + 1), tag, fill=n_color, font=font_sm)

        # Draw detected ban ROIs
        for (bx0, by0, bx1, by1, b_hero, b_conf) in self._last_ban_boxes:
            draw.rectangle([bx0 - 1, by0 - 1, bx1 + 1, by1 + 1], outline=(245, 70, 70), width=3)
            draw.rectangle([bx0, by1 + 1, max(bx1, bx0 + 110), min(h - 1, by1 + 18)], fill=(48, 12, 14))
            draw.text((bx0 + 3, by1 + 2), f"BAN {b_hero} ({b_conf:.2f})", fill=(255, 145, 145), font=font_sm)

        # Top-right / bottom telemetry watermark bar
        bar_h = 34
        draw.rectangle([0, h - bar_h, w, h], fill=(10, 14, 20))
        summary = (
            f"SIDE: {draft_state.team_side}  |  STEP #{scan_result.step_index}  |  "
            f"{scan_result.timings.format_compact()}  |  "
            f"BANS: {', '.join(draft_state.banned_heroes) or 'None'}"
        )
        draw.text((14, h - bar_h + 8), summary, fill=(235, 240, 248), font=font_md)
        return canvas


class LiveDraftScanSession:
    """Manages a 3-minute (180s) live continuous screen scan session with a hard max_steps limit.
    Continually scans the target screen as heroes are drafted and invokes `on_tick` so the
    RecommendationEngine updates in real time."""

    def __init__(
        self,
        scanner: ScreenScanner,
        duration_seconds: float = LIVE_SCAN_DURATION_SECONDS,
        interval_seconds: float = LIVE_SCAN_INTERVAL_SECONDS,
        max_steps: int = MAX_LIVE_SCAN_STEPS,
    ) -> None:
        self.scanner = scanner
        self.duration_seconds = float(duration_seconds)
        self.interval_seconds = float(interval_seconds)
        self.max_steps = int(max_steps)

        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._is_running: bool = False

    @property
    def is_running(self) -> bool:
        return self._is_running and not self._stop_event.is_set()

    def stop(self) -> None:
        """Signals the 3-minute live scan session to stop."""
        self._stop_event.set()
        self._is_running = False

    def start(
        self,
        mapped_players: List[MappedPlayer],
        get_draft_state: Callable[[], DraftState],
        on_tick: Callable[[DraftState, ScanResult], None],
        on_complete: Callable[[str], None],
        monitor_index: Optional[int] = None,
        frame_provider: Optional[Callable[[int, float], Image.Image]] = None,
        recorder: Optional[Any] = None,
        get_recorder: Optional[Callable[[], Optional[Any]]] = None,
        debug_vision_dir: Optional[Path] = None,
    ) -> None:
        """Starts the 3-minute live continuous scan in a background thread.
        - Enforces both `self.duration_seconds` (180s) and `self.max_steps` (hard cap).
        - If `frame_provider` is given (e.g. for progressive simulation/testing), scans that image;
          otherwise captures the live target monitor.
        - Optionally records deduplicated keyframes via `get_recorder()` / `recorder` and writes
          annotated debug vision PNGs into `debug_vision_dir`."""
        if self.is_running:
            self.stop()

        if debug_vision_dir is not None:
            debug_vision_dir = Path(debug_vision_dir)
            debug_vision_dir.mkdir(parents=True, exist_ok=True)

        self._stop_event.clear()
        self._is_running = True

        def loop_worker() -> None:
            start_time = time.monotonic()
            step = 0

            while not self._stop_event.is_set() and step < self.max_steps:
                elapsed = time.monotonic() - start_time
                if elapsed >= self.duration_seconds:
                    break

                step += 1
                tick_start = time.monotonic()
                captured_img: Optional[Image.Image] = None

                try:
                    current_draft = get_draft_state()
                    active_recorder = get_recorder() if get_recorder is not None else recorder
                    if frame_provider is not None:
                        captured_img = frame_provider(step, elapsed)
                        updated_draft, scan_res = self.scanner.scan_image(
                            captured_img, mapped_players, current_draft=current_draft, incremental=True
                        )
                    else:
                        t_cap = time.perf_counter()
                        captured_img = self.scanner.capture_screen(monitor_index=monitor_index)
                        cap_ms = (time.perf_counter() - t_cap) * 1000.0
                        updated_draft, scan_res = self.scanner.scan_image(
                            captured_img, mapped_players, current_draft=current_draft, incremental=True
                        )
                        scan_res.timings.capture_ms = cap_ms
                        scan_res.timings.total_tick_ms += cap_ms

                    now_elapsed = time.monotonic() - start_time
                    remaining = max(0.0, self.duration_seconds - now_elapsed)
                    scan_res.step_index = step
                    scan_res.elapsed_seconds = round(now_elapsed, 1)
                    scan_res.remaining_seconds = round(remaining, 1)

                    if active_recorder is not None and captured_img is not None:
                        try:
                            active_recorder.record_tick(captured_img, updated_draft, scan_res, step_index=step)
                        except Exception:
                            pass

                    if debug_vision_dir is not None and captured_img is not None:
                        try:
                            overlay = self.scanner.render_debug_overlay(
                                captured_img, updated_draft, scan_res
                            )
                            overlay.save(debug_vision_dir / "debug_latest.png", format="PNG")
                            overlay.save(debug_vision_dir / f"debug_step_{step:04d}.png", format="PNG")
                        except Exception:
                            pass

                    if not self._stop_event.is_set():
                        on_tick(updated_draft, scan_res)
                except Exception as exc:
                    now_elapsed = time.monotonic() - start_time
                    remaining = max(0.0, self.duration_seconds - now_elapsed)
                    err_res = ScanResult(
                        success=False,
                        detected_side=get_draft_state().team_side,
                        message=f"Scan tick #{step} error: {exc}",
                        step_index=step,
                        elapsed_seconds=round(now_elapsed, 1),
                        remaining_seconds=round(remaining, 1),
                    )
                    if not self._stop_event.is_set():
                        on_tick(get_draft_state(), err_res)

                # Wait until next interval or until duration expires / stop requested
                tick_duration = time.monotonic() - tick_start
                sleep_time = max(0.1, self.interval_seconds - tick_duration)
                total_elapsed = time.monotonic() - start_time
                if total_elapsed + sleep_time > self.duration_seconds:
                    sleep_time = max(0.0, self.duration_seconds - total_elapsed)

                if sleep_time > 0 and not self._stop_event.is_set():
                    self._stop_event.wait(timeout=sleep_time)

            self._is_running = False
            final_elapsed = round(time.monotonic() - start_time, 1)
            if self._stop_event.is_set():
                on_complete(f"⏹ Live scan stopped at {final_elapsed:.0f}s ({step} scan steps).")
            else:
                on_complete(
                    f"✔ Completed full 3-minute ({final_elapsed:.0f}s / {step} steps) live draft scan."
                )

        self._thread = threading.Thread(target=loop_worker, daemon=True)
        self._thread.start()
