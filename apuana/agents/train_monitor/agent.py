#!/usr/bin/env python3
"""Read-only SLURM training notification agent for the Apuana cluster."""

from __future__ import annotations

import argparse
import fcntl
import datetime as dt
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

try:
    from .event_store import EventStore
except ImportError:
    from event_store import EventStore


APP_DIR = Path.home() / ".apuana-train-agent"
STATE_PATH = APP_DIR / "state.json"
EVENTS_PATH = APP_DIR / "events.jsonl"
REPORT_PATH = APP_DIR / "latest-report.md"
DEFAULT_CONFIG_PATH = APP_DIR / "config.json"
DEFAULT_BIN_PATH = Path.home() / "bin" / "apuana-train-agent"

TERMINAL_SUCCESS_STATES = {"COMPLETED"}
TERMINAL_FAILURE_STATES = {"FAILED", "TIMEOUT", "NODE_FAIL", "OUT_OF_MEMORY", "CANCELLED"}
ACTIVE_STATES = {"RUNNING", "COMPLETING", "CONFIGURING", "PENDING"}

DEFAULT_CONFIG = {
    "poll_seconds": 300,
    "stale_minutes": 45,
    "tail_bytes": 65536,
    "sacct_since_days": 3,
    "event_history_limit": 2000,
    "checkpoint_extensions": [".pt", ".pth", ".ckpt", ".safetensors", ".bin"],
    "checkpoint_dirs": [
        "checkpoints",
        "checkpoint",
        "ckpts",
        "outputs",
        "results",
        "runs",
        "lightning_logs",
    ],
    "notify_command": "",
    "watched_name_regex": "",
}

PROGRESS_RE = re.compile(
    r"(epoch|step|iter|iteration|loss|val|valid|miou|iou|dice|biou|bf1|"
    r"checkpoint|ckpt|saved|saving)",
    re.IGNORECASE,
)
ERROR_RE = re.compile(
    r"(traceback|cuda error|cuda out of memory|out of memory|oom|nan\b|inf\b|"
    r"runtimeerror|killed|segmentation fault|exception|failed|error)",
    re.IGNORECASE,
)
KEY_VALUE_RE = re.compile(
    r"\b(loss|val_loss|miou|iou|dice|biou|bf1|acc|accuracy)\s*[:=]\s*([-+]?\d+(?:\.\d+)?(?:e[-+]?\d+)?)",
    re.IGNORECASE,
)


def _now() -> str:
    return dt.datetime.now().astimezone().isoformat(timespec="seconds")


def _ensure_app_dir() -> None:
    APP_DIR.mkdir(parents=True, exist_ok=True)


def _load_json(path: Path, default: dict[str, Any]) -> dict[str, Any]:
    if not path.exists():
        return default.copy()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            merged = default.copy()
            merged.update(data)
            return merged
    except Exception:
        pass
    return default.copy()


def _write_json(path: Path, data: dict[str, Any]) -> None:
    _ensure_app_dir()
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True), encoding="utf-8")
    tmp.replace(path)


def load_config(path: Path = DEFAULT_CONFIG_PATH) -> dict[str, Any]:
    return _load_json(path, DEFAULT_CONFIG)


def _run(args: list[str], timeout: int = 15) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(
            args,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=timeout,
            check=False,
        )
    except FileNotFoundError:
        return 127, "", f"{args[0]} not found"
    except subprocess.TimeoutExpired as exc:
        return 124, exc.stdout or "", exc.stderr or "command timed out"
    return proc.returncode, proc.stdout, proc.stderr


def _split_rows(text: str) -> list[list[str]]:
    return [line.strip().split("|") for line in text.splitlines() if line.strip()]


def parse_squeue(text: str) -> list[dict[str, str]]:
    jobs = []
    for cols in _split_rows(text):
        cols += [""] * (8 - len(cols))
        jobs.append(
            {
                "job_id": cols[0],
                "name": cols[1],
                "state": cols[2],
                "elapsed": cols[3],
                "time_limit": cols[4],
                "nodes": cols[5],
                "reason": cols[6],
                "partition": cols[7],
            }
        )
    return jobs


