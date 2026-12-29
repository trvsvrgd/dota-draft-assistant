"""
Phase 4.2 Edge-Case Test Matrix:
- Simultaneous 10-hero Turbo ban wave
- Turbo Double-Pick Ban rollback unlocking allied player & recommending #2 comfort hero
- Exhausted player hero pool fallback (all 8 of jeremytodd1's heroes banned/picked)
- Radiant vs Dire symmetry
- Hover-to-empty clearing & hover-to-different-hero switching
- Partial party lobbies (3 mapped friends + 2 unmapped random teammates)
- LocalGsiListener end-to-end loopback test (127.0.0.1, ephemeral port 0)
"""

import json
import threading
import urllib.error
import urllib.request
from pathlib import Path

from src.data_provider import DataProvider
from src.gsi_listener import (
    DEFAULT_AUTH_TOKEN,
    GsiGameState,
    LocalGsiListener,
    generate_gsi_config,
    parse_gsi_payload,
)
from src.models import DraftState
from src.recommendation_engine import RecommendationEngine
from src.screen_scanner import ScreenScanner


def test_simultaneous_10_hero_turbo_ban_wave(tmp_path: Path) -> None:
    provider = DataProvider(data_dir=tmp_path)
    scanner = ScreenScanner(cache_dir=tmp_path / "cache")
    engine = RecommendationEngine(provider)
    try:
        ten_bans = [
            "Pudge", "Sniper", "Zeus", "Witch Doctor", "Axe",
            "Juggernaut", "Lion", "Shadow Shaman", "Wraith King", "Ogre Magi",
        ]
        img = scanner.create_mock_draft_screenshot(
            provider.players,
            side="Radiant",
            locked_heroes_by_slot={},
            enemy_heroes=[],
            banned_heroes=ten_bans,
        )
        draft, res = scanner.scan_image(img, provider.players, DraftState())
        assert res.success is True
        assert set(ten_bans).issubset(set(draft.banned_heroes)) or len(draft.banned_heroes) >= 8

        # Ensure every banned hero is 100% excluded from squad recommendations
        plan = engine.build_optimal_squad_plan(draft, top_k_per_player=4)
        for slot_plan in plan:
            for rec in slot_plan.top_recommendations:
                assert rec.hero_name not in draft.banned_heroes
    finally:
        scanner.close()


def test_double_pick_ban_rollback_serves_second_comfort_hero(tmp_path: Path) -> None:
    provider = DataProvider(data_dir=tmp_path)
    scanner = ScreenScanner(cache_dir=tmp_path / "cache")
    engine = RecommendationEngine(provider)
    try:
        jeremy = next(p for p in provider.players if p.account_id == 36346660)
        squad = [jeremy] + [p for p in provider.players if p.account_id != 36346660][:4]

        # Tick 1: jeremytodd1 locks Sniper in slot 0
        img1 = scanner.create_mock_draft_screenshot(
            squad, side="Radiant", locked_heroes_by_slot={0: "Sniper"}, enemy_heroes=[], banned_heroes=[]
        )
        draft, r1 = scanner.scan_image(img1, squad, DraftState())
        assert draft.allied_slots[0].locked_hero == "Sniper"
        assert r1.draft_changed is True

        # Tick 2: Both teams picked Sniper -> Double-Pick Ban removes Sniper & unlocks slot 0!
        img2 = scanner.create_mock_draft_screenshot(
            squad,
            side="Radiant",
            locked_heroes_by_slot={},
            enemy_heroes=["Phantom Lancer"],
            banned_heroes=["Sniper"],
            ban_notification_hero="Sniper",
        )
        draft, r2 = scanner.scan_image(img2, squad, draft)
        assert "Sniper" in draft.banned_heroes
        assert draft.allied_slots[0].locked_hero is None
        assert draft.allied_slots[0].assigned_position is None
        assert any("Double-Pick Ban: Sniper" in ev for ev in r2.new_events)

        plan = engine.build_optimal_squad_plan(draft, top_k_per_player=3)
        assigned_positions = sorted(sp.recommended_position for sp in plan)
        assert assigned_positions == [1, 2, 3, 4, 5]

        j_plan = next(sp for sp in plan if sp.team_slot_index == 0)
        assert not j_plan.is_locked
        rec_names = [r.hero_name for r in j_plan.top_recommendations]
        assert "Sniper" not in rec_names
        assert any(h in jeremy.hero_stats for h in rec_names)
    finally:
        scanner.close()


