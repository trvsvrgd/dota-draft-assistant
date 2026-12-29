"""
Historical Turbo Draft Backtester & Weight Evaluator for Dota 2 Live Draft Assistant.
- Enforces hard `max_matches` (default 200) and `max_grid_steps` (default 125) ceilings.
- Replays historical Turbo drafts pick-by-pick using RecommendationEngine factor scorers
  (comfort, lane, synergy, meta) and checks whether higher-scoring drafts correlate with
  higher win rates.
- Performs bounded simplex grid search over (w_comfort, w_lane, w_synergy, w_meta) summing
  to 100.0, keeping default 30/25/25/20 unless statistically significant lift (p < 0.05 and
  lift delta >= 2.0%) is confirmed.
"""

import json
import random
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
from scipy import stats

from src.constants import HERO_BY_NAME, HERO_DATABASE
from src.data_provider import DataProvider
from src.models import DraftState, MappedPlayer
from src.recommendation_engine import RecommendationEngine

DEFAULT_WEIGHTS: Tuple[float, float, float, float] = (30.0, 25.0, 25.0, 20.0)


@dataclass
class HistoricalDraftMatch:
    """Single historical Turbo match draft record for backtesting."""
    match_id: int
    player_slot_ids: List[int]  # 5 mapped player slot_ids
    allied_picks: List[str]     # 5 allied heroes in slot order
    enemy_picks: List[str]      # 5 enemy heroes
    won: bool


@dataclass
class BacktestReport:
    """Summary metrics from running ModelBacktester."""
    matches_evaluated: int
    grid_steps_evaluated: int
    data_source: str
    default_weights: Tuple[float, float, float, float]
    default_top_q_wr: float
    default_bottom_q_wr: float
    default_wr_lift: float
    pearson_r: float
    pearson_p: float
    spearman_r: float
    spearman_p: float
    comfort_alignment_score: float
    role_coverage_score: float
    candidate_best_weights: Tuple[float, float, float, float]
    candidate_wr_lift: float
    recommend_change: bool
    decision_reason: str
    per_match_scores: List[float] = field(default_factory=list)

    def format_report(self) -> str:
        dw = "/".join(f"{w:.0f}" for w in self.default_weights)
        cw = "/".join(f"{w:.0f}" for w in self.candidate_best_weights)
        return (
            f"=== Model Backtest Report ({self.matches_evaluated} Turbo matches | {self.data_source}) ===\n"
            f"  Comfort Alignment Score : {self.comfort_alignment_score:.1f} / 100\n"
            f"  Role Coverage Score     : {self.role_coverage_score:.1f} / 100\n"
            f"  Default Weights ({dw}) :\n"
            f"    Top-Quartile Win Rate    : {self.default_top_q_wr:.1f}%\n"
            f"    Bottom-Quartile Win Rate : {self.default_bottom_q_wr:.1f}%\n"
            f"    Win-Rate Lift (Q4 - Q1)  : {self.default_wr_lift:+.1f}%\n"
            f"    Pearson r = {self.pearson_r:+.3f} (p = {self.pearson_p:.4f}) | "
            f"Spearman rho = {self.spearman_r:+.3f} (p = {self.spearman_p:.4f})\n"
            f"  Grid Search ({self.grid_steps_evaluated} steps): Best candidate = ({cw}) "
            f"with lift {self.candidate_wr_lift:+.1f}%\n"
            f"  Recommendation          : {'UPDATE WEIGHTS' if self.recommend_change else 'KEEP DEFAULT 30/25/25/20'} — {self.decision_reason}"
        )


