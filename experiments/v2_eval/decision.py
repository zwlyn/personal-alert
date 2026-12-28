"""Offline demonstration of V2 notification policy, not production integration.

Inputs are validated facts supplied by a source adapter or reviewed extractor.
An unverified LLM result must not be promoted to verified here.
"""
from dataclasses import dataclass
from datetime import date, timedelta
from enum import Enum

class Verdict(str, Enum):
    ALERT = "ALERT"
    NOTICE = "NOTICE"  # timely, optional personal/family opportunity
    TRACK = "TRACK"
    DIGEST = "DIGEST"
    VERIFY = "VERIFY"
    IGNORE = "IGNORE"
    MERGE = "MERGE"

@dataclass(frozen=True)
class Fact:
    # Identity includes topic, entity, precise scope and event period/occurrence.
    key: tuple[str, ...]
    verified: bool
    relevant: bool | None
    valid: bool | None
    actionable: bool
    kind: str = "other"
    status: str = "open"
    severity: int = 0
    action: str = ""
    deadline: date | None = None
    starts: date | None = None
    ends: date | None = None
    evidence: str = ""
    # Canonical normalized scope/action IDs (not model paraphrases).
    scope: str = ""
    benefit_or_risk: str = ""
    # A verified opportunity can be valuable without preventing any loss.
    opportunity: bool = False
    time_sensitive: bool = False  # verified limited slots or a specific booking window

class DecisionEngine:
    def __init__(self):
        self.events: dict[tuple[str, ...], Fact] = {}
        self.last_alert: dict[tuple[str, ...], Fact] = {}
        self.last_opportunity: dict[tuple[str, ...], tuple[Fact, Verdict]] = {}

    def decide(self, f: Fact, now: date) -> Verdict:
        if f.relevant is False or f.valid is False:
            return Verdict.IGNORE
        if f.deadline and f.deadline < now or f.ends and f.ends < now:
            return Verdict.IGNORE
        if f.status in {"closed", "expired", "cancelled"}:
            if f.verified and f.key in self.events:
                self.events[f.key] = f
                return Verdict.TRACK
            return Verdict.IGNORE
        if f.kind in {"general_knowledge", "general_news", "portal"}:
            return Verdict.IGNORE
        if not f.verified or not f.evidence or f.relevant is None or f.valid is None:
            return Verdict.VERIFY
        if not f.key or any(not p for p in f.key):
            return Verdict.VERIFY
        if f.opportunity:
            return self._opportunity(f, now)
        if f.kind == "routine_forecast":
            return Verdict.DIGEST
        if not f.actionable or not f.action:
            return Verdict.TRACK
        last = self.last_alert.get(f.key)
        self.events[f.key] = f
        if last is None:
            self.last_alert[f.key] = f
            return Verdict.ALERT
        # Only objective decision-changing differences; not model scores or titles.
        material_change = (
            f.severity > last.severity
            or f.action != last.action
            or f.deadline != last.deadline
            or f.starts != last.starts
            or f.ends != last.ends
            or f.scope != last.scope
            or f.benefit_or_risk != last.benefit_or_risk
        )
        if material_change:
            self.last_alert[f.key] = f
            return Verdict.ALERT
        return Verdict.MERGE

    def _opportunity(self, f: Fact, now: date) -> Verdict:
        # Missing a fun activity is not a safety risk. Nevertheless, verified scarce
        # opportunities deserve a prompt notification, even if action is optional.
        due_soon = f.deadline is not None and f.deadline <= now + timedelta(days=7)
        verdict = Verdict.NOTICE if f.time_sensitive or due_soon else Verdict.DIGEST
        if verdict is Verdict.NOTICE and not f.action:
            return Verdict.VERIFY  # no confirmed way to participate yet
        previous = self.last_opportunity.get(f.key)
        self.events[f.key] = f
        if previous:
            last, last_verdict = previous
            changed = (
                f.action != last.action
                or f.deadline != last.deadline
                or f.starts != last.starts
                or f.ends != last.ends
                or f.scope != last.scope
                or f.benefit_or_risk != last.benefit_or_risk
            )
            # Promote a previously summarized opportunity once when the booking
            # window becomes scarce/near; do not repeat the same notice.
            if not changed and not (last_verdict is Verdict.DIGEST and verdict is Verdict.NOTICE):
                return Verdict.MERGE
        self.last_opportunity[f.key] = (f, verdict)
        return verdict
