"""
Tests for Phase 2 Record-and-Replay Harness, Debug Vision Overlay, and Committed Replay Fixtures.
"""

import json
from pathlib import Path

from PIL import Image

from src.data_provider import DataProvider
from src.models import DraftState
from src.recorder import DraftSessionRecorder
from src.replay_verifier import ReplayVerifier
from src.screen_scanner import ScanResult, ScreenScanner

REPLAYS_ROOT = Path(__file__).resolve().parent / "fixtures" / "replays"


def test_recorder_deduplication_and_max_frames_cap(tmp_path: Path) -> None:
    provider = DataProvider(data_dir=tmp_path)
    scanner = ScreenScanner(cache_dir=tmp_path / "cache")
    try:
        out_dir = tmp_path / "rec"
        recorder = DraftSessionRecorder(output_dir=out_dir, max_frames=3, dedup_mad_threshold=1.5)

        img1 = scanner.create_mock_draft_screenshot(
            provider.players, side="Radiant", locked_heroes_by_slot={}, enemy_heroes=["Sniper"]
        )
        img2 = scanner.create_mock_draft_screenshot(
            provider.players, side="Radiant", locked_heroes_by_slot={0: "Juggernaut"}, enemy_heroes=["Sniper"]
        )
        img3 = scanner.create_mock_draft_screenshot(
            provider.players, side="Radiant", locked_heroes_by_slot={0: "Juggernaut", 2: "Axe"}, enemy_heroes=["Sniper"]
        )
        img4 = scanner.create_mock_draft_screenshot(
            provider.players, side="Radiant", locked_heroes_by_slot={0: "Juggernaut", 2: "Axe"}, enemy_heroes=["Sniper", "Huskar"]
        )

        # Frame 1 saved
        assert recorder.record_tick(img1, DraftState(), ScanResult(True, "Radiant", draft_changed=True), 1) is True
        # Duplicate frame 1 skipped
        assert recorder.record_tick(img1, DraftState(), ScanResult(True, "Radiant", draft_changed=False), 2) is False
        # Distinct frames 2 and 3 saved (hits max_frames=3)
        assert recorder.record_tick(img2, DraftState(), ScanResult(True, "Radiant", draft_changed=True), 3) is True
        assert recorder.record_tick(img3, DraftState(), ScanResult(True, "Radiant", draft_changed=True), 4) is True
        # Frame 4 blocked by hard max_frames=3 cap
        assert recorder.record_tick(img4, DraftState(), ScanResult(True, "Radiant", draft_changed=True), 5) is False

        assert recorder.tick_count == 5
        assert recorder.saved_frame_count == 3

        recorder.finalize()
        manifest = json.loads((out_dir / "manifest.json").read_text(encoding="utf-8"))
        assert manifest["saved_frames"] == 3
        assert manifest["total_ticks"] == 5
        assert (out_dir / "ground_truth.json").exists()
        telemetry_lines = (out_dir / "telemetry.jsonl").read_text(encoding="utf-8").splitlines()
        assert len(telemetry_lines) == 5
    finally:
        scanner.close()


def test_debug_vision_overlay_renders_annotated_png(tmp_path: Path) -> None:
    provider = DataProvider(data_dir=tmp_path)
    scanner = ScreenScanner(cache_dir=tmp_path / "cache")
    try:
        img = scanner.create_mock_draft_screenshot(
            provider.players,
            side="Radiant",
            locked_heroes_by_slot={0: "Juggernaut"},
            hovered_heroes_by_slot={2: "Axe"},
            enemy_heroes=["Sniper"],
            banned_heroes=["Pudge"],
        )
        draft, res = scanner.scan_image(img, provider.players, DraftState())
        overlay = scanner.render_debug_overlay(img, draft, res)
        assert isinstance(overlay, Image.Image)
        assert overlay.size == img.size
        out_path = tmp_path / "debug_overlay.png"
        overlay.save(out_path, format="PNG")
        assert out_path.exists() and out_path.stat().st_size > 10_000
    finally:
        scanner.close()


