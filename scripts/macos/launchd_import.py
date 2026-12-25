#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import os
import plistlib
import re
import subprocess
import sys
import tempfile
from pathlib import Path

DEFAULT_LABEL = "com.trivae.import-once"
DEFAULT_DIGEST_LABEL = "com.trivae.daily-digest"
PROJECT_DIRECTORY = Path(__file__).resolve().parents[2]
LAUNCHCTL = "/bin/launchctl"


def _absolute(value: str | Path) -> Path:
    return Path(value).expanduser().resolve()


def build_plist(
    *,
    project_dir: Path,
    python: Path,
    raw_dir: Path,
    database: Path,
    log_dir: Path,
    label: str = DEFAULT_LABEL,
    settle_seconds: float = 5,
    min_age_seconds: float = 60,
    update_indexes: bool = True,
    digest_label: str | None = None,
    qce_config: Path | None = None,
) -> dict[str, object]:
    python_path = python.expanduser().absolute()
    arguments = [
        str(python_path),
        "-m",
        "trivae",
        "import-once",
        "--raw-dir",
        str(_absolute(raw_dir)),
        "--database",
        str(_absolute(database)),
        "--settle-seconds",
        str(settle_seconds),
        "--min-age-seconds",
        str(min_age_seconds),
    ]
    if qce_config:
        config_path = _absolute(qce_config)
        config = json.loads(config_path.read_text(encoding="utf-8"))
        if _absolute(config["output_dir"]) != _absolute(raw_dir):
            raise ValueError("QCE output_dir must equal the import raw directory")
        arguments = [str(python_path), str(_absolute(project_dir) / "scripts/qce-incremental/incremental_backup.py"),
                     "--config", str(config_path), "--then-import", *arguments[6:]]
    environment = {"PYTHONUNBUFFERED": "1", "PYTHONUTF8": "1"}
    if digest_label:
        arguments.extend(("--digest-label", digest_label))
    if update_indexes:
        arguments.append("--update-indexes")
        environment["HF_HUB_OFFLINE"] = "1"
    calendar = [{"Hour": 10, "Minute": 0 if qce_config else 30},
                {"Hour": 22, "Minute": 0 if qce_config else 30}]
    return {
        "Label": label,
        "ProgramArguments": arguments,
        "WorkingDirectory": str(_absolute(project_dir)),
        "StartCalendarInterval": calendar,
        "RunAtLoad": True,
        "KeepAlive": {"SuccessfulExit": False},
        "ThrottleInterval": 300,
        "StandardOutPath": str(_absolute(log_dir) / f"{label}.stdout.log"),
        "StandardErrorPath": str(_absolute(log_dir) / f"{label}.stderr.log"),
        "EnvironmentVariables": environment,
    }


def build_digest_plist(*, project_dir: Path, python: Path, database: Path, log_dir: Path,
                       mail_env_file: Path, label: str = DEFAULT_DIGEST_LABEL) -> dict[str, object]:
    return {
        "Label": label,
        "ProgramArguments": [str(python.expanduser().absolute()), "-m", "trivae", "digest", "run",
                             "--database", str(_absolute(database)), "--mail-env-file", str(_absolute(mail_env_file))],
        "WorkingDirectory": str(_absolute(project_dir)),
        "RunAtLoad": False,
        "StandardOutPath": str(_absolute(log_dir) / f"{label}.stdout.log"),
        "StandardErrorPath": str(_absolute(log_dir) / f"{label}.stderr.log"),
        "EnvironmentVariables": {"PYTHONUNBUFFERED": "1", "PYTHONUTF8": "1"},
    }


