"""Mode ladder + promotion gates (pure functions over recorded stats) + durable mode state.

Promotion statistics are validated before they can influence a gate: NaN, infinity, wrong types
and negative day counts are reported as explicit reasons instead of silently comparing as
"not positive". A malformed Stats object is denied, never trusted and never allowed to raise.
"""
from __future__ import annotations
import enum, os
from dataclasses import dataclass
from decimal import Decimal
from .models import Approval

class Mode(str, enum.Enum):
    REPLAY="REPLAY"; PAPER="PAPER"; LIVE_APPROVAL="LIVE_APPROVAL"; LIVE_AUTO="LIVE_AUTO"
LADDER = [Mode.REPLAY, Mode.PAPER, Mode.LIVE_APPROVAL, Mode.LIVE_AUTO]
def live_enabled() -> bool: return os.environ.get("LIVE_ENABLED","false").lower() == "true"

@dataclass(frozen=True)
class Stats:
    oos_net_expectancy: Decimal | None = None; calibration_ok: bool = False
    paper_days: int = 0; paper_net_expectancy: Decimal | None = None
    reconciliation_drift: Decimal | None = None; kill_drill_passed: bool = False
    live_days: int = 0; slippage_within_model: bool = False

_DEC_FIELDS = ("oos_net_expectancy", "paper_net_expectancy", "reconciliation_drift")
_INT_FIELDS = ("paper_days", "live_days")
_BOOL_FIELDS = ("calibration_ok", "kill_drill_passed", "slippage_within_model")

def stats_problems(s) -> list[str]:
    """Every reason `s` cannot be trusted as promotion evidence. Empty list means well-formed.
    None is a legal value for the Decimal fields: it means "unknown", which the gate denies."""
    if not isinstance(s, Stats): return [f"statistics object is not Stats (got {type(s).__name__})"]
    out: list[str] = []
    for f in _DEC_FIELDS:
        v = getattr(s, f, None)
        if v is not None and not (isinstance(v, Decimal) and v.is_finite()): out.append(f"{f} is not a finite Decimal ({v!r})")
    for f in _INT_FIELDS:
        v = getattr(s, f, None)
        if type(v) is not int or v < 0: out.append(f"{f} must be a non-negative int ({v!r})")
    for f in _BOOL_FIELDS:
        if type(getattr(s, f, None)) is not bool: out.append(f"{f} must be a bool")
    return out

@dataclass(frozen=True)
class GateResult:
    allowed: bool; reasons: tuple[str,...]

def _positive_finite(value: Decimal | None) -> bool:
    return isinstance(value, Decimal) and value.is_finite() and value > 0

def _zero_finite(value: Decimal | None) -> bool:
    return isinstance(value, Decimal) and value.is_finite() and value == 0

def gate(frm: Mode, to: Mode, s: Stats, approval: Approval | None = None) -> GateResult:
    r = []
    if not isinstance(s, Stats): return GateResult(False, tuple("malformed statistics: " + b for b in stats_problems(s)))
    r.extend("malformed statistics: " + b for b in stats_problems(s))
    if LADDER.index(to) != LADDER.index(frm) + 1: return GateResult(False, ("can only promote one rung",))
    if to is Mode.PAPER:
        if not _positive_finite(s.oos_net_expectancy): r.append("needs positive out-of-sample net expectancy")
        if s.calibration_ok is not True: r.append("needs calibration")
    elif to is Mode.LIVE_APPROVAL:
        if type(s.paper_days) is not int or s.paper_days < 30: r.append(f"needs 30+ paper days (have {s.paper_days})")
        if not _positive_finite(s.paper_net_expectancy): r.append("needs positive paper net expectancy")
        if not _zero_finite(s.reconciliation_drift): r.append("reconciliation drift present/unknown")
        if s.kill_drill_passed is not True: r.append("kill-switch drill not passed")
        if not live_enabled(): r.append("LIVE_ENABLED=false")
    elif to is Mode.LIVE_AUTO:
        if type(s.live_days) is not int or s.live_days < 30: r.append(f"needs 30+ supervised live days (have {s.live_days})")
        if s.slippage_within_model is not True: r.append("live slippage outside/unknown versus model")
        if not _zero_finite(s.reconciliation_drift): r.append("reconciliation drift present/unknown")
        if s.kill_drill_passed is not True: r.append("kill-switch drill not passed")
        if not live_enabled(): r.append("LIVE_ENABLED=false")
    if LADDER.index(to) > LADDER.index(Mode.PAPER):
        want = f"promote:{frm.value}->{to.value}"
        if approval is None or not approval.verify() or approval.subject != want or approval.decision != "APPROVE":
            r.append("signed owner approval required")
    return GateResult(not r, tuple(r))

MODE_STATE_ACTION = "mode_state"

class ModeController:
    """Holds the current mode. With a store, every change is written to the append-only audit log and
    the last durable mode is restored on start-up. Unreadable, unknown or unverified state fails closed
    at PAPER; a live rung is only restored while LIVE_ENABLED is true."""
    def __init__(self, log=None, store=None):
        self.mode = Mode.PAPER; self.log = log if log is not None else []; self.store = store
        self.restored_from: str | None = None
        if store is not None: self._restore()

    def _restore(self) -> None:
        try: raw = self.store.latest_mode_state()
        except Exception as e:   # durable state unreadable: stay at the fail-closed default
            self.log.append(("restore-failed", type(e).__name__, str(e)[:120])); return
        if not raw: return
        try: mode = Mode(str(raw).split("|", 1)[0])
        except ValueError:
            self.log.append(("restore-rejected", str(raw)[:60])); return
        if mode in (Mode.LIVE_APPROVAL, Mode.LIVE_AUTO) and not live_enabled():
            self.log.append(("restore-demoted", f"{mode.value}: LIVE_ENABLED=false")); return
        self.mode = mode; self.restored_from = str(raw)

    def _persist(self, action: str, reason: str = "") -> None:
        if self.store is None: return
        self.store.audit("mode-controller", MODE_STATE_ACTION, f"{self.mode.value}|{action}|{reason}")

    def set_mode(self, to: Mode, reason: str = "operator") -> Mode:
        """Demotion / same-rung move. Persisted; an unpersisted move is still applied in memory
        because dropping a demotion would be the unsafe direction."""
        self.mode = to; self.log.append(("set", to.value, reason))
        try: self._persist("set", reason)
        except Exception as e: self.log.append(("persist-failed", type(e).__name__, str(e)[:120]))
        return self.mode

    def promote(self, to: Mode, s: Stats, approval=None) -> GateResult:
        g = gate(self.mode, to, s, approval)
        self.log.append(("promote", self.mode.value, to.value, g.allowed, g.reasons))
        if g.allowed:
            prev = self.mode; self.mode = to
            try: self._persist("promote")
            except Exception as e:   # a promotion that cannot be recorded durably is refused
                self.mode = prev
                self.log.append(("persist-failed", type(e).__name__, str(e)[:120]))
                return GateResult(False, g.reasons + ("durable mode state unavailable; promotion refused",))
        return g

    def demote(self, reason: str) -> Mode:
        i = LADDER.index(self.mode)
        if i > 0: self.mode = LADDER[i-1]
        self.log.append(("auto-demote", self.mode.value, reason))
        try: self._persist("demote", reason)
        except Exception as e: self.log.append(("persist-failed", type(e).__name__, str(e)[:120]))
        return self.mode
    def on_breach(self, reason: str) -> Mode: return self.demote(reason)
