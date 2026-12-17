"""S141d, the owner's news guard: no new trade 15 minutes before and after the US jobs report, the
CPI, PCE prices and GDP, and from 15 minutes before the Fed's decision to 90 minutes after it, at
the official calendars' times; exits never held back."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta

from cosmic.trading import news
from cosmic.trading.policy import BlackoutWindow
from cosmic.trading.risk import checks
from cosmic.trading.risk.checks import Status
from cosmic.trading.risk.engine import evaluate
from tests.risk_factory import POLICY, context


def at(*parts: int) -> datetime:
    return datetime(*parts, tzinfo=UTC)


def test_the_releases_are_the_official_times_in_utc_with_new_yorks_daylight_saving() -> None:
    times = {(r.what, r.at) for r in news.RELEASES}
    # Eastern standard time (UTC-5) until 14 March 2027, daylight (UTC-4) until 7 November 2027.
    assert (news.FED, at(2026, 12, 9, 19, 0)) in times  # "For release at 2:00 p.m. EST"
    assert (news.CPI, at(2026, 12, 10, 13, 30)) in times
    assert (news.JOBS, at(2027, 1, 8, 13, 30)) in times
    assert (news.CPI, at(2027, 3, 10, 13, 30)) in times  # before the clocks change
    assert (news.FED, at(2027, 3, 17, 18, 0)) in times  # after they changed
    assert (news.JOBS, at(2027, 4, 2, 12, 30)) in times
    assert (news.JOBS, at(2027, 11, 5, 12, 30)) in times  # two days before they change back
    assert (news.CPI, at(2027, 11, 10, 13, 30)) in times
    assert (news.FED, at(2027, 11, 17, 19, 0)) in times
    assert (news.JOBS, at(2027, 12, 3, 13, 30)) in times
    assert (news.GDP_PCE, at(2026, 12, 23, 13, 30)) in times  # the rest of December 2026
    assert (news.GDP_PCE, at(2027, 3, 31, 12, 30)) in times
    assert (news.GDP_PCE, at(2027, 12, 22, 13, 30)) in times
    counts = {what: sum(1 for r in news.RELEASES if r.what == what) for what in news.SOURCES}
    assert counts == {news.JOBS: 13, news.CPI: 13, news.FED: 9, news.GDP_PCE: 13}
    # December 2026, the rest of it included: four windows, the last on the 23rd.
    december = [r.words for r in news.RELEASES if (r.at.year, r.at.month) == (2026, 12)]
    assert december == [
        "the US jobs report at 13:30 UTC on 04 Dec: no new trade from 13:15 to 13:45 UTC",
        "the Fed's decision at 19:00 UTC on 09 Dec: no new trade from 18:45 to 20:30 UTC",
        "US consumer prices (CPI) at 13:30 UTC on 10 Dec: no new trade from 13:15 to 13:45 UTC",
        "US GDP and PCE prices at 13:30 UTC on 23 Dec: no new trade from 13:15 to 13:45 UTC",
    ]
    assert [r.at for r in news.RELEASES] == sorted(r.at for r in news.RELEASES)


def test_the_rule_is_said_with_the_windows_it_holds() -> None:
    """The morning report and the robots' cockpit say one sentence, made of the rule's own numbers:
    the cockpit still said the Fed's old 45 minutes after the owner chose 90 (2026-12-13)."""
    assert news.RULE == (
        "no new robot trade 15 minutes before and after the US jobs report, the CPI, GDP and PCE, "
        "nor from 15 minutes before to 90 minutes after the Fed's decision (its press conference)"
    )
    fed = next(r for r in news.RELEASES if r.what == news.FED)
    assert (fed.at - fed.start, fed.end - fed.at) == (timedelta(minutes=15), timedelta(minutes=90))


def test_a_decision_that_waits_for_something_else_says_the_window_too() -> None:
    """Qodo's review of PR #13: its first cause stays the last line."""
    inside, outside = at(2027, 1, 8, 13, 20), at(2027, 1, 8, 12, 0)
    window = news.wait_reason(inside)
    assert window is not None and window.startswith("WAIT — news window: ")
    paused = ["what it saw", "WAIT — paused: by the owner"]
    news.beside(paused, inside)
    assert paused == ["what it saw", window, "WAIT — paused: by the owner"]
    news.beside(paused, inside)  # once
    assert paused.count(window) == 1
    held = ["what it saw", window]  # held by the window itself
    news.beside(held, inside)
    assert held == ["what it saw", window]
    quiet = ["WAIT — no setup"]
    news.beside(quiet, outside)
    assert quiet == ["WAIT — no setup"]


