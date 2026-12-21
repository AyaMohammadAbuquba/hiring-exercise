"""The current time, in one place, so tests can pretend it is another day."""

from datetime import datetime, timezone


def now():
    return datetime.now(timezone.utc)


def timestamp():
    """Now, as text: 2026-11-03T14:02:11Z"""
    return now().strftime("%Y-%m-%dT%H:%M:%SZ")


def today():
    """Today's date, as text: 2026-11-03"""
    return now().strftime("%Y-%m-%d")