def test_replay_fixture_radiant_double_pick_ban(tmp_path: Path) -> None:
    provider = DataProvider(data_dir=tmp_path)
    scanner = ScreenScanner(cache_dir=tmp_path / "cache")
    verifier = ReplayVerifier(scanner=scanner)
    try:
        metrics = verifier.run_replay(REPLAYS_ROOT / "radiant_double_pick_ban", provider.players)
        assert metrics.frames_evaluated == 5
        assert metrics.player_slot_accuracy == 1.0, metrics.mismatches
        assert metrics.allied_pick_precision == 1.0, metrics.mismatches
        assert metrics.allied_pick_recall == 1.0, metrics.mismatches
        assert metrics.hover_precision == 1.0, metrics.mismatches
        assert metrics.hover_recall == 1.0, metrics.mismatches
        assert metrics.enemy_precision == 1.0, metrics.mismatches
        assert metrics.enemy_recall == 1.0, metrics.mismatches
        assert metrics.ban_precision == 1.0, metrics.mismatches
        assert metrics.ban_recall == 1.0, metrics.mismatches
        assert metrics.flicker_violations == 0, metrics.mismatches
        assert metrics.steady_p95_ms < 150.0, metrics.summary()
    finally:
        scanner.close()


def test_replay_fixture_dire_guild_tags_truncation(tmp_path: Path) -> None:
    provider = DataProvider(data_dir=tmp_path)
    scanner = ScreenScanner(cache_dir=tmp_path / "cache")
    verifier = ReplayVerifier(scanner=scanner)
    try:
        metrics = verifier.run_replay(REPLAYS_ROOT / "dire_guild_tags_truncation", provider.players)
        assert metrics.frames_evaluated == 4
        assert metrics.player_slot_accuracy == 1.0, metrics.mismatches
        assert metrics.allied_pick_precision == 1.0, metrics.mismatches
        assert metrics.allied_pick_recall == 1.0, metrics.mismatches
        assert metrics.hover_precision == 1.0, metrics.mismatches
        assert metrics.hover_recall == 1.0, metrics.mismatches
        assert metrics.enemy_precision == 1.0, metrics.mismatches
        assert metrics.enemy_recall == 1.0, metrics.mismatches
        assert metrics.ban_precision == 1.0, metrics.mismatches
        assert metrics.ban_recall == 1.0, metrics.mismatches
        assert metrics.flicker_violations == 0, metrics.mismatches
        assert metrics.steady_p95_ms < 150.0, metrics.summary()
    finally:
        scanner.close()


def test_live_session_dynamic_get_recorder_mid_scan(tmp_path: Path) -> None:
    import threading
    from src.screen_scanner import LiveDraftScanSession

    provider = DataProvider(data_dir=tmp_path)
    scanner = ScreenScanner(cache_dir=tmp_path / "cache")
    try:
        out_dir = tmp_path / "late_rec"
        rec_box = [None]
        draft = DraftState()
        done = threading.Event()
        frames = [
            scanner.create_mock_draft_screenshot(provider.players, side="Radiant", locked_heroes_by_slot={}, enemy_heroes=["Sniper"]),
            scanner.create_mock_draft_screenshot(provider.players, side="Radiant", locked_heroes_by_slot={0: "Juggernaut"}, enemy_heroes=["Sniper"]),
            scanner.create_mock_draft_screenshot(provider.players, side="Radiant", locked_heroes_by_slot={0: "Juggernaut", 2: "Axe"}, enemy_heroes=["Sniper", "Huskar"]),
        ]

        def on_tick(_d: DraftState, res: ScanResult) -> None:
            # Simulate clicking "Record Draft" AFTER Live Scan has already started
            if res.step_index == 1 and rec_box[0] is None:
                rec_box[0] = DraftSessionRecorder(output_dir=out_dir, max_frames=20)

        session = LiveDraftScanSession(scanner=scanner, duration_seconds=20.0, interval_seconds=0.05, max_steps=3)
        session.start(
            mapped_players=provider.players,
            get_draft_state=lambda: draft,
            on_tick=on_tick,
            on_complete=lambda _m: done.set(),
            frame_provider=lambda step, _el: frames[min(step - 1, len(frames) - 1)],
            get_recorder=lambda: rec_box[0],
        )
        assert done.wait(timeout=15.0)
        assert rec_box[0] is not None
        rec_box[0].finalize()
        assert rec_box[0].saved_frame_count >= 2
        assert (out_dir / "manifest.json").exists()
        assert (out_dir / "ground_truth.json").exists()
    finally:
        scanner.close()