def parse_sacct(text: str) -> list[dict[str, str]]:
    records = []
    for cols in _split_rows(text):
        cols += [""] * (8 - len(cols))
        records.append(
            {
                "job_id": cols[0],
                "name": cols[1],
                "state": cols[2],
                "exit_code": cols[3],
                "elapsed": cols[4],
                "start": cols[5],
                "end": cols[6],
                "partition": cols[7],
            }
        )
    return records


def parse_scontrol(text: str) -> dict[str, str]:
    compact = " ".join(line.strip() for line in text.splitlines() if line.strip())
    matches = list(re.finditer(r"(?<!\S)([A-Za-z][A-Za-z0-9_:/]*)=", compact))
    fields: dict[str, str] = {}
    for idx, match in enumerate(matches):
        end = matches[idx + 1].start() if idx + 1 < len(matches) else len(compact)
        fields[match.group(1)] = compact[match.end() : end].strip()
    return fields


def _squeue(user: str) -> list[dict[str, str]]:
    fmt = "%i|%j|%T|%M|%l|%D|%R|%P"
    rc, out, err = _run(["squeue", "-u", user, "-h", "-o", fmt], timeout=10)
    if rc != 0:
        raise RuntimeError(err or out or "squeue failed")
    return parse_squeue(out)


def _sacct(user: str, since_days: int) -> list[dict[str, str]]:
    start = (dt.datetime.now() - dt.timedelta(days=max(since_days, 1))).strftime("%Y-%m-%d")
    fmt = "JobIDRaw,JobName%80,State,ExitCode,Elapsed,Start,End,Partition"
    rc, out, _err = _run(
        ["sacct", "-u", user, "-X", "-S", start, "--format", fmt, "-P", "-n"],
        timeout=15,
    )
    if rc != 0:
        return []
    return parse_sacct(out)


def _scontrol(job_id: str) -> dict[str, str]:
    rc, out, err = _run(["scontrol", "show", "job", job_id], timeout=10)
    if rc != 0 or not out.strip():
        return {"_error": err or out}
    return parse_scontrol(out)


def _normalize_path(value: str) -> str:
    raw = os.path.expandvars(os.path.expanduser(value or "")).rstrip("/")
    return raw or "-"


def project_fields(work_dir: str, job_name: str) -> dict[str, str]:
    clean_work_dir = _normalize_path(work_dir)
    clean_job_name = (job_name or "-").strip() or "-"
    project_name = Path(clean_work_dir).name if clean_work_dir not in {"", "-"} else clean_job_name
    return {
        "project_key": f"{clean_work_dir}::{clean_job_name}",
        "project_name": project_name,
        "work_dir": clean_work_dir,
        "job_name": clean_job_name,
    }


def _expand_slurm_path(raw: str, fields: dict[str, str]) -> Path | None:
    value = (raw or "").strip()
    if not value or value in {"-", "(null)"}:
        return None
    replacements = {
        "%j": fields.get("JobId", ""),
        "%A": fields.get("ArrayJobId", fields.get("JobId", "")),
        "%a": fields.get("ArrayTaskId", ""),
        "%x": fields.get("JobName", ""),
        "%u": os.environ.get("USER", ""),
    }
    for key, replacement in replacements.items():
        value = value.replace(key, replacement)
    path = Path(os.path.expandvars(os.path.expanduser(value)))
    work_dir = fields.get("WorkDir", "")
    if not path.is_absolute() and work_dir:
        path = Path(work_dir) / path
    return path


