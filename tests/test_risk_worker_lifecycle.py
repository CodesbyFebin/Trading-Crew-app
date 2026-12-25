"""The risk engine's worker thread must not outlive its use (a leak that broke the SQLite concurrency test)."""
import time

from crew.drills import LIMITS, _oi, _pf
from crew.risk import Limits, RiskEngine


def _engine(idle: float = 0.05) -> RiskEngine:
    e = RiskEngine(Limits(LIMITS)); e.IDLE_EXIT_S = idle; return e


def _wait(pred, tries: int = 200) -> bool:
    for _ in range(tries):
        if pred(): return True
        time.sleep(0.02)
    return pred()


def test_idle_worker_exits_and_a_later_check_restarts_it():
    e = _engine()
    assert e.check(_oi(), _pf()).approved
    first = e._worker
    assert first is not None and first.is_alive()
    assert _wait(lambda: not first.is_alive())
    assert e.check(_oi(), _pf()).approved            # lazily restarted
    assert e._worker is not None and e._worker is not first and e._worker.is_alive()
    e.shutdown()


def test_shutdown_stops_the_worker_and_later_checks_fail_closed():
    e = _engine(idle=30)
    assert e.check(_oi(), _pf()).approved
    w = e._worker
    e.shutdown(2)
    assert not w.is_alive()
    d = e.check(_oi(), _pf())
    assert not d.approved and "shut down" in d.reasons[0]
    e.shutdown()                                      # idempotent


def test_many_engines_do_not_leak_worker_threads():
    engines = [_engine() for _ in range(30)]
    for e in engines: assert e.check(_oi(), _pf()).approved
    workers = [e._worker for e in engines]
    assert all(w.is_alive() for w in workers)
    assert _wait(lambda: not any(w.is_alive() for w in workers))


# --- shutdown race, worker startup failure, invalid timeout ------------------------------------

import threading, time
from decimal import Decimal as D

import pytest

from crew.risk import Decision


def test_check_that_finishes_after_shutdown_is_rejected():
    e = _engine(idle=30)
    e._check = lambda o, p: (time.sleep(0.3), Decision(True, ()))[1]      # slow in-flight check
    out = {}
    t = threading.Thread(target=lambda: out.setdefault("d", e.check(_oi(), _pf(), timeout_s=5)))
    t.start(); time.sleep(0.05); e.shutdown(1); t.join(5)
    assert "d" in out and not out["d"].approved
    assert out["d"].reasons and "shut down" in out["d"].reasons[0]


def test_worker_startup_failure_fails_closed_and_leaves_no_pending_future(monkeypatch):
    e = _engine(idle=30)
    def boom(): raise RuntimeError("can't start new thread")
    monkeypatch.setattr(e, "_start_worker_locked", boom)
    d = e.check(_oi(), _pf())
    assert not d.approved and d.reasons[0] == "fail-closed: risk worker unavailable"
    assert e._pending is None and e._worker is None
    monkeypatch.undo()
    assert e.check(_oi(), _pf()).approved          # recovers on the next check
    e.shutdown()


@pytest.mark.parametrize("timeout", [float("nan"), float("inf"), float("-inf"), 0, -1, -0.5, "1", None, True, False])
def test_invalid_timeout_is_rejected(timeout):
    e = _engine(idle=30)
    d = e.check(_oi(), _pf(), timeout_s=timeout)
    assert not d.approved and d.reasons[0] == "fail-closed: invalid risk check timeout"
    assert e.check(_oi(), _pf(), timeout_s=1.0).approved
    e.shutdown()
