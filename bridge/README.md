# COSMICTRADING MetaTrader 5 bridge (HFM, ADR-028)

One small program that runs on **Windows** next to a logged-in MetaTrader 5 terminal. It connects the terminal to the portal. Outbound HTTPS only, demo accounts only, buys and protective stops on positions only.

## What it needs

- MetaTrader 5, logged in to the HFM **demo** account, with the password **saved**. Check **Tools → Options → Expert Advisors**: "Disable algorithmic trading via external Python API" must be unticked.
- Python 3.11+ for Windows, and the official package: `python -m pip install --user MetaTrader5==5.0.6231`.
- A folder on the PC containing:

  | File | Content |
  |---|---|
  | `cosmic_mt5_bridge.py` | this program |
  | `config.json` | see below |
  | `bridge_token.txt` | the same value as the server's `secrets/hfm_bridge_token` |
  | `cf_access.json` | Cloudflare Access service token `{"client_id": …, "client_secret": …}` |

`config.json`:

```json
{
  "url": "https://staging.cosmictrading.bond",
  "bridge": "hfm-demo",
  "terminal": "C:\\Program Files\\MetaTrader 5\\terminal64.exe",
  "symbols": ["XAUUSD", "#BTCUSD"],
  "token_file": "bridge_token.txt",
  "cf_access_file": "cf_access.json"
}
```

## Running

Start `start-bridge.bat`, which runs `python cosmic_mt5_bridge.py config.json` and starts it again 10 s after it stops, and keep its window open. On the owner's PC it starts at logon, from `COSMICTRADING MT5 bridge.cmd` in the Windows Startup folder (since 2026-10-18; delete that file to stop it). `run-bridge.bat` runs it once, without the restart loop. Its log is `bridge.log`, and finished commands are recorded in `journal.jsonl` (do not delete it while orders are open). When the computer or MT5 is off, the portal shows HFM as unavailable and nothing new is sent.

## Updating

Version 2 (2026-10-16) sends the stop-loss with each entry. The server refuses entries with a stop while an older bridge is connected, so update the bridge when the server is updated.

Version 3 (2026-10-22) also reports each symbol's swap mode, triple-swap day and point size, so the server can count the overnight swap in its tests (ADR-032 addendum). Nothing else changes: an older bridge keeps working, and the swap is then shown as "not reported yet".

To update:

1. Copy the new `cosmic_mt5_bridge.py` into the folder.
2. End the running bridge's `python` process; `start-bridge.bat` starts it again within 10 s with the new code.
3. Check `bridge.log`: it shows the start, and the portal's HFM prices stay fresh.

## Production

Since 2026-10-22 the bridge runs on a dedicated Windows VM on the owner's Proxmox host (ADR-027), in `C:\Users\cosmic\cosmic-bridge`, with Python 3.11.9 and `MetaTrader5==5.0.6231`. Windows signs in by itself, and the scheduled task "COSMICTRADING MT5 bridge" runs `start-bridge.bat` at that sign-in and every 5 minutes if it is not running. The owner's PC no longer runs it (docs/15 §11).

MT5 does not accept a saved login copied from another computer ("Accounts deleted due security reason"), so a new machine needs the demo password typed once in MT5. After an account change, check that Algo Trading is on.

## A second bridge (S74)

A second robot trades its own HFM demo account through a second MT5 terminal and bridge on the same computer:
- **MT5:** a portable copy of the MT5 folder, started with `/portable`, logged in to the second demo account with the password saved. Its options are the same as the first terminal's.
- **Bridge folder:** `C:\Users\cosmic\cosmic-bridge-2`, with the same files.
- **`config.json`:** `"bridge": "hfm-demo-2"` and the portable terminal's `terminal64.exe` path.
- **`bridge_token.txt`:** the same value as the server's `secrets/hfm_bridge2_token`.
- **Startup:** its own scheduled task, "COSMICTRADING MT5 bridge 2".

The bridges never share a terminal or an MT5 account. The server refuses a second bridge signed in to the first account.

## Version 7: accounts from the portal, and the read-only third terminal (S83)

- **Signing in comes from the portal:** Admin → Broker Connections. A terminal's MT5 is signed in to the account saved there, with its password, by the bridge (`LOGIN`). Nobody needs to sign in on the bridge computer, except when MT5 asks for something only a person can do.
  - An account MT5 is already signed in to is only checked (`VERIFY`), never signed in again.
  - A refused sign-in signs MT5 back in to the account it had.
  - The password is used once for `mt5.login` and is never written to `journal.jsonl` or `bridge.log`.