def _tail(path: Path | None, max_bytes: int) -> dict[str, Any]:
    if not path:
        return {"path": "", "exists": False, "size": 0, "mtime": 0, "text": ""}
    try:
        stat = path.stat()
        with path.open("rb") as fh:
            if stat.st_size > max_bytes:
                fh.seek(-max_bytes, os.SEEK_END)
            data = fh.read()
        return {
            "path": str(path),
            "exists": True,
            "size": stat.st_size,
            "mtime": int(stat.st_mtime),
            "text": data.decode("utf-8", errors="replace"),
        }
    except Exception as exc:
        return {"path": str(path), "exists": False, "size": 0, "mtime": 0, "text": "", "error": str(exc)}


def interesting_lines(text: str, limit: int = 12) -> dict[str, list[str]]:
    progress: list[str] = []
    errors: list[str] = []
    metrics: list[str] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if ERROR_RE.search(line):
            errors.append(line[-320:])
        elif PROGRESS_RE.search(line):
            progress.append(line[-320:])
        if KEY_VALUE_RE.search(line):
            metrics.append(line[-320:])
    return {"errors": errors[-limit:], "progress": progress[-limit:], "metrics": metrics[-limit:]}


def _checkpoint_candidates(work_dir: str, config: dict[str, Any]) -> list[dict[str, Any]]:
    root = Path(os.path.expandvars(os.path.expanduser(work_dir or "")))
    if not work_dir or not root.exists():
        return []
    extensions = {str(ext).lower() for ext in config.get("checkpoint_extensions", [])}
    candidates: list[dict[str, Any]] = []
    for rel in [str(item) for item in config.get("checkpoint_dirs", [])]:
        base = root / rel
        if not base.is_dir():
            continue
        try:
            for path in base.rglob("*"):
                if path.is_file() and path.suffix.lower() in extensions:
                    stat = path.stat()
                    candidates.append({"path": str(path), "size": stat.st_size, "mtime": int(stat.st_mtime)})
        except Exception:
            continue
    return sorted(candidates, key=lambda item: item["mtime"], reverse=True)[:20]


def _job_snapshot(job: dict[str, str], config: dict[str, Any]) -> dict[str, Any]:
    fields = _scontrol(job["job_id"])
    job_name = fields.get("JobName") or job.get("name", "")
    work_dir = fields.get("WorkDir", "")
    stdout = _tail(_expand_slurm_path(fields.get("StdOut", ""), fields), int(config["tail_bytes"]))
    stderr = _tail(_expand_slurm_path(fields.get("StdErr", ""), fields), int(config["tail_bytes"]))
    combined_text = "\n".join([stdout.get("text", ""), stderr.get("text", "")])
    return {
        "queue": job,
        "project": project_fields(work_dir, job_name),
        "fields": {
            key: fields.get(key, "")
            for key in [
                "JobId",
                "JobName",
                "JobState",
                "Reason",
                "Partition",
                "QOS",
                "RunTime",
                "TimeLimit",
                "NodeList",
                "BatchHost",
                "NumCPUs",
                "NumNodes",
                "TresPerNode",
                "TRES",
                "WorkDir",
                "Command",
                "StdOut",
                "StdErr",
                "ExitCode",
            ]
        },
        "stdout": {k: v for k, v in stdout.items() if k != "text"},
        "stderr": {k: v for k, v in stderr.items() if k != "text"},
        "interesting": interesting_lines(combined_text),
        "checkpoints": _checkpoint_candidates(work_dir, config),
    }


def _latest_activity_mtime(snapshot: dict[str, Any]) -> int:
    log_mtime = max(int(snapshot.get("stdout", {}).get("mtime") or 0), int(snapshot.get("stderr", {}).get("mtime") or 0))
    ckpt_mtime = max([int(item.get("mtime") or 0) for item in snapshot.get("checkpoints", [])] or [0])
    return max(log_mtime, ckpt_mtime)


def event_id(event: dict[str, Any]) -> str:
    basis = "|".join(
        str(event.get(key, ""))
        for key in ("kind", "job_id", "job_name", "work_dir", "state", "exit_code", "message")
    )
    digest = hashlib.sha1(basis.encode("utf-8")).hexdigest()[:12]
    return f"{event.get('job_id', 'job')}-{event.get('kind', 'event')}-{digest}"


