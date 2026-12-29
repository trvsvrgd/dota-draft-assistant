"""
Phase 4.1 Performance & Latency SLA Test Suite.
Validates:
- RecommendationEngine.build_optimal_squad_plan() p95 < 25 ms (50 randomized drafts)
- HeroPortraitMatcher.match_top_bar() p95 < 20 ms (50 iterations)
- Steady-state ScreenScanner.scan_image() (roster_locked=True) p95 < 150 ms (25 iterations)
- GUI diff-gating on `draft_changed` prevents unnecessary rebuilds/recomputes
"""

import random
import time
from pathlib import Path
from unittest.mock import MagicMock

import numpy as np

from src.constants import HERO_DATABASE
from src.data_provider import DataProvider
from src.models import DraftState, ScanTimings
from src.portrait_matcher import HeroPortraitMatcher
from src.recommendation_engine import RecommendationEngine
from src.screen_scanner import ScanResult, ScreenScanner


def _p95(samples_ms) -> float:
    return float(np.percentile(samples_ms, 95))


def test_recommendation_engine_p95_under_25ms(tmp_path: Path) -> None:
    provider = DataProvider(data_dir=tmp_path)
    engine = RecommendationEngine(provider)
    rng = random.Random(42)
    hero_names = [h["name"] for h in HERO_DATABASE]

    # Warmup call
    draft_warm = DraftState()
    for i in range(5):
        draft_warm.allied_slots[i].player_slot_id = provider.players[i].slot_id
        draft_warm.allied_slots[i].detected_name = provider.players[i].name
    engine.build_optimal_squad_plan(draft_warm, top_k_per_player=4)

    timings_ms = []
    for _ in range(50):
        draft = DraftState()
        chosen_players = rng.sample(provider.players, 5)
        for i, pl in enumerate(chosen_players):
            draft.allied_slots[i].player_slot_id = pl.slot_id
            draft.allied_slots[i].detected_name = pl.name
        n_locked = rng.randint(0, 3)
        n_enemies = rng.randint(0, 4)
        n_bans = rng.randint(0, 10)
        pool = rng.sample(hero_names, n_locked + n_enemies + n_bans)
        locked_slots = rng.sample(range(5), n_locked)
        for k, s_idx in enumerate(locked_slots):
            draft.allied_slots[s_idx].locked_hero = pool[k]
        draft.enemy_heroes = pool[n_locked : n_locked + n_enemies]
        draft.banned_heroes = pool[n_locked + n_enemies :]

        t0 = time.perf_counter()
        plan = engine.build_optimal_squad_plan(draft, top_k_per_player=4)
        timings_ms.append((time.perf_counter() - t0) * 1000.0)
        assert len(plan) == 5

    p95_val = _p95(timings_ms)
    assert p95_val < 25.0, f"RecommendationEngine p95={p95_val:.2f}ms exceeded 25ms SLA"


def test_portrait_matcher_p95_under_20ms(tmp_path: Path) -> None:
    provider = DataProvider(data_dir=tmp_path)
    scanner = ScreenScanner(cache_dir=tmp_path / "cache")
    try:
        matcher: HeroPortraitMatcher = scanner.portrait_matcher
        img = scanner.create_mock_draft_screenshot(
            provider.players,
            side="Radiant",
            locked_heroes_by_slot={0: "Juggernaut", 2: "Axe"},
            hovered_heroes_by_slot={1: "Zeus"},
            enemy_heroes=["Sniper", "Phantom Lancer", "Huskar"],
            banned_heroes=["Pudge"],
        )
        geom = scanner.extract_top_bar_geometry(img)
        assert geom is not None

        # Warmup
        matcher.match_top_bar(img, geom)

        timings_ms = []
        for _ in range(50):
            t0 = time.perf_counter()
            res = matcher.match_top_bar(img, geom)
            timings_ms.append((time.perf_counter() - t0) * 1000.0)
            assert len(res["Radiant"]) == 5 and len(res["Dire"]) == 5

        p95_val = _p95(timings_ms)
        assert p95_val < 20.0, f"HeroPortraitMatcher p95={p95_val:.2f}ms exceeded 20ms SLA"
    finally:
        scanner.close()


