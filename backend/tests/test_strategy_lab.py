from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.strategy_lab import _research_status


def test_positive_underlying_only_backtest_is_not_an_option_candidate():
    assert _research_status(trades=40, holdout_samples=12, holdout_expectancy=0.20) == "RESEARCH_ONLY_UNDERLYING"


def test_low_sample_strategy_remains_low_sample():
    assert _research_status(trades=5, holdout_samples=2, holdout_expectancy=0.30) == "LOW_SAMPLE"


def test_non_positive_holdout_is_only_watch():
    assert _research_status(trades=40, holdout_samples=20, holdout_expectancy=0.0) == "WATCH"
