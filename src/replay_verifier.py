"""
Deterministic Replay Verifier for Golden Frame Draft Fixtures.
- Loads a replay directory (`manifest.json` + `ground_truth.json` + `frame_*.png`).
- Drives `LiveDraftScanSession(frame_provider=...)` deterministically with hard `max_frames` ceiling.
- Computes slot-exact player accuracy, pick/hover/enemy/ban precision & recall,
  state monotonicity / zero-flicker invariants (allowing valid Double-Pick Ban rollbacks),
  and latency percentiles (p50, p95, max).
"""

import json
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

import numpy as np
from PIL import Image

from src.models import DraftState, MappedPlayer
from src.screen_scanner import LiveDraftScanSession, ScanResult, ScreenScanner


@dataclass
class ReplayMetrics:
    """Aggregated accuracy, invariant, and latency metrics across a replay session."""
    replay_dir: str
    frames_evaluated: int = 0
    player_slot_correct: int = 0
    player_slot_total: int = 0
    allied_pick_tp: int = 0
    allied_pick_fp: int = 0
    allied_pick_fn: int = 0
    hover_tp: int = 0
    hover_fp: int = 0
    hover_fn: int = 0
    enemy_tp: int = 0
    enemy_fp: int = 0
    enemy_fn: int = 0
    ban_tp: int = 0
    ban_fp: int = 0
    ban_fn: int = 0
    flicker_violations: int = 0
    tick_times_ms: List[float] = field(default_factory=list)
    steady_tick_times_ms: List[float] = field(default_factory=list)
    mismatches: List[str] = field(default_factory=list)

    @staticmethod
    def _prf(tp: int, fp: int, fn: int) -> Tuple[float, float]:
        prec = tp / (tp + fp) if (tp + fp) > 0 else 1.0
        rec = tp / (tp + fn) if (tp + fn) > 0 else 1.0
        return round(prec, 4), round(rec, 4)

    @property
    def player_slot_accuracy(self) -> float:
        if self.player_slot_total == 0:
            return 1.0
        return round(self.player_slot_correct / self.player_slot_total, 4)

    @property
    def allied_pick_precision(self) -> float:
        return self._prf(self.allied_pick_tp, self.allied_pick_fp, self.allied_pick_fn)[0]

    @property
    def allied_pick_recall(self) -> float:
        return self._prf(self.allied_pick_tp, self.allied_pick_fp, self.allied_pick_fn)[1]

    @property
    def hover_precision(self) -> float:
        return self._prf(self.hover_tp, self.hover_fp, self.hover_fn)[0]

    @property
    def hover_recall(self) -> float:
        return self._prf(self.hover_tp, self.hover_fp, self.hover_fn)[1]

    @property
    def enemy_precision(self) -> float:
        return self._prf(self.enemy_tp, self.enemy_fp, self.enemy_fn)[0]

    @property
    def enemy_recall(self) -> float:
        return self._prf(self.enemy_tp, self.enemy_fp, self.enemy_fn)[1]

    @property
    def ban_precision(self) -> float:
        return self._prf(self.ban_tp, self.ban_fp, self.ban_fn)[0]

    @property
    def ban_recall(self) -> float:
        return self._prf(self.ban_tp, self.ban_fp, self.ban_fn)[1]

    @property
    def p50_ms(self) -> float:
        return round(float(np.percentile(self.tick_times_ms, 50)), 2) if self.tick_times_ms else 0.0

    @property
    def p95_ms(self) -> float:
        return round(float(np.percentile(self.tick_times_ms, 95)), 2) if self.tick_times_ms else 0.0

    @property
    def max_ms(self) -> float:
        return round(float(max(self.tick_times_ms)), 2) if self.tick_times_ms else 0.0

    @property
    def steady_p95_ms(self) -> float:
        return round(float(np.percentile(self.steady_tick_times_ms, 95)), 2) if self.steady_tick_times_ms else 0.0

    def summary(self) -> str:
        return (
            f"Replay '{Path(self.replay_dir).name}' ({self.frames_evaluated} frames) | "
            f"Players: {self.player_slot_accuracy * 100:.1f}% | "
            f"Picks P/R: {self.allied_pick_precision:.2f}/{self.allied_pick_recall:.2f} | "
            f"Hovers P/R: {self.hover_precision:.2f}/{self.hover_recall:.2f} | "
            f"Enemies P/R: {self.enemy_precision:.2f}/{self.enemy_recall:.2f} | "
            f"Bans P/R: {self.ban_precision:.2f}/{self.ban_recall:.2f} | "
            f"Flickers: {self.flicker_violations} | "
            f"Latency p50={self.p50_ms:.1f}ms p95={self.p95_ms:.1f}ms steady_p95={self.steady_p95_ms:.1f}ms"
        )


