"""RC1 hardening: promotion statistics validation, durable mode state, evidence-bound promotion."""
from decimal import Decimal as D

import pytest

from crew import evidence
from crew.modes import Mode, ModeController, Stats, gate, stats_problems
from crew.models import Approval
from crew.store import SQLiteStore

OWN = {"Authorization": "Bearer own-t"}


# --- promotion statistics must be finite, typed and non-negative -------------------------------

@pytest.mark.parametrize("bad", [D("NaN"), D("Infinity"), D("-Infinity"), "1.0", 1.0])
def test_malformed_decimals_are_reported_and_denied(bad):
    for s in (Stats(oos_net_expectancy=bad), Stats(paper_net_expectancy=bad), Stats(reconciliation_drift=bad)):
        assert stats_problems(s)
    g = gate(Mode.REPLAY, Mode.PAPER, Stats(oos_net_expectancy=bad, calibration_ok=True))
    assert not g.allowed and any(r.startswith("malformed statistics") for r in g.reasons)


@pytest.mark.parametrize("days", [-1, 1.5, "30", True])
def test_malformed_day_counts_are_reported(days):
    assert stats_problems(Stats(paper_days=days))
    assert stats_problems(Stats(live_days=days))


def test_non_bool_flags_are_reported():
    assert stats_problems(Stats(calibration_ok="yes"))


def test_gate_denies_instead_of_raising_on_malformed_statistics():
    class Forged:                      # bypasses Stats.__post_init__ on purpose
        oos_net_expectancy = D("NaN"); calibration_ok = True; paper_days = 99
        paper_net_expectancy = D("Infinity"); reconciliation_drift = D(0)
        kill_drill_passed = True; live_days = 99; slippage_within_model = True

    g = gate(Mode.PAPER, Mode.LIVE_APPROVAL, Forged())
    assert not g.allowed and "malformed statistics" in g.reasons[0]
    assert stats_problems(Forged()) and stats_problems(Stats()) == []


# --- durable mode state: restore or fail closed ------------------------------------------------

def test_mode_controller_restores_persisted_mode():
    st = SQLiteStore()
    mc = ModeController(store=st)
    assert mc.mode is Mode.PAPER
    mc.set_mode(Mode.REPLAY, "test")
    assert ModeController(store=st).mode is Mode.REPLAY
    assert st.latest_mode_state().startswith("REPLAY|set|test")


def test_mode_controller_fails_closed_on_unknown_or_unreadable_state():
    st = SQLiteStore()
    st.audit("mode-controller", "mode_state", "NOT_A_MODE|promote|")
    assert ModeController(store=st).mode is Mode.PAPER

    class Boom(SQLiteStore):
        def latest_mode_state(self): raise OSError("audit store unreadable")
    mc = ModeController(store=Boom())
    assert mc.mode is Mode.PAPER and any(e[0] == "restore-failed" for e in mc.log)


def test_live_rung_only_restores_while_live_is_enabled(monkeypatch):
    st = SQLiteStore()
    st.audit("mode-controller", "mode_state", "LIVE_APPROVAL|promote|")
    monkeypatch.setenv("LIVE_ENABLED", "false")
    assert ModeController(store=st).mode is Mode.PAPER
    monkeypatch.setenv("LIVE_ENABLED", "true")
    assert ModeController(store=st).mode is Mode.LIVE_APPROVAL


def test_promotion_is_refused_when_durable_state_cannot_be_written(monkeypatch):
    monkeypatch.setenv("LIVE_ENABLED", "true")
    good = Stats(D(1), True, 45, D(1), D(0), True, 45, True)
    approval = Approval("promote:PAPER->LIVE_APPROVAL", "owner", "APPROVE").signed()

    class Boom(SQLiteStore):
        def audit(self, actor, action, detail=""): raise OSError("disk full")
    mc = ModeController(store=Boom())
    g = mc.promote(Mode.LIVE_APPROVAL, good, approval)
    assert not g.allowed and "durable mode state unavailable" in g.reasons[-1]
    assert mc.mode is Mode.PAPER


# --- promotion evidence is derived, never supplied ---------------------------------------------

def _system():
    from crew.engine import CrewSystem
    s = CrewSystem(); s.run_paper_day(); return s


