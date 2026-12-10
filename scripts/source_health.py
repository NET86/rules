"""Escalate outages after two six-hour sync intervals, or immediately without verified evidence."""
from datetime import datetime, timedelta
import http.client
import ssl
import urllib.error

from source_http import RETRYABLE_HTTP_STATUSES


def saved_observation(table, source):
    row = table.get(source) if isinstance(table, dict) else None
    return row if isinstance(row, dict) else {}


def recent_success(stamp, now):
    if not isinstance(stamp, str):
        return False
    try:
        age = now - datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    except (ValueError, TypeError, OverflowError):
        return False
    return timedelta(0) <= age < timedelta(hours=12)


def transient_fetch_error(error):
    if isinstance(error, urllib.error.HTTPError):
        return error.code in RETRYABLE_HTTP_STATUSES
    if isinstance(error, (ssl.SSLError, ValueError)):
        return False
    if isinstance(error, urllib.error.URLError) and isinstance(error.reason, BaseException):
        return transient_fetch_error(error.reason)
    if error.__cause__ is not None:
        return transient_fetch_error(error.__cause__)
    return isinstance(error, (OSError, http.client.IncompleteRead))
