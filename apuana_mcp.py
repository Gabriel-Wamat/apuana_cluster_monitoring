"""Apuana Monitor MCP entry point. Each stdio process owns its SSH session."""
import posixpath
import re
from datetime import date, timedelta
from pathlib import Path
from typing import Annotated, Any

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations
from pydantic import Field

from apuana.dashboard.server import config, remote_files, runtime, slurm, transfers

server = FastMCP(
    "Apuana Monitor",
    instructions="Use for Apuana CIn/UFPE Slurm jobs, GPUs, logs and transfers. "
    "Remote paths are relative to the SSH home. Check job history before retrying a submission.",
    log_level="WARNING",
)
READ = ToolAnnotations(readOnlyHint=True)
WRITE = ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=False)
Job = Annotated[str, Field(pattern=r"^[0-9]+(?:_[0-9]+)?$")]
Limit = Annotated[int, Field(ge=1, le=300)]


def checked(payload: dict) -> dict[str, Any]:
    if not payload.get("ok"):
        raise RuntimeError(payload.get("error") or "Operação no Apuana falhou.")
    return payload


def connect() -> dict[str, Any]:
    if runtime._session_token() and runtime._run(["true"])[0]:
        runtime._clear_session()
    if not runtime._session_token():
        checked(runtime._auto_login_session(config.DEFAULT_USER or ""))
    session = runtime._session_public()
    if not session["token"]:
        raise RuntimeError("Sem conexão SSH com o Apuana. Confira a VPN.")
    return {key: session[key] for key in ("login", "host", "home")}


def command(args: list[str], *, mutation: bool = False) -> str:
    code, output, error = runtime._run(args, timeout=30, retry_after_send=not mutation)
    if code:
        hint = " Confira a fila e o histórico antes de repetir." if mutation else ""
        raise RuntimeError((error or output or f"Falha no SLURM ({code}).") + hint)
    return output


def remote(path: str) -> str:
    if not path.strip():
        raise ValueError("Informe o caminho remoto.")
    normalized, error = remote_files._safe_remote_path(path)
    if error:
        raise ValueError(error)
    return normalized


@server.tool(annotations=READ)
def cluster_status() -> dict[str, Any]:
    """Verify live SSH and Slurm connectivity and show partition states."""
    session = connect()
    return {**session, "partitions": command(["sinfo", "-h", "-o", "%P %a %D %t"])}


@server.tool(annotations=READ)
def list_jobs(all_users: bool = False, offset: int = 0, limit: Limit = 100) -> dict[str, Any]:
    """List queued and running jobs, including pending reasons. Defaults to my jobs."""
    user = connect()["login"]
    jobs = checked(slurm._resources_payload())["jobs"]
    if not all_users:
        jobs = [job for job in jobs if job["user"] == user]
    return page(jobs, offset, limit)


def page(items: list, offset: int, limit: int) -> dict[str, Any]:
    if offset < 0:
        raise ValueError("offset deve ser positivo ou zero.")
    return {"total": len(items), "items": items[offset:offset + limit]}


@server.tool(annotations=READ)
def job_details(job_id: Job) -> dict[str, Any]:
    """Show Slurm resources, state, working directory and log paths of a recent job."""
    connect()
    return checked(slurm._job_info_payload(job_id))


@server.tool(annotations=READ)
def job_history(days: Annotated[int, Field(ge=1, le=90)] = 7,
                offset: int = 0, limit: Limit = 100) -> dict[str, Any]:
    """List my Slurm accounting records, most recent rows first, including exit codes."""
    user = connect()["login"]
    start = date.today() - timedelta(days=days)
    fields = "JobID,JobName,State,ExitCode,Start,End,Elapsed,AllocTRES"
    columns = fields.split(",")
    try:
        output = command(["sacct", "-X", "-n", "-P", "-u", user, "-S", str(start),
                          "-o", fields])
    except RuntimeError as exc:
        records = []
        for line in command(["scontrol", "-o", "show", "jobs"]).splitlines():
            job = slurm._parse_scontrol_fields(line)
            if slurm._strip_slurm_identity(job.get("UserId", "")) != user:
                continue
            end = job.get("EndTime", "")
            if end[:1].isdigit() and end[:10] < str(start):
                continue
            keys = ("JobId", "JobName", "JobState", "ExitCode", "StartTime",
                    "EndTime", "RunTime", "AllocTRES")
            records.append(dict(zip(columns, (job.get(key, "") for key in keys))))
        return {"source": "scontrol", "partial": True,
                "warning": f"Somente jobs ainda retidos pelo controlador. {exc}",
                **page(records[::-1], offset, limit)}
    records = [dict(zip(columns, row.split("|"))) for row in output.splitlines()]
    return {"source": "sacct", "partial": False, **page(records[::-1], offset, limit)}