def test_derived_stats_come_from_the_ledger_and_result(monkeypatch):
    s = _system()
    monkeypatch.setenv("LIVE_ENABLED", "true")
    stats, ev = evidence.derive_stats(s.store, s.result, {}, None)
    assert stats.paper_days == 1                       # one UTC day of ledger rows
    assert stats.paper_net_expectancy is not None and stats.paper_net_expectancy <= 0
    assert stats.reconciliation_drift == D(str(s.result["D4"]["reconciliation_drift"]))
    assert stats.kill_drill_passed is False            # no drill report supplied -> fail closed
    assert stats.oos_net_expectancy is None and stats.calibration_ok is False
    assert stats.live_days == 0 and stats.slippage_within_model is False
    assert ev["digest"].startswith("sha256:")
    g = gate(Mode.PAPER, Mode.LIVE_APPROVAL, stats, Approval("promote:PAPER->LIVE_APPROVAL", "owner", "APPROVE").signed())
    assert not g.allowed and "needs 30+ paper days (have 1)" in g.reasons


def test_evidence_digest_changes_when_evidence_changes():
    st = SQLiteStore()
    s1, e1 = evidence.derive_stats(st, {}, {}, None)
    s2, e2 = evidence.derive_stats(st, {}, {}, None)
    assert e1["digest"] == e2["digest"]
    st.append_ledger("PAPER", "t1", "BUY", D("-10"), D("0.01"), "entry")
    _, e3 = evidence.derive_stats(st, {}, {}, None)
    assert e3["digest"] != e1["digest"]


def test_approval_is_bound_to_the_evidence_it_was_given(client, monkeypatch):
    monkeypatch.setenv("LIVE_ENABLED", "true")
    rec = client.post("/api/approvals", headers=OWN,
                      json={"subject": "promote:PAPER->LIVE_APPROVAL", "decision": "APPROVE"}).json()
    assert rec["gate_result"]["allowed"] is False
    digest = rec["gate_result"]["evidence_digest"]
    assert digest.startswith("sha256:")
    r = client.post("/api/mode", headers=OWN, json={"mode": "LIVE_APPROVAL"})
    assert r.status_code == 403
    assert r.json()["detail"]["evidence"]["digest"] == digest
    assert client.get("/api/mode", headers=OWN).json()["mode"] == "PAPER"


def test_api_mode_demotion_is_persisted_and_reraises_need_evidence(client):
    from crew import api
    r = client.post("/api/mode", headers=OWN, json={"mode": "REPLAY"})
    assert r.status_code == 200 and r.json()["mode"] == "REPLAY" and r.json()["evidence_digest"] is None
    assert api.SYS.store.latest_mode_state().startswith("REPLAY|set|")
    # REPLAY -> PAPER is a promotion rung: it needs positive out-of-sample evidence, not a plain switch.
    assert client.post("/api/mode", headers=OWN, json={"mode": "PAPER"}).status_code == 403
    api.SYS.modes.set_mode(Mode.PAPER, "test cleanup")
    assert client.get("/api/mode", headers=OWN).json()["mode"] == "PAPER"


# --- the signed approval covers the evidence digest -------------------------------------------

def test_approval_signature_covers_the_evidence_digest():
    a = Approval("promote:PAPER->LIVE_APPROVAL", "owner", "APPROVE", evidence_digest="sha256:abc").signed()
    assert a.verify()
    assert not Approval(a.subject, a.approver, a.decision, a.ts, a.signature, "sha256:def").verify()
    assert not Approval(a.subject, a.approver, a.decision, a.ts, a.signature).verify()


def test_derived_evidence_records_source_hashes_and_changes_with_the_report():
    _, ev = evidence.derive_stats(None, {}, {"kill": {"passed": True}}, {"provenance": {"verified_historical": False}})
    src = ev["derived_from"]["source_sha256"]
    assert src["drills"] and src["backtests"]
    _, ev2 = evidence.derive_stats(None, {}, {"kill": {"passed": False}}, {"provenance": {"verified_historical": False}})
    assert ev2["digest"] != ev["digest"]


def test_api_approval_records_the_digest_it_signed(client):
    rec = client.post("/api/approvals", headers=OWN,
                      json={"subject": "promote:PAPER->LIVE_APPROVAL", "decision": "APPROVE"}).json()
    assert rec["evidence_digest"].startswith("sha256:")
    assert rec["evidence_digest"] == rec["gate_result"]["evidence_digest"]
    assert rec["verified"] is True
