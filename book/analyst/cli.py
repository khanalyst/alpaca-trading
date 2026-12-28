"""Command line of the analyst service: ``python -m book.analyst <command>``.

Paths come from the environment, per the build contract: ``BOOK_CONFIG``
(default ``config.yaml``), ``BOOK_RUNTIME_DIR`` (overrides
``paths.runtime_dir``) and ``BOOK_ANALYST_DIR`` (default
``<runtime_dir>/analyst``).  The LLM key comes from ``BOOK_LLM_API_KEY`` or
``BOOK_LLM_API_KEY_FILE``.  Broker credentials must be absent.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sqlite3
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Mapping, Sequence

from ..alerts import build_notifier
from ..config import Config, load_config, runtime_dir
from ..models import NEW_YORK, UTC
from .audit import AuditLog, removed_log
from .event_risk import event_risk_study
from .service import (JOBS, AnalystPaths, build_gateway, process_date, refuse_broker_credentials,
                      serve)


def _now() -> datetime:
    return datetime.now(UTC)


def resolve_paths(config: Config, config_path: Path, env: Mapping[str, str]) -> AnalystPaths:
    """Outbox and analyst directories from the environment and the config."""
    runtime = runtime_dir(config, env, config_path)
    analyst = Path(env["BOOK_ANALYST_DIR"]) if env.get("BOOK_ANALYST_DIR") else runtime / "analyst"
    return AnalystPaths(outbox_dir=runtime / "outbox", analyst_dir=analyst)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m book.analyst", description=__doc__.split("\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("serve", help="watch the outbox and run every job once per session")
    run = commands.add_parser("run", help="run the jobs of one session now")
    run.add_argument("--date", required=True, help="session date, YYYY-MM-DD")
    run.add_argument("--job", choices=["digest", "review", "triage", "event-risk"])
    run.add_argument("--force", action="store_true", help="run again even if already done")
    commands.add_parser("verify-audit", help="check the hash chains of the audit log and registry")
    commands.add_parser("budget", help="show today's token and cost usage against the limits")
    commands.add_parser("event-risk-study", help="compare would-veto and other closed trades")
    grids = commands.add_parser("grids", help="research grids proposed by the model")
    grid_actions = grids.add_subparsers(dest="action", required=True)
    propose = grid_actions.add_parser(
        "propose", help="ask the model for up to five grids built from the rule templates")
    propose.add_argument("--research-dir", default="research",
                         help="folder of the research ledger and results (default: research); "
                         "proposals are written to its proposed/ folder")
    hypotheses = commands.add_parser("hypotheses", help="the pre-registration registry")
    actions = hypotheses.add_subparsers(dest="action", required=True)
    actions.add_parser("propose", help="ask the model for up to five proposals")
    actions.add_parser("list")
    actions.add_parser("summary")
    add = actions.add_parser("add", help="add a proposal from a JSON specification file")
    add.add_argument("--file", required=True)
    add.add_argument("--origin", required=True, choices=["human", "baseline_grid"])
    for name in ("show", "register", "withdraw", "record-result"):
        action = actions.add_parser(name)
        action.add_argument("id")
        if name == "withdraw":
            action.add_argument("--note", default="")
        if name == "record-result":
            action.add_argument("--p-value", type=float, required=True)
            action.add_argument("--effect", type=float, required=True)
            action.add_argument("--n", type=int, required=True)
            action.add_argument("--note", default="")
    return parser


def _show(value: Any) -> None:
    print(json.dumps(value, indent=1, sort_keys=True))


def _hypotheses(args: argparse.Namespace, config: Config, paths: AnalystPaths,
                env: Mapping[str, str]) -> int:
    from .hypotheses import HypothesisRegistry   # loads the statistics module; not needed by serve

    reading = args.action in ("list", "show", "summary")
    if reading and not paths.hypotheses_db.exists():     # reading never creates the registry
        print(f"hypothesis registry: not created yet ({paths.hypotheses_db})")
        return 0
    registry = HypothesisRegistry(paths.hypotheses_db, _now)
    if args.action == "propose":
        if not (config.llm.enabled and config.llm.hypothesis_proposals):
            raise ValueError("proposals need llm.enabled and llm.hypothesis_proposals in the config")
        gateway = build_gateway(config.llm, env, paths, _now)
        if gateway is None:
            raise ValueError("no LLM provider is available (see the log)")
        context = {"sleeves": [{"name": s.name, "kind": s.kind} for s in config.enabled_sleeves()],
                   "universe": "US index ETFs, sector ETFs and liquid single stocks; daily bars; "
                               "one decision per session shortly before the close"}
        _show(registry.propose(gateway, context))
    elif args.action == "list":
        for item in registry.entries():
            print(f"{item['id']}  {item['state']:<10}  {item['origin']:<13}  {item['spec']['title']}")
    elif args.action == "summary":
        _show(registry.summary())
    elif args.action == "add":
        spec = json.loads(Path(args.file).read_text(encoding="utf-8"))
        print(registry.add_manual(spec, args.origin))
    elif args.action == "show":
        _show(registry.get(args.id))
    elif args.action == "register":
        print(f"{args.id} registered; it will be tested at level {registry.register(args.id):.6g}")
    elif args.action == "withdraw":
        registry.withdraw(args.id, args.note)
        print(f"{args.id} withdrawn")
    else:
        reject = registry.record_result(args.id, args.p_value, args.effect, args.n, args.note)
        print(f"{args.id}: {'discovery' if reject else 'no discovery'} at its assigned level")
    if not reading:     # an anchor the operator can keep outside the analyst directory
        seq, row_hash = registry.head()
        print(f"registry head: row {seq}, hash {row_hash}")
    return 0


def _grids(args: argparse.Namespace, config: Config, paths: AnalystPaths,
           env: Mapping[str, str]) -> int:
    from .grids import propose_grids, write_proposals    # loads the research module

    if not (config.llm.enabled and config.llm.hypothesis_proposals):
        raise ValueError("proposals need llm.enabled and llm.hypothesis_proposals in the config")
    gateway = build_gateway(config.llm, env, paths, _now)
    if gateway is None:
        raise ValueError("no LLM provider is available (see the log)")
    book = [{"name": s.name, "kind": s.kind, "groups": [g.value for g in s.groups],
             "status": s.status.value, "parameters": dict(s.params)} for s in config.sleeves]
    proposals = propose_grids(gateway, args.research_dir, today=_now().date(), book=book)
    for path in write_proposals(proposals, args.research_dir):
        print(f"proposed: {path}")
    print("Nothing was tested. Read each file, then run the ones you accept with "
          "`python -m book research sweep <file>`; each run spends one budgeted test.")
    return 0


def _verify(paths: AnalystPaths) -> int:
    from .hypotheses import HypothesisRegistry

    broken = False
    checks = [("audit log", paths.audit_db, AuditLog),
              ("hypothesis registry", paths.hypotheses_db, lambda path: HypothesisRegistry(path, _now))]
    for label, path, open_chain in checks:
        if removed_log(path):
            print(f"{label}: BROKEN, the database is missing although its anchor file is still there")
            broken = True
            continue
        if not path.exists():
            print(f"{label}: not created yet ({path})")
            continue
        try:
            chain = open_chain(path)
            ok, bad = chain.verify_chain()
            seq, row_hash = chain.head()
        except (sqlite3.Error, ValueError) as exc:
            print(f"{label}: BROKEN, cannot be read ({type(exc).__name__}: {exc})")
            broken = True
            continue
        print(f"{label}: {'OK' if ok else f'BROKEN at row {bad}'}; {seq} row(s), head {row_hash}")
        broken = broken or not ok
    return 1 if broken else 0


def main(argv: Sequence[str] | None = None, env: Mapping[str, str] = os.environ) -> int:
    """Run one analyst command and return the process exit code."""
    args = _parser().parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    try:
        refuse_broker_credentials(env)
        config_path = Path(env.get("BOOK_CONFIG") or "config.yaml")
        config = load_config(config_path)
        paths = resolve_paths(config, config_path, env)
        if args.command == "verify-audit":
            return _verify(paths)
        if args.command == "budget":
            today = _now().astimezone(NEW_YORK).date()
            tokens, cost = AuditLog(paths.audit_db).usage(today) if paths.audit_db.exists() else (0, 0.0)
            print(f"{today} (New York): {tokens} of {config.llm.daily_token_budget} tokens, "
                  f"{cost:.4f} of {config.llm.daily_cost_budget_usd:.2f} USD")
            return 0
        if args.command == "event-risk-study":
            study = event_risk_study(paths.analyst_db, paths.outbox_dir)
            print(study.pop("report"), end="\n\n")
            _show(study)
            return 0
        if args.command == "hypotheses":
            return _hypotheses(args, config, paths, env)
        if args.command == "grids":
            return _grids(args, config, paths, env)
        gateway = build_gateway(config.llm, env, paths, _now)
        notifier = build_notifier(env)
        if args.command == "serve":
            serve(paths=paths, llm=config.llm, gateway=gateway, notifier=notifier, clock=_now)
            return 0
        jobs = JOBS if args.job is None else (args.job.replace("-", "_"),)
        results = process_date(args.date, paths=paths, llm=config.llm, gateway=gateway,
                               notifier=notifier, clock=_now, jobs=jobs, force=args.force)
        _show(results)
        return 1 if "failed" in results.values() or "bad_packet" in results.values() else 0
    except KeyboardInterrupt:
        return 130
    except (ValueError, RuntimeError, OSError) as exc:   # config, registry and usage errors
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except sqlite3.Error as exc:                         # an analyst database that cannot be read
        print(f"error: database problem ({type(exc).__name__}: {exc}); try verify-audit",
              file=sys.stderr)
        return 2
