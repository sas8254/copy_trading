"""Market hours (IST) and Zerodha token-expiry helpers.

Shares (NSE / BSE) trade 9:15-15:30 and F&O (NFO / BFO) until 15:45 (since
7 December 2026; change COPYTRADING_EQUITY_CLOSE / COPYTRADING_FNO_CLOSE if the
exchanges move it again). The copy engine runs 5 minutes longer, so orders that
fill in the last seconds are still seen and reported; it places nothing after
the close.
Set COPYTRADING_FORCE_MARKET_OPEN=True in the env to bypass (testing).
"""

from __future__ import annotations

from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from django.conf import settings
from django.utils import timezone

IST = ZoneInfo("Asia/Kolkata")
FNO_EXCHANGES = ("NFO", "BFO")
_OPEN = time(9, 15)
_ENGINE_EXTRA = timedelta(minutes=5)
_TOKEN_RESET = time(6, 0)


def _between(start: time, end: time, now) -> bool:
    if getattr(settings, "COPYTRADING_FORCE_MARKET_OPEN", False):
        return True
    now = (now or timezone.now()).astimezone(IST)
    if now.weekday() >= 5:  # Sat/Sun
        return False
    return start <= now.time() < end


def is_market_open(now=None, exchange: str | None = None) -> bool:
    """Can orders be placed now on `exchange`? Without an exchange: on any."""
    fno = exchange is None or exchange in FNO_EXCHANGES
    close = settings.COPYTRADING_FNO_CLOSE if fno else settings.COPYTRADING_EQUITY_CLOSE
    return _between(_OPEN, close, now)


def is_engine_time(now=None) -> bool:
    """Should the copy engine run? Market hours plus a few minutes."""
    stop = datetime.combine(datetime.min, settings.COPYTRADING_FNO_CLOSE) + _ENGINE_EXTRA
    return _between(_OPEN, stop.time(), now)


def to_ist(ts) -> datetime | None:
    """A Zerodha timestamp (datetime or text, in IST) as an aware datetime."""
    if isinstance(ts, str):
        try:
            ts = datetime.fromisoformat(ts)
        except ValueError:
            return None
    if ts is None:
        return None
    return ts.replace(tzinfo=IST) if timezone.is_naive(ts) else ts


def last_token_reset(now=None) -> datetime:
    """Most recent 6:00 AM IST, when Zerodha invalidates all access tokens."""
    now = (now or timezone.now()).astimezone(IST)
    reset = datetime.combine(now.date(), _TOKEN_RESET, tzinfo=IST)
    if now < reset:
        reset -= timedelta(days=1)
    return reset
