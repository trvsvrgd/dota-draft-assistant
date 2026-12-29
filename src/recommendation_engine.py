"""
Recommendation Engine for the Dota 2 Live Draft Assistant.
Computes hero & lane position recommendations for the mapped players based on:
1. Needed lane positions (Pos 1..5)
2. Player hero comfort from Dotabuff / OpenDota Active-Patch Turbo data (strictly enforcing each player's true hero pool)
3. Team synergy, composition balance, lane partner pairing, and enemy counters
4. Active patch Legend-tier Turbo win rates
5. Full exclusion of Banned Heroes (both the persistent Banned Hero List and live match bans)
"""

import math
from typing import Dict, List, Optional, Set, Tuple

import numpy as np
from scipy.optimize import linear_sum_assignment

from src.constants import (
    HERO_BY_NAME,
    HERO_COUNTERS,
    HERO_DATABASE,
    HERO_PAIR_SYNERGIES,
    LANE_POSITIONS,
)
from src.data_provider import DataProvider
from src.models import (
    DraftState,
    HeroRecommendation,
    MappedPlayer,
    SquadSlotAssignment,
    TeamSlot,
)


class RecommendationEngine:
    """Scores and ranks hero picks and assigns optimal lane roles across detected teammates."""

    # Scoring weights (Total = 100 pts max scale)
    WEIGHT_LANE_FIT = 25.0
    WEIGHT_PLAYER_COMFORT = 30.0
    WEIGHT_SYNERGY_COMPLEMENT = 25.0
    WEIGHT_PATCH_META_WR = 20.0

    def __init__(self, data_provider: DataProvider) -> None:
        self.data_provider = data_provider

    @classmethod
    def get_algorithm_guide_sections(cls) -> List[Tuple[str, str]]:
        """Returns structured documentation of the 4-factor weighted recommendation algorithm
        for display inside the application UI."""
        return [
            (
                "Master Composite Score Formula (0 - 100 Points) & Ban Filtering",
                (
                    "1. Ban & Availability Filter: Any hero in the Persistent Banned Hero List, live match bans,\n"
                    "   enemy picks, or locked allied picks is 100% excluded before scoring.\n"
                    "2. Strict Player Hero Pool Enforcement: For your 9 mapped players, candidate picks are strictly\n"
                    "   drawn from heroes that player actually plays in Active-Patch Turbo (>=3% of their patch games\n"
                    "   and >=2 games with >=1 win), eliminating outdated all-time heroes or 1-game flukes.\n\n"
                    "  Total Score = (30% [0.30] × Player Comfort) + (25% [0.25] × Lane Position Fit)\n"
                    "              + (25% [0.25] × Team Complement & Counters) + (20% [0.20] × Active Patch Legend Turbo WR)"
                ),
            ),
            (
                "1. Player Hero Comfort — 30% Weight (Active-Patch Turbo History Only)",
                (
                    "Measures how well and how often that specific mapped player plays the hero in the ACTIVE PATCH in Turbo:\n"
                    "• Strict Active-Patch Pool Pruning: Discards 0-game or <3% pick-share noise from old patches.\n"
                    "• Bayesian Confidence Smoothing prevents 2-game 100% WR flukes from beating 50-game signature heroes:\n"
                    "    - Active Patch Turbo Smoothed WR = (patch_wins + 2.0) / (patch_games + 4.0) × 100\n"
                    "• Experience Volume Factor: min(1.0, ln(1 + patch_games) / ln(25)) → scales up to 38 pts.\n"
                    "• Win Rate Factor: ((Smoothed WR - 40%) / 25%) → scales up to 24 pts between 40% and 65% WR.\n"
                    "• Role Alignment Bonus: +8 pts if the target lane position is in the player's preferred roles."
                ),
            ),
            (
                "2. Needed Lane Position & Optimal Squad Assignment — 25% Weight",
                (
                    "Ensures all 5 Dota 2 lane roles (Pos 1 Safe, Pos 2 Mid, Pos 3 Offlane, Pos 4 Soft Sup, Pos 5 Hard Sup) are filled:\n"
                    "• Locked Role Inference: Automatically infers which positions are already taken by locked allied heroes.\n"
                    "• Viability Filter: Excludes heroes with < 0.30 positional viability for the open lane.\n"
                    "• Sub-Score: Hero Role Fit Weight (0.30..1.00) × 100.\n"
                    "• Squad-Wide Hungarian Assignment (scipy.optimize.linear_sum_assignment): Simultaneously assigns every\n"
                    "  unpicked mapped friend on your team to the remaining needed lane position that maximizes the total\n"
                    "  squad score based on their actual comfort pool, while reserving top hero recommendations."
                ),
            ),
            (
                "3. Team Complement, Pair Synergies & Enemy Counters — 25% Weight",
                (
                    "Starts from a neutral 50/100 baseline and applies additive composition & matchup modifiers:\n"
                    "• Explicit Hero Pair Combos (+11 to +17 pts): High-impact duo combos with locked/hovered allies\n"
                    "  (e.g., Chronosphere + Death Ward/Cataclysm, Empower + PA/Jugg, Duel + Mystic Flare/Ice Blast, Drow + Venge).\n"
                    "• Missing Team Composition Needs:\n"
                    "    - No Reliable Stun/Disable on team ('stun'):       +12.0 pts (+6.0 pts if only 1 stun)\n"
                    "    - No Teamfight Initiation ('init'):                +10.0 pts\n"
                    "    - No Frontline / Tank ('frontline'):               +11.0 pts\n"
                    "    - No Tower Push / Wave Clear ('push', key in Turbo): +9.0 pts\n"
                    "    - No Defensive Save / Sustain ('save'):            +7.5 pts\n"
                    "    - Physical vs. Magic Damage Balance:               +8.0 pts when balancing a 1-dimensional draft\n"
                    "• Lane Partner Ranged + Melee Pairing (+6.5 pts): Rewards Melee + Ranged balance in Pos 1+5 and Pos 3+4.\n"
                    "• Enemy Counter-Pick Advantage (+10 to +15 pts / -9 pts if countered): Direct kit counters against\n"
                    "  detected enemy picks (e.g., Axe/Earthshaker vs PL, AA/Necro vs Huskar, Spectre/Bara vs Sniper)."
                ),
            ),
            (
                "4. Active Patch Legend-Tier Turbo Win Rate — 20% Weight",
                (
                    "Anchors recommendations to what actually wins in the current patch at Legend Tier (Rank Tier 5) in Turbo:\n"
                    "• Linearly maps Legend Turbo Win Rate around a 50.0% baseline:\n"
                    "    Meta Sub-Score = clamp(55.0 + (Legend_Turbo_WR - 50.0) × 7.0, 5.0, 100.0)\n"
                    "• Examples:\n"
                    "    - 55.8% WR hero → 95.6 / 100 sub-score (contributes 19.1 / 20 pts)\n"
                    "    - 50.0% WR hero → 55.0 / 100 sub-score (contributes 11.0 / 20 pts)\n"
                    "    - 47.0% WR hero → 34.0 / 100 sub-score (contributes  6.8 / 20 pts)"
                ),
            ),
        ]

    def infer_missing_locked_positions(self, draft_state: DraftState) -> Dict[int, int]:
        """For any allied slot that has a locked hero but no explicit position assigned,
        infers the best unique lane position (1..5) so remaining needed positions are accurate."""
        assigned: Dict[int, int] = {}
        used_positions: Set[int] = set()

        for slot in draft_state.allied_slots:
            if slot.assigned_position in (1, 2, 3, 4, 5) and slot.locked_hero:
                assigned[slot.slot_index] = slot.assigned_position
                used_positions.add(slot.assigned_position)

        unlocked_slots_with_hero = [
            s for s in draft_state.allied_slots
            if s.locked_hero and s.slot_index not in assigned
        ]
        for slot in unlocked_slots_with_hero:
            hero = HERO_BY_NAME.get(slot.locked_hero or "")
            if not hero:
                continue
            roles: Dict[int, float] = hero.get("roles", {})
            best_pos = None
            best_weight = -1.0
            for pos in (1, 2, 3, 4, 5):
                if pos in used_positions:
                    continue
                w = roles.get(pos, 0.0)
                if w > best_weight:
                    best_weight = w
                    best_pos = pos
            if best_pos is not None:
                assigned[slot.slot_index] = best_pos
                used_positions.add(best_pos)

        return assigned

    def get_still_needed_positions(self, draft_state: DraftState) -> List[int]:
        """Returns the list of lane positions (1..5) still needed by the team."""
        inferred = self.infer_missing_locked_positions(draft_state)
        filled = set(inferred.values())
        for slot in draft_state.allied_slots:
            if slot.assigned_position in (1, 2, 3, 4, 5) and slot.locked_hero:
                filled.add(slot.assigned_position)
        return [pos for pos in (1, 2, 3, 4, 5) if pos not in filled]

    def _score_player_comfort(
        self,
        hero_name: str,
        position: int,
        player: Optional[MappedPlayer],
    ) -> Tuple[float, int, float, int, float, List[str]]:
        """Computes a 0..100 player comfort score strictly based on Active-Patch Turbo history."""
        reasons: List[str] = []
        if player is None:
            return 45.0, 0, 0.0, 0, 0.0, []

        stat = player.hero_stats.get(hero_name)
        role_bonus = 8.0 if position in player.preferred_roles else -4.0

        if not stat or stat.patch_games <= 0:
            # Not in this player's Active-Patch Turbo hero pool (shown only on exhausted-pool fallback)
            return 35.0, 0, 0.0, 0, 0.0, ["Flex Fallback (comfort pool unavailable)"]

        p_games = stat.patch_games
        p_wins = stat.patch_wins
        p_wr = stat.patch_win_rate

        # Bayesian smoothed active-patch Turbo win rate (prior: 4 games at 50% WR)
        patch_smoothed_wr = ((p_wins + 2.0) / (p_games + 4.0)) * 100.0

        # Experience volume score in the active patch (logarithmic scaling up to 25+ patch games)
        volume_factor = min(1.0, math.log1p(p_games) / math.log1p(25.0))
        wr_factor = max(0.0, min(1.0, (patch_smoothed_wr - 40.0) / 25.0))

        comfort = 34.0 + (38.0 * volume_factor) + (24.0 * wr_factor) + role_bonus
        comfort = max(10.0, min(100.0, comfort))

        reasons.append(f"{player.name}: {p_wr:.0f}% WR ({p_games} patch Turbo games)")
        return comfort, p_games, p_wr, p_games, p_wr, reasons

    def _score_synergy_and_complement(
        self,
        hero_name: str,
        position: int,
        allied_heroes: List[str],
        allied_positions: Dict[int, str],
        enemy_heroes: List[str],
    ) -> Tuple[float, List[str]]:
        """Computes a 0..100 complement score based on:
        - Explicit hero pair synergies with allied picks
        - Filling missing team composition needs (stun, initiation, frontline, push, save, damage mix)
        - Ranged/Melee lane partner synergy (Pos 1+5 or Pos 3+4)
        - Counter-picking enemy heroes
        """
        hero = HERO_BY_NAME.get(hero_name)
        if not hero:
            return 50.0, []

        score = 50.0
        reasons: List[str] = []
        hero_tags = set(hero.get("tags", []))

        # 1. Explicit pairwise synergies with existing allied heroes
        for ally in allied_heroes:
            if ally == hero_name:
                continue
            pair_key_1 = (hero_name, ally)
            pair_key_2 = (ally, hero_name)
            if pair_key_1 in HERO_PAIR_SYNERGIES:
                bonus, desc = HERO_PAIR_SYNERGIES[pair_key_1]
                score += bonus * 1.8
                reasons.append(f"Synergy w/ {ally}: {desc}")
            elif pair_key_2 in HERO_PAIR_SYNERGIES:
                bonus, desc = HERO_PAIR_SYNERGIES[pair_key_2]
                score += bonus * 1.8
                reasons.append(f"Synergy w/ {ally}: {desc}")

        # 2. Team Composition Needs Analysis
        existing_tag_counts: Dict[str, int] = {
            "stun": 0,
            "init": 0,
            "frontline": 0,
            "push": 0,
            "save": 0,
            "burst_magic": 0,
            "dps_phys": 0,
            "teamfight": 0,
        }
        for ally in allied_heroes:
            ally_info = HERO_BY_NAME.get(ally)
            if ally_info:
                for t in ally_info.get("tags", []):
                    existing_tag_counts[t] = existing_tag_counts.get(t, 0) + 1

        if existing_tag_counts["stun"] == 0 and "stun" in hero_tags:
            score += 12.0
            reasons.append("Fills needed Reliable Stun/Disable")
        elif existing_tag_counts["stun"] == 1 and "stun" in hero_tags:
            score += 6.0

        if existing_tag_counts["init"] == 0 and "init" in hero_tags:
            score += 10.0
            reasons.append("Provides needed Teamfight Initiation")

        if existing_tag_counts["frontline"] == 0 and "frontline" in hero_tags:
            score += 11.0
            reasons.append("Provides needed Frontline/Tank")

        if existing_tag_counts["push"] == 0 and "push" in hero_tags:
            score += 9.0
            reasons.append("Adds Tower Push (key in Turbo)")

        if existing_tag_counts["save"] == 0 and "save" in hero_tags and position in (4, 5, 3):
            score += 7.5
            reasons.append("Adds Defensive Save/Sustain")

        if existing_tag_counts["dps_phys"] >= 2 and existing_tag_counts["burst_magic"] == 0 and "burst_magic" in hero_tags:
            score += 8.0
            reasons.append("Balances heavy physical draft with Magic Burst")
        elif existing_tag_counts["burst_magic"] >= 2 and existing_tag_counts["dps_phys"] == 0 and "dps_phys" in hero_tags:
            score += 8.0
            reasons.append("Balances magic draft with Physical Scaling")

        # 3. Lane Partner Ranged + Melee Complement (Pos 1 <-> Pos 5, Pos 3 <-> Pos 4)
        lane_partner_pos = {1: 5, 5: 1, 3: 4, 4: 3}.get(position)
        if lane_partner_pos and lane_partner_pos in allied_positions:
            partner_hero_name = allied_positions[lane_partner_pos]
            partner_info = HERO_BY_NAME.get(partner_hero_name)
            if partner_info and partner_info.get("attack") != hero.get("attack"):
                score += 6.5
                reasons.append(f"{hero['attack']} + {partner_info['attack']} lane balance w/ {partner_hero_name}")

        # 4. Counter-Pick Advantage vs Enemy Heroes
        for enemy in enemy_heroes:
            ckey = (hero_name, enemy)
            rev_key = (enemy, hero_name)
            if ckey in HERO_COUNTERS:
                c_bonus, c_desc = HERO_COUNTERS[ckey]
                score += c_bonus * 1.6
                reasons.append(f"Counters {enemy}: {c_desc}")
            elif rev_key in HERO_COUNTERS:
                c_penalty, _ = HERO_COUNTERS[rev_key]
                score -= c_penalty * 1.1

        return max(5.0, min(100.0, score)), reasons

    def _score_patch_meta_wr(self, hero_name: str) -> Tuple[float, float, List[str]]:
        """Maps Legend-tier Turbo active patch win rate onto a 0..100 score."""
        wr = self.data_provider.get_hero_winrate(hero_name)
        meta_score = 55.0 + (wr - 50.0) * 7.0
        meta_score = max(5.0, min(100.0, meta_score))
        reasons: List[str] = []
        if wr >= 53.5:
            reasons.append(f"High Legend Turbo Meta WR ({wr:.1f}%)")
        return meta_score, wr, reasons

    def recommend_for_player_and_position(
        self,
        draft_state: DraftState,
        player: Optional[MappedPlayer],
        position: int,
        top_k: int = 5,
        extra_unavailable: Optional[Set[str]] = None,
        extra_allied_heroes: Optional[List[str]] = None,
        extra_allied_positions: Optional[Dict[int, str]] = None,
    ) -> List[HeroRecommendation]:
        """Generates the top_k hero recommendations for a specific player & lane position.
        - Excludes all Banned Heroes (both persistent ban list and live match bans).
        - For mapped players with an active-patch hero pool, strictly recommends from their actual hero pool first!"""
        unavailable = draft_state.unavailable_heroes() | set(self.data_provider.banned_heroes)
        if extra_unavailable:
            unavailable |= extra_unavailable

        inferred_pos = self.infer_missing_locked_positions(draft_state)
        allied_positions: Dict[int, str] = {}
        for slot in draft_state.allied_slots:
            if slot.locked_hero:
                pos = slot.assigned_position or inferred_pos.get(slot.slot_index)
                if pos:
                    allied_positions[pos] = slot.locked_hero
        if extra_allied_positions:
            allied_positions.update(extra_allied_positions)

        allied_heroes = list(draft_state.locked_allied_heroes())
        for slot in draft_state.allied_slots:
            if not slot.locked_hero and slot.hovered_hero and slot.hovered_hero not in allied_heroes:
                if player is None or slot.player_slot_id != player.slot_id:
                    allied_heroes.append(slot.hovered_hero)
        if extra_allied_heroes:
            for h in extra_allied_heroes:
                if h not in allied_heroes:
                    allied_heroes.append(h)

        player_name = player.name if player else "Unmapped Teammate"
        player_slot_id = player.slot_id if player else None
        has_player_pool = bool(player and len(player.hero_stats) > 0)

        in_pool_recs: List[HeroRecommendation] = []
        fallback_recs: List[HeroRecommendation] = []

        for hero in HERO_DATABASE:
            h_name = hero["name"]
            if h_name in unavailable:
                continue

            role_weight = hero.get("roles", {}).get(position, 0.0)
            if role_weight < 0.30:
                continue

            is_in_player_pool = (not has_player_pool) or (
                player is not None and h_name in player.hero_stats and player.hero_stats[h_name].patch_games > 0
            )

            lane_fit_score = role_weight * 100.0
            comfort_score, games, wr, p_games, p_wr, comfort_reasons = self._score_player_comfort(
                h_name, position, player
            )
            synergy_score, synergy_reasons = self._score_synergy_and_complement(
                h_name, position, allied_heroes, allied_positions, draft_state.enemy_heroes
            )
            meta_score, legend_turbo_wr, meta_reasons = self._score_patch_meta_wr(h_name)

            total = (
                (lane_fit_score * (self.WEIGHT_LANE_FIT / 100.0))
                + (comfort_score * (self.WEIGHT_PLAYER_COMFORT / 100.0))
                + (synergy_score * (self.WEIGHT_SYNERGY_COMPLEMENT / 100.0))
                + (meta_score * (self.WEIGHT_PATCH_META_WR / 100.0))
            )

            if not is_in_player_pool:
                # Calibrated fallback penalty (in-pool picks are always returned first)
                total = max(5.0, total - 12.0)

            reasons: List[str] = []
            reasons.extend(comfort_reasons)
            reasons.extend(synergy_reasons[:2])
            reasons.extend(meta_reasons)
            if not reasons:
                reasons.append(f"Solid {LANE_POSITIONS[position]['short']} fit ({legend_turbo_wr:.1f}% Legend Turbo WR)")

            rec_obj = HeroRecommendation(
                hero_name=h_name,
                position=position,
                player_slot_id=player_slot_id,
                player_name=player_name,
                total_score=round(total, 1),
                lane_fit_score=round(lane_fit_score, 1),
                player_comfort_score=round(comfort_score, 1),
                synergy_score=round(synergy_score, 1),
                meta_wr_score=round(meta_score, 1),
                legend_turbo_wr=round(legend_turbo_wr, 1),
                player_games=games,
                player_wr=wr,
                player_patch_games=p_games,
                player_patch_wr=p_wr,
                reasons=reasons,
            )

            if is_in_player_pool:
                in_pool_recs.append(rec_obj)
            else:
                fallback_recs.append(rec_obj)

        in_pool_recs.sort(key=lambda r: r.total_score, reverse=True)
        if in_pool_recs:
            return in_pool_recs[:top_k]

        # Only if 100% of a player's comfort pool for a forced role is banned/picked, show fallbacks
        fallback_recs.sort(key=lambda r: r.total_score, reverse=True)
        return fallback_recs[:top_k]

    def build_optimal_squad_plan(
        self,
        draft_state: DraftState,
        top_k_per_player: int = 4,
    ) -> List[SquadSlotAssignment]:
        """Solves the optimal assignment of remaining needed lane positions (Pos 1..5)
        across all unpicked teammates on the team using the Hungarian algorithm, then
        generates complementary non-duplicate hero recommendations across the squad."""
        player_map: Dict[int, MappedPlayer] = {p.slot_id: p for p in self.data_provider.players}
        inferred_locked_pos = self.infer_missing_locked_positions(draft_state)
        needed_positions = self.get_still_needed_positions(draft_state)

        assignments: List[SquadSlotAssignment] = []
        unpicked_slots: List[TeamSlot] = []

        for slot in draft_state.allied_slots:
            player = player_map.get(slot.player_slot_id) if slot.player_slot_id else None
            p_name = player.name if player else (slot.detected_name or f"Teammate {slot.slot_index + 1}")
            if slot.locked_hero:
                pos = slot.assigned_position or inferred_locked_pos.get(slot.slot_index, 1)
                assignments.append(
                    SquadSlotAssignment(
                        team_slot_index=slot.slot_index,
                        player_slot_id=slot.player_slot_id,
                        player_name=p_name,
                        recommended_position=pos,
                        is_locked=True,
                        locked_hero=slot.locked_hero,
                        top_recommendations=[],
                    )
                )
            else:
                unpicked_slots.append(slot)

        if not unpicked_slots:
            assignments.sort(key=lambda a: a.team_slot_index)
            return assignments

        available_positions = list(needed_positions)
        for p in (1, 2, 3, 4, 5):
            if len(available_positions) < len(unpicked_slots) and p not in available_positions:
                available_positions.append(p)

        n_slots = len(unpicked_slots)
        n_pos = len(available_positions)
        cost_matrix = np.zeros((n_slots, n_pos), dtype=float)

        for i, slot in enumerate(unpicked_slots):
            player = player_map.get(slot.player_slot_id) if slot.player_slot_id else None
            for j, pos in enumerate(available_positions):
                if slot.assigned_position == pos:
                    cost_matrix[i, j] = -1000.0
                    continue
                recs = self.recommend_for_player_and_position(
                    draft_state=draft_state,
                    player=player,
                    position=pos,
                    top_k=1,
                )
                best_score = recs[0].total_score if recs else 10.0
                if player and pos in player.preferred_roles:
                    best_score += 4.0
                cost_matrix[i, j] = -best_score

        row_ind, col_ind = linear_sum_assignment(cost_matrix)
        slot_to_pos: Dict[int, int] = {}
        for r, c in zip(row_ind, col_ind):
            slot_to_pos[unpicked_slots[r].slot_index] = available_positions[c]

        reserved_primary_heroes: Set[str] = set()
        simulated_allied_heroes: List[str] = list(draft_state.locked_allied_heroes())
        simulated_allied_positions: Dict[int, str] = {}
        for a in assignments:
            if a.locked_hero:
                simulated_allied_positions[a.recommended_position] = a.locked_hero

        for slot in unpicked_slots:
            player = player_map.get(slot.player_slot_id) if slot.player_slot_id else None
            p_name = player.name if player else (slot.detected_name or f"Teammate {slot.slot_index + 1}")
            pos = slot_to_pos.get(slot.slot_index, available_positions[0])

            recs = self.recommend_for_player_and_position(
                draft_state=draft_state,
                player=player,
                position=pos,
                top_k=top_k_per_player,
                extra_unavailable=reserved_primary_heroes,
                extra_allied_heroes=simulated_allied_heroes,
                extra_allied_positions=simulated_allied_positions,
            )
            if recs:
                top_hero = recs[0].hero_name
                reserved_primary_heroes.add(top_hero)
                simulated_allied_heroes.append(top_hero)
                simulated_allied_positions[pos] = top_hero

            assignments.append(
                SquadSlotAssignment(
                    team_slot_index=slot.slot_index,
                    player_slot_id=slot.player_slot_id,
                    player_name=p_name,
                    recommended_position=pos,
                    is_locked=False,
                    locked_hero=None,
                    top_recommendations=recs,
                )
            )

        assignments.sort(key=lambda a: a.team_slot_index)
        return assignments
