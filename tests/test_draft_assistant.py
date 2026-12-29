"""
Comprehensive unit and integration tests for the Dota 2 Live Draft Assistant.
"""

import threading
from pathlib import Path
from src.constants import HERO_BY_NAME, LANE_POSITIONS, MAX_MAPPED_PLAYERS
from src.data_provider import DataProvider, parse_steam32_account_id
from src.models import DraftState, MappedPlayer, PlayerHeroStat
from src.recommendation_engine import RecommendationEngine
from src.screen_scanner import (
    LIVE_SCAN_DURATION_SECONDS,
    MAX_LIVE_SCAN_STEPS,
    LiveDraftScanSession,
    OcrWordBox,
    ScanResult,
    ScreenScanner,
)


def test_parse_dotabuff_and_steam_ids() -> None:
    assert parse_steam32_account_id("https://www.dotabuff.com/players/86745912") == 86745912
    assert parse_steam32_account_id("https://www.opendota.com/players/105248644/heroes") == 105248644
    assert parse_steam32_account_id("86745912") == 86745912
    assert parse_steam32_account_id("76561198047011640") == 86745912
    assert parse_steam32_account_id("") is None


def test_startup_check_and_nine_mapped_players(tmp_path: Path) -> None:
    provider = DataProvider(data_dir=tmp_path)
    assert len(provider.players) == MAX_MAPPED_PLAYERS == 9

    expected_ids = [
        69131618,
        41496613,
        132317425,
        41829384,
        99303768,
        41782007,
        43653137,
        101082489,
        36346660,
    ]
    assert [p.account_id for p in provider.players] == expected_ids
    for p, exp_id in zip(provider.players, expected_ids):
        assert f"https://www.dotabuff.com/players/{exp_id}" == p.dotabuff_url_or_id

    res = provider.confirm_startup_up_to_date(check_network=False)
    assert res.up_to_date is True
    assert res.players_configured == 9
    assert res.players_up_to_date == 9
    assert "Nothing to update" in res.status_message
    assert "Legend" in res.status_message
    assert "Turbo" in res.status_message

    engine = RecommendationEngine(provider)
    sections = engine.get_algorithm_guide_sections()
    assert len(sections) == 5
    assert "30%" in sections[0][1] and "25%" in sections[0][1] and "20%" in sections[0][1]


def test_jeremytodd1_strict_active_patch_small_hero_pool_no_meepo_or_zeus(tmp_path: Path) -> None:
    provider = DataProvider(data_dir=tmp_path)
    engine = RecommendationEngine(provider)

    jeremy = next(p for p in provider.players if p.account_id == 36346660)
    assert jeremy.name == "jeremytodd1"

    # Verify outdated all-time Meepo and 0-win Zeus are NOT in jeremytodd1's pool
    assert "Meepo" not in jeremy.hero_stats
    assert "Zeus" not in jeremy.hero_stats
    assert set(jeremy.hero_stats.keys()) == {
        "Huskar",
        "Sniper",
        "Viper",
        "Magnus",
        "Skywrath Mage",
        "Drow Ranger",
        "Dawnbreaker",
        "Medusa",
    }

    draft = DraftState()
    for pos in (1, 2, 3, 4, 5):
        recs = engine.recommend_for_player_and_position(draft, jeremy, position=pos, top_k=5)
        rec_names = [r.hero_name for r in recs]
        assert "Meepo" not in rec_names
        assert "Zeus" not in rec_names
        # Every recommended hero must come strictly from jeremytodd1's true 8-hero comfort pool
        for h_name in rec_names:
            assert h_name in jeremy.hero_stats


