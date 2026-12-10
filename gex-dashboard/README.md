# GEX Monitor

Gamma exposure dashboard for SPY, QQQ, SPX, NDX, ES and NQ. Python 3.9+ only, no packages to install.

## Run

On Windows, double-click `start_dashboard.bat` (starts the server and opens the page). To have it start by
itself every time you log in, run `install_autostart.bat` once (`uninstall_autostart.bat` undoes it).

```
cd gex-dashboard
python3 server.py            # live data, open http://localhost:8050
python3 server.py --demo     # synthetic data, to try it offline or on weekends
```

Options: `--port 8050`, `--refresh 60` (seconds between data pulls).

The UI uses IBM Plex Sans and Plex Mono, bundled in `static/fonts/` (OFL licence), so it looks the same offline.

## What it shows

- **Regime banner**: positive/negative regime, above/below HVL, net GEX, mean reversion vs trend.
- **Levels view**: net dealer gamma per strike (green +, red −) with GEX 1–10 labels, HVL, call resistance,
  put support and the 1-day max/min.
- **Price view**: candlesticks (white up, blue down) or a line, on 1/5/15/30/60-minute bars (Schwab, or Yahoo),
  with the largest GEX levels drawn as rows of dots, one per bar. A dot's size and brightness is the net gamma at
  that strike at that time, so a level visibly builds or unwinds through the day (yellow = positive, purple =
  negative, white = the largest level). Labels show each level's strength vs the largest (%) and ▲/▼ for building
  or unwinding. Top 5/8/12 picks how many levels; the overlay menu adds another instrument's top levels
  (SPY, SPX, QQQ or NDX; by default the paired one, e.g. SPY on SPX, QQQ on NDX), converted to this price by the
  ratio of the two prices. Per-strike history is kept in `premium_data/nodes_<date>.json`
  and only builds while the server is running (start it before the open); until then dots show today's value.
- **Zoom** on every view: scroll to zoom, drag to pan, scroll over the price axis (or hold Shift) to zoom price,
  double-click or Reset to go back. The +/− buttons do the same. Full screen button (or press F) on every view.
- **GEX by DTE view**: gamma per strike stacked and coloured by days to expiry (0DTE, 1-2d, 3-7d, 8-30d, 31d+)
  with call wall, put wall and max pain.
- **Greeks view**: delta, vanna and charm exposure per strike (or gamma), with a summary line: which way charm
  and vanna hedging pushes (dealers buy or sell), and a "hedging lean" when both agree.
- **Strike ladders** (Price view, right side): net GEX per strike for the current instrument, the overlay or its
  paired index / ETF, and more columns when the window is wide, coloured purple (most negative) to yellow (most
  positive). White strike = spot, ★ = largest level, chips = change since the first reading today. Click a row to
  open that instrument. The Ladders button collapses or expands them.
- **Net premium view**: price line with net call premium and net put premium through the session, a Net Prem
  toggle (calls minus puts), and net volume (bullish minus bearish contracts) as a green/red area underneath.
  Totals across the top: volume, gross premium, net call, net put, net premium. See "Net premium" below for how
  it is estimated from free data.
- **Side panel**: a Dealer positioning card (long or short gamma, net GEX, DEX, vanna, charm and a plain-language read),
  all levels with distance from price, the GEX 1–10 list, call/put GEX and P/C OI ratio. Click a section header to
  collapse or expand it; the app remembers your choice.
- **All-tickers table** for SPY, QQQ, SPX, NDX, ES, NQ. Click a row to open it. Hover any chart for details.

