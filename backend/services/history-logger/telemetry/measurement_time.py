"""Server-owned timestamp provenance, independent of Redis delay and retries."""

from datetime import datetime, timezone
from math import isfinite

MIN_VALID_TIMESTAMP = 1_000_000_000
MAX_FUTURE_SEC = 2  # AE3 decision window tolerance for timestamp(0)
MAX_DELAY_SEC = 300  # Existing firmware clock drift threshold


def measurement_time(raw_ts, received_at: datetime) -> tuple[datetime, dict]:
    measured = None
    reason = None
    if raw_ts is None:
        reason = "missing"
    else:
        try:
            if isinstance(raw_ts, str) and not raw_ts.strip().replace(".", "", 1).isdigit():
                measured = datetime.fromisoformat(raw_ts.strip().replace("Z", "+00:00"))
                if measured.tzinfo is None:
                    measured = measured.replace(tzinfo=timezone.utc)
                measured = measured.astimezone(timezone.utc)
            else:
                epoch = float(raw_ts)
                if epoch >= 1_000_000_000_000:
                    epoch /= 1000
                measured = datetime.fromtimestamp(epoch, timezone.utc)
            drift = (measured - received_at).total_seconds()
            if measured.timestamp() < MIN_VALID_TIMESTAMP:
                reason = "below_minimum"
            elif drift > MAX_FUTURE_SEC:
                reason = "future"
            elif drift < -MAX_DELAY_SEC:
                reason = "delayed"
        except (ValueError, TypeError, OverflowError, OSError):
            reason = "invalid"
    replaced = reason not in (None, "delayed")
    return (received_at if replaced else measured), {
        "raw_ts": str(raw_ts) if isinstance(raw_ts, float) and not isfinite(raw_ts) else raw_ts,
        "measured_at": measured.isoformat() if measured else None,
        "received_at": received_at.isoformat(),
        "quality": "UNCERTAIN" if reason else "GOOD",
        "reason": reason,
        "replaced": replaced,
    }


def decision_quality(sample) -> str:
    if getattr(sample, "stub", False) or getattr(sample, "ts", None) is None:
        return "UNCERTAIN"
    info = (getattr(sample, "raw", None) or {}).get("_time")
    if info is not None and (not isinstance(info, dict) or info.get("quality") != "GOOD"):
        return "UNCERTAIN"
    return "GOOD"
