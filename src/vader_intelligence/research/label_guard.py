"""Fail-closed as-of checks for labels used by research models.

This checks recorded timestamps, not their provenance or the timeliness of features.
Equality is refused because no ordering within an identical timestamp is established.
"""

from datetime import datetime, timezone

POLICY = "label-availability-strict-v1"


def timestamp(value, field):
    if not isinstance(value, str):
        raise ValueError(f"{field} must be a timezone-aware ISO timestamp")
    try:
        parsed = datetime.fromisoformat(value)
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            raise ValueError
        return parsed.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        raise ValueError(f"{field} must be a timezone-aware ISO timestamp") from None


def first_cutoff(rows):
    if not rows:
        raise ValueError("no prediction rows for label availability check")
    return min(timestamp(row.get("cutoff"), "cutoff") for row in rows)


def latest_label(rows):
    if not rows:
        raise ValueError("no label rows for label availability check")
    return max(timestamp(row.get("label_available_at"), "label_available_at") for row in rows)


def check(label_rows, prediction_rows, *, context):
    latest = latest_label(label_rows)
    cutoff = first_cutoff(prediction_rows)
    if latest >= cutoff:
        raise ValueError(f"{context}: label unavailable before first prediction cutoff")
    return latest.isoformat()


def check_artifact(artifact, prediction_rows):
    policy = artifact.training.get("label_availability")
    if not isinstance(policy, dict) or policy.get("policy") != POLICY:
        raise ValueError("model lacks verified label-availability policy; retrain it")
    latest = timestamp(policy.get("latest_label_at"), "latest_label_at")
    if latest >= first_cutoff(prediction_rows):
        raise ValueError("model labels unavailable before first prediction cutoff")
