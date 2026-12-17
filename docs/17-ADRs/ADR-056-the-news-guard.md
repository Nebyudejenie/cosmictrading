# ADR-056: The news guard

- **Status:** proposed, 2026-12-11 (S141d, the owner's "build the news guard", typed by them that day). It changes when a new trade may open, so it goes live only with the owner's OK.
- **Context:** the owner asked whether both robots skip new trades 15 minutes before and after big US news (jobs data, inflation, Fed decisions). They did not: no news window had ever been set (13 versions of the risk policy, none with one; R13 had refused 0 of 307 checks), and no economic calendar was connected. On 2026-12-09 at 19:00:01 UTC, the second of the Fed's decision, Robot A sent a BUY; Exness requoted it.

## Decision

1. **The windows:** 15 minutes before to 15 minutes after each release (that moment excluded), the owner's rule: the US jobs report (the BLS Employment Situation, 8:30 a.m.), US consumer prices (the BLS CPI, 8:30 a.m.), and US GDP with the PCE prices (the BEA's GDP and Personal Income and Outlays, released together at 8:30 a.m., one window). The Fed's decision (the FOMC statement on the second day of each meeting, 2:00 p.m.) has one window from 15 minutes before it to 90 minutes after: 13:45 to 15:30 New York, the whole press conference. The owner's changes: PCE and GDP added, and the Fed's window, 45 minutes on 2026-12-11 evening, widened to 90 on 2026-12-13. New York time as published, turned into UTC with New York's own clock, daylight saving included.
2. **The dates are the official calendars' only** (`trading.news.SOURCES`: the BLS schedules, the BEA's schedules for 2026 and 2027 and the Federal Reserve's meeting calendar, all read 2026-12-11; the statement time from the Fed's own statement, "For release at 2:00 p.m. EST"). The Fed's own events calendar lists the press conference ("2:30 p.m. FOMC Press Conference", December 2026), and it usually lasts about an hour. An earlier version of this ADR said the Fed's pages give it no time; the independent review found that wrong. The 45 minutes then chosen covered only its first 15 minutes, so the owner widened the window to 90 minutes, to 15:30 New York (2026-12-13). December 2026 is in the calendar too: the jobs report on the 4th, the Fed on the 9th, the CPI on the 10th and GDP with PCE on the 23rd (13:15 to 13:45 UTC).
3. **Where it holds** (the owner approved these choices on 2026-12-11):
   - **Both robots** check it on every decision inside a window, a signal or not, before anything is asked (`trend_test` for Robot A, `hfm_demo._decide_m1` for Robot B): each decision says "WAIT — news window: …", so their decision cards (the /why card, the dashboard) say it all through the window; a signal held keeps its side in the record, so the morning report counts the signals a window held, not every decision in it.
   - **The risk check R13** refuses any new trade in a window, on every account: a robot's, and a trade by hand from the dashboard.
   - **An exit, a stop-loss or a take-profit is never held back** (R13 is not among the exits' checks).
4. **The calendar runs to `KNOWN_UNTIL`** (1 January 2028). The morning report warns from 30 days before. After it, R13 is UNKNOWN and every new trade waits: no news is never assumed.
5. **Shown:** the dashboard's robot cockpit (the window now, or the next one), and the morning report (the next window, and the last window that held a signal, with how many for each robot).

## Consequences

- About 3 windows a month of 30 minutes each (the jobs report, the CPI, GDP with PCE), plus the Fed's 8 a year of 1 hour 45 minutes each (13:45 to 15:30 New York): a signal inside one is not taken, and the next is.
- The calendar is code, released and reviewed like any other: a date the BLS moves needs a release (runbook §15).
- The risk policy's own blackout windows still work as before, and come first.
- **Pending orders (closed by the independent review, 2026-12-13):** a pending order (an entry waiting at a level, S123) can fill at any moment of its life at Exness, so one whose life (1, 4 or 8 hours) meets a news window, or runs past the calendar's end, is refused when it is proposed, with the window's words (`exness_demo_trade._propose_pending`, `news.window_within`). The robots' own entries are immediate, never resting.
- **The pages say it:** the gold analysis page and Manual Trading show the window now, or the next one (`news.page_line`). Manual Trading also says that a trade the owner places in MT5 themselves is not held.