def _write_plist(path: Path, document: dict[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, suffix=".plist", delete=False) as stream:
        temporary_path = Path(stream.name)
        try:
            plistlib.dump(document, stream, sort_keys=False)
            stream.flush()
            os.fsync(stream.fileno())
            temporary_path.chmod(0o644)
            os.replace(temporary_path, path)
        finally:
            temporary_path.unlink(missing_ok=True)


def _launchctl(*arguments: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run([LAUNCHCTL, *arguments], text=True, capture_output=True, check=False)


def _require_success(result: subprocess.CompletedProcess[str]) -> None:
    if result.returncode != 0:
        raise subprocess.CalledProcessError(result.returncode, result.args, output=result.stdout, stderr=result.stderr)


def _job_status(target: str) -> subprocess.CompletedProcess[str]:
    result = _launchctl("print", target)
    missing = result.returncode == 113 and "Could not find service" in result.stderr
    if result.returncode != 0 and not missing:
        _require_success(result)
    return result


def _paths(args: argparse.Namespace) -> tuple[Path, Path, str]:
    if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.-]*", args.label) is None:
        raise ValueError("label must contain only letters, digits, dots and hyphens")
    prepared = _absolute(args.plist_dir) / f"{args.label}.plist"
    installed = _absolute(args.launch_agents_dir) / f"{args.label}.plist"
    target = f"gui/{os.getuid()}/{args.label}"
    return prepared, installed, target


def install(args: argparse.Namespace) -> dict[str, object]:
    prepared, installed, target = _paths(args)
    if prepared.parent == installed.parent or prepared.parent == (Path.home() / "Library/LaunchAgents").resolve():
        raise ValueError("prepared plist directory must be outside Library/LaunchAgents")
    project_dir = _absolute(args.project_dir)
    python = Path(args.python).expanduser().absolute() if args.python else project_dir / ".venv/bin/python"
    if not python.is_file() or not os.access(python, os.X_OK):
        raise ValueError(f"Python environment is not executable: {python}; run uv sync in the project first")
    preflight = subprocess.run(
        [str(python), "-m", "trivae", "digest" if args.job == "digest" else "import-once", "--help"],
        cwd=project_dir,
        text=True,
        capture_output=True,
        check=False,
    )
    _require_success(preflight)
    raw_dir = _absolute(args.raw_dir) if args.raw_dir else project_dir / "data/raw"
    database = _absolute(args.database) if args.database else project_dir / "data/trivae.sqlite3"
    log_dir = _absolute(args.log_dir)
    document = build_digest_plist(
        project_dir=project_dir, python=python, database=database, log_dir=log_dir,
        mail_env_file=Path(args.mail_env_file) if args.mail_env_file else project_dir / ".env.digest", label=args.label,
    ) if args.job == "digest" else build_plist(
        project_dir=project_dir,
        python=python,
        raw_dir=raw_dir,
        database=database,
        log_dir=log_dir,
        label=args.label,
        settle_seconds=args.settle_seconds,
        min_age_seconds=args.min_age_seconds,
        update_indexes=args.update_indexes,
        digest_label=args.digest_label,
        qce_config=Path(args.qce_config) if args.qce_config else None,
    )
    _write_plist(prepared, document)
    result: dict[str, object] = {
        "status": "prepared",
        "enabled": False,
        "label": args.label,
        "prepared_plist": str(prepared),
        "installed_plist": str(installed),
        "database": str(database),
        "raw_dir": str(raw_dir),
        "log_dir": str(log_dir),
        "update_indexes": args.update_indexes,
        "integration_required": not args.update_indexes,
    }
    if args.qce_config and args.job == "import":
        result["qce_config"] = str(_absolute(args.qce_config))
        result["schedule"] = document["StartCalendarInterval"]
    if args.job == "digest":
        for key in ("raw_dir", "update_indexes", "integration_required"):
            result.pop(key)
        result["mail_env_file"] = str(_absolute(args.mail_env_file or project_dir / ".env.digest"))
    if not args.enable:
        return result
    log_dir.mkdir(parents=True, exist_ok=True)
    current = _job_status(target)
    if current.returncode == 0:
        _require_success(_launchctl("bootout", target))
    _write_plist(installed, document)
    _require_success(_launchctl("enable", target))
    _require_success(_launchctl("bootstrap", f"gui/{os.getuid()}", str(installed)))
    result.update(status="enabled", enabled=True)
    return result


def status(args: argparse.Namespace) -> dict[str, object]:
    prepared, installed, target = _paths(args)
    current = _job_status(target)
    return {
        "label": args.label,
        "service_target": target,
        "prepared_plist": str(prepared),
        "installed_plist": str(installed),
        "prepared": prepared.exists(),
        "installed": installed.exists(),
        "loaded": current.returncode == 0,
        "launchctl_output": current.stdout if current.returncode == 0 else current.stderr,
    }


def uninstall(args: argparse.Namespace) -> dict[str, object]:
    prepared, installed, target = _paths(args)
    current = _job_status(target)
    if current.returncode == 0:
        _require_success(_launchctl("bootout", target))
    installed.unlink(missing_ok=True)
    prepared.unlink(missing_ok=True)
    return {"status": "uninstalled", "label": args.label, "logs_preserved": True}


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest="command", required=True)
    for command in ("install", "status", "uninstall"):
        subparser = commands.add_parser(command)
        subparser.add_argument("--job", choices=("import", "digest"), default="import")
        subparser.add_argument("--label", default=DEFAULT_LABEL)
        subparser.add_argument("--plist-dir", default=Path.home() / "Library/Application Support/Trivae/launchd")
        subparser.add_argument("--launch-agents-dir", default=Path.home() / "Library/LaunchAgents")
        if command == "install":
            subparser.add_argument("--project-dir", default=PROJECT_DIRECTORY)
            subparser.add_argument("--python", help="default: PROJECT/.venv/bin/python")
            subparser.add_argument("--raw-dir")
            subparser.add_argument("--database")
            subparser.add_argument("--qce-config", help="Export QCE windows before importing; schedule at 10:00/22:00")
            subparser.add_argument("--digest-label", help="Wake the independent digest worker after evening import")
            subparser.add_argument("--mail-env-file", help="Digest SMTP configuration file; default: PROJECT/.env.digest")
            subparser.add_argument("--log-dir", default=Path.home() / "Library/Logs/Trivae")
            subparser.add_argument("--settle-seconds", type=float, default=5)
            subparser.add_argument("--min-age-seconds", type=float, default=60)
            subparser.add_argument(
                "--update-indexes",
                action=argparse.BooleanOptionalAction,
                default=True,
                help="update pending indexes by default; use --no-update-indexes for isolated import-only runs",
            )
            subparser.add_argument(
                "--enable", action="store_true", help="register and immediately run the prepared LaunchAgent"
            )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    if args.job == "digest" and args.label == DEFAULT_LABEL:
        args.label = DEFAULT_DIGEST_LABEL
    try:
        if args.command == "install":
            result = install(args)
        elif args.command == "status":
            result = status(args)
        else:
            result = uninstall(args)
    except subprocess.CalledProcessError as error:
        print(
            json.dumps(
                {
                    "status": "failed",
                    "command": error.cmd,
                    "returncode": error.returncode,
                    "stdout": error.stdout,
                    "stderr": error.stderr,
                },
                ensure_ascii=False,
            ),
            file=sys.stderr,
        )
        return 1
    except (OSError, ValueError) as error:
        print(
            json.dumps({"status": "failed", "error": f"{type(error).__name__}: {error}"}, ensure_ascii=False),
            file=sys.stderr,
        )
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
