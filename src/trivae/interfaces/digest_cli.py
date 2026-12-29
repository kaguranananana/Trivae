from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sqlite3
from datetime import date, datetime, time, timedelta
from pathlib import Path

from trivae.bootstrap.digest import (
    deliver_existing_report,
    generate_report,
    resume_and_deliver_report,
    run_daily_digest,
)
from trivae.config.dotenv import load_environment_file
from trivae.data.model import IngestionError
from trivae.data.storage.sqlite_digest import check_digest_database
from trivae.digest.contracts import TIMEZONE
from trivae.digest.mail import MailSettings


def configure_digest_parser(subparsers: argparse._SubParsersAction) -> None:
    parser = subparsers.add_parser("digest", help="Generate and email the daily group-chat digest")
    commands = parser.add_subparsers(dest="digest_command", required=True)
    for name in ("preview", "run", "resume", "send", "status"):
        command = commands.add_parser(name)
        command.add_argument("--database", type=Path, default=Path("data/trivae.sqlite3"))
        command.add_argument("--state-database", type=Path)
        command.add_argument("--output-dir", type=Path, default=Path("data/digests"))
        if name != "status":
            command.add_argument("--env-file", type=Path)
            command.add_argument("--model", default=None, help="Named model profile override (e.g. deepseek-flash)")
        if name in ("run", "resume", "send"):
            command.add_argument("--mail-env-file", type=Path)
        if name == "run":
            command.add_argument("--delivery-day", type=date.fromisoformat, help="Explicit digest date for catch-up delivery")
            command.add_argument(
                "--scheduled-hour",
                type=int,
                choices=range(24),
                metavar="HOUR",
                help="Scheduled Beijing hour (0-23); persistent catch-up before this hour targets yesterday",
            )
        if name == "preview":
            command.add_argument("--date", type=date.fromisoformat, help="Beijing calendar date; default: last 24h")
            command.add_argument("--resume-from", type=Path, help="Explicitly continue this same preview and date")
        if name in ("resume", "send"):
            command.add_argument("--run-id", required=True)


def resolve_scheduled_delivery_day(
    current: datetime,
    *,
    delivery_day: date | None = None,
    scheduled_hour: int | None = None,
) -> date | None:
    if delivery_day is not None and scheduled_hour is not None:
        raise ValueError("--delivery-day 与 --scheduled-hour 不能同时指定")
    if delivery_day is not None:
        return delivery_day
    if scheduled_hour is None:
        return None
    beijing_now = current.astimezone(TIMEZONE)
    return beijing_now.date() if beijing_now.hour >= scheduled_hour else (beijing_now - timedelta(days=1)).date()


def run_digest_command(args: argparse.Namespace) -> int:
    try:
        if args.digest_command != "status":
            check_digest_database(args.database)
        return _execute_digest(args)
    except sqlite3.Error:
        print(json.dumps({"status": "error", "error": "无法读取日报数据库。"}, ensure_ascii=False))
        return 1
    except IngestionError as exc:
        print(json.dumps({"status": "error", "error": str(exc)}, ensure_ascii=False))
        return 1


def _execute_digest(args: argparse.Namespace) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    state_path = args.state_database or args.database.with_name(args.database.stem + ".digest.sqlite3")
    if args.digest_command == "status":
        if not state_path.is_file():
            print(json.dumps({"status": "not_initialized"}, ensure_ascii=False))
            return 0
        from contextlib import closing

        with closing(sqlite3.connect(state_path.resolve().as_uri() + "?mode=ro", uri=True)) as connection:
            connection.row_factory = sqlite3.Row
            rows = connection.execute("SELECT * FROM digest_runs ORDER BY created_at DESC LIMIT 10").fetchall()
            print(json.dumps({"runs": [dict(row) for row in rows]}, ensure_ascii=False, indent=2))
        return 0
    load_environment_file(args.env_file)
    if args.digest_command == "preview":
        current = datetime.now(TIMEZONE)
        if args.date is None:
            start, end = current - timedelta(days=1), current
        else:
            start = datetime.combine(args.date, time.min, TIMEZONE)
            end = start + timedelta(days=1)
        run_id = args.resume_from.name if args.resume_from else "preview-" + current.strftime("%Y%m%d-%H%M%S-%f")
        directory = args.resume_from or args.output_dir / run_id
        model_kwargs = {"model_id": args.model} if args.model is not None else {}
        report = asyncio.run(generate_report(args.database, directory, run_id=run_id,
                                             start=int(start.timestamp() * 1000), end=int(end.timestamp() * 1000),
                                             resume=args.resume_from is not None, **model_kwargs))
        result = {"status": "preview", "report_directory": str(directory.resolve()),
                  "items": len(report["items"]), "messages": report["root_message_count"],
                  "batches": report["batch_count"]}
    else:
        if args.mail_env_file is not None:
            load_environment_file(args.mail_env_file)
        settings = MailSettings.from_environment()
        model_kwargs = {"model_id": args.model} if args.model is not None else {}
        if args.digest_command == "run":
            resolved_day = resolve_scheduled_delivery_day(
                datetime.now(TIMEZONE),
                delivery_day=args.delivery_day,
                scheduled_hour=args.scheduled_hour,
            )
            result = asyncio.run(run_daily_digest(
                args.database,
                state_path,
                args.output_dir,
                settings,
                delivery_day=resolved_day,
                scheduled=args.scheduled_hour is not None,
                **model_kwargs,
            ))
        elif args.digest_command == "resume":
            result = asyncio.run(resume_and_deliver_report(
                args.database, state_path, args.run_id, settings, **model_kwargs
            ))
        else:
            result = deliver_existing_report(state_path, args.run_id, settings)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0
