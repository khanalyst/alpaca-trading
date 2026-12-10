# Operations

A runbook for one operator. Commands assume Docker Compose; prefix them with `docker compose exec trader` (or use `docker compose run --rm trader` when the service is down).

## Daily routine

| When (New York) | What to check |
|---|---|
| Any time | Your alert channel. Silence means the trader is alive and trading; the watchdog alerts when it is not. |
| After 15:45 | The close-run summary alert: entries, exits, skips and rejections. |
| After 16:25 | The reconcile alert: fills, any unfilled exit, any journal-versus-broker mismatch. With the analyst on, the digest follows. |
| Weekly | `python -m book report performance` and `python -m book report costs`. |
| After 20 sessions | `python -m book report fidelity`. Every line should pass before you draw any conclusion from results. |

`python -m book status` shows the whole state at any moment.

## Risk modes

| Mode | Entries | Exits | How it starts | How it ends |
|---|---|---|---|---|
| `running` | Yes | Yes | Default | |
| `paused` | No | Yes | `pause --reason "..."`, `flatten` (pauses first), or `unkill` | `resume` |
| `daily_loss_stop` | No | Yes | Equity 2% below the previous close | Lapses at the next session |
| `drawdown_pause` | No | Yes | Equity 10% below its peak | `resume --ack-drawdown` (resets the peak to current equity) |
| `killed` | No | No | `kill --reason "..."` | `unkill` (goes to `paused`), then `resume` |

A restart keeps the mode. The container health check reports unhealthy while the trader is paused, killed or in a drawdown pause, so a trader that is not trading never looks fine.

## Alerts and what to do