def _base_event(snapshot: dict[str, Any] | None, job_id: str, kind: str, severity: str, message: str) -> dict[str, Any]:
    snapshot = snapshot or {}
    queue = snapshot.get("queue", {})
    fields = snapshot.get("fields", {})
    project = snapshot.get("project") or project_fields(fields.get("WorkDir", ""), fields.get("JobName") or queue.get("name", ""))
    event = {
        "ts": _now(),
        "kind": kind,
        "severity": severity,
        "project_key": project.get("project_key", "-::-"),
        "project_name": project.get("project_name", "-"),
        "work_dir": project.get("work_dir", "-"),
        "job_id": str(job_id),
        "job_name": project.get("job_name", queue.get("name", "-")),
        "state": fields.get("JobState") or queue.get("state", ""),
        "exit_code": fields.get("ExitCode", ""),
        "stdout": fields.get("StdOut") or snapshot.get("stdout", {}).get("path", ""),
        "stderr": fields.get("StdErr") or snapshot.get("stderr", {}).get("path", ""),
        "partition": fields.get("Partition") or queue.get("partition", ""),
        "runtime": fields.get("RunTime") or queue.get("elapsed", ""),
        "message": message,
    }
    event["id"] = event_id(event)
    return event


def _terminal_event_from_accounting(row: dict[str, str], previous_snapshot: dict[str, Any] | None) -> dict[str, Any] | None:
    if not row:
        return None
    state = (row.get("state") or "").split()[0].upper()
    exit_code = row.get("exit_code") or ""
    failed_exit = bool(exit_code and exit_code != "0:0")
    if state in TERMINAL_SUCCESS_STATES and not failed_exit:
        event = _base_event(
            previous_snapshot,
            row["job_id"],
            "job_completed",
            "success",
            f"Job {row['job_id']} completed successfully.",
        )
    elif state in TERMINAL_FAILURE_STATES or failed_exit:
        event = _base_event(
            previous_snapshot,
            row["job_id"],
            "job_failed",
            "error",
            f"Job {row['job_id']} finished with state {state or 'UNKNOWN'} and exit code {exit_code or '-'}.",
        )
    else:
        return None
    event.update({"state": state, "exit_code": exit_code, "runtime": row.get("elapsed") or event.get("runtime", "")})
    event["id"] = event_id(event)
    return event


def detect_events(previous: dict[str, Any], active: dict[str, dict[str, Any]], accounting: list[dict[str, str]], config: dict[str, Any]) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    previous_jobs = previous.get("jobs", {}) if isinstance(previous.get("jobs"), dict) else {}
    emitted_ids = set(previous.get("emitted_event_ids", []))
    accounting_by_id = {row.get("job_id"): row for row in accounting}

    def add(event: dict[str, Any] | None) -> None:
        if event and event["id"] not in emitted_ids:
            events.append(event)
            emitted_ids.add(event["id"])

    for job_id, snapshot in active.items():
        prev = previous_jobs.get(job_id, {})
        state = snapshot.get("queue", {}).get("state") or snapshot.get("fields", {}).get("JobState", "")
        if not prev:
            add(_base_event(snapshot, job_id, "job_detected", "info", f"Job {job_id} identificado em {state or 'estado desconhecido'}."))
        elif state != (prev.get('queue', {}).get('state') or prev.get('fields', {}).get('JobState')):
            old_state = prev.get('queue', {}).get('state') or prev.get('fields', {}).get('JobState')
            add(_base_event(snapshot, job_id, 'job_state_changed', 'info', f'Estado alterado: {old_state} → {state}.'))

        errors = snapshot.get("interesting", {}).get("errors", [])
        prev_errors = set(prev.get("interesting", {}).get("errors", []))
        for line in [line for line in errors if line not in prev_errors][-3:]:
            event = _base_event(snapshot, job_id, "log_error", "error", f"Job {job_id} produced an error-like log line.")
            event["line"] = line
            event["id"] = event_id({**event, "message": event["message"] + line})
            add(event)

        prev_ckpts = {item.get("path") for item in prev.get("checkpoints", [])}
        for ckpt in [item for item in snapshot.get("checkpoints", []) if item.get("path") not in prev_ckpts][:5]:
            event = _base_event(snapshot, job_id, "checkpoint_created", "success", f"Job {job_id} wrote a new checkpoint.")
            event["checkpoint"] = ckpt.get("path", "")
            event["id"] = event_id({**event, "message": event["message"] + event["checkpoint"]})
            add(event)

        last_mtime = _latest_activity_mtime(snapshot)
        if state in {"RUNNING", "COMPLETING"} and last_mtime:
            stale_after = int(config["stale_minutes"]) * 60
            snapshot["_stale"] = time.time() - last_mtime > stale_after
            if snapshot["_stale"] and not prev.get("_stale"):
                add(
                    _base_event(
                        snapshot,
                        job_id,
                        "stale_job",
                        "warning",
                        f"Job {job_id} has no recent log or checkpoint updates for more than {config['stale_minutes']} minutes.",
                    )
                )

    for job_id, prev in previous_jobs.items():
        if job_id in active:
            continue
        add(_terminal_event_from_accounting(accounting_by_id.get(job_id, {}), prev))

    return events