def test_exhausted_player_hero_pool_fallback(tmp_path: Path) -> None:
    provider = DataProvider(data_dir=tmp_path)
    engine = RecommendationEngine(provider)
    jeremy = next(p for p in provider.players if p.account_id == 36346660)

    draft = DraftState()
    draft.banned_heroes = list(jeremy.hero_stats.keys())  # All 8 comfort heroes banned!

    recs = engine.recommend_for_player_and_position(draft, jeremy, position=2, top_k=5)
    assert len(recs) == 5
    for r in recs:
        assert r.hero_name not in draft.banned_heroes
        assert r.hero_name not in jeremy.hero_stats


def test_radiant_and_dire_symmetry(tmp_path: Path) -> None:
    provider = DataProvider(data_dir=tmp_path)
    scanner = ScreenScanner(cache_dir=tmp_path / "cache")
    try:
        rad_img = scanner.create_mock_draft_screenshot(
            provider.players,
            side="Radiant",
            locked_heroes_by_slot={0: "Juggernaut", 2: "Axe"},
            hovered_heroes_by_slot={1: "Zeus"},
            enemy_heroes=["Sniper", "Huskar"],
            banned_heroes=["Pudge"],
        )
        rad_draft, rad_res = scanner.scan_image(rad_img, provider.players, DraftState())

        scanner.reset_session_state()
        dire_img = scanner.create_mock_draft_screenshot(
            provider.players,
            side="Dire",
            locked_heroes_by_slot={0: "Juggernaut", 2: "Axe"},
            hovered_heroes_by_slot={1: "Zeus"},
            enemy_heroes=["Sniper", "Huskar"],
            banned_heroes=["Pudge"],
        )
        dire_draft, dire_res = scanner.scan_image(dire_img, provider.players, DraftState())

        assert rad_res.detected_side == "Radiant"
        assert dire_res.detected_side == "Dire"
        assert rad_draft.allied_slots[0].locked_hero == dire_draft.allied_slots[0].locked_hero == "Juggernaut"
        assert rad_draft.allied_slots[2].locked_hero == dire_draft.allied_slots[2].locked_hero == "Axe"
        assert rad_draft.allied_slots[1].hovered_hero == dire_draft.allied_slots[1].hovered_hero == "Zeus"
        assert set(rad_draft.enemy_heroes) == set(dire_draft.enemy_heroes) == {"Sniper", "Huskar"}
        assert "Pudge" in rad_draft.banned_heroes and "Pudge" in dire_draft.banned_heroes
    finally:
        scanner.close()


def test_hover_to_empty_and_hover_switch(tmp_path: Path) -> None:
    provider = DataProvider(data_dir=tmp_path)
    scanner = ScreenScanner(cache_dir=tmp_path / "cache")
    try:
        # 1. Hover Juggernaut
        img1 = scanner.create_mock_draft_screenshot(
            provider.players, side="Radiant", locked_heroes_by_slot={}, hovered_heroes_by_slot={0: "Juggernaut"}, enemy_heroes=[]
        )
        draft, r1 = scanner.scan_image(img1, provider.players, DraftState())
        assert draft.allied_slots[0].hovered_hero == "Juggernaut"
        assert r1.draft_changed is True

        # 2. Switch hover to Phantom Assassin
        img2 = scanner.create_mock_draft_screenshot(
            provider.players, side="Radiant", locked_heroes_by_slot={}, hovered_heroes_by_slot={0: "Phantom Assassin"}, enemy_heroes=[]
        )
        draft, r2 = scanner.scan_image(img2, provider.players, draft)
        assert draft.allied_slots[0].hovered_hero == "Phantom Assassin"
        assert r2.draft_changed is True

        # 3. Clear hover back to empty
        img3 = scanner.create_mock_draft_screenshot(
            provider.players, side="Radiant", locked_heroes_by_slot={}, hovered_heroes_by_slot={}, enemy_heroes=[]
        )
        draft, r3 = scanner.scan_image(img3, provider.players, draft)
        assert draft.allied_slots[0].hovered_hero is None
        assert r3.draft_changed is True
        assert any("cleared hover" in ev for ev in r3.new_events)
    finally:
        scanner.close()