@server.tool(annotations=READ)
def gpu_status(job_id: Job | None = None) -> dict[str, Any]:
    """Show node GPU resources, or sample live GPU metrics via srun for my running job."""
    connect()
    if job_id:
        return checked(slurm._job_gpu_payload(job_id))
    return {"nodes": command(["sinfo", "-N", "-O", "NodeList:24,StateLong:16,Gres:60,GresUsed:80"])}


@server.tool(annotations=READ)
def list_files(path: str = "~", offset: int = 0, limit: Limit = 100) -> dict[str, Any]:
    """Browse a remote Apuana directory, including file sizes and modification times."""
    connect()
    result = checked(remote_files._explorer_payload(remote(path), "all"))
    return {"path": result["path"], **page(result["items"], offset, limit)}


@server.tool(annotations=READ)
def read_logs(path: str, lines: Limit = 80) -> dict[str, Any]:
    """Read the last lines of a remote log or text file, capped at 32 KiB."""
    connect()
    code, data, error = runtime._run_bytes(["tail", "-c", "32769", "--", remote(path)])
    if code:
        raise RuntimeError(error.decode(errors="replace"))
    content = data[-32768:].decode(errors="replace").splitlines()
    return {"text": "\n".join(content[-lines:]), "truncated": len(data) > 32768 or len(content) > lines}


@server.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False))
def submit_job(script: str, working_directory: str | None = None) -> dict[str, Any]:
    """Submit an existing remote Slurm script once. Defaults to its parent directory."""
    connect()
    path = remote(script)
    folder = remote(working_directory) if working_directory else posixpath.dirname(path)
    result = command(["sbatch", "--parsable", "--chdir", folder, path], mutation=True)
    return {"job_id": result.split(";")[0], "result": result}


@server.tool(annotations=WRITE)
def cancel_job(job_id: Job) -> dict[str, Any]:
    """Cancel one explicitly requested Slurm job or array task owned by the current user."""
    user = connect()["login"]
    command(["scancel", "--user", user, job_id], mutation=True)
    return {"cancellation_requested": job_id}


def transfer(local_path: str, remote_path: str, upload: bool) -> dict[str, Any]:
    local = Path(local_path).expanduser()
    if not local.is_absolute() or "$" in local_path:
        raise ValueError("Use o caminho local absoluto, sem variáveis.")
    connect()
    target = remote(remote_path)
    if not re.fullmatch(r"[A-Za-z0-9_./+@-]+", target):
        raise ValueError("Use um caminho remoto simples, sem espaços ou caracteres especiais.")
    if upload:
        result = transfers._execute_rsync_upload(str(local), target, False, append=False)
    else:
        result = transfers._execute_rsync_download(str(local), target, False)
    checked(result)
    return {"local": str(local), "remote": target, "output": result.get("stdout", "")[-2000:]}


@server.tool(annotations=WRITE)
def upload_files(local_path: str, remote_directory: str) -> dict[str, Any]:
    """Copy an absolute local file or folder into a remote directory. Can replace matching files."""
    return transfer(local_path, remote_directory, True)


@server.tool(annotations=WRITE)
def download_files(remote_path: str, local_path: str) -> dict[str, Any]:
    """Copy a remote file or folder to an absolute local destination. Can replace matching files."""
    return transfer(local_path, remote_path, False)


if __name__ == "__main__":
    try:
        server.run(transport="stdio")
    finally:
        runtime._clear_session()