def read_events(path: Path = EVENTS_PATH, limit: int = 100) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    events = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            item = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(item, dict) and item.get("id"):
            events.append(item)
    return sorted(events, key=lambda item: item.get("ts", ""), reverse=True)[: max(limit, 0)]


def _append_events(events: list[dict[str, Any]], history_limit: int) -> None:
    if not events:
        return
    _ensure_app_dir()
    existing = read_events(EVENTS_PATH, limit=max(history_limit, 0)) if EVENTS_PATH.exists() else []
    by_id = {event.get("id"): event for event in existing if event.get("id")}
    for event in events:
        by_id[event["id"]] = event
    ordered = sorted(by_id.values(), key=lambda item: item.get("ts", ""))[-history_limit:]
    tmp = EVENTS_PATH.with_suffix(".jsonl.tmp")
    with tmp.open("w", encoding="utf-8") as fh:
        for event in ordered:
            fh.write(json.dumps(event, ensure_ascii=False, sort_keys=True) + "\n")
    tmp.replace(EVENTS_PATH)


def _render_report(state: dict[str, Any], events: list[dict[str, Any]]) -> str:
    lines = [
        "# Apuana Train Agent",
        "",
        f"- Updated: `{state.get('updated_at', '-')}`",
        f"- User: `{state.get('user', '-')}`",
        f"- Active jobs: `{len(state.get('jobs', {}))}`",
        f"- New events: `{len(events)}`",
        "",
    ]
    if events:
        lines.append("## New Events")
        for event in events:
            lines.append(f"- `{event['severity']}` `{event['kind']}` job `{event['job_id']}`: {event['message']}")
            if event.get("line"):
                lines.append(f"  - `{event['line']}`")
            if event.get("checkpoint"):
                lines.append(f"  - `{event['checkpoint']}`")
        lines.append("")

    if state.get("jobs"):
        lines.append("## Active Jobs")
        for job_id, snapshot in state["jobs"].items():
            queue = snapshot.get("queue", {})
            fields = snapshot.get("fields", {})
            project = snapshot.get("project", {})
            lines.extend(
                [
                    f"### {job_id} - {project.get('job_name') or queue.get('name')}",
                    f"- Project: `{project.get('project_name', '-')}`",
                    f"- State: `{queue.get('state') or fields.get('JobState')}`",
                    f"- Partition: `{fields.get('Partition') or queue.get('partition')}`",
                    f"- Runtime: `{fields.get('RunTime') or queue.get('elapsed')}` / `{fields.get('TimeLimit') or queue.get('time_limit')}`",
                    f"- WorkDir: `{project.get('work_dir', '-')}`",
                    f"- StdOut: `{snapshot.get('stdout', {}).get('path', '')}`",
                    f"- StdErr: `{snapshot.get('stderr', {}).get('path', '')}`",
                ]
            )
            interesting = snapshot.get("interesting", {})
            for label, key in (("Error-like lines", "errors"), ("Recent metrics", "metrics"), ("Recent progress", "progress")):
                if interesting.get(key):
                    lines.append(f"- {label}:")
                    for item in interesting[key][-4:]:
                        lines.append(f"  - `{item}`")
            if snapshot.get("checkpoints"):
                lines.append("- Latest checkpoints:")
                for item in snapshot["checkpoints"][:3]:
                    stamp = dt.datetime.fromtimestamp(item["mtime"]).isoformat(timespec="seconds")
                    lines.append(f"  - `{item['path']}` ({stamp})")
            lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def _notify(config: dict[str, Any], events: list[dict[str, Any]]) -> None:
    command = str(config.get("notify_command") or "").strip()
    if not command or not events:
        return
    env = os.environ.copy()
    env["APUANA_TRAIN_AGENT_REPORT"] = str(REPORT_PATH)
    env["APUANA_TRAIN_AGENT_EVENTS"] = json.dumps(events, ensure_ascii=False)
    subprocess.run(command, shell=True, env=env, timeout=20, check=False)


