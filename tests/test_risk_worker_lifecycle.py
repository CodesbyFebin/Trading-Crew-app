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