| Alert | Meaning | Action |
|---|---|---|
| Trader heartbeat stale, missing or error (critical, from the watchdog) | The trader process is down, stuck, or its last cycle failed | `docker compose ps`, `docker compose logs trader --tail 100`, then `docker compose up -d trader`. On start the trader catches up: it runs today's close run if the window is still open, reconciles any unsettled session (again every five minutes if another command holds the journal lock), and sends one "Missed close run" alert for each recent session that had no close run. |
| Trader is paused, killed or drawdown pause (warning, from the watchdog) | The trader is alive but not entering trades; sent once per change | Read `status`. If you did not mean it (for example after `flatten`), `resume`. |
| Missed close run (critical) | The trader was not running at decision time, was killed, or its close run did not finish in the window | Nothing more trades for that session; orders already sent stand. Open exits carry to the next session on their own. Find out why. |
| Close run blocked (critical) | Another process (a manual command) held the journal lock when the close run was due | Finish or stop the other command at once. The run is tried every minute until the deadline shown. |
| Monitor blocked (warning) | Three monitor passes in a row found the journal locked | Catastrophe exits are not checked meanwhile. Finish or stop the other command. |
| N order(s) rejected or unanswered (warning) | The broker refused an order, or did not answer | Read the reason in `status`. A refused entry is not re-sent. An unanswered order is looked up and sent again under the same id; while one is unanswered the close run stays open and the service retries it every minute. |
| Exit not sent (critical) | An exit ended the close run rejected, unanswered or cut by the order cap; the lots named stay open | Read the reason. Close the position yourself if it must not wait; otherwise the exit is judged again at the next close. |
| Order rejected after acceptance (warning) | The broker accepted an order and rejected it later | As above. |
| Order cap reached (critical) | The run hit `execution.max_orders_per_run`; the symbols listed got no order and are journalled as skips (`order_cap`) | Check why so many orders were planned. Exits among them also raise "Exit not sent". |
| Market-on-close order refused (warning) | The account refused the close order type itself; the order went out again as a limit order and the rest of the session uses limit orders | Set `execution.style: limit_near_close` in `config.yaml` and restart. An exit refused for a reason the book does not recognise also goes out again as a limit order, without this alert. |
| Broker clock unreadable (warning) | The broker's clock could not be read during the close run; the cls window was judged on this machine's clock | Check the broker connection and `Clock drift` alerts. The broker adapter checks its own clock again before it sends. |
| Clock drift (warning) | At start-up this machine and the broker disagreed about the time by more than 30 s | Fix the host's time sync (NTP). The schedule runs on this machine's clock. |
| Positions do not reconcile (critical at the close run and after the close, warning from the monitor) | The journal's lots and the broker's positions differ in a symbol | Entries stop for the close run and that symbol is frozen at the close: no exit there, and `flatten` skips it. A catastrophe exit is still sent when the broker holds at least the lots' shares on their side. The monitor says it again only when the difference changes, and once a session. See below. |
| Exit withheld (critical) | A lot was due to exit but no order was sent; the reason follows each lot id (a frozen symbol, or an earlier order of a resumed run that may still reach the broker) | Clear the cause (mismatch or foreign order); the exit is judged again next session. |
| Foreign open order (critical) | An open order that the book did not create | The book never touches it. Cancel it yourself in the Alpaca dashboard, or let it complete. Keep this account for the book alone. |
| Catastrophe exit (critical) | A stock lot moved 15% against its entry; it was closed with a market order | No new entry in that symbol for the rest of the session. Check the news. |
| Catastrophe exit withheld (critical) | A lot is past its catastrophe threshold but got no order (another order working in the symbol, the broker holding fewer shares than the lots, or the session's four retries used up); sent once per symbol and session | Check the account and close the position in the dashboard if needed, then `adopt`. |
| `<SYMBOL>` moved more than 35% (warning) | Possible corporate action since the previous close | The paper simulator does not process splits. Check the symbol; if it split, close the position in the dashboard and use `adopt`. |
| Risk mode daily_loss_stop / drawdown_pause (warning) | A risk limit fired | Read `status`. Decide deliberately before `resume --ack-drawdown`. |
| Account cannot sell short (warning) | The account has shorting disabled | Every short entry is skipped; exits of short lots continue. Enable shorting on the account. A blocked account fails the close run before any order. |
| Market data missing (warning, critical when no tradable symbol has data) | Tradable symbols had no bar today or no fresh quote at the close run | They get no entry. Check the data feed and subscription. Symbols the broker reports as not tradable are left out. |
| Daily history is not from SIP (warning) | The data plan refused consolidated history | Stock liquidity filters read far too low on IEX volume, so stock entries stop. Check the data subscription; `doctor` fails on this too. |
| No official close (warning) | 60 minutes after the close, a symbol still had no official close; its latest earlier daily close stood in | Informational; marks and slippage figures for that symbol are approximate. |
| Session not reconciled (critical) | 60 minutes after the close the session still had orders working or no reconcile completed; the service stops trying for that session | Check the account and the orders in `status`, then run `python -m book run-reconcile --session-date YYYY-MM-DD`. Its close packet (and so the analyst digest) is written only when it completes. |
| Close run failed, Reconcile run failed, `<cycle>` cycle failed, Service step failed (critical) | An unexpected error in a cycle or in the service loop | The loop continues and retries. `docker compose logs trader`, then `python -m book --debug run-close` (inside the window) or `run-reconcile` to see the traceback. |
| Decision packet not written, Close packet not written (warning) | The outbox file for the analyst could not be written | Trading is unaffected. Check the `outbox-data` volume (space, permissions). |
| Alert test (warning) | Sent by `alert-test` | None: it proves the channel works. |
| Analyst job `<job>` failed for `<date>` (warning) | A digest, review, triage or event-risk job raised | Not retried on its own. Read `docker compose logs analyst`, then `python -m book.analyst run --date <date> --job <job> --force`. |
| Event-risk verdicts missing for `<date>` (warning) | Some entry decisions got no final verdict | Retry with the command in the alert. Verdicts never affect trading. |
| Analyst left older sessions unprocessed (warning) | Outbox sessions older than the analyst's look-back have no reports | Run each listed date with `python -m book.analyst run --date YYYY-MM-DD`. |
| Analyst audit log failed verification (critical) | The hash chain of the LLM audit log is broken: rows were changed or removed | Stop the analyst, keep a copy of `analyst-data`, run `verify-audit` and find out what wrote to it. Trading is unaffected. |

## Recovering from an unreconciled position

1. Look at the difference:

   ```bash
   docker compose exec trader python -m book adopt --symbol XYZ
   ```

2. Decide which side is right. The book never trades to fix a mismatch.
   - The broker has shares the journal does not know (for example a manual trade): close them in the Alpaca dashboard.
   - The journal has lots the broker does not hold (for example a manual close): clear the journal lots, which books them closed at the last price with the reason `operator_adopt`:

     ```bash
     docker compose exec trader python -m book adopt --symbol XYZ --confirm PAPER
     ```

3. Confirm with `status` that reconciliation is clean. Entries resume at the next close run.

## Stopping everything

Stop new entries and keep managing exits:

```bash
docker compose exec trader python -m book pause --reason "going away"
```

Close every position now (session hours only; pauses first; symbols with a working order or a position that does not reconcile are skipped and listed):

```bash
docker compose exec trader python -m book flatten --confirm PAPER
```

Stop every order, exits included:

```bash
docker compose exec trader python -m book kill --reason "investigating"
```

Market-on-close orders that are already sent cannot be cancelled.

## Updating the code or the configuration

```bash
git pull
```

```bash
BOOK_BUILD_COMMIT=$(git rev-parse --short HEAD) docker compose build
```

```bash
docker compose up -d
```

`BOOK_BUILD_COMMIT` stamps the commit into the image, and every run and decision packet records it as `code_version`. Without it the stamp reads `unknown`.

The journal, risk mode and lots live in the `runtime-data` volume and survive updates. Nothing depends on the code version: an update never resets evidence or blocks trading. Avoid restarting between 15:40 and 16:30 New York time.

A sleeve you disable stops opening lots; its open lots are not exited by the rule any more, so close them first with `flatten` or leave the sleeve enabled until it is flat.

## Backups

Everything worth keeping is in three Docker volumes: `runtime-data` (journal), `outbox-data` (decision and close packets) and `analyst-data` (audit log, reports, registry). Copy the journal while the trader is stopped or outside session hours:

```bash
docker run --rm -v paper-book_runtime-data:/data -v "$PWD":/backup busybox tar czf /backup/runtime-backup.tgz -C /data .
```

## Keys and access

| Secret | File on the host | Mounted into |
|---|---|---|
| Alpaca paper key pair | `deploy/broker.env` | `trader` only |
| Alert channel settings | `deploy/alerts.env` | `trader`, `watchdog`, `analyst` |
| Model provider key | `deploy/llm.key` | `analyst` only |

- Keep the files out of git (`.gitignore` covers them). `deploy/alerts.env` is read by Compose on the host: mode 600. `deploy/broker.env` and `deploy/llm.key` are mounted into the containers as they are on the host (Compose ignores ownership and mode settings for file secrets), and the containers run as user and group 10001: give them group 10001 and mode 640 (README, Getting started). `doctor` says so when the trader cannot read its file.
- Never paste a key into a chat, an issue or a coding-assistant session. Nothing in the development workflow needs one: the test suite and the simulator replay run without any.
- The analyst refuses to start when it finds Alpaca credentials in its environment.
- To rotate a key: regenerate it in the provider's dashboard, replace the file, `docker compose up -d --force-recreate`.

## The analyst

Enable it with `llm.enabled: true` and the `analyst` profile. It runs each job once per session after the packets appear.

| Command (`docker compose exec analyst python -m book.analyst ...`) | Purpose |
|---|---|
| `run --date 2026-12-10 [--job digest\|review\|triage\|event-risk] [--force]` | Run or re-run a session's jobs. A digest built before the decision packet arrived is rebuilt once when it does |
| `budget` | Today's token and cost use against the limits in `config.yaml` |
| `verify-audit` | Check the hash chains of the audit log and the registry |
| `event-risk-study` | Compare trades the model would have vetoed with the rest |
| `hypotheses list\|show\|add\|propose\|register\|record-result\|withdraw\|summary` | The pre-registration registry |

When the model is off, over budget or failing, the digest still arrives with its deterministic section.

The event-risk verdicts never affect trading. The study reports a gate (`eligible_for_blocking_review`) that needs at least 30 vetoed trades, a veto rate of 25% or less, and vetoed trades worse by a t-statistic of -2 or beyond. Passing the gate justifies a human review and nothing more.

Research workflow: `hypotheses propose` asks the model for ideas outside daily price rules and stores them as proposals. You `register` the one you will test (its specification is frozen and a test level is assigned), run the test yourself, and `record-result` with the p-value. Add your own ideas with `hypotheses add --origin human` so that model proposals and your own can be compared at equal budget.

## Where things are

| Path in the trader container | Content |
|---|---|
| `/app/runtime/journal.sqlite3` | Runs, decisions, orders, lots, equity, events, state |
| `/app/runtime/heartbeat.json` | Last heartbeat |
| `/app/runtime/trader.lock` | Lock held while a cycle or a trading command works on the journal |
| `/app/runtime/outbox/<date>/decision.json`, `close.json` | The packets the analyst reads |
| `/app/analyst/` (analyst container) | `audit.sqlite3`, `analyst.sqlite3`, `hypotheses.sqlite3`, `reports/<date>/` |
