"""The news guard (S141d; the owner, 2026-12-11, typed by them: "build the news guard"): no new
trade 15 minutes before and after big US news: the jobs report, consumer prices (CPI), PCE prices
and GDP; and from 15 minutes before the Fed's decision to 90 minutes after it, its press
conference included (the owner's changes of 2026-12-11 and 2026-12-13). Exits, stop-losses and
take-profits are never held back.

The dates and times are the official calendars', read on ``READ_ON``. They are kept as published,
Eastern time, and turned into UTC with New York's own clock (daylight saving included):
- the jobs report (the Employment Situation) and the CPI, at 8:30 a.m.: the US Bureau of Labor
  Statistics' schedules (``SOURCES``), which say a date can still move ("updated as needed,
  usually at least a week before each release");
- GDP and Personal Income and Outlays (the PCE prices), at 8:30 a.m.: the US Bureau of Economic
  Analysis' schedules, this year's and next year's (``SOURCES``); the two come out together, so
  they make one window;
- the Fed's decision, the second day of each FOMC meeting, at 2:00 p.m.: the Federal Reserve's
  meeting calendar, and the time on its statements ("For release at 2:00 p.m. EST", 2026-12-09).
  Its window runs to 90 minutes after it (``FED_AFTER``): 13:45 to 15:30 New York, the whole
  press conference. The Fed's own events calendar gives it at 2:30 p.m. ("2:30 p.m. FOMC Press
  Conference", December 2026), and it usually lasts about an hour. The owner's choice of
  2026-12-13, in place of the 45 minutes of 2026-12-11, which ended 15 minutes into it.

The calendar is known to ``KNOWN_UNTIL``. After it, every new trade waits (``UNKNOWN``, the risk
check R13): no news is never assumed. The morning report says from ``WARN_BEFORE`` ahead that next
year's dates are needed (the BLS publishes them in the autumn, the Fed earlier)."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

NEW_YORK = ZoneInfo("America/New_York")
BEFORE = AFTER = timedelta(minutes=15)  # the owner's rule: 15 minutes before and after
FED_AFTER = timedelta(minutes=90)  # to 15:30 New York: the press conference (the owner, 12-13)
WARN_BEFORE = timedelta(days=30)
# The rule in words, for the morning report and the robots' cockpit: from the numbers above, so it
# can never say another window than the one held (the cockpit still said the Fed's old 45 minutes).
RULE = (
    f"no new robot trade {BEFORE // timedelta(minutes=1)} minutes before and after the US jobs "
    f"report, the CPI, GDP and PCE, nor from {BEFORE // timedelta(minutes=1)} minutes before to "
    f"{FED_AFTER // timedelta(minutes=1)} minutes after the Fed's decision (its press conference)"
)

JOBS = "the US jobs report"
CPI = "US consumer prices (CPI)"
FED = "the Fed's decision"
GDP_PCE = "US GDP and PCE prices"

READ_ON = date(2026, 12, 11)
SOURCES = {
    JOBS: "https://www.bls.gov/schedule/news_release/empsit.htm",
    CPI: "https://www.bls.gov/schedule/news_release/cpi.htm",
    FED: "https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm",
    GDP_PCE: "https://www.bea.gov/news/schedule and https://www.bea.gov/news/schedule/next-year",
}

# As published: (year, month, day) of each release, at its own time in New York.
JOBS_DAYS = (
    (2026, 12, 4),
    (2027, 1, 8),
    (2027, 2, 5),
    (2027, 3, 5),
    (2027, 4, 2),
    (2027, 5, 7),
    (2027, 6, 4),
    (2027, 7, 2),
    (2027, 8, 6),
    (2027, 9, 3),
    (2027, 10, 8),
    (2027, 11, 5),
    (2027, 12, 3),
)
CPI_DAYS = (
    (2026, 12, 10),
    (2027, 1, 13),
    (2027, 2, 11),
    (2027, 3, 10),
    (2027, 4, 13),
    (2027, 5, 12),
    (2027, 6, 10),
    (2027, 7, 14),
    (2027, 8, 11),
    (2027, 9, 14),
    (2027, 10, 14),
    (2027, 11, 10),
    (2027, 12, 10),
)
FED_DAYS = (  # the second day of each meeting (October 2027: the strategy meeting)
    (2026, 12, 9),
    (2027, 1, 27),
    (2027, 3, 17),
    (2027, 4, 28),
    (2027, 6, 9),
    (2027, 7, 28),
    (2027, 9, 15),
    (2027, 10, 27),
    (2027, 11, 17),
)
GDP_PCE_DAYS = (  # "GDP (... Estimate) ..." and "Personal Income and Outlays", both 8:30 a.m.
    (2026, 12, 23),
    (2027, 1, 28),
    (2027, 2, 25),
    (2027, 3, 31),
    (2027, 4, 29),
    (2027, 5, 27),
    (2027, 6, 25),
    (2027, 7, 29),
    (2027, 8, 25),
    (2027, 9, 30),
    (2027, 10, 28),
    (2027, 11, 24),
    (2027, 12, 22),
)
AT = {JOBS: (8, 30), CPI: (8, 30), FED: (14, 0), GDP_PCE: (8, 30)}  # New York, as published
KNOWN_UNTIL = datetime(2028, 1, 1, tzinfo=UTC)  # the 2028 schedules are not in the calendar


@dataclass(frozen=True)
class Release:
    what: str
    at: datetime  # UTC
    after: timedelta = field(default=AFTER)  # how long after it no new trade opens

    @property
    def start(self) -> datetime:
        return self.at - BEFORE

    @property
    def end(self) -> datetime:
        return self.at + self.after

    @property
    def words(self) -> str:
        """How the owner reads it: "the US jobs report at 13:30 UTC: no new trade from 13:15 to
        13:45 UTC"."""
        return (
            f"{self.what} at {self.at:%H:%M} UTC on {self.at:%d %b}: no new trade from "
            f"{self.start:%H:%M} to {self.end:%H:%M} UTC"
        )


