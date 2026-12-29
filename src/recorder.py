"""
Draft Session Recorder ("Golden Frame" Capture Harness) for Dota 2 Live Draft Assistant.
- Enforces hard `max_frames` cap (default 400).
- Deduplicates near-identical frames using fast downsampled (160x90) grayscale NumPy MAD < 1.5
  (always saves frame #1 and frames where `draft_changed` is True).
- Logs every tick to `telemetry.jsonl`.
- Writes `manifest.json` and a pre-filled `ground_truth.json` template on finalize().
"""

import json
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

import numpy as np
from PIL import Image

from src.models import DraftState
from src.screen_scanner import ScanResult


def _draft_snapshot(draft_state: DraftState) -> Dict[str, Any]:
    return {
        "team_side": draft_state.team_side,
        "allied_slots": {
            str(s.slot_index): {
                "player_slot_id": s.player_slot_id,
                "player_name": s.detected_name or None,
                "locked_hero": s.locked_hero,
                "hovered_hero": s.hovered_hero,
                "assigned_position": s.assigned_position,
            }
            for s in draft_state.allied_slots
        },
        "enemy_heroes": list(draft_state.enemy_heroes),
        "banned_heroes": list(draft_state.banned_heroes),
    }


def _downsample_gray(image: Image.Image, size: tuple = (160, 90)) -> np.ndarray:
    return np.asarray(image.convert("L").resize(size, Image.Resampling.BILINEAR), dtype=np.float32)


class DraftSessionRecorder:
    """Records deduplicated keyframes + full per-tick telemetry for deterministic replay testing."""

    def __init__(
        self,
        output_dir: Path,
        max_frames: int = 400,
        dedup_mad_threshold: float = 1.5,
        portrait_source: str = "live_capture",
    ) -> None:
        self.output_dir = Path(output_dir)
        self.output_dir.mkdir(parents=True, exist_ok=True)
        self.max_frames = int(max_frames)
        self.dedup_mad_threshold = float(dedup_mad_threshold)
        self.portrait_source = str(portrait_source)

        self._lock = threading.Lock()
        self._last_thumb: Optional[np.ndarray] = None
        self._saved_frames: List[Dict[str, Any]] = []
        self._ground_truth_frames: List[Dict[str, Any]] = []
        self._tick_count: int = 0
        self._telemetry_path = self.output_dir / "telemetry.jsonl"
        self._manifest_path = self.output_dir / "manifest.json"
        self._gt_path = self.output_dir / "ground_truth.json"
        self._started_at_iso = datetime.now(timezone.utc).isoformat()
        self._t0 = time.monotonic()

    @property
    def saved_frame_count(self) -> int:
        return len(self._saved_frames)

    @property
    def tick_count(self) -> int:
        return self._tick_count

    def record_tick(
        self,
        image: Image.Image,
        draft_state: DraftState,
        scan_result: ScanResult,
        step_index: Optional[int] = None,
    ) -> bool:
        """Logs tick telemetry to telemetry.jsonl and saves frame_XXXX.png if it passes dedup & cap.
        Returns True if a keyframe PNG was written, False if skipped."""
        with self._lock:
            self._tick_count += 1
            eff_step = int(step_index if step_index is not None else (scan_result.step_index or self._tick_count))
            elapsed_s = round(time.monotonic() - self._t0, 3)

            snap = _draft_snapshot(draft_state)
            telemetry_entry = {
                "tick": self._tick_count,
                "step_index": eff_step,
                "elapsed_seconds": elapsed_s,
                "draft_changed": bool(scan_result.draft_changed),
                "new_events": list(scan_result.new_events),
                "timings": scan_result.timings.to_dict(),
                "message": scan_result.message,
            }
            with self._telemetry_path.open("a", encoding="utf-8") as tf:
                tf.write(json.dumps(telemetry_entry) + "\n")

            if len(self._saved_frames) >= self.max_frames:
                return False

            thumb = _downsample_gray(image)
            mad = float(np.mean(np.abs(thumb - self._last_thumb))) if self._last_thumb is not None else 999.0
            should_save = (
                self._last_thumb is None
                or bool(scan_result.draft_changed)
                or mad >= self.dedup_mad_threshold
            )
            if not should_save:
                return False

            frame_num = len(self._saved_frames) + 1
            fname = f"frame_{frame_num:04d}.png"
            fpath = self.output_dir / fname
            image.save(fpath, format="PNG")
            self._last_thumb = thumb

            self._saved_frames.append(
                {
                    "frame_index": frame_num,
                    "filename": fname,
                    "step_index": eff_step,
                    "elapsed_seconds": elapsed_s,
                    "mad_from_prev": round(mad, 3) if mad < 900.0 else None,
                    "draft_state": snap,
                    "timings": scan_result.timings.to_dict(),
                    "new_events": list(scan_result.new_events),
                }
            )
            self._ground_truth_frames.append(
                {
                    "filename": fname,
                    "team_side": snap["team_side"],
                    "players_by_slot": {
                        k: v["player_name"]
                        for k, v in snap["allied_slots"].items()
                        if v["player_name"]
                    },
                    "locked_by_slot": {
                        k: v["locked_hero"]
                        for k, v in snap["allied_slots"].items()
                        if v["locked_hero"]
                    },
                    "hovered_by_slot": {
                        k: v["hovered_hero"]
                        for k, v in snap["allied_slots"].items()
                        if v["hovered_hero"]
                    },
                    "enemy_heroes": list(snap["enemy_heroes"]),
                    "banned_heroes": list(snap["banned_heroes"]),
                }
            )
            return True

    def finalize(self) -> Path:
        """Writes manifest.json and (if absent) ground_truth.json template."""
        with self._lock:
            manifest = {
                "created_at_iso": self._started_at_iso,
                "finished_at_iso": datetime.now(timezone.utc).isoformat(),
                "total_ticks": self._tick_count,
                "saved_frames": len(self._saved_frames),
                "max_frames": self.max_frames,
                "dedup_mad_threshold": self.dedup_mad_threshold,
                "portrait_source": self.portrait_source,
                "frames": self._saved_frames,
            }
            self._manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")

            if not self._gt_path.exists():
                gt = {
                    "description": "Recorded draft session ground truth (edit manually to verify).",
                    "frames": self._ground_truth_frames,
                }
                self._gt_path.write_text(json.dumps(gt, indent=2), encoding="utf-8")

        return self.output_dir
