"""Made-up hours of gold for the tests of Gold's Clock: no market data. From June 2025 to July
2026, on gold's real calendar (weekends, the daily break, both changes of New York's clock, its
holidays and their early closes), with calm weeks and wild ones, so that stops and targets are
reached too. ``golden_gc1_golds_clock.json`` is what the gold lab's own engine (Run 14, trial 40,
its BUY side) traded on exactly these hours."""

from __future__ import annotations

import math
import random
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

NEW_YORK = ZoneInfo("America/New_York")
FIRST, LAST = date(2025, 6, 2), date(2026, 7, 10)
# The days gold does not trade at all, and the hour (New York) from which it stops early.
CLOSED = {date(2025, 12, 25), date(2026, 1, 1), date(2026, 4, 3)}
STOPS = {
    date(2025, 6, 19): 13,
    date(2025, 7, 4): 13,
    date(2025, 9, 1): 14,
    date(2025, 11, 27): 13,
    date(2025, 11, 28): 14,
    date(2025, 12, 24): 14,
    date(2026, 1, 19): 15,
    date(2026, 2, 16): 15,
    date(2026, 5, 25): 14,
    date(2026, 6, 19): 13,
    date(2026, 7, 3): 13,
}

Hour = tuple[datetime, Decimal, Decimal, Decimal, Decimal]


def made_up_hours() -> list[Hour]:
    """[start (UTC), open, high, low, close] of each hour, oldest first."""
    rng = random.Random(40)
    out: list[Hour] = []
    price, day, n = 3300.0, FIRST, 0
    while day <= LAST:
        if day.weekday() < 5 and day not in CLOSED:
            wild = 1 + 0.8 * math.sin(n / 9) + (3.5 if n % 11 == 0 else 0)
            drift = 0.9 * math.sin(n / 5)
            start = datetime.combine(day - timedelta(days=1), time(18), NEW_YORK).astimezone(UTC)
            end = datetime.combine(day, time(STOPS.get(day, 17)), NEW_YORK).astimezone(UTC)
            while start < end:
                move = [rng.gauss(drift, 5.5 * wild) for _ in range(4)]
                path = [price]
                for m in move:
                    path.append(path[-1] + m)
                o, h, low, c = path[0], max(path), min(path), path[-1]
                out.append((start, *(Decimal(f"{x:.3f}") for x in (o, h, low, c))))
                price = c + rng.gauss(0, 0.3)
                start += timedelta(hours=1)
            n += 1
        day += timedelta(days=1)
    return out