def test_a_window_is_15_minutes_before_to_15_minutes_after_the_release() -> None:
    jobs = at(2027, 1, 8, 13, 30)
    assert news.window_at(jobs - timedelta(minutes=15, seconds=1)) is None
    first = news.window_at(jobs - timedelta(minutes=15))
    assert first is not None and first.what == news.JOBS and first.at == jobs
    assert news.window_at(jobs + timedelta(minutes=14, seconds=59)) == first
    assert news.window_at(jobs + timedelta(minutes=15)) is None
    assert first.words == (
        "the US jobs report at 13:30 UTC on 08 Jan: no new trade from 13:15 to 13:45 UTC"
    )
    upcoming = news.next_window(at(2026, 12, 11, 12, 0))
    assert upcoming is not None and upcoming.what == news.GDP_PCE
    assert upcoming.at == at(2026, 12, 23, 13, 30)
    assert news.next_window(at(2026, 12, 23, 13, 45)) == first  # then the jobs report


def test_the_fed_s_window_runs_to_90_minutes_after_its_decision() -> None:
    """The owner, 2026-12-13: on Fed days no new trade from 13:45 to 15:30 New York, the whole
    press conference (2:30 p.m., about an hour), whatever New York's clock."""
    fed = at(2027, 1, 27, 19, 0)  # 2:00 p.m. EST
    assert news.window_at(fed - timedelta(minutes=15, seconds=1)) is None
    w = news.window_at(fed - timedelta(minutes=15))
    assert w is not None and w.what == news.FED and w.end == fed + timedelta(minutes=90)
    assert news.window_at(fed + timedelta(minutes=45)) == w  # where 45 minutes ended: still held
    assert news.window_at(fed + timedelta(minutes=89, seconds=59)) == w
    assert news.window_at(fed + timedelta(minutes=90)) is None
    assert (
        w.words == "the Fed's decision at 19:00 UTC on 27 Jan: no new trade from 18:45 to 20:30 UTC"
    )
    summer = news.window_at(at(2027, 6, 9, 18, 0))  # 2:00 p.m. EDT
    for r in (w, summer):
        assert r is not None
        assert r.start.astimezone(news.NEW_YORK).strftime("%H:%M") == "13:45"
        assert r.end.astimezone(news.NEW_YORK).strftime("%H:%M") == "15:30"
    assert news.release(news.CPI, fed).end == fed + timedelta(minutes=15)


def test_after_its_calendar_no_news_is_never_assumed() -> None:
    last_day = at(2027, 12, 31, 23, 59)
    assert news.known(last_day) and news.wait_reason(last_day) is None
    assert not news.ending(at(2027, 12, 1, 23, 59)) and news.ending(at(2027, 12, 2))
    after = at(2028, 1, 1)
    assert not news.known(after) and news.next_window(after) is None
    reason = news.wait_reason(after)
    assert reason is not None and reason.startswith("WAIT — the news calendar ends 01 Jan 2028")
    assert news.wait_reason(at(2027, 1, 8, 13, 20)) == (
        "WAIT — news window: the US jobs report at 13:30 UTC on 08 Jan: no new trade from 13:15 "
        "to 13:45 UTC"
    )


def test_the_risk_check_holds_every_new_trade_in_a_window_and_never_an_exit() -> None:
    inside = replace(context(), now=at(2027, 1, 27, 19, 5))  # the Fed's decision
    d = evaluate(inside, POLICY)
    assert checks.r13_blackout(inside, POLICY).status is Status.FAIL
    assert "inside a news window: the Fed's decision at 19:00 UTC on 27 Jan" in d.plain_summary()
    assert not d.passed
    outside = replace(context(), now=at(2027, 1, 27, 20, 30))  # 15:30 New York: it ends
    assert checks.r13_blackout(outside, POLICY).status is Status.PASS
    after = replace(context(), now=at(2028, 1, 3))
    unknown = checks.r13_blackout(after, POLICY)
    assert unknown.status is Status.UNKNOWN and "next year's dates are needed" in unknown.message
    assert checks.r13_blackout not in checks.REDUCE_CHECKS  # an exit never meets it
    # the risk policy's own windows still come first
    policy = POLICY.model_copy(
        update={
            "blackout_windows": (
                BlackoutWindow(
                    start=inside.now - timedelta(hours=1),
                    end=inside.now + timedelta(hours=1),
                    reason="the owner's own window",
                ),
            )
        }
    )
    assert "the owner's own window" in checks.r13_blackout(inside, policy).message


def test_an_entry_must_leave_before_the_next_window_begins() -> None:
    """With Qodo's fifth review of PR #10: an entry handed to the broker carries the next
    blackout's start as the time it must leave by; a news window, or the calendar's end, is one."""
    before = replace(context(), now=at(2027, 1, 8, 12, 0))
    assert checks.next_blackout(before, POLICY) == at(2027, 1, 8, 13, 15)  # the jobs report
    late_in_2027 = replace(context(), now=at(2027, 12, 31, 12, 0))
    assert checks.next_blackout(late_in_2027, POLICY) == news.KNOWN_UNTIL
    own = POLICY.model_copy(
        update={
            "blackout_windows": (
                BlackoutWindow(
                    start=at(2027, 1, 8, 12, 30),
                    end=at(2027, 1, 8, 12, 40),
                    reason="the owner's own window",
                ),
            )
        }
    )
    assert checks.next_blackout(before, own) == at(2027, 1, 8, 12, 30)  # the sooner one