def test_steady_state_scan_tick_p95_under_150ms(tmp_path: Path) -> None:
    provider = DataProvider(data_dir=tmp_path)
    scanner = ScreenScanner(cache_dir=tmp_path / "cache")
    try:
        img = scanner.create_mock_draft_screenshot(
            provider.players,
            side="Radiant",
            locked_heroes_by_slot={0: "Juggernaut", 2: "Axe"},
            hovered_heroes_by_slot={3: "Lion"},
            enemy_heroes=["Sniper", "Phantom Lancer", "Huskar"],
            banned_heroes=["Pudge", "Invoker"],
        )
        # Lock roster explicitly as after initial banner OCR tick
        draft = DraftState()
        for i in range(5):
            draft.allied_slots[i].player_slot_id = provider.players[i].slot_id
            draft.allied_slots[i].detected_name = provider.players[i].name
        scanner._roster_locked = True
        scanner._ticks_since_roster_check = 0
        scanner.roster_recheck_interval = 100  # steady-state ticks between periodic re-checks

        timings_ms = []
        for _ in range(25):
            draft, res = scanner.scan_image(img, provider.players, draft, incremental=True)
            timings_ms.append(res.timings.total_tick_ms)
            assert res.timings.full_ocr_ms == 0.0
            assert res.timings.banner_ocr_ms == 0.0

        p95_val = _p95(timings_ms)
        assert p95_val < 150.0, f"Steady-state scan_image p95={p95_val:.2f}ms exceeded 150ms SLA"
    finally:
        scanner.close()


def test_gui_diff_gating_skips_recompute_when_unchanged(tmp_path: Path) -> None:
    from src.gui import DotaDraftAssistantApp

    # Construct lightweight app stub without spawning a visible Tk root window
    app = object.__new__(DotaDraftAssistantApp)
    app.draft_state = DraftState()
    app.live_progress_var = MagicMock()
    app.live_timer_var = MagicMock()
    app.telemetry_var = MagicMock()
    app.scan_status_var = MagicMock()
    app.live_scan_btn = MagicMock()
    app.live_session = MagicMock(is_running=True)
    app.engine = MagicMock()
    app.engine.build_optimal_squad_plan.return_value = []
    app._sync_draft_state_to_ui = MagicMock()
    app._apply_squad_plan_to_ui = MagicMock()

    # Step #2 with draft_changed=False must SKIP engine & UI rebuilds
    res_unchanged = ScanResult(
        success=True,
        detected_side="Radiant",
        draft_changed=False,
        step_index=2,
        elapsed_seconds=1.0,
        remaining_seconds=179.0,
        timings=ScanTimings(portrait_match_ms=10.0, roster_locked=True),
    )
    app._on_live_scan_tick(app.draft_state, res_unchanged)
    app.engine.build_optimal_squad_plan.assert_not_called()
    app._sync_draft_state_to_ui.assert_not_called()
    app._apply_squad_plan_to_ui.assert_not_called()
    app.telemetry_var.set.assert_called_once()

    # Step #3 with draft_changed=True MUST invoke engine & UI rebuilds
    res_changed = ScanResult(
        success=True,
        detected_side="Radiant",
        draft_changed=True,
        step_index=3,
        elapsed_seconds=1.5,
        remaining_seconds=178.5,
        new_events=["Allied Pick: Actual Cannibal locked Juggernaut"],
        timings=ScanTimings(portrait_match_ms=10.0, roster_locked=True),
    )
    app._on_live_scan_tick(app.draft_state, res_changed)
    app.engine.build_optimal_squad_plan.assert_called_once()
    app._sync_draft_state_to_ui.assert_called_once()
    app._apply_squad_plan_to_ui.assert_called_once()
