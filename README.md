# Paper book

A daily-bar, long and short paper-trading book for US ETFs and large-cap stocks on an Alpaca **paper** account. It decides once per session, about 16 minutes before the close, sends one net order per symbol, and journals every decision, order, fill and skipped trade.

The job of this build is a working, audited trading loop with measured costs. Performance figures are not kept in this document: each edge has its own results file, see [Edge results](#edge-results), and new rules are tested in the [Research loop](#research-loop).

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
| `multi_asset_trend_follow` | Long | Index and sector ETFs plus eight bond, gold, commodity, international and real-estate ETFs | Hold while the 63-session return is positive and the close is above the 200-day average; exit on a close below that average | Probationary, 1% of equity a position |
| `stock_rally_fade` | Short | Stocks | RSI(2) above 90 while below the 200-day average, after an event-gap filter; mirror exit | Switched off |
| `stock_xs_reversal` | Long and short | Stocks | Weekly: buy the 10 weakest and short the 10 strongest five-day movers, sector neutral | Switched off |

Portfolio limits (fractions of equity, all in `config.yaml`): 10% per ETF position, 4% per long stock and 3% per short stock before the sleeve multiplier, 30% across index ETFs, 40% across sector and other ETFs, 15% per stock sector, 10% per symbol, 60% long, 30% short, 80% gross, 40 positions, and no order under 200 dollars. Entries that do not fit are skipped with a recorded reason.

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

## Research loop

The book started with four rule types from one family (short-term mean reversion); trend following came in through this loop. The research loop is how a new rule, or a variant of an old one, earns a place without being picked because it looked best after the fact. Results live in [`research/`](research/), never in this document.

A **grid** is one question written down before it is run: a rule template, its instruments, a handful of parameter variants and two date windows. Grid files are in `research/grids/`. A sweep does four things in a fixed order:

1. It back-tests every variant alone, through the same sleeves, planner and cost model as the trader.
2. It chooses one variant on the **in-sample** window only (the highest alpha t-statistic against SPY among variants with enough trades).
3. It tests that one variant on the **holdout** window, which played no part in the choice.
4. It charges the test to a false-discovery budget of 5% (LORD++) and appends it to `research/ledger.jsonl`, whatever the outcome.

So a grid costs one budgeted test however many variants it holds, and a grid that was tested once is refused a second time. Verdicts: **confirmed** beat its budget level; **candidate** did not, but alpha has a t-statistic of at least 1 in both windows, and at three times the cost it still shows positive alpha and a positive mean trade; **rejected** is the rest. A candidate is an argument for a small probationary paper sleeve, where live results judge it. Nothing in the loop changes `config.yaml` or the running book: you decide.

```bash
python -m book research templates
```

```bash
python -m book research check research/grids/*.yaml
```

```bash
python -m book research look research/grids/03_multi_asset_trend_follow.yaml
```

```bash
python -m book research sweep research/grids/my_new_grid.yaml
```

`templates` lists the rules a grid may use and the range of every parameter. `check` validates grid files. `look` runs the in-sample window only and records nothing, so you can shape an idea without spending its holdout. `sweep` runs the test and writes `research/results/<id>.json` (the specification, every variant in both windows, the choice and the test) and [`research/SUMMARY.md`](research/SUMMARY.md).

Rule templates: `dip_buy`, `rally_fade`, `weak_close`, `down_streak`, `trend_follow`, `breakout`, `breakdown`, `turn_of_month`, `xs_reversal` and `xs_momentum`. Each is an ordinary sleeve kind, so a variant that passes can go into `config.yaml` exactly as tested. ETF grids choose on 2003 to 2015 and test from 2016. Stock grids use `universe/stocks_2016.csv` (the large caps of January 2016, so that today's winners are not picked in hindsight), choose on 2016 to 2020 and test from 2021. A grid may add other ETFs (bonds, gold, commodities, international); they are sized and capped as sector ETFs, exactly like `universe.extra_etfs` in `config.yaml`.

The model can propose grids:

```bash
python -m book.analyst grids propose
```

It needs `llm.enabled` and `llm.hypothesis_proposals` in `config.yaml` and the model key, and it runs from a checkout. The model sees the templates and the verdict of every earlier test, and returns up to five grids. It can only pick from the templates and stay inside their ranges, it cannot choose the windows, and nothing it proposes is run: each proposal is a file in `research/proposed/` for you to read and then sweep, or delete.

How to read the results:

- The budget is strict. With a handful of earlier tests, a new one needs a t-statistic above 3 to be confirmed.
- Alpha against SPY is the test because that is how the book is scored. A long rule can make money on every trade and still show no alpha: it earned market exposure.
- The holdout wears out. Every grid reuses the same recent years, and each result you read shapes the next idea. The paper book's own record is the only test that stays clean.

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

The analyst has two research routes. `python -m book.analyst grids propose` asks the model for research grids built from the rule templates (see [Research loop](#research-loop)); a person reviews each one before it is run. The registry (`python -m book.analyst hypotheses ...`) holds pre-registered hypotheses for ideas the templates cannot express, such as event and text signals, and charges each test to a false-discovery budget before it runs.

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
| `research templates \| check GRID... \| look GRID... \| sweep GRID... \| summary [--dir DIR] [--cache-dir DIR] [--refresh]` | The research loop: list the rule templates, validate grid files, run a grid in-sample only, or choose in-sample, test the holdout once and record the test in `research/` |
| `replay --start D --end D [--cache-dir DIR] [--store-dir DIR]` | Run the live cycles over history in the simulator (journal: `<runtime>/replay/<start>_<end>`) |
| `report fidelity\|performance\|evaluate\|costs [--out F]` | Reports from the journal; all four work without broker keys (fidelity then uses the sessions the journal knows) |

Analyst: `python -m book.analyst serve | run --date D [--job J] [--force] | verify-audit | budget | event-risk-study | grids propose | hypotheses ...`.

## How the book is scored

1. **Execution fidelity, after 20 sessions** (`report fidelity`, NOT YET DUE before then): every scheduled run completed, no unreconciled position at any close, median realised cost within twice the assumption, fewer than 2% of orders rejected, and slippage against both the decision price and the official close.
2. **Performance, once at 6 months and once at 12 months** (`report evaluate`): a one-sided test of annualised alpha over SPY (Newey-West), at 1% and 4% significance. The start date is fixed at the first completed close run, and only daily returns after it count (performance uses the same rule). The command refuses before the due date, waits until a session on or after the due date is reconciled, and then computes each verdict exactly once. A horizon with fewer than 60 paired daily returns is stored as INCONCLUSIVE, never as a pass.
3. **Costs** (`report costs`): measured one-way cost per symbol and group against the assumptions in `config.yaml`. A group or symbol with at least 20 fills gets its measured median, which `backtest --measured-costs` uses in place of the assumption.

`report performance` is available at any time and prints per-sleeve results against the benchmark, with the warning that a few months cannot separate skill from luck.

## Configuration

`config.yaml` holds everything that is not a secret: the universe (`universe/stocks.csv` for the stock list; `extra_etfs` are traded only by a sleeve that sets `include_extra_etfs`), the sleeves with their parameters, position sizes and caps, risk limits, execution timing, data feeds, cost assumptions, the evaluation rule and the analyst settings. Unknown keys, wrong types and out-of-range values stop the program at start, including a bad parameter in a disabled sleeve.

Free-plan data works: completed bars come from the consolidated feed with its 15-minute delay, and the last minutes and quotes come from IEX.

## Repository layout

```
book/              the package
  models.py, interfaces.py, config.py   shared types, protocols, configuration
  indicators.py, universe.py, sleeves/  signals and rules
  portfolio.py                          sizing, caps, netting, fill attribution
  backtest.py, stats.py, public_data.py research
  edges.py                              per-edge simulation and results files
  research.py                           rule templates, grids, budgeted holdout tests
  alpaca.py, sim.py                     broker adapter and simulator
  store.py                              SQLite journal
  execution.py, risk.py, runner.py      orders, risk state, the daily cycles
  outbox.py, costs.py, report.py        packets, cost measurement, reports
  alerts.py, watchdog.py, cli.py        alerting and the command line
  analyst/                              the model-backed analyst service
config.yaml, universe/stocks.csv        the traded universe; universe/stocks_2016.csv is for research
edges/                                  generated results, one file per edge (python -m book edges)
research/                               grid files, the test ledger and results (python -m book research)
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