def release(what: str, at: datetime) -> Release:
    """A release at ``at`` (UTC) with its own window: the Fed's runs to ``FED_AFTER``."""
    return Release(what, at, FED_AFTER if what == FED else AFTER)


def _release(what: str, day: tuple[int, int, int]) -> Release:
    hour, minute = AT[what]
    local = datetime(*day, hour, minute, tzinfo=NEW_YORK)
    return release(what, local.astimezone(UTC))


RELEASES: tuple[Release, ...] = tuple(
    sorted(
        (
            *(_release(JOBS, d) for d in JOBS_DAYS),
            *(_release(CPI, d) for d in CPI_DAYS),
            *(_release(FED, d) for d in FED_DAYS),
            *(_release(GDP_PCE, d) for d in GDP_PCE_DAYS),
        ),
        key=lambda r: r.at,
    )
)


def known(now: datetime) -> bool:
    """Whether the calendar covers ``now``: before ``KNOWN_UNTIL``."""
    return now < KNOWN_UNTIL


def window_at(now: datetime) -> Release | None:
    """The release whose window ``now`` is in (from ``Release.start`` to ``Release.end``, that
    last moment excluded), or None."""
    for r in RELEASES:
        if r.start <= now < r.end:
            return r
    return None


def window_within(start: datetime, end: datetime) -> Release | None:
    """The first release whose window meets the time from ``start`` to ``end`` (a pending order's
    life at Exness: it could fill at any moment of it), or None."""
    for r in RELEASES:
        if r.start <= end and start < r.end:
            return r
    return None


def next_window(now: datetime) -> Release | None:
    """The next release whose window has not ended yet, or None when the calendar has none."""
    for r in RELEASES:
        if now < r.end:
            return r
    return None


def ending(now: datetime) -> bool:
    """Whether next year's dates are needed soon (``WARN_BEFORE`` ahead of ``KNOWN_UNTIL``)."""
    return now >= KNOWN_UNTIL - WARN_BEFORE


def page_line(now: datetime, *, by_hand: bool = False) -> str:
    """The news line of a page (the gold analysis, Manual Trading): the window now, else the next
    one, from this calendar. ``by_hand``: a trade the owner places in MT5 themselves is not held
    by anything here, and the line says so."""
    yours = " A trade you place in MT5 yourself is not held: wait for its end." if by_hand else ""
    r = window_at(now)
    if r is not None:
        return f"News: inside a news window now: {r.words}. No new trade opens from here.{yours}"
    if not known(now):
        return (
            f"News: the news calendar ended {KNOWN_UNTIL:%d %b %Y}; next year's dates are needed "
            f"before a new trade.{yours}"
        )
    upcoming = next_window(now)
    if upcoming is None:  # pragma: no cover - within the calendar a next window always exists
        return "News: no news window is known ahead."
    return f"News: the next news window: {upcoming.words}.{yours}"


def beside(reasons: list[str], now: datetime) -> None:
    """A waiting decision's reasons, with the window's own beside them when it waits for something
    else (paused, stopped for today, no estimate): its first cause, the last line, stays last."""
    why = wait_reason(now)
    if why is not None and why not in reasons:
        reasons.insert(max(len(reasons) - 1, 0), why)


def wait_reason(now: datetime) -> str | None:
    """Why a robot opens no new trade now for the news, or None: its decision's own words."""
    r = window_at(now)
    if r is not None:
        return f"WAIT — news window: {r.words}"
    if not known(now):
        return (
            f"WAIT — the news calendar ends {KNOWN_UNTIL:%d %b %Y}: next year's dates are "
            "needed before a new trade"
        )
    return None