def test_banned_hero_list_and_match_bans_excluded(tmp_path: Path) -> None:
    provider = DataProvider(data_dir=tmp_path)
    engine = RecommendationEngine(provider)

    jeremy = next(p for p in provider.players if p.account_id == 36346660)
    draft = DraftState()

    # Initially Sniper is recommended for jeremytodd1 in Pos 2
    initial_recs = [r.hero_name for r in engine.recommend_for_player_and_position(draft, jeremy, position=2, top_k=5)]
    assert "Sniper" in initial_recs
    assert "Huskar" in initial_recs

    # Add Sniper to the persistent Banned Hero List and Huskar to match bans
    assert provider.add_banned_hero("Sniper") is True
    assert "Sniper" in provider.banned_heroes
    draft.banned_heroes.append("Huskar")

    filtered_recs = [r.hero_name for r in engine.recommend_for_player_and_position(draft, jeremy, position=2, top_k=5)]
    assert "Sniper" not in filtered_recs
    assert "Huskar" not in filtered_recs

    # Removing Sniper from the persistent Ban List restores it
    assert provider.remove_banned_hero("Sniper") is True
    restored_recs = [r.hero_name for r in engine.recommend_for_player_and_position(draft, jeremy, position=2, top_k=5)]
    assert "Sniper" in restored_recs


def test_needed_lane_positions_inference(tmp_path: Path) -> None:
    provider = DataProvider(data_dir=tmp_path)
    engine = RecommendationEngine(provider)

    draft = DraftState()
    draft.allied_slots[0].locked_hero = "Juggernaut"
    draft.allied_slots[2].locked_hero = "Axe"

    needed = engine.get_still_needed_positions(draft)
    assert needed == [2, 4, 5]


def test_recommendation_factors_comfort_synergy_counter_and_meta(tmp_path: Path) -> None:
    provider = DataProvider(data_dir=tmp_path)
    engine = RecommendationEngine(provider)

    custom_player = MappedPlayer(
        slot_id=4,
        name="SkyMaster",
        preferred_roles=[4],
        hero_stats={
            "Skywrath Mage": PlayerHeroStat(
                hero_name="Skywrath Mage",
                games=18,
                wins=13,
                patch_games=18,
                patch_wins=13,
            )
        },
    )

    draft = DraftState()
    draft.allied_slots[0].locked_hero = "Legion Commander"
    draft.allied_slots[0].assigned_position = 3

    recs = engine.recommend_for_player_and_position(
        draft_state=draft,
        player=custom_player,
        position=4,
        top_k=5,
    )
    assert len(recs) > 0
    assert recs[0].hero_name == "Skywrath Mage"
    joined_reasons = " ".join(recs[0].reasons)
    assert "SkyMaster" in joined_reasons
    assert "Legion Commander" in joined_reasons


def test_optimal_squad_assignment_unique_lanes_and_heroes(tmp_path: Path) -> None:
    provider = DataProvider(data_dir=tmp_path)
    engine = RecommendationEngine(provider)

    draft = DraftState()
    for i in range(5):
        draft.allied_slots[i].player_slot_id = provider.players[i].slot_id
        draft.allied_slots[i].detected_name = provider.players[i].name

    draft.allied_slots[0].locked_hero = "Juggernaut"
    draft.allied_slots[0].assigned_position = 1

    squad_plan = engine.build_optimal_squad_plan(draft, top_k_per_player=3)
    assert len(squad_plan) == 5

    assigned_positions = [s.recommended_position for s in squad_plan]
    assert sorted(assigned_positions) == [1, 2, 3, 4, 5]

    top_heroes = [
        s.top_recommendations[0].hero_name
        for s in squad_plan
        if not s.is_locked and s.top_recommendations
    ]
    assert len(top_heroes) == 4
    assert len(set(top_heroes)) == 4


