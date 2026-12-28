# Paper book

A daily-bar, long and short paper-trading book for US ETFs and large-cap stocks on an Alpaca **paper** account. It decides once per session, about 16 minutes before the close, sends one net order per symbol, and journals every decision, order, fill and skipped trade.

The job of this build is a working, audited trading loop with measured costs. Performance figures are not kept in this document: each edge has its own results file, see [Edge results](#edge-results).

## How a session runs

| New York time | What happens |
|---|---|
| During the session, every 5 minutes | Monitor: heartbeat, equity mark, daily-loss and drawdown checks, safety exits for stock lots 15% against their entry, order and position checks |
| Close minus 16 minutes (15:44) | Close run: reconcile with the broker, build today's provisional bar, evaluate every sleeve, apply the portfolio caps, send market-on-close orders, write the decision packet |
| Close plus 20 minutes (16:20), then every 5 minutes | Reconcile run: read the fills, book them into lots, mark equity, compare journal and broker positions, and once no order is still working, write the close packet |
| After the close packet | Analyst (optional): operator digest, trade review, log triage, observe-only event-risk verdicts |

Early closes are read from the broker calendar and shift every time accordingly.

## The book

Rules are called sleeves. Each sleeve owns its lots, and the broker only ever sees the net position per symbol. The same sleeve and portfolio code runs in the backtest, in the simulator replay and against the broker.

| Sleeve | Side | Instruments | Rule | Status |
|---|---|---|---|---|
| `etf_dip_buy` | Long | Index and sector ETFs | RSI(2) below 10 while above the 200-day average; exit on a close above the 5-day average or after 10 sessions | Core |
| `index_weak_close` | Long | Index ETFs | Close in the bottom fifth of the day's range; exit at the next close | Core |
| `index_rally_fade` | Short | Index ETFs | RSI(2) above 90 while below the 200-day average; mirror exit | Probationary, quarter size |
| `stock_dip_buy` | Long | 101 large-cap stocks | Same rule as the ETF dip buy | Probationary, quarter size (1% of equity a name) |
| `stock_rally_fade` | Short | Stocks | RSI(2) above 90 while below the 200-day average, after an event-gap filter; mirror exit | Switched off |
| `stock_xs_reversal` | Long and short | Stocks | Weekly: buy the 10 weakest and short the 10 strongest five-day movers, sector neutral | Switched off |

Portfolio limits (fractions of equity, all in `config.yaml`): 10% per ETF position, 4% per long stock and 3% per short stock before the sleeve multiplier, 30% across index ETFs, 15% per stock sector, 60% long, 30% short, 80% gross. Entries that do not fit are skipped with a recorded reason.

Short selling works for ETFs and stocks: whole shares only, shortable and easy-to-borrow names only, separate short caps, and no order ever takes a position through zero.

Risk controls: a 2% daily loss blocks new entries for the session; a 10% drawdown from the equity peak blocks them until you resume; `pause` blocks entries, `kill` blocks every order. Exits keep working in every state except killed. A restart never changes the state.

## Edge results

An edge is one sleeve: a rule, its parameters, the instruments it trades and its size. Results are generated, dated and stored per edge in [`edges/`](edges/), never written into this document or into `config.yaml`:

- `edges/<sleeve>.json`: the sleeve's parameters and size, the simulation settings (window, data, universe, costs, caps), the code version and configuration fingerprint, and the results (trades, win rate, mean return and excess over SPY with t-statistics, equity statistics, and breakdowns by year, side, instrument group and exit reason). Each sleeve runs alone, with every other sleeve switched off, switched-off sleeves included.
- `edges/_book_as_configured.json` and `edges/_book_all_edges.json`: the enabled sleeves together, and every sleeve together.
- [`edges/SUMMARY.md`](edges/SUMMARY.md): one table over all of them.

Refresh them after any change to a rule, a parameter, the universe or the costs, and whenever you want current figures:

```bash
python -m book edges --start 2016-01-04 --end 2026-12-24 --refresh
```

`--refresh` downloads every symbol again; without it the cache is used. The command needs a checkout with the Python requirements installed (it writes into the repository, which the container image does not hold).

How to read a results file:

- The stock list is today's large caps, so stock figures carry survivorship bias.
- The back-test decides and fills on the same closing price. Live, the decision comes 16 minutes earlier. The fidelity report measures that gap.
- A t-statistic below about 2 in absolute value means the figure is not distinguishable from zero.

## Three services, three trust zones

| Service | Holds | Can do |
|---|---|---|
| `trader` | Alpaca paper keys | Trade the paper account, write the journal and the outbox |
| `watchdog` | Alert settings only | Read the heartbeat and alert when the trader is stale, paused or killed |
| `analyst` (optional) | The model provider's key | Read the outbox read-only, write reports and its own audit log |

The analyst has no broker keys, no journal access and no route to the trader. It cannot place, change or block an order. Every model call (including failures and budget refusals) lands in an append-only, hash-chained audit table with the full prompt, the raw response, the model id, token counts, cost and the linked decision. `python -m book.analyst verify-audit` checks the chain.

What the analyst produces for each session under `reports/<date>/` in its own data directory:

- `digest.md`: account, exposure, orders and fills with slippage, lots opened and closed, every skipped trade with its reason in plain language, then model-written notes.
- `review.md`: an assessment of each closed trade that separates process from outcome.
- `triage.md`: warnings and errors grouped by cause, with the operator action.
- `event_risk.json`: for each entry, whether the model would have vetoed it on the news. Observe only. `event-risk-study` compares vetoed and other trades once enough have closed; blocking is not implemented.

The research registry (`python -m book.analyst hypotheses ...`) holds pre-registered hypotheses and charges each test to a false-discovery budget before it runs.

This build trades paper only. `mode` must be `paper`, the adapter always builds a paper client and checks the endpoint, and no live path exists in the code.

## Getting started

You need Docker with Compose, and a dedicated Alpaca paper account with no other activity and short selling enabled.

Keys stay on the machine that runs the book. No key goes into this repository, a chat or a cloud coding session.

1. Create the secret files on the host:

   ```bash
   cp deploy/broker.env.example deploy/broker.env
   ```

   ```bash
   cp deploy/alerts.env.example deploy/alerts.env
   ```

   Fill in the paper key pair and at least one alert channel, then restrict the files. Compose reads `alerts.env` on the host, so only you need it:

   ```bash
   chmod 600 deploy/alerts.env
   ```

   Compose mounts `broker.env` into the trader as it is on the host, with the host file's owner and mode, and the trader runs as user and group 10001. Give that group read access and nobody else:

   ```bash
   sudo chgrp 10001 deploy/broker.env
   ```

   ```bash
   chmod 640 deploy/broker.env
   ```

   If the trader still cannot read it, `doctor` (step 3) says so.

2. Build the image, stamped with the commit so that every run in the journal records the code it ran:

   ```bash
   BOOK_BUILD_COMMIT=$(git rev-parse --short HEAD) docker compose build
   ```

3. Run the preflight. It sends no order:

   ```bash
   docker compose run --rm trader python -m book doctor
   ```

4. During market hours, prove the order path with one share:

   ```bash
   docker compose run --rm trader python -m book paper-smoke --confirm PAPER --symbol KO
   ```

5. Before 15:49 New York time (11 minutes before the close), learn whether the account accepts market-on-close orders:

   ```bash
   docker compose run --rm trader python -m book paper-smoke --confirm PAPER --symbol KO --cls
   ```

   If it reports a rejection, set `execution.style: limit_near_close` in `config.yaml`. The runner also falls back to a limit order on its own when the account refuses the close order type itself.

6. Sell the smoke share by running the first smoke command again: it sells the share the close probe left and ends flat. (`flatten` also sells it, but it pauses the book first; after it, run `docker compose run --rm trader python -m book resume`, or the service never enters a trade.) Check with `status` that the account is flat and the mode is `running`, then start the service:

   ```bash
   docker compose up -d
   ```

7. Send a test alert and look at the state:

   ```bash
   docker compose exec trader python -m book alert-test
   ```

   ```bash
   docker compose exec trader python -m book status
   ```

8. Optional analyst: put the model provider's key in `deploy/llm.key`, give it the same access as `broker.env` (`sudo chgrp 10001 deploy/llm.key`, then `chmod 640 deploy/llm.key`), set `llm.enabled: true` in `config.yaml`, then:

   ```bash
   docker compose --profile analyst up -d
   ```

Without Docker: `pip install -r requirements.lock.txt`, export `ALPACA_SECRETS_FILE=deploy/broker.env`, and run `python -m book serve`. The runtime directory is `BOOK_RUNTIME_DIR` when set, else `paths.runtime_dir` relative to the folder of the config file.

[OPERATIONS.md](OPERATIONS.md) covers the daily routine, every alert and every recovery step.

## Commands

`python -m book <command>` (inside the container: `docker compose exec trader python -m book <command>`).

| Command | Purpose |
|---|---|
| `doctor` | Preflight checks, no orders |
| `paper-smoke --confirm PAPER [--symbol S] [--cls] [--timeout SEC]` | One-share round trip, or a market-on-close probe |
| `serve` | The long-running service |
| `run-close`, `run-reconcile [--session-date D]`, `run-monitor` | Single cycles, for debugging; `--session-date` reconciles an earlier session |
| `status [--offline]` | Risk mode, heartbeat, lots, runs, orders, reconciliation |
| `pause --reason T`, `resume [--ack-drawdown]` | Block and allow new entries |
| `kill --reason T`, `unkill` | Block every order; leave that state for paused |
| `flatten --confirm PAPER [--timeout SEC]` | Close every lot with market orders (pauses first); skips symbols with a working order or a position that does not reconcile |
| `adopt --symbol S [--confirm PAPER]` | Show a symbol that does not reconcile; with `--confirm`, close its journal lots without trading |
| `alert-test` | Test every alert channel |
| `backtest --start D --end D [--cost-multiplier X] [--measured-costs] [--cache-dir DIR]` | Back-test the configured book on public daily data (cache: `<runtime>/cache`); `--measured-costs` uses the one-way costs measured from the journal's fills (`report costs`) in place of the assumptions |
| `edges --start D --end D [--cost-multiplier X] [--cache-dir DIR] [--out DIR] [--refresh]` | Back-test every sleeve alone, plus the book as configured and with every sleeve on; write one results file per edge and `SUMMARY.md` into `edges/` |
| `replay --start D --end D [--cache-dir DIR] [--store-dir DIR]` | Run the live cycles over history in the simulator (journal: `<runtime>/replay/<start>_<end>`) |
| `report fidelity\|performance\|evaluate\|costs [--out F]` | Reports from the journal; all four work without broker keys (fidelity then uses the sessions the journal knows) |

Analyst: `python -m book.analyst serve | run --date D [--job J] [--force] | verify-audit | budget | event-risk-study | hypotheses ...`.

## How the book is scored

1. **Execution fidelity, after 20 sessions** (`report fidelity`, NOT YET DUE before then): every scheduled run completed, no unreconciled position at any close, median realised cost within twice the assumption, fewer than 2% of orders rejected, and slippage against both the decision price and the official close.
2. **Performance, once at 6 months and once at 12 months** (`report evaluate`): a one-sided test of annualised alpha over SPY (Newey-West), at 1% and 4% significance. The start date is fixed at the first completed close run, and only daily returns after it count (performance uses the same rule). The command refuses before the due date, waits until a session on or after the due date is reconciled, and then computes each verdict exactly once. A horizon with fewer than 60 paired daily returns is stored as INCONCLUSIVE, never as a pass.
3. **Costs** (`report costs`): measured one-way cost per symbol and group against the assumptions in `config.yaml`. A group or symbol with at least 20 fills gets its measured median, which `backtest --measured-costs` uses in place of the assumption.

`report performance` is available at any time and prints per-sleeve results against the benchmark, with the warning that a few months cannot separate skill from luck.

## Configuration

`config.yaml` holds everything that is not a secret: the universe (`universe/stocks.csv` for the stock list), the sleeves with their parameters, position sizes and caps, risk limits, execution timing, data feeds, cost assumptions, the evaluation rule and the analyst settings. Unknown keys, wrong types and out-of-range values stop the program at start, including a bad parameter in a disabled sleeve.

Free-plan data works: completed bars come from the consolidated feed with its 15-minute delay, and the last minutes and quotes come from IEX.

## Repository layout

```
book/              the package
  models.py, interfaces.py, config.py   shared types, protocols, configuration
  indicators.py, universe.py, sleeves/  signals and rules
  portfolio.py                          sizing, caps, netting, fill attribution
  backtest.py, stats.py, public_data.py research
  edges.py                              per-edge simulation and results files
  alpaca.py, sim.py                     broker adapter and simulator
  store.py                              SQLite journal
  execution.py, risk.py, runner.py      orders, risk state, the daily cycles
  outbox.py, costs.py, report.py        packets, cost measurement, reports
  alerts.py, watchdog.py, cli.py        alerting and the command line
  analyst/                              the model-backed analyst service
config.yaml, universe/stocks.csv
edges/                                  generated results, one file per edge (python -m book edges)
compose.yaml, Dockerfile, deploy/       deployment and secret templates
requirements.txt                        direct dependencies, from which the lock is resolved
requirements.lock.txt                   the full pinned set that the image, CI and pip install
tests/                                  hermetic test suite
```

Run the tests with:

```bash
python -m pytest tests -q -p no:cacheprovider
```

## Known limits

- Alpaca's paper simulator fills close orders at the quote a few seconds before the close, fills partially at random about one time in ten, and ignores dividends, borrow fees and corporate actions. A split in a held name shows up as a price jump and a warning.
- Market-on-close support on a given account is unconfirmed until the `--cls` smoke test runs.
- There is no earnings calendar. The event-gap filter and the observe-only analyst verdicts are the only event awareness.
- The watchdog runs on the same host as the trader, and nothing outside the host checks either of them. If the host, Docker or the network fails, every alert goes quiet at once, so treat a missing daily close-run summary alert as a fault.
- One trader process per account. A lock file (`<runtime>/trader.lock`) stops `serve` and a manual cycle, `flatten`, `adopt` or `paper-smoke` from working on the journal at the same moment: the second one exits with an error, and the service tries again later: the close run every minute (with one critical alert, because the window is short), the start-up catch-up every five minutes.
- The back-test applies the minimum-price and dollar-volume filters to the prices a share actually traded at, rebuilt from the data source's split events, so a stock that split later is no longer refused on days when it traded above the floor. Dividends still scale the prices the indicators read, as intended. The rebuild trusts the source's split list, which also records some spin-offs as fractional splits, and a replay assumes today's split factor is yesterday's, so on the day a split takes effect its price floor reads the pre-split price.

## History

This repository previously held an intraday rule system with a research factory. Its last commit is `98569a3`. The pre-registered evaluation of 29 October in that system can only be run from a checkout of commit `4d82354` with that system's recorded data.
