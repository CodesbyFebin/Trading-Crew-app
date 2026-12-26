from decimal import Decimal
import pytest
from crew.modes import Mode, Stats, gate

@pytest.mark.parametrize("value", [Decimal("NaN"), Decimal("sNaN"), Decimal("Infinity"), Decimal("-Infinity"), None, Decimal("0"), Decimal("-1"), "1"])
def test_invalid_expectancy_blocks_paper(value):
    result = gate(Mode.REPLAY, Mode.PAPER, Stats(oos_net_expectancy=value, calibration_ok=True))
    assert not result.allowed

def test_finite_positive_expectancy_allows_paper():
    assert gate(Mode.REPLAY, Mode.PAPER, Stats(oos_net_expectancy=Decimal("1"), calibration_ok=True)).allowed

@pytest.mark.parametrize("value", [Decimal("NaN"), Decimal("sNaN"), Decimal("Infinity"), Decimal("-Infinity"), None, Decimal("1"), "0"])
def test_invalid_reconciliation_evidence(value):
    result = gate(Mode.PAPER, Mode.LIVE_APPROVAL, Stats(paper_days=30, paper_net_expectancy=Decimal("1"), reconciliation_drift=value, kill_drill_passed=True))
    assert not result.allowed
    assert "reconciliation drift present/unknown" in result.reasons

@pytest.mark.parametrize("value", [1, "true", None, False])
def test_calibration_requires_explicit_true(value):
    assert not gate(Mode.REPLAY, Mode.PAPER, Stats(oos_net_expectancy=Decimal("1"), calibration_ok=value)).allowed

@pytest.mark.parametrize("value", [30.0, "30", True, None, float("nan"), float("inf")])
def test_paper_duration_requires_integer(value):
    result = gate(Mode.PAPER, Mode.LIVE_APPROVAL, Stats(paper_days=value))
    assert not result.allowed
    assert any("30+ paper days" in reason for reason in result.reasons)

@pytest.mark.parametrize("value", [30.0, "30", True, None, float("nan"), float("inf")])
def test_live_duration_requires_integer(value):
    result = gate(Mode.LIVE_APPROVAL, Mode.LIVE_AUTO, Stats(live_days=value))
    assert not result.allowed
    assert any("30+ supervised live days" in reason for reason in result.reasons)