def test_screen_scanner_fuzzy_matching_and_ocr_with_bans(tmp_path: Path) -> None:
    provider = DataProvider(data_dir=tmp_path)
    scanner = ScreenScanner(cache_dir=tmp_path / "cache")

    monitors = scanner.get_monitors()
    assert len(monitors) >= 1
    assert monitors[0].width > 0 and monitors[0].height > 0

    matched = scanner.match_player_name("Bubbles", provider.players)
    assert matched is not None
    assert matched[0].slot_id == 2

    matched_alias = scanner.match_player_name("Dominos Delivery", provider.players)
    assert matched_alias is not None
    assert matched_alias[0].slot_id == 5

    assert scanner.match_hero_name("Juggernaut") == "Juggernaut"
    assert scanner.match_hero_name("shaman") == "Shadow Shaman"
    assert scanner.match_hero_name("jugg") == "Juggernaut"
    assert scanner.match_hero_name("Phantom L") == "Phantom Lancer"

    mock_img = scanner.create_mock_draft_screenshot(
        mapped_players=provider.players,
        side="Radiant",
        locked_heroes_by_slot={0: "Juggernaut", 2: "Axe"},
        enemy_heroes=["Sniper", "Phantom Lancer", "Huskar"],
        banned_heroes=["Pudge"],
    )
    updated_draft, scan_res = scanner.scan_image(mock_img, provider.players, DraftState())
    assert scan_res.success is True
    assert scan_res.detected_side == "Radiant"
    assert len(scan_res.matched_players) == 5
    assert updated_draft.allied_slots[0].locked_hero == "Juggernaut"
    assert updated_draft.allied_slots[2].locked_hero == "Axe"
    assert "Sniper" in updated_draft.enemy_heroes
    assert "Huskar" in updated_draft.enemy_heroes
    assert "Pudge" in updated_draft.banned_heroes


def test_continuous_live_scan_session_updates_recommendations_progressively(tmp_path: Path) -> None:
    provider = DataProvider(data_dir=tmp_path)
    scanner = ScreenScanner(cache_dir=tmp_path / "cache")
    engine = RecommendationEngine(provider)

    default_session = LiveDraftScanSession(scanner=scanner)
    assert default_session.duration_seconds == LIVE_SCAN_DURATION_SECONDS == 180.0
    assert default_session.max_steps == MAX_LIVE_SCAN_STEPS

    draft = DraftState()
    stages = [
        {"locked": {}, "hover": {0: "Juggernaut"}, "enemies": ["Sniper"]},
        {"locked": {0: "Juggernaut"}, "hover": {}, "enemies": ["Sniper", "Phantom Lancer"]},
        {"locked": {0: "Juggernaut", 2: "Axe"}, "hover": {}, "enemies": ["Sniper", "Phantom Lancer", "Huskar"]},
    ]

    needed_history = []
    done = threading.Event()

    def on_tick(updated_draft: DraftState, _res: ScanResult) -> None:
        needed_history.append(engine.get_still_needed_positions(updated_draft))

    session = LiveDraftScanSession(
        scanner=scanner,
        duration_seconds=180.0,
        interval_seconds=0.05,
        max_steps=3,
    )
    session.start(
        mapped_players=provider.players,
        get_draft_state=lambda: draft,
        on_tick=on_tick,
        on_complete=lambda _msg: done.set(),
        frame_provider=lambda step, _el: scanner.create_mock_draft_screenshot(
            mapped_players=provider.players,
            side="Radiant",
            locked_heroes_by_slot=stages[step - 1]["locked"],
            hovered_heroes_by_slot=stages[step - 1]["hover"],
            enemy_heroes=stages[step - 1]["enemies"],
        ),
    )
    assert done.wait(timeout=20.0)
    assert len(needed_history) == 3
    assert needed_history[0] == [1, 2, 3, 4, 5]
    assert needed_history[1] == [2, 3, 4, 5]
    assert needed_history[2] == [2, 4, 5]


