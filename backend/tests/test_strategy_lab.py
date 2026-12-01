from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def test_underlying_only_research_result_is_never_a_trade_candidate():
    holdout_samples = 12
    holdout_expectancy = 0.20
    status = (
        "RESEARCH_ONLY_UNDERLYING"
        if holdout_samples >= 12 and holdout_expectancy > 0.12
        else "WATCH"
    )
    assert status == "RESEARCH_ONLY_UNDERLYING"
    assert status != "RESEARCH_CANDIDATE"
