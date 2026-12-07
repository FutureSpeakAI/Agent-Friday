"""The no-surprise rule (NS-12.9-7): a cloud model call whose cost cannot be estimated does not go out.

A cloud model with no known rate meters as $0 (an id cost_meter has no price for) or as NULL (UNPRICED_MODELS:
a rate this install cannot confirm). Either way the spending cap cannot see what it costs. With
``cost_budget.no_surprise_enabled`` on, spend_guard.check (the choke point every paid model call already passes:
model_router._seal_or_block, the egress gate, the OpenAI voice bridge) refuses such a call in plain words, and says
so once a day per model as a notification, so a refused scheduled job is not silent.

What counts as "can be estimated" (estimable):
  * a call that stays on this computer: free, so known;
  * a cloud model cost_meter has a rate for: known;
  * a cloud model in UNPRICED_MODELS: not known ("unpriced");
  * a cloud model with no rate at all, which would meter at $0: not known ("unknown_rate").
Calls with no model id (Twilio, Firecrawl, image and video generation) are priced by their own meters and are not
judged here.

The rule ships OFF: turning it on changes what Friday will do, so the default is the owner's call. It is recommended
on for anyone who has set a spending cap. Tests: tests/unit/test_cost_no_surprise.py.
"""
from __future__ import annotations

import logging
from datetime import datetime
from typing import Tuple

from agent_friday.user_errors import UserFacingError

_log = logging.getLogger("friday.cost_estimate")

SETTING = "no_surprise_enabled"
RECOMMENDED = True


class CostUnknown(UserFacingError, RuntimeError):
    """Raised at a cloud choke point when the no-surprise rule is on and a model call's cost cannot be estimated.
    A RuntimeError, like SpendCapReached, so callers that turn a raising gate into a blocked send do the same here."""

    def __init__(self, model: str, why: str, what: str = ""):
        self.model, self.why, self.what = model, why, what
        reason = ("its rate has not been confirmed" if why == "unpriced" else "Friday has no rate for it")
        super().__init__(
            "Not sent: Friday can't tell what a call to %s would cost (%s), and your no-surprise rule stops calls "
            "whose cost can't be estimated. Choose a model with a known price, use a model on this computer, or "
            "turn the rule off in Settings > Spending." % (model, reason))


def _is_cloud(provider: str, model: str) -> bool:
    try:
        from agent_friday.services.egress_gate import _is_cloud as _cloud
        return bool(_cloud(provider or "", model or ""))
    except Exception:
        return True          # uncertain = paid, as the egress gate and spend_guard default


def estimable(provider: str, model: str) -> Tuple[bool, str]:
    """(can the cost be estimated, why): (True, "local" | "priced") or (False, "unpriced" | "unknown_rate")."""
    if not _is_cloud(provider, model):
        return True, "local"
    from agent_friday.services import cost_meter as cm
    rate = cm.price_for(model)
    if rate is None:
        return False, "unpriced"
    if not (float(rate.get("in") or 0) or float(rate.get("out") or 0)):
        return False, "unknown_rate"
    return True, "priced"


def enabled() -> bool:
    try:
        from agent_friday.services import cost_meter as cm
        return bool(cm.get_budget().get(SETTING))
    except Exception:
        return False


def check(provider: str, model: str, what: str = "") -> None:
    """Refuse a cloud model call whose cost cannot be estimated, when the rule is on. Never raises when it is off,
    for a call with no model id, or for any reason but the rule."""
    if not model or not enabled():
        return
    try:
        ok, why = estimable(provider, model)
    except Exception as e:
        # The model id is not logged (CodeQL #1337): the error type is enough to find the fault.
        _log.error("no-surprise rule could not evaluate a model call (%s); call allowed", type(e).__name__)
        return
    if ok:
        return
    err = CostUnknown(model, why, what)
    _tell(model, str(err))
    raise err


_TOLD: dict = {}


def _tell(model: str, body: str) -> None:
    """One notification per model per day, so a refused scheduled job is seen in the morning, not once a call."""
    key = "no_surprise:%s:%s" % (model, datetime.now().strftime("%Y-%m-%d"))
    if _TOLD.get(key):
        return
    _TOLD[key] = True
    try:
        import agent_friday.notifications_engine as _ne
        _ne.push(title="A call was not sent: its cost is unknown", body=body, priority="medium",
                 source="spend-guard", kind="spend_halt", dedupe_key=key,
                 target={"workspace": "settings", "tab": "costs"})
    except Exception as e:
        _log.warning("no-surprise notification failed: %s", e)


def reset_for_tests() -> None:
    _TOLD.clear()