def _update_set_counts(pred: Set[str], truth: Set[str]) -> Tuple[int, int, int]:
    tp = len(pred & truth)
    fp = len(pred - truth)
    fn = len(truth - pred)
    return tp, fp, fn


class ReplayVerifier:
    """Runs a recorded replay directory deterministically through LiveDraftScanSession."""

    def __init__(
        self,
        scanner: Optional[ScreenScanner] = None,
        max_frames: int = 400,
    ) -> None:
        self._owns_scanner = scanner is None
        self.scanner = scanner or ScreenScanner()
        self.max_frames = int(max_frames)

    def run_replay(
        self,
        replay_dir: Path,
        mapped_players: List[MappedPlayer],
        timeout_seconds: float = 30.0,
    ) -> ReplayMetrics:
        rdir = Path(replay_dir)
        gt_path = rdir / "ground_truth.json"
        manifest_path = rdir / "manifest.json"
        if not gt_path.exists():
            raise FileNotFoundError(f"Missing ground_truth.json in {rdir}")

        gt_data = json.loads(gt_path.read_text(encoding="utf-8"))
        gt_frames: List[Dict[str, Any]] = list(gt_data.get("frames", []))[: self.max_frames]

        if manifest_path.exists():
            _manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        else:
            _manifest = {}

        # Match procedural replay fixtures cleanly even when workspace CDN portraits are synced
        orig_matcher = self.scanner.portrait_matcher
        swapped_matcher = False
        if (
            _manifest.get("portrait_source") == "procedural"
            and self._owns_scanner
            and getattr(orig_matcher, "uses_cdn_portraits", False)
        ):
            from src.portrait_matcher import HeroPortraitMatcher

            self.scanner.portrait_matcher = HeroPortraitMatcher(
                cache_dir=self.scanner.cache_dir,
                force_procedural=True,
            )
            swapped_matcher = True

        images: List[Image.Image] = []
        for gf in gt_frames:
            fpath = rdir / gf["filename"]
            images.append(Image.open(fpath).convert("RGB"))

        self.scanner.reset_session_state()
        draft = DraftState()
        metrics = ReplayMetrics(replay_dir=str(rdir))
        prev_locked: Dict[int, Optional[str]] = {i: None for i in range(5)}
        prev_enemies: Set[str] = set()
        done = threading.Event()

        def on_tick(updated_draft: DraftState, scan_res: ScanResult) -> None:
            nonlocal prev_enemies
            idx = max(0, min(len(gt_frames) - 1, scan_res.step_index - 1))
            truth = gt_frames[idx]
            metrics.frames_evaluated += 1
            metrics.tick_times_ms.append(scan_res.timings.total_tick_ms)
            if idx >= 1:
                metrics.steady_tick_times_ms.append(scan_res.timings.total_tick_ms)

            # 1. Side check
            if updated_draft.team_side != truth.get("team_side", updated_draft.team_side):
                metrics.mismatches.append(
                    f"Frame {idx + 1}: side pred={updated_draft.team_side} truth={truth.get('team_side')}"
                )

            # 2. Player slot accuracy (accept persona rename if alias matches same MappedPlayer)
            players_by_id = {p.slot_id: p for p in mapped_players}
            gt_players = truth.get("players_by_slot", {})
            for slot_str, expected_name in gt_players.items():
                si = int(slot_str)
                metrics.player_slot_total += 1
                slot_obj = updated_draft.allied_slots[si]
                actual_name = slot_obj.detected_name
                mapped_p = players_by_id.get(slot_obj.player_slot_id) if slot_obj.player_slot_id else None
                alias_match = bool(
                    mapped_p
                    and expected_name.strip().lower() in {n.strip().lower() for n in mapped_p.all_match_names()}
                )
                if actual_name == expected_name or alias_match:
                    metrics.player_slot_correct += 1
                else:
                    metrics.mismatches.append(
                        f"Frame {idx + 1} slot {si}: player pred={actual_name!r} truth={expected_name!r}"
                    )

            # 3. Allied locked picks (slot-aware as hero set "slot:Hero")
            pred_locked = {
                f"{s.slot_index}:{s.locked_hero}"
                for s in updated_draft.allied_slots
                if s.locked_hero
            }
            truth_locked = {f"{k}:{v}" for k, v in truth.get("locked_by_slot", {}).items()}
            tp, fp, fn = _update_set_counts(pred_locked, truth_locked)
            metrics.allied_pick_tp += tp
            metrics.allied_pick_fp += fp
            metrics.allied_pick_fn += fn
            if fp or fn:
                metrics.mismatches.append(f"Frame {idx + 1}: locked pred={sorted(pred_locked)} truth={sorted(truth_locked)}")

            # 4. Hovers
            pred_hover = {
                f"{s.slot_index}:{s.hovered_hero}"
                for s in updated_draft.allied_slots
                if s.hovered_hero and not s.locked_hero
            }
            truth_hover = {f"{k}:{v}" for k, v in truth.get("hovered_by_slot", {}).items()}
            tp, fp, fn = _update_set_counts(pred_hover, truth_hover)
            metrics.hover_tp += tp
            metrics.hover_fp += fp
            metrics.hover_fn += fn
            if fp or fn:
                metrics.mismatches.append(f"Frame {idx + 1}: hover pred={sorted(pred_hover)} truth={sorted(truth_hover)}")

            # 5. Enemies
            pred_enemies = set(updated_draft.enemy_heroes)
            truth_enemies = set(truth.get("enemy_heroes", []))
            tp, fp, fn = _update_set_counts(pred_enemies, truth_enemies)
            metrics.enemy_tp += tp
            metrics.enemy_fp += fp
            metrics.enemy_fn += fn
            if fp or fn:
                metrics.mismatches.append(f"Frame {idx + 1}: enemies pred={sorted(pred_enemies)} truth={sorted(truth_enemies)}")

            # 6. Bans
            pred_bans = set(updated_draft.banned_heroes)
            truth_bans = set(truth.get("banned_heroes", []))
            tp, fp, fn = _update_set_counts(pred_bans, truth_bans)
            metrics.ban_tp += tp
            metrics.ban_fp += fp
            metrics.ban_fn += fn
            if fp or fn:
                metrics.mismatches.append(f"Frame {idx + 1}: bans pred={sorted(pred_bans)} truth={sorted(truth_bans)}")

            # 7. Monotonicity / zero-flicker check (allow Double-Pick Ban rollbacks!)
            for s in updated_draft.allied_slots:
                prev_h = prev_locked[s.slot_index]
                if prev_h is not None and s.locked_hero != prev_h:
                    if prev_h not in pred_bans:
                        metrics.flicker_violations += 1
                        metrics.mismatches.append(
                            f"Frame {idx + 1}: flicker slot {s.slot_index} {prev_h} -> {s.locked_hero} (not banned)"
                        )
                prev_locked[s.slot_index] = s.locked_hero

            removed_enemies = prev_enemies - pred_enemies
            for re_h in removed_enemies:
                if re_h not in pred_bans:
                    metrics.flicker_violations += 1
                    metrics.mismatches.append(
                        f"Frame {idx + 1}: enemy flicker removed {re_h} (not banned)"
                    )
            prev_enemies = set(pred_enemies)

        session = LiveDraftScanSession(
            scanner=self.scanner,
            duration_seconds=180.0,
            interval_seconds=0.05,
            max_steps=len(images),
        )
        try:
            session.start(
                mapped_players=mapped_players,
                get_draft_state=lambda: draft,
                on_tick=on_tick,
                on_complete=lambda _msg: done.set(),
                frame_provider=lambda step, _el: images[min(step - 1, len(images) - 1)],
            )
            finished = done.wait(timeout=timeout_seconds)
            if not finished:
                session.stop()
                raise TimeoutError(f"Replay verification timed out after {timeout_seconds}s")
            return metrics
        finally:
            if swapped_matcher:
                self.scanner.portrait_matcher = orig_matcher

    def close(self) -> None:
        if self._owns_scanner and self.scanner is not None:
            self.scanner.close()
