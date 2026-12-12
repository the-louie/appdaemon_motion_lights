"""What a driving app expects its lights to be, published on the irisone bus (H-78).

Each app that switches lights publishes `irisone.intent_<app instance>` with the
attribute `expect: {entity_id: "on" | "off"}`. The expected-state check reads every
intent and compares it with the live states. The rules stay in the app that owns
them: the checker knows no schedules, so the two cannot disagree after an edit.

Pure: no AppDaemon import, no clock of its own.

Canonical copy: `appdaemon_state_check/state_intent.py`. Publishers carry
byte-identical copies, guarded by tests/test_policy_copies_match.py.
"""
import re
from datetime import datetime

PREFIX = "irisone.intent_"
VALID = frozenset({"on", "off"})
# An intent older than this counts as missing: the checker skips that app.
MAX_AGE_S = 6 * 3600


def intent_entity(app_name: str) -> str:
    """`irisone.intent_<app>`, with the name folded to the bus's `[a-z0-9_]`."""
    slug = re.sub(r"[^a-z0-9_]", "_", str(app_name).lower()).strip("_")
    if not slug:
        raise ValueError(f"cannot build an intent entity from {app_name!r}")
    return PREFIX + slug


def build_intent(source: str, now: datetime, expect: dict, since: datetime | None = None) -> tuple:
    """(state, attributes) for `set_state(..., replace=True)`.

    `since` is when this expectation took effect (a scene start, a ramp end).
    Heartbeats republish with a new `updated` but keep `since`, so the checker
    can leave a light alone while the app is still switching it (a staggered
    scene takes up to 15 min). Default: now.

    The state is the number of entities as a string ("0" is a string, so
    AppDaemon's lossy HTTP write keeps it). Values must be "on" or "off": a
    bool would arrive as "true" or vanish (PROJECT_RULES §4, T-78).
    """
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("intent needs a tz-aware time; use self.get_now()")
    if not source:
        raise ValueError("intent needs a source")
    since = now if since is None else since
    if since.tzinfo is None or since.utcoffset() is None:
        raise ValueError("intent since needs a tz-aware time")
    clean = {}
    for entity_id, want in expect.items():
        if want not in VALID:
            raise ValueError(f"intent for {entity_id}: {want!r} is not 'on' or 'off'")
        clean[str(entity_id)] = want
    attrs = {"updated": now.isoformat(), "source": source, "since": since.isoformat(),
             "expect": clean}
    return str(len(clean)), attrs