def test_real_draft_banner_guild_tags_truncation_and_slot_alignment(tmp_path: Path) -> None:
    """Verifies that real Dota 2 top-bar player names with guild tags ([AOM], IAOMJ),
    in-game truncation (Dominos Deliv...), and alternate Steam names (Gorter Kombat / Corter Kombat)
    map to their exact geometric slots (Slots 1..5) with zero duplicate/stale player slots."""
    provider = DataProvider(data_dir=tmp_path)
    scanner = ScreenScanner(cache_dir=tmp_path / "cache")

    # Verify individual name matching for all 5 players from the real screenshot
    m1 = scanner.match_player_name("KAAAAHN![AOM]", provider.players)
    assert m1 is not None and m1[0].name == "KAAAAHN!"

    m1_ocr = scanner.match_player_name("KAAMHN!IAO'.'", provider.players)
    assert m1_ocr is not None and m1_ocr[0].name == "KAAAAHN!"

    m2 = scanner.match_player_name("jeremytodd1[A...", provider.players)
    assert m2 is not None and m2[0].name == "jeremytodd1"

    m2_ocr = scanner.match_player_name("jeremytoddt", provider.players)
    assert m2_ocr is not None and m2_ocr[0].name == "jeremytodd1"

    m3 = scanner.match_player_name("Actual Cannibal", provider.players)
    assert m3 is not None and m3[0].name == "Actual Cannibal"

    m4 = scanner.match_player_name("Dominos Deliv...", provider.players)
    assert m4 is not None and m4[0].name == "Dominos Delivery Service"

    m5 = scanner.match_player_name("Gorter Kombat...", provider.players)
    assert m5 is not None and m5[0].name == "Gorterlicious"

    m5_ocr = scanner.match_player_name("Corter Kombat", provider.players)
    assert m5_ocr is not None and m5_ocr[0].name == "Gorterlicious"

    # Simulate pre-populated DraftState with stale/duplicate defaults (e.g. Actual Cannibal in Slot 2 & 4, Rand McNally in Slot 3)
    draft = DraftState()
    draft.allied_slots[0].player_slot_id = 7
    draft.allied_slots[1].player_slot_id = 1
    draft.allied_slots[2].player_slot_id = 8
    draft.allied_slots[3].player_slot_id = 1
    draft.allied_slots[4].player_slot_id = 5

    boxes = [
        OcrWordBox(text="KAAAAHN![AOM]", x_norm=0.076, y_norm=0.08, w_norm=0.065, h_norm=0.02),
        OcrWordBox(text="jeremytodd1[A...", x_norm=0.149, y_norm=0.08, w_norm=0.065, h_norm=0.02),
        OcrWordBox(text="Actual Cannibal", x_norm=0.225, y_norm=0.08, w_norm=0.065, h_norm=0.02),
        OcrWordBox(text="Dominos Deliv...", x_norm=0.301, y_norm=0.08, w_norm=0.065, h_norm=0.02),
        OcrWordBox(text="Gorter Kombat...", x_norm=0.377, y_norm=0.08, w_norm=0.065, h_norm=0.02),
        OcrWordBox(text="CHOOSE YOUR HERO", x_norm=0.43, y_norm=0.36, w_norm=0.18, h_norm=0.03),
        # Noise inside the hero selection grid (y_norm=0.55) should NOT lock in Morphling
        OcrWordBox(text="Morphling", x_norm=0.18, y_norm=0.55, w_norm=0.06, h_norm=0.02),
    ]

    updated_draft, res = scanner.analyze_ocr_boxes(boxes, provider.players, current_draft=draft)
    assert len(res.matched_players) == 5
    assert updated_draft.team_side == "Radiant"
    assert [s.detected_name for s in updated_draft.allied_slots] == [
        "KAAAAHN!",
        "jeremytodd1",
        "Actual Cannibal",
        "Dominos Delivery Service",
        "Gorterlicious",
    ]
    assert [s.player_slot_id for s in updated_draft.allied_slots] == [7, 9, 1, 5, 4]
    assert updated_draft.locked_allied_heroes() == []

    # Verify Dire side isolated cell detection (KAAAAHN!, jeremytodd1, Actual Cannibal, Dominos De..., Gorter Kom...)
    dire_boxes = [
        OcrWordBox(
            text="KAAAAHN![A...",
            x_norm=0.580,
            y_norm=0.08,
            w_norm=0.065,
            h_norm=0.02,
            slot_index=0,
            slot_side="Dire",
            is_banner_slot=True,
        ),
        OcrWordBox(
            text="jeremytoddl",
            x_norm=0.652,
            y_norm=0.08,
            w_norm=0.065,
            h_norm=0.02,
            slot_index=1,
            slot_side="Dire",
            is_banner_slot=True,
        ),
        OcrWordBox(
            text="Actual Cann...",
            x_norm=0.725,
            y_norm=0.08,
            w_norm=0.065,
            h_norm=0.02,
            slot_index=2,
            slot_side="Dire",
            is_banner_slot=True,
        ),
        OcrWordBox(
            text="Dominos De...",
            x_norm=0.798,
            y_norm=0.08,
            w_norm=0.065,
            h_norm=0.02,
            slot_index=3,
            slot_side="Dire",
            is_banner_slot=True,
        ),
        OcrWordBox(
            text="Gorter Kom...",
            x_norm=0.870,
            y_norm=0.08,
            w_norm=0.065,
            h_norm=0.02,
            slot_index=4,
            slot_side="Dire",
            is_banner_slot=True,
        ),
        # Non-banner noise should be ignored when banner slot boxes are present
        OcrWordBox(text="PATTY", x_norm=0.66, y_norm=0.22, w_norm=0.05, h_norm=0.02),
        OcrWordBox(text="Snapfire", x_norm=0.58, y_norm=0.20, w_norm=0.06, h_norm=0.02),
        OcrWordBox(text="Tidehunter", x_norm=0.72, y_norm=0.20, w_norm=0.06, h_norm=0.02),
    ]
    dire_draft, dire_res = scanner.analyze_ocr_boxes(dire_boxes, provider.players, current_draft=DraftState())
    assert dire_draft.team_side == "Dire"
    assert len(dire_res.matched_players) == 5
    assert [s.detected_name for s in dire_draft.allied_slots] == [
        "KAAAAHN!",
        "jeremytodd1",
        "Actual Cannibal",
        "Dominos Delivery Service",
        "Gorterlicious",
    ]
    assert [s.player_slot_id for s in dire_draft.allied_slots] == [7, 9, 1, 5, 4]
    assert dire_draft.locked_allied_heroes() == []