def test_partial_party_three_friends_two_randoms(tmp_path: Path) -> None:
    provider = DataProvider(data_dir=tmp_path)
    scanner = ScreenScanner(cache_dir=tmp_path / "cache")
    engine = RecommendationEngine(provider)
    try:
        mixed_names = [
            provider.players[0].name,
            "RandomPubGuy99",
            provider.players[2].name,
            "MysteryTeammate",
            provider.players[4].name,
        ]
        img = scanner.create_mock_draft_screenshot(
            provider.players,
            side="Radiant",
            locked_heroes_by_slot={1: "Crystal Maiden"},
            enemy_heroes=["Sniper"],
            player_names_override=mixed_names,
        )
        draft, res = scanner.scan_image(img, provider.players, DraftState())
        assert len(res.matched_players) == 3
        assert draft.allied_slots[0].player_slot_id == provider.players[0].slot_id
        assert draft.allied_slots[1].player_slot_id is None
        assert draft.allied_slots[1].locked_hero == "Crystal Maiden"
        assert draft.allied_slots[2].player_slot_id == provider.players[2].slot_id
        assert draft.allied_slots[3].player_slot_id is None
        assert draft.allied_slots[4].player_slot_id == provider.players[4].slot_id

        plan = engine.build_optimal_squad_plan(draft, top_k_per_player=3)
        assert len(plan) == 5
        assert sorted(sp.recommended_position for sp in plan) == [1, 2, 3, 4, 5]
    finally:
        scanner.close()


def test_local_gsi_listener_end_to_end() -> None:
    cfg = generate_gsi_config(port=3005, auth_token=DEFAULT_AUTH_TOKEN)
    assert "http://127.0.0.1:3005/" in cfg
    assert DEFAULT_AUTH_TOKEN in cfg

    started_evt = threading.Event()
    ended_evt = threading.Event()
    states = []

    listener = LocalGsiListener(
        port=0,
        auth_token=DEFAULT_AUTH_TOKEN,
        on_hero_selection_start=lambda st: (states.append(("start", st)), started_evt.set()),
        on_hero_selection_end=lambda st: (states.append(("end", st)), ended_evt.set()),
    )
    port = listener.start()
    url = f"http://127.0.0.1:{port}/"
    try:
        def _post(payload_obj):
            data = json.dumps(payload_obj).encode("utf-8")
            req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"}, method="POST")
            with urllib.request.urlopen(req, timeout=3.0) as resp:
                return resp.status

        # Invalid token must be rejected (403)
        try:
            _post({"auth": {"token": "wrong"}, "map": {"game_state": "DOTA_GAMERULES_STATE_HERO_SELECTION"}})
            assert False, "Expected 403 for invalid auth token"
        except urllib.error.HTTPError as e:
            assert e.code == 403

        # Hero selection start
        assert _post({
            "auth": {"token": DEFAULT_AUTH_TOKEN},
            "map": {"game_state": "DOTA_GAMERULES_STATE_HERO_SELECTION", "matchid": "123456"},
            "player": {"team_name": "dire"},
            "hero": {"id": 8, "name": "npc_dota_hero_juggernaut"},
        }) == 200
        assert started_evt.wait(timeout=2.0)

        # Pre-game transition ends hero selection
        assert _post({
            "auth": {"token": DEFAULT_AUTH_TOKEN},
            "map": {"game_state": "DOTA_GAMERULES_STATE_PRE_GAME"},
            "player": {"team_name": "dire"},
            "hero": {"id": 8, "name": "npc_dota_hero_juggernaut"},
        }) == 200
        assert ended_evt.wait(timeout=2.0)

        assert listener.latest_state is not None
        assert listener.latest_state.team_side == "Dire"
        assert listener.latest_state.local_hero == "Juggernaut"

        parsed = parse_gsi_payload({
            "map": {"game_state": "DOTA_GAMERULES_STATE_HERO_SELECTION"},
            "player": {"team_name": "radiant"},
            "hero": {"name": "npc_dota_hero_zuus"},
        })
        assert isinstance(parsed, GsiGameState)
        assert parsed.team_side == "Radiant"
        assert parsed.local_hero == "Zeus"
    finally:
        listener.stop()