Definitions: HVL = price where total dealer gamma changes sign (re-priced across ±6% with Black-Scholes and each
contract's IV). Call resistance / put support = strike with the most call / put gamma. GEX 1–10 = strikes ranked
by size of net gamma. Max pain = strike where option holders' total payout would be smallest.
1D max/min = spot ± at-the-money IV of the nearest expiry / sqrt(252).
Expiry filter: 0DTE, ≤1 day, ≤1 week, ≤45 days, all. After the close, "0DTE" means the next session's expiry.

## Data

- **Options**: CBOE's public delayed quotes (about 15 minutes behind, free, no key):
  `https://cdn.cboe.com/api/global/delayed_quotes/options/{SPY|QQQ|_SPX|_NDX}.json`
- **ES / NQ**: there is no free futures-options feed, so ES uses SPX + SPY options and NQ uses NDX + QQQ options,
  with every strike rescaled by `futures price / index (or ETF) price`. The futures price comes from Yahoo
  (`ES=F`, `NQ=F`); you can type your own in the "Futures px" box. The dashboard labels this as an approximation.
- Open interest only updates once a day (overnight), so intraday GEX changes come from price and IV, not new positions.

## Greeks

All computed with Black-Scholes from each contract's IV, in dollars of the underlying:

- **Delta** = delta × OI × 100 × spot. Calls add, puts subtract, so it shows which way positioning leans.
- **Vanna** = how much dealers would buy (+) or sell (−) to stay hedged if implied vol fell 1 point.
  Falling IV with positive vanna is the classic "vol crush rally". If IV rises, flip the sign.
- **Charm** = how much dealers would buy (+) or sell (−) from one day of time decay (for 0DTE, from now to the
  close). This is the drift that tends to show up in the afternoon and into expiry.

Vanna and charm use the same dealer model as GEX (long calls, short puts). Like GEX, they show likely hedging
pressure, not a guarantee of direction.

## Net premium (estimated)

Services like Unusual Whales build net premium from every individual options trade. The free CBOE feed only gives a
snapshot per contract (today's volume, last trade, bid, ask), so the server polls it every `--refresh` seconds and:

- counts new contracts traded since the previous snapshot, priced at the last trade (x100);
- signs them by where the last trade sat in the bid/ask spread: at the ask = bought (+), at the bid = sold (−),
  in between = partly each. Net call / net put premium = signed premium summed since tracking started.

Limits: it only measures flow while the server is running (start it before 9:30 ET; a restart picks up where it
left off from `premium_data/`), points are about 15 minutes behind on CBOE (live with Schwab), and the side of each trade is inferred from one
snapshot rather than known. ES/NQ use SPX + SPY / NDX + QQQ flow. In `--demo` it shows a synthetic session.

## Model assumptions

Standard public GEX convention: dealers are long calls and short puts, so call gamma is positive and put gamma
negative. `GEX = gamma × OI × 100 × spot² × 0.01`. Real dealer positioning differs (customers sell calls too),
so treat levels as a map of where hedging flows are likely, not a guarantee. Not investment advice.

## Real-time data with Schwab (free with a thinkorswim account)

The CBOE feed is about 15 minutes behind. Your Schwab / thinkorswim account gets you real-time option chains,
greeks, open interest and quotes through Schwab's free Trader API. You register an "app" once, and approval
can take a few days.

1. Go to https://developer.schwab.com and create a developer account. It's separate from your brokerage
   login, so sign up with your email.
2. Dashboard → Apps → **Create App**. Pick the API product **Market Data Production** (adding
   "Accounts and Trading Production" too is fine). Callback URL: `https://127.0.0.1`. Any app name works.
3. Wait until the app's status says **Ready For Use**. It says "Approved – Pending" first, which can last a few days.
4. Open the app's details, copy the **App Key** and **Secret**, then run:
   ```
   python3 schwab.py setup
   ```
   Paste the key and secret. A browser opens on Schwab's login: log in with your normal Schwab / thinkorswim
   username, accept, and pick your account. The browser then lands on a page that doesn't load
   (`https://127.0.0.1/?code=...`). That's expected: copy the whole address and paste it into the terminal.
5. Check it with `python3 schwab.py test`, then start the dashboard as usual (`python3 server.py`). The status line
   under the header says "Schwab real-time". With real-time data you can refresh faster: `python3 server.py --refresh 30`.

Schwab makes you log in again every 7 days: run `python3 schwab.py login`. If Schwab fails for any reason
(expired login, outage), the dashboard falls back to CBOE delayed data and Yahoo and says so in the status line.
ES / NQ futures quotes come from Schwab if your account has futures enabled, otherwise from Yahoo.
Keep `schwab_config.json` and `schwab_tokens.json` private: they let anyone read market data as you.
Don't share the folder with them in it. `python3 server.py --provider cboe` forces the free feed.

## Swapping in a paid feed

Write a class in `providers.py` with `get_chain(symbol) -> Chain` (list of `Option`: strike, expiry,
is_call, open_interest, iv, gamma) and add it to `PROVIDERS`, then run `python3 server.py --provider yourname`.
A real ES/NQ options feed (CME via Databento, IBKR, etc.) can replace the approximation by giving the `ES`
and `NQ` entries in `server.py` their own chain instead of the index legs.

## MotiveWave study (plots the levels on your chart)

`motivewave/GexLevels.jar` draws HVL, call resistance, put support, 1D max/min and GEX 1–10 as
horizontal lines, refreshed from the dashboard server every 60 seconds.

1. Keep the dashboard server running (`python3 server.py`).
2. Copy `motivewave/GexLevels.jar` into the `MotiveWave Extensions` folder in your home folder
   (Mac: `/Users/<you>/MotiveWave Extensions`), then restart MotiveWave.
3. On a chart: Study menu → **GEX → GEX Levels**.

It picks the instrument from the chart symbol (ES/MES → ES, NQ/MNQ → NQ, SPY, QQQ, SPX, NDX), or set it in
the study settings. On ES/NQ it sends the chart's own price to the server, so levels line up with the exact
contract on your chart. Settings also cover the dashboard URL, expiry window, how many strikes, refresh and colors.

If the prebuilt jar fails to load, rebuild it against your SDK: download `mwave_sdk.jar` from
https://motivewave.com/sdk.htm, install a JDK (11+), then run `sh motivewave/build.sh /path/to/mwave_sdk.jar`.

The server also exposes the levels as plain text at `http://localhost:8050/api/levels?inst=ES`
(params: `inst`, `dte`, `top`, `px`) for any other platform.