- **Every order names its account** (`expected_account`); MT5 signed in to any other account refuses it, sending nothing.
- **A third terminal for a REAL account, read-only:**
  - folder `C:\Users\cosmic\cosmic-bridge-3`, with its own portable MT5;
  - `config.json`: `"bridge": "hfm-real"` and `"read_only": true`;
  - `bridge_token.txt`: the server's `hfm_bridge3_token`;
  - its own scheduled task.
  It reports the account and signs in; it refuses every trading command, whatever the server sends. The portal holds the REAL account only with its investor (read-only) password.
- **The Exness demo on terminal 3 (version 15, ADR-042):** a second bridge program on the same MT5, bound to the owner's Exness demo:
  - folder `C:\Users\cosmic\cosmic-bridge-3d`;
  - `config.json`: `"bridge": "exness-demo"`, the same `"terminal"` as terminal 3, `"symbols": ["XAUUSD"]` (the owner's demo is a Pro account), and `"only_account"`, the demo's fingerprint (written on the bridge computer once the demo is signed in, never sent by the server);
  - `bridge_token.txt`: the server's `exness_demo_token`;
  - its own scheduled task.
  While that demo is signed in, it reports and trades like the HFM demos' bridges. While any other account is signed in (the real one above all), it reports nothing, refuses every command and signs the terminal in to no other account. Terminal 3's own bridge stays read-only.
- **Terminals 4 and 5, Robot C's and Robot D's own Exness demos (S151a, ADR-061):** each its own portable MT5 and its own bridge folder (`C:\Users\cosmic\cosmic-bridge-4`, `-5`), set up like terminal 2's:
  - `config.json`: `"bridge": "exness-demo-4"` (or `-5`), that terminal's own `"terminal"`, `"symbols": ["XAUUSD"]` (Pro demos) and `"only_account"`, the demo's fingerprint, written before the bridge first starts (a bridge never runs unbound);
  - `bridge_token.txt`: the server's `exness_demo4_token` (or `exness_demo5_token`), copied from the server without being shown;
  - its own scheduled task, made from task 2's (no time limit, restarted every 5 minutes if it is not running).
  They trade only their own demo, and never feed the gold candles: those come from terminals 1 to 3.
- **Before bridge 7 is installed:** the portal can still verify the demo account a terminal is already signed in to, from that terminal's report (no command, no password). Every other test needs version 7.

## Version 8: the fast lane (S87)

The owner's rule (2026-11-12): an order leaves for HFM within one second of its prediction, or not at all.

- **Why:** the report (`/bridge/v1/sync`) carries the whole account. Measured on the owner's demo it arrives every two to three seconds, so HFM's price reached the robot that late and an order waited for the next report.
- **The fast lane** is a second request the bridge keeps open all the time, on one connection that stays up (`/bridge/v1/fast`), in its own thread:
  - up: HFM's newest prices, a few times a second, and the results of the orders it ran;
  - down: an order, the moment one waits (the server holds the request for up to a quarter of a second and answers at once when an order arrives).
  The order is sent to MT5 at once. The report then follows immediately.
- **It starts only when the server offers it** (the report's answer says so). With an older server, version 8 behaves like version 7. If the lane fails, orders go with the report as before, and the robot opens nothing until the lane is back.
- **Only orders travel on it** (SUBMIT, CANCEL), and only beside a fresh report of the demo account. Sign-ins and candles still go with the report.
- **An order's time limit (`ttl_ms`):** how long the order may still be sent, counted here from its arrival, on this computer's clock. Past it, the order is refused and nothing is sent.
- **Only one thread ever calls MT5:** the main one, as in every version. The report and the fast lane each wait on the network in their own thread and pass what arrives to it through a queue. So an order never waits for a request in flight, the account is read as of one moment (no order runs between its four readings), and only one command runs at a time.
- **The order of things:** every finished command gets a number, and every report says how many were finished when it read the account. The server reads a command's outcome only from a report that has reached its number.
- **Measured and reported:** per order, how long it waited here and how long HFM took to answer; per report, how long the snapshot and the request took.
- **`config.json`:** nothing to add. `"fast_lane": false` switches the lane off.
- **Installing it** is the same as every version: replace `cosmic_mt5_bridge.py` in the bridge folder and restart its scheduled task. Positions and orders at HFM are not touched by it; MT5 stays signed in.

## Version 9: several lanes at once (S90)

- **Measured with version 8 on the owner's path (2026-11-13):** the round trip from the bridge computer to the server through the internet was about 0.37 s (0.06 s the day before). With one lane no request waits at the server while an answer and the next request are on their way, so an order arriving then waited up to a whole round trip more.
- **Three order lanes:** three requests held open at the server, each on its own connection, each for up to a second, started a third of a second apart. An order nearly always finds one already waiting.
- **A price lane:** HFM's newest prices every quarter of a second, never held; it takes an order too when one waits.
- **Nothing else changes:** only the main thread calls MT5; an order's time limit, the numbering of commands and reports, and the fallback to the report are as in version 8. No setting to add.

## Version 10: the direct link on the home network (S91)

- **Why:** the round trip through the internet changes from day to day (0.02 to 0.43 s, measured 2026-11-12 to 14). Where the bridge computer and the server share a home network, they are a few milliseconds apart.
- **The link:** one SSH connection to the server, kept open by the bridge (the Windows OpenSSH client), that forwards a port on this computer's loopback to the relay on the server's loopback. The same requests travel through it, with the bridge's token.
- **What the connection can do on the server:** forward to that relay, and nothing else: no command, no terminal, no other port. The relay reaches the bridge's two addresses only.
- **The server is checked:** its key is stored beside the config, and the bridge refuses any server that shows another (it then uses the internet path).
- **Fallback at every request:** when the tunnel is down, or a request on it fails, the same request goes over the internet path at once, and the link is tried again a few seconds later. Nothing waits for the link. The tunnel is started again when it ends, and it ends with the bridge (also when the bridge is stopped by force).
- **`config.json`:** a block `"direct": {"host": "<the server's home-network address>", "user": "<the link's sign-in>", "key_file": "<file>", "known_hosts_file": "<file>"}`; both files are named relative to the config and must have no spaces in their path. Without the block, version 10 runs as version 9.
- **Setting it up:** the key pair is made on this computer and only its public half leaves it; the server's side is set up by a release (docs/12 §10). Until then, or if the server refuses the sign-in, the bridge uses the internet path and tries the link ever more rarely.
- **In `bridge.log`:** "the direct link is up", "the direct link failed (…); the internet path carries on", "the direct link is back", "the direct link ended (…)".

## Version 11: the fallback takes over at once (S94)

- **Why:** on 2026-11-17 this computer's network paused for six seconds (a Windows security update). The link came back by itself, but each lane's request over the internet path waited 15 seconds on a connection that had lain unused since the link came up, and the lanes carried nothing for 18 seconds.
- **A kept connection that lay unused for more than 20 seconds is not used again:** the request opens a new one.
- **An answer is waited for as long as the request may be held by the server, and a little:** one second more on the link, four over the internet (it was a fixed 15).
- **Nothing to set.** Installing it is the same as every version.

## Version 12: a held window never stops the bridge (S95)

- **Why:** on 2026-11-17 the bridge's window took no lines (Windows holds a console program while text is selected in its window), and the bridge stopped with it until it was restarted, three hours later.
- **Now** every line goes to `bridge.log` at once, and lines for the window wait in a queue written by a thread of their own; while the window is held they wait, then are dropped. The bridge itself never waits for its window. `bridge.log` says when the window takes no lines.
- **If the window looks frozen:** click into it and press Esc. Nothing else is needed; the bridge has kept working.

## Version 17: orders that wait for gold to reach their price (S123)

- **Why:** the owner's pending orders on their Exness demo (ADR-044).
  - A BUY above the price waits until gold rises to it; a SELL below the price waits until gold falls to it.
  - A BUY below the price and a SELL above it already waited as limits.
- **How:**
  - An entry with `order_type` STOP_LIMIT is placed as MT5's BUY STOP or SELL STOP at its `stop_price`, with its stop-loss and take-profit, and left at the broker.
  - It is never placed when the price is already at its level (EXPIRED: nothing placed), and never as immediate-or-cancel.
  - The server cancels it when its time is up.
- **Where:** terminal 3's demo bridge (`exness-demo`) only. The server never sends such an order to an older bridge: an older bridge would take it as a limit and fill it at once.
- **Nothing to set.** Installing it is the same as every version.

## Version 18: the time limit looked at again, and a capped log (S141e)

- **Why:**
  - An order that must leave within its time (`ttl_ms`, version 8) was checked as its command started. Before MT5 is asked, the bridge looks the order up in the account's history (never twice), which took up to 0.2 s (Qodo's review of 2026-12-15). The news guard's window opens 15 minutes before the news, so this was harmless, but "never late" should hold to the moment the order is sent.
  - `bridge.log` had no cap: it grew for as long as the bridge ran (the reliability report of 2026-12-13).
- **Now:**
  - The time limit is looked at again at the very moment MT5 is asked. Past it, the order fails with "late: … nothing was sent", as before.
  - `bridge.log` holds at most 10 MB. It then becomes `bridge.log.1`, the older ones move up to `bridge.log.5`, and the oldest is dropped: 60 MB at most. If Windows refuses the move (the file held open by another program), every line still goes to `bridge.log`, and the move is tried again a minute later.
- **Nothing to set.** Installing it is the same as every version, while gold is closed.