def test_tarvish_alias_and_thin_patch_pool_blending(tmp_path: Path) -> None:
    from src.data_provider import blend_thin_active_patch_pool

    provider = DataProvider(data_dir=tmp_path)
    scanner = ScreenScanner(cache_dir=tmp_path / "cache")
    try:
        m = scanner.match_player_name("Tarvish [AOM]", provider.players)
        assert m is not None
        assert m[0].account_id == 69131618
        assert m[0].slot_id == 1

        # Thin active-patch pool (1 hero, 2 games) softly blends prior-patch heroes
        thin_active = {
            "Witch Doctor": PlayerHeroStat("Witch Doctor", games=2, wins=1, patch_games=2, patch_wins=1)
        }
        prior = {
            "Witch Doctor": PlayerHeroStat("Witch Doctor", games=36, wins=21, patch_games=36, patch_wins=21),
            "Shadow Shaman": PlayerHeroStat("Shadow Shaman", games=18, wins=9, patch_games=18, patch_wins=9),
            "Lion": PlayerHeroStat("Lion", games=12, wins=5, patch_games=12, patch_wins=5),
        }
        blended = blend_thin_active_patch_pool(thin_active, prior)
        assert "Witch Doctor" in blended and blended["Witch Doctor"].patch_games == 2
        assert "Shadow Shaman" in blended and blended["Shadow Shaman"].patch_games == 6
        assert "Lion" in blended and blended["Lion"].patch_games == 5

        # Rich active-patch pool (>=8 games AND >=3 heroes) stays strictly untouched
        rich_active = {
            "Huskar": PlayerHeroStat("Huskar", games=10, wins=6, patch_games=10, patch_wins=6),
            "Sniper": PlayerHeroStat("Sniper", games=8, wins=5, patch_games=8, patch_wins=5),
            "Viper": PlayerHeroStat("Viper", games=6, wins=4, patch_games=6, patch_wins=4),
        }
        kept = blend_thin_active_patch_pool(rich_active, prior)
        assert set(kept.keys()) == {"Huskar", "Sniper", "Viper"}
    finally:
        scanner.close()