class ModelBacktester:
    """Evaluates and validates RecommendationEngine scoring weights on Turbo draft histories."""

    def __init__(
        self,
        data_provider: Optional[DataProvider] = None,
        max_matches: int = 200,
        max_grid_steps: int = 125,
        cache_path: Optional[Path] = None,
    ) -> None:
        self.data_provider = data_provider or DataProvider()
        self.engine = RecommendationEngine(self.data_provider)
        self.max_matches = min(200, max(1, int(max_matches)))
        self.max_grid_steps = min(125, max(1, int(max_grid_steps)))
        self.cache_path = cache_path or (self.data_provider.data_dir / "cache" / "historical_turbo_matches.json")

    def _load_or_build_dataset(self, target_count: int) -> Tuple[List[HistoricalDraftMatch], str]:
        """Loads cached historical Turbo matches if present; otherwise generates a deterministic
        realistic offline dataset grounded in the 9 mapped players' real Active-Patch hero pools."""
        if self.cache_path.exists():
            try:
                raw = json.loads(self.cache_path.read_text(encoding="utf-8"))
                matches = [
                    HistoricalDraftMatch(
                        match_id=int(m["match_id"]),
                        player_slot_ids=[int(x) for x in m["player_slot_ids"]],
                        allied_picks=list(m["allied_picks"]),
                        enemy_picks=list(m["enemy_picks"]),
                        won=bool(m["won"]),
                    )
                    for m in raw[:target_count]
                ]
                if matches:
                    return matches, f"cached:{self.cache_path.name}"
            except Exception:
                pass

        rng = random.Random(20261229)
        players = list(self.data_provider.players)
        all_hero_names = [h["name"] for h in HERO_DATABASE]
        matches: List[HistoricalDraftMatch] = []

        for m_idx in range(target_count):
            squad = rng.sample(players, 5)
            used: set = set()
            allied_picks: List[str] = []
            comfort_sum = 0.0
            role_hits = 0

            # Pick heroes mostly from each player's Active-Patch comfort pool, occasionally off-pool
            for pl in squad:
                pool = [h for h in pl.hero_stats.keys() if h not in used and h in HERO_BY_NAME]
                if pool and rng.random() < 0.78:
                    h = rng.choice(pool)
                    stat = pl.hero_stats[h]
                    comfort_sum += stat.patch_win_rate
                    if any(pos in pl.preferred_roles for pos, w in HERO_BY_NAME[h].get("roles", {}).items() if w >= 0.6):
                        role_hits += 1
                else:
                    alt = [h for h in all_hero_names if h not in used]
                    h = rng.choice(alt)
                    comfort_sum += 46.0
                used.add(h)
                allied_picks.append(h)

            enemy_pool = [h for h in all_hero_names if h not in used]
            enemy_picks = rng.sample(enemy_pool, 5)

            # Outcome probability gently linked to true comfort, role coverage & meta WR
            meta_avg = float(np.mean([self.data_provider.get_hero_winrate(h) for h in allied_picks]))
            enemy_meta_avg = float(np.mean([self.data_provider.get_hero_winrate(h) for h in enemy_picks]))
            comfort_avg = comfort_sum / 5.0
            logit = (
                0.08 * (comfort_avg - 50.0)
                + 0.14 * (meta_avg - enemy_meta_avg)
                + 0.18 * (role_hits - 2.5)
            )
            win_prob = 1.0 / (1.0 + float(np.exp(-logit)))
            won = rng.random() < win_prob

            matches.append(
                HistoricalDraftMatch(
                    match_id=9000000000 + m_idx,
                    player_slot_ids=[pl.slot_id for pl in squad],
                    allied_picks=allied_picks,
                    enemy_picks=enemy_picks,
                    won=won,
                )
            )
        return matches, "offline_grounded_fixture"

    def _compute_match_factor_matrix(
        self, matches: List[HistoricalDraftMatch]
    ) -> Tuple[np.ndarray, np.ndarray, float, float]:
        """Replays each historical match pick-by-pick and returns:
        - factors: shape (N_matches, 4) -> mean [comfort, lane, synergy, meta] in 0..100
        - outcomes: shape (N_matches,) -> 1.0 for win, 0.0 for loss
        - comfort_alignment: % of picks from player's Active-Patch comfort pool
        - role_coverage: % of unique lane roles covered (out of 5)"""
        player_map: Dict[int, MappedPlayer] = {p.slot_id: p for p in self.data_provider.players}
        factors = np.zeros((len(matches), 4), dtype=np.float64)
        outcomes = np.zeros((len(matches),), dtype=np.float64)
        comfort_hits = 0
        total_picks = 0
        role_cov_total = 0.0

        for idx, m in enumerate(matches):
            draft = DraftState()
            draft.enemy_heroes = list(m.enemy_picks)
            c_vals, l_vals, s_vals, m_vals = [], [], [], []
            covered_positions: set = set()

            for slot_i in range(5):
                p = player_map.get(m.player_slot_ids[slot_i])
                h_name = m.allied_picks[slot_i]
                h_info = HERO_BY_NAME.get(h_name)
                if not h_info:
                    continue

                if p and h_name in p.hero_stats:
                    comfort_hits += 1
                total_picks += 1

                # Pick best remaining open position for this hero
                roles = h_info.get("roles", {})
                open_pos = [pos for pos in (1, 2, 3, 4, 5) if pos not in covered_positions] or [1, 2, 3, 4, 5]
                best_pos = max(open_pos, key=lambda pos: roles.get(pos, 0.0))
                role_w = float(roles.get(best_pos, 0.0))
                if role_w >= 0.45:
                    covered_positions.add(best_pos)

                allied_so_far = draft.locked_allied_heroes()
                allied_pos_map = {
                    s.assigned_position: s.locked_hero
                    for s in draft.allied_slots
                    if s.locked_hero and s.assigned_position
                }
                c_score, *_ = self.engine._score_player_comfort(h_name, best_pos, p)
                l_score = role_w * 100.0
                s_score, _ = self.engine._score_synergy_and_complement(
                    h_name, best_pos, allied_so_far, allied_pos_map, draft.enemy_heroes
                )
                meta_score, *_ = self.engine._score_patch_meta_wr(h_name)

                c_vals.append(c_score)
                l_vals.append(l_score)
                s_vals.append(s_score)
                m_vals.append(meta_score)

                draft.allied_slots[slot_i].locked_hero = h_name
                draft.allied_slots[slot_i].assigned_position = best_pos

            role_cov_total += len(covered_positions) / 5.0
            factors[idx, 0] = float(np.mean(c_vals)) if c_vals else 50.0
            factors[idx, 1] = float(np.mean(l_vals)) if l_vals else 50.0
            factors[idx, 2] = float(np.mean(s_vals)) if s_vals else 50.0
            factors[idx, 3] = float(np.mean(m_vals)) if m_vals else 50.0
            outcomes[idx] = 1.0 if m.won else 0.0

        comfort_align = (comfort_hits / max(1, total_picks)) * 100.0
        role_cov_pct = (role_cov_total / max(1, len(matches))) * 100.0
        return factors, outcomes, round(comfort_align, 2), round(role_cov_pct, 2)

    @staticmethod
    def _eval_weights(
        factors: np.ndarray,
        outcomes: np.ndarray,
        weights: Tuple[float, float, float, float],
    ) -> Tuple[np.ndarray, float, float, float]:
        w_vec = np.array(weights, dtype=np.float64) / 100.0
        scores = factors @ w_vec
        if len(scores) < 8:
            return scores, 50.0, 50.0, 0.0
        q25 = float(np.percentile(scores, 25))
        q75 = float(np.percentile(scores, 75))
        bottom = outcomes[scores <= q25]
        top = outcomes[scores >= q75]
        bottom_wr = float(np.mean(bottom) * 100.0) if len(bottom) else 50.0
        top_wr = float(np.mean(top) * 100.0) if len(top) else 50.0
        return scores, round(top_wr, 2), round(bottom_wr, 2), round(top_wr - bottom_wr, 2)

    def _build_weight_grid(self) -> List[Tuple[float, float, float, float]]:
        """Generates a bounded simplex grid around default weights (summing to 100.0),
        strictly capped at `self.max_grid_steps`."""
        grid: List[Tuple[float, float, float, float]] = [DEFAULT_WEIGHTS]
        seen = {DEFAULT_WEIGHTS}
        for wc in (20.0, 25.0, 30.0, 35.0, 40.0):
            for wl in (15.0, 20.0, 25.0, 30.0, 35.0):
                for ws in (15.0, 20.0, 25.0, 30.0, 35.0):
                    wm = 100.0 - (wc + wl + ws)
                    if 10.0 <= wm <= 35.0:
                        cand = (wc, wl, ws, wm)
                        if cand not in seen:
                            grid.append(cand)
                            seen.add(cand)
                            if len(grid) >= self.max_grid_steps:
                                return grid
        return grid[: self.max_grid_steps]

    def run_backtest(self, n_matches: int = 120) -> BacktestReport:
        target = min(self.max_matches, max(10, int(n_matches)))
        matches, source = self._load_or_build_dataset(target)
        factors, outcomes, comfort_align, role_cov = self._compute_match_factor_matrix(matches)

        def_scores, top_wr, bot_wr, def_lift = self._eval_weights(factors, outcomes, DEFAULT_WEIGHTS)
        if np.std(def_scores) > 1e-6 and np.std(outcomes) > 1e-6:
            p_res = stats.pearsonr(def_scores, outcomes)
            s_res = stats.spearmanr(def_scores, outcomes)
            pr, pp = float(p_res.statistic), float(p_res.pvalue)
            sr, sp = float(s_res.statistic), float(s_res.pvalue)
        else:
            pr, pp, sr, sp = 0.0, 1.0, 0.0, 1.0

        grid = self._build_weight_grid()
        best_w = DEFAULT_WEIGHTS
        best_lift = def_lift
        best_p = pp
        for cand_w in grid:
            c_scores, _ct, _cb, c_lift = self._eval_weights(factors, outcomes, cand_w)
            if c_lift > best_lift:
                best_lift = c_lift
                best_w = cand_w
                if np.std(c_scores) > 1e-6 and np.std(outcomes) > 1e-6:
                    best_p = float(stats.pearsonr(c_scores, outcomes).pvalue)

        lift_delta = best_lift - def_lift
        recommend_change = (best_w != DEFAULT_WEIGHTS) and (best_p < 0.05) and (lift_delta >= 2.0)
        if recommend_change:
            reason = f"Statistically significant lift improvement (+{lift_delta:.1f}%, p={best_p:.4f})."
        else:
            reason = (
                f"No statistically significant lift advantage over default "
                f"(delta={lift_delta:+.1f}%, best_p={best_p:.4f})."
            )

        return BacktestReport(
            matches_evaluated=len(matches),
            grid_steps_evaluated=len(grid),
            data_source=source,
            default_weights=DEFAULT_WEIGHTS,
            default_top_q_wr=top_wr,
            default_bottom_q_wr=bot_wr,
            default_wr_lift=def_lift,
            pearson_r=round(pr, 4),
            pearson_p=round(pp, 4),
            spearman_r=round(sr, 4),
            spearman_p=round(sp, 4),
            comfort_alignment_score=comfort_align,
            role_coverage_score=role_cov,
            candidate_best_weights=best_w,
            candidate_wr_lift=best_lift,
            recommend_change=recommend_change,
            decision_reason=reason,
            per_match_scores=[round(float(s), 2) for s in def_scores],
        )
