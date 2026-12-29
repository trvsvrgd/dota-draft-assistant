"""
Tests for Phase 4.3 Historical Draft Backtester & Weight Evaluator.
"""

from pathlib import Path

from src.data_provider import DataProvider
from src.model_backtester import DEFAULT_WEIGHTS, ModelBacktester


def test_model_backtester_respects_caps_and_outputs_report(tmp_path: Path) -> None:
    provider = DataProvider(data_dir=tmp_path)
    bt = ModelBacktester(
        data_provider=provider,
        max_matches=80,
        max_grid_steps=40,
        cache_path=tmp_path / "missing_cache.json",
    )
    report = bt.run_backtest(n_matches=500)  # Intentionally above max_matches=80 cap
    assert report.matches_evaluated == 80
    assert report.grid_steps_evaluated <= 40
    assert sum(report.default_weights) == 100.0
    assert sum(report.candidate_best_weights) == 100.0
    assert report.default_weights == DEFAULT_WEIGHTS
    assert 0.0 <= report.comfort_alignment_score <= 100.0
    assert 0.0 <= report.role_coverage_score <= 100.0
    assert len(report.per_match_scores) == 80

    txt = report.format_report()
    assert "Model Backtest Report" in txt
    assert "Win-Rate Lift" in txt
    assert "Grid Search" in txt
