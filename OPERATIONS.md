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
| `paused` | No | Yes | `pause --reason "..."`, or `unkill` | `resume` |
| `daily_loss_stop` | No | Yes | Equity 2% below the previous close | Lapses at the next session |
| `drawdown_pause` | No | Yes | Equity 10% below its peak | `resume --ack-drawdown` (resets the peak to current equity) |
| `killed` | No | No | `kill --reason "..."` | `unkill` (goes to `paused`), then `resume` |

A restart keeps the mode. The container health check reports unhealthy while the trader is paused, killed or in a drawdown pause, so a trader that is not trading never looks fine.

## Alerts and what to do

| Alert | Meaning | Action |
|---|---|---|
| Heartbeat stale or missing (critical, from the watchdog) | The trader process is down or stuck | `docker compose ps`, `docker compose logs trader --tail 100`, then `docker compose up -d trader`. On start the trader catches up: it runs today's close run if the window is still open and reconciles any unsettled session. |
| Missed close run (critical) | The trader was not running at decision time | Nothing trades for that session. Open exits carry to the next session on their own. Find out why it was down. |
| Order rejected (warning or critical) | The broker refused an order | Read the reason in `status`. A rejected market-on-close order is re-sent once as a limit order. A rejected exit is retried at the next close. |
| Market-on-close not supported (warning) | The account refused a close order; the session uses limit orders | Set `execution.style: limit_near_close` in `config.yaml` and restart. |
| Unreconciled position (critical) | The journal's lots and the broker's positions differ in a symbol | Entries stop for the run and that symbol is frozen. See below. |
| Foreign order (critical) | An open order that the book did not create | The book never touches it. Cancel it yourself in the Alpaca dashboard, or let it complete. Keep this account for the book alone. |
| Possible corporate action (warning) | A held symbol moved more than 35% since the previous close | The paper simulator does not process splits. Check the symbol; if it split, close the position in the dashboard and use `adopt`. |
| Daily loss stop / drawdown pause (warning) | A risk limit fired | Read `status`. Decide deliberately before `resume --ack-drawdown`. |
| History fell back to IEX (warning) | The data plan refused consolidated history | Stock liquidity filters read far too low on IEX volume, so stock entries stop. Check the data subscription. |
| Official close missing (warning) | Fills were booked with the last known price as a stand-in | Informational; slippage figures for that session are approximate. |
| Run failed (critical) | An unexpected error in a cycle | The loop continues. `docker compose logs trader`, then `python -m book --debug run-close` (inside the window) or `run-reconcile` to see the traceback. |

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

Close every position now (session hours only; pauses first):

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
docker compose build
```

```bash
docker compose up -d
```

The journal, risk mode and lots live in the `runtime-data` volume and survive updates. Nothing depends on the code version: an update never resets evidence or blocks trading. Avoid restarting between 15:40 and 16:30 New York time.

A sleeve you disable stops opening lots; its open lots are not exited by the rule any more, so close them first with `flatten` or leave the sleeve enabled until it is flat.

## Backups

Everything worth keeping is in two Docker volumes: `runtime-data` (journal) and `analyst-data` (audit log, reports, registry). Copy the journal while the trader is stopped or outside session hours:

```bash
docker run --rm -v paper-book_runtime-data:/data -v "$PWD":/backup busybox tar czf /backup/runtime-backup.tgz -C /data .
```

## Keys and access

| Secret | File on the host | Mounted into |
|---|---|---|
| Alpaca paper key pair | `deploy/broker.env` | `trader` only |
| Alert channel settings | `deploy/alerts.env` | `trader`, `watchdog`, `analyst` |
| Model provider key | `deploy/llm.key` | `analyst` only |

- Keep the files at mode 600 and out of git (`.gitignore` covers them).
- Never paste a key into a chat, an issue or a coding-assistant session. Nothing in the development workflow needs one: the test suite and the simulator replay run without any.
- The analyst refuses to start when it finds Alpaca credentials in its environment.
- To rotate a key: regenerate it in the provider's dashboard, replace the file, `docker compose up -d --force-recreate`.

## The analyst

Enable it with `llm.enabled: true` and the `analyst` profile. It runs each job once per session after the packets appear.

| Command (`docker compose exec analyst python -m book.analyst ...`) | Purpose |
|---|---|
| `run --date 2026-12-10 [--job digest\|review\|triage\|event-risk] [--force]` | Run or re-run a session's jobs |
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
| `/app/runtime/outbox/<date>/decision.json`, `close.json` | The packets the analyst reads |
| `/app/analyst/` (analyst container) | `audit.sqlite3`, `analyst.sqlite3`, `hypotheses.sqlite3`, `reports/<date>/` |