def poll_once(config: dict[str, Any]) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    _ensure_app_dir()
    with (APP_DIR / 'collector.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {'ok': True, 'skipped': True, 'jobs': {}}, []
        store = EventStore(APP_DIR)
        try:
            store.migrate()
            return _poll_once_locked(config, store)
        finally:
            store.close()


def _poll_once_locked(config: dict[str, Any], store) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    _ensure_app_dir()
    user = os.environ.get("USER") or os.environ.get("LOGNAME") or ""
    previous = store.state() or _load_json(STATE_PATH, {})

    rc, out, err = _run(["squeue", "--version"], timeout=5)
    if rc != 0:
        state = {**previous, "last_attempt_at": _now(), "user": user, "ok": False, "error": err or out or "squeue unavailable"}
        store.save([], state)
        _write_json(STATE_PATH, state)
        REPORT_PATH.write_text(_render_report(state, []), encoding="utf-8")
        return state, []

    try:
        queue_jobs = _squeue(user)
    except RuntimeError as exc:
        state = {**previous, 'ok': False, 'last_attempt_at': _now(), 'error': str(exc)}
        store.save([], state)
        _write_json(STATE_PATH, state)
        return state, []
    name_regex = str(config.get("watched_name_regex") or "").strip()
    if name_regex:
        name_filter = re.compile(name_regex)
        queue_jobs = [job for job in queue_jobs if name_filter.search(job.get("name", ""))]

    active = {job["job_id"]: _job_snapshot(job, config) for job in queue_jobs if job.get("state") in ACTIVE_STATES}
    accounting = _sacct(user, int(config.get("sacct_since_days", 3)))
    events = detect_events(previous, active, accounting, config)
    emitted = list(dict.fromkeys((previous.get("emitted_event_ids") or []) + [event["id"] for event in events]))[-5000:]

    state = {
        "last_attempt_at": _now(),
        "last_success_at": _now(),
        "poll_seconds": config.get('poll_seconds', 300),
        "updated_at": _now(),
        "user": user,
        "ok": True,
        "slurm": out.strip().splitlines()[0] if out.strip() else "squeue ok",
        "jobs": active,
        "recent_accounting": accounting[:100],
        "emitted_event_ids": emitted,
    }
    store.save(events, state)
    _write_json(STATE_PATH, state)
    _append_events(events, int(config.get("event_history_limit", 2000)))
    REPORT_PATH.write_text(_render_report(state, events), encoding="utf-8")
    _notify(config, events)
    return state, events


def install_agent() -> None:
    _ensure_app_dir()
    if not DEFAULT_CONFIG_PATH.exists():
        _write_json(DEFAULT_CONFIG_PATH, DEFAULT_CONFIG)
    source = Path(__file__).resolve()
    target = APP_DIR / "agent.py"
    if source != target:
        shutil.copy2(source, target)
        shutil.copy2(source.with_name('event_store.py'), APP_DIR / 'event_store.py')
    target.chmod(0o755)
    DEFAULT_BIN_PATH.parent.mkdir(parents=True, exist_ok=True)
    DEFAULT_BIN_PATH.write_text(f'#!/usr/bin/env bash\nexec "{target}" "$@"\n', encoding="utf-8")
    DEFAULT_BIN_PATH.chmod(0o755)


def command_install(_args: argparse.Namespace) -> int:
    install_agent()
    print(f"Installed Apuana Train Agent in {APP_DIR}")
    print(f"Command: {DEFAULT_BIN_PATH}")
    print("Recommended cron entry:")
    print(f"*/5 * * * * {DEFAULT_BIN_PATH} once >/dev/null 2>&1")
    return 0


def command_once(args: argparse.Namespace) -> int:
    config = load_config(Path(args.config))
    state, events = poll_once(config)
    print(f"updated={state.get('updated_at')} ok={state.get('ok')} jobs={len(state.get('jobs', {}))} events={len(events)}")
    print(f"report={REPORT_PATH}")
    return 0 if state.get("ok", False) else 1


def command_status(_args: argparse.Namespace) -> int:
    state = _load_json(STATE_PATH, {})
    if not state:
        print("No state yet. Run: apuana-train-agent once")
        return 1
    events = read_events(EVENTS_PATH, limit=5)
    print(f"updated={state.get('updated_at')} ok={state.get('ok')} user={state.get('user')} jobs={len(state.get('jobs', {}))}")
    print(f"events_file={EVENTS_PATH} report={REPORT_PATH}")
    for job_id, snapshot in state.get("jobs", {}).items():
        queue = snapshot.get("queue", {})
        project = snapshot.get("project", {})
        print(f"- {job_id} {queue.get('state')} {project.get('project_name')} {queue.get('name')} {queue.get('elapsed')}/{queue.get('time_limit')}")
    for event in events:
        print(f"* {event.get('ts')} {event.get('severity')} {event.get('kind')} {event.get('message')}")
    return 0


def command_doctor(args: argparse.Namespace) -> int:
    config = load_config(Path(args.config))
    _ensure_app_dir()
    if not DEFAULT_CONFIG_PATH.exists():
        _write_json(DEFAULT_CONFIG_PATH, config)
    checks = []
    for tool in ("squeue", "sacct", "scontrol"):
        rc, out, err = _run([tool, "--version"], timeout=5)
        checks.append((tool, rc == 0, (out or err).strip().splitlines()[0] if (out or err).strip() else ""))
    checks.append(("app_dir", APP_DIR.exists(), str(APP_DIR)))
    checks.append(("config", DEFAULT_CONFIG_PATH.exists(), str(DEFAULT_CONFIG_PATH)))
    ok = all(item[1] for item in checks)
    for name, passed, detail in checks:
        print(f"{'OK' if passed else 'FAIL'} {name}: {detail}")
    print(f"cron: */5 * * * * {DEFAULT_BIN_PATH} once >/dev/null 2>&1")
    return 0 if ok else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Read-only SLURM training notification agent for Apuana")
    parser.add_argument("--config", default=str(DEFAULT_CONFIG_PATH), help="Path to config.json")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("install", help="Install under ~/.apuana-train-agent and create ~/bin/apuana-train-agent").set_defaults(func=command_install)
    sub.add_parser("once", help="Poll once and write state/events/report").set_defaults(func=command_once)
    sub.add_parser("status", help="Print compact status from latest state/events").set_defaults(func=command_status)
    sub.add_parser("doctor", help="Check SLURM commands and local agent files").set_defaults(func=command_doctor)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
