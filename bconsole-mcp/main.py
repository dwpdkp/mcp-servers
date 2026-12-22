"""
bconsole MCP Server — Real-time Bacula Director access via bconsole over SSH.

Unlike the Bacularis REST API (which reads the catalog and shows 0 bytes for
running jobs), this server runs `status director` directly in the Director's
memory, giving accurate real-time byte counts for running jobs.
"""

import os
import re
import subprocess
from typing import Optional

from mcp.server.fastmcp import FastMCP

mcp = FastMCP("bconsole")

BACULA_HOST = os.environ.get("BCONSOLE_SSH_HOST", "sra-bacula-01")
# Optional login override; unset means whatever ~/.ssh/config gives BACULA_HOST.
# The account needs passwordless sudo for bconsole.
BACULA_SSH_USER = os.environ.get("BCONSOLE_SSH_USER")
BCONSOLE_CMD = "sudo bconsole"
SSH_BASE = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10"] + (
    ["-l", BACULA_SSH_USER] if BACULA_SSH_USER else []
)

# Storage device archive paths — used for physical file truncation
STORAGE_PATHS = {
    "File1": "/mnt/nas/bacula",
    "PlasticFile1": "/mnt/nas/plastic-bacula",
}

# MediaType → storage name mapping
MEDIATYPE_STORAGE = {
    "File1": "File1",
    "PlasticFile": "PlasticFile1",
}

# Known status suffixes for running jobs (longest-first for greedy match)
_RUNNING_STATUSES = [
    "is waiting for higher priority jobs to finish",
    "is waiting on max Job jobs",
    "is waiting on SD max Job jobs",
    "is waiting for a tape mount",
    "is waiting execution",
    "is waiting for Client resource",
    "is running (executing Before Job Scripts)",
    "is running",
    "has been canceled",
    "is being stopped",
]


def _reject_injection(value: str, name: str) -> str:
    """Reject values that could inject extra bconsole commands via stdin.

    _run() joins commands with '\\n' and pipes them to bconsole's REPL over
    stdin — a newline embedded in an otherwise-legitimate argument (job name,
    volume name, client name) would be interpreted as a second command.
    """
    if not value or "\n" in value or "\r" in value:
        raise ValueError(f"Invalid {name}: must be non-empty and contain no newlines")
    return value


def _require_confirm(confirm: bool, action: str) -> None:
    if not confirm:
        raise ValueError(
            f"SECURITY: {action} was not run. This is a destructive/high-impact Bacula "
            "operation. Ask the user for explicit permission, then call again with "
            "confirm=true."
        )


def _run(commands: list[str], timeout: int = 30) -> tuple[str, str]:
    """Send commands to bconsole on BACULA_HOST via SSH. Returns (stdout, stderr)."""
    input_str = "\n".join(commands) + "\nquit\n"
    result = subprocess.run(
        SSH_BASE + [BACULA_HOST, BCONSOLE_CMD],
        input=input_str,
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    return result.stdout, result.stderr


def _ssh(command: str, timeout: int = 60) -> tuple[str, str]:
    """Run a shell command directly on BACULA_HOST via SSH (not bconsole)."""
    result = subprocess.run(
        SSH_BASE + [BACULA_HOST, command],
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    return result.stdout.strip(), result.stderr.strip()


def _bytes_str_to_int(s: str) -> int:
    """Convert Bacula byte string like '8.597 T' or '246.0 G' to bytes."""
    s = s.strip()
    suffixes = {"K": 1024, "M": 1024**2, "G": 1024**3, "T": 1024**4, "P": 1024**5}
    for suffix, mult in suffixes.items():
        if s.endswith(suffix):
            try:
                return int(float(s[:-1].strip()) * mult)
            except ValueError:
                return 0
    try:
        return int(s.replace(",", ""))
    except ValueError:
        return 0


def _parse_status_director(output: str) -> dict:
    """Parse `status director` bconsole output into structured dict."""
    result = {
        "version": "",
        "started": "",
        "running_count": 0,
        "max_jobs": 0,
        "scheduled": [],
        "running": [],
        "terminated": [],
    }

    lines = output.splitlines()

    # Header
    for line in lines:
        if "bacula-dir Version:" in line:
            result["version"] = line.strip()
        elif "Daemon started" in line:
            result["started"] = line.strip()
        elif line.strip().startswith("Jobs:"):
            m = re.search(r"running=(\d+).*max=(\d+)", line)
            if m:
                result["running_count"] = int(m.group(1))
                result["max_jobs"] = int(m.group(2))

    # Sections
    section = None
    for line in lines:
        stripped = line.strip()

        if stripped.startswith("Scheduled Jobs"):
            section = "scheduled"
            continue
        elif stripped.startswith("Running Jobs"):
            section = "running"
            continue
        elif stripped.startswith("Terminated Jobs"):
            section = "terminated"
            continue
        elif stripped == "====" or stripped.startswith("===="):
            continue
        elif stripped.startswith("Level") or stripped.startswith("JobId"):
            continue  # header rows
        elif stripped.startswith("Console connected"):
            continue

        if not stripped or not section:
            continue

        if section == "scheduled":
            m = re.match(
                r"(\S+)\s+(\S+)\s+(\d+)\s+(\d{2}-\w{3}-\d{2}\s+\d{2}:\d{2})\s{2,}(.+?)\s{2,}(\S+)\s*$",
                stripped,
            )
            if m:
                result["scheduled"].append({
                    "level": m.group(1),
                    "type": m.group(2),
                    "priority": int(m.group(3)),
                    "scheduled": m.group(4),
                    "job": m.group(5).strip(),
                    "volume": m.group(6).strip(),
                })

        elif section == "running":
            m = re.match(r"\s*(\d+)\s+(\S+)\s+(\S+)\s+([\d,]+)\s+([\d,.]+\s*[KMGTP]?)\s+(.+)$", line)
            if m:
                jobid = int(m.group(1))
                files = int(m.group(4).replace(",", ""))
                bytes_raw = m.group(5).strip()
                remainder = m.group(6).strip()

                name = remainder
                status = ""
                for known in _RUNNING_STATUSES:
                    if remainder.endswith(known):
                        name = remainder[: -len(known)].strip()
                        status = known
                        break

                result["running"].append({
                    "jobid": jobid,
                    "type": m.group(2),
                    "level": m.group(3),
                    "files": files,
                    "bytes": _bytes_str_to_int(bytes_raw),
                    "bytes_display": bytes_raw,
                    "name": name,
                    "status": status or remainder,
                })

        elif section == "terminated":
            m = re.match(
                r"\s*(\d+)\s+(\S+)\s+([\d,]+)\s+([\d,.]+\s*[KMGTP]?)\s+(OK|Cancel|Error|Warn)\s+"
                r"(\d{2}-\w{3}-\d{2}\s+\d{2}:\d{2})\s+(.+)$",
                line,
            )
            if m:
                result["terminated"].append({
                    "jobid": int(m.group(1)),
                    "level": m.group(2),
                    "files": int(m.group(3).replace(",", "")),
                    "bytes": _bytes_str_to_int(m.group(4).strip()),
                    "bytes_display": m.group(4).strip(),
                    "status": m.group(5),
                    "finished": m.group(6),
                    "name": m.group(7).strip(),
                })

    return result


def _parse_volumes(output: str) -> list[dict]:
    """Parse `list volumes` output into a list of volume dicts."""
    volumes = []
    for line in output.splitlines():
        # Skip headers and pool section lines
        if "|" not in line:
            continue
        parts = [p.strip() for p in line.split("|")]
        if len(parts) < 6 or not parts[1].isdigit():
            continue
        volumes.append({
            "media_id": int(parts[1]),
            "volume_name": parts[2],
            "vol_status": parts[3],
            "enabled": parts[4],
            "vol_bytes": int(parts[5].replace(",", "")) if parts[5].replace(",", "").isdigit() else 0,
            "vol_files": int(parts[6].replace(",", "")) if len(parts) > 6 and parts[6].replace(",", "").isdigit() else 0,
            "media_type": parts[10] if len(parts) > 10 else "",
            "last_written": parts[13] if len(parts) > 13 else "",
        })
    return volumes


# ---------------------------------------------------------------------------
# Tools
# ---------------------------------------------------------------------------

@mcp.tool()
def status_director() -> dict:
    """Get real-time Bacula Director status including running job byte counts.

    This calls `status director` in bconsole, which reads from the Director's
    memory — unlike Bacularis which reads the catalog and shows 0 bytes for
    running jobs. Use this to check actual progress of running backup jobs.

    Returns structured data with:
    - running: jobs currently executing with live files/bytes transferred
    - scheduled: jobs queued for future execution
    - terminated: recently completed jobs (last ~10)
    """
    stdout, stderr = _run(["status dir"])
    if not stdout:
        return {"error": f"bconsole failed: {stderr[:200]}"}
    return _parse_status_director(stdout)


@mcp.tool()
def list_running_jobs() -> list[dict]:
    """List currently running Bacula jobs with real-time byte counts.

    Returns only the running jobs section from `status director`, with
    accurate files/bytes transferred as reported by the Director (not catalog).
    """
    result = status_director()
    if "error" in result:
        return [result]
    return result.get("running", [])


@mcp.tool()
def cancel_job(jobid: int, confirm: bool = False) -> str:
    """Cancel a running or queued Bacula job.

    WARNING: Verify the job is actually a zombie (stuck with no real progress)
    before canceling. Use list_running_jobs() first to check actual byte counts —
    a job showing 0 bytes in Bacularis may have significant real data per
    status_director().

    Args:
        jobid: The Bacula job ID to cancel
        confirm: Must be true to cancel. Ask the user for permission first.
    """
    _require_confirm(confirm, f"cancel_job({jobid})")
    stdout, stderr = _run([f"cancel jobid={jobid}"])
    if not stdout:
        return f"Error: {stderr[:200]}"
    for line in stdout.splitlines():
        if "marked to be canceled" in line or "already been canceled" in line or "not found" in line:
            return line.strip()
    return stdout.strip()


@mcp.tool()
def run_job(
    job_name: str,
    level: Optional[str] = None,
    client: Optional[str] = None,
    when: Optional[str] = None,
    confirm: bool = False,
) -> str:
    """Start a Bacula backup job, immediately or at a set time.

    Args:
        job_name: Exact job name as defined in Bacula config (e.g. "SRS-Plastic-01 Plastic Data Backup")
        level: Override backup level: Full, Incremental, or Differential
        client: Override client name
        when: Optional start time in the Director's local time, "YYYY-MM-DD HH:MM[:SS]".
            The job is queued now and waits until then (shows as "waiting for start time").
        confirm: Must be true to run the job. Ask the user for permission first.
    """
    _require_confirm(confirm, f"run_job({job_name!r})")
    _reject_injection(job_name, "job_name")
    if client is not None:
        _reject_injection(client, "client")
    if level and level not in ("Full", "Incremental", "Differential"):
        raise ValueError("Invalid level: must be Full, Incremental or Differential")
    if when and not re.fullmatch(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}(:\d{2})?", when):
        raise ValueError('Invalid when: use "YYYY-MM-DD HH:MM[:SS]"')
    cmd = f'run job="{job_name}"'
    if level:
        cmd += f" level={level}"
    if client:
        cmd += f" client={client}"
    if when:
        cmd += f' when="{when}"'
    cmd += " yes"
    stdout, stderr = _run([cmd])
    if not stdout:
        return f"Error: {stderr[:200]}"
    for line in stdout.splitlines():
        if "JobId=" in line or "Job queued" in line or "Error" in line:
            return line.strip()
    return stdout.strip()


# Restores only ever go under these folders on the job's own client. Every FileSet
# excludes /tmp or C:/Windows/Temp, so restored copies are not backed up again.
RESTORE_BASE = "/tmp/bacula-restores"
RESTORE_BASE_WINDOWS = "C:/Windows/Temp/bacula-restores"
RESTORE_JOB = "RestoreFiles"
_RESTORE_MAX_PATHS = 50


def _check_restore_path(path: str) -> str:
    """Accept only a plain absolute path, /... or C:/...: no wildcards, quoting or '..'."""
    _reject_injection(path, "path")
    clean = path.rstrip("/")
    if (
        not re.match(r"(?:[A-Za-z]:)?/", clean)
        or re.search(r'[\x00-\x1f"\\*?\[\]]', clean)
        or any(part in ("", ".", "..") for part in clean.split("/")[1:])
    ):
        raise ValueError(
            f"Invalid path {path!r}: must be an absolute path below / or a "
            "drive such as C:/ (forward slashes), with no wildcards, quotes, "
            "backslashes, '.' or '..'"
        )
    return clean


def _is_windows_path(path: str) -> bool:
    return path[1:2] == ":"


def _restore_where(jobid: int, paths: list[str]) -> str:
    """Scratch folder for a job, by the style of its (already checked) paths."""
    base = RESTORE_BASE_WINDOWS if _is_windows_path(paths[0]) else RESTORE_BASE
    return f"{base}/job{jobid}"


def _restore_folder(path: str) -> str:
    """Parent folder as bconsole's file tree names it: / and C:/ keep their slash."""
    folder = path.rsplit("/", 1)[0]
    return folder + "/" if folder == "" or folder.endswith(":") else folder


def _restore_commands(jobid: int, client: str, paths: list[str], run: bool) -> list[str]:
    """bconsole commands that select paths from one job. Declines at the end unless run."""
    cmd = (
        f'restore jobid={jobid} client="{client}" restoreclient="{client}" '
        f'restorejob="{RESTORE_JOB}" where="{_restore_where(jobid, paths)}" replace=never'
    )
    commands = [cmd + (" yes" if run else "")]
    for path in paths:
        name = path.rsplit("/", 1)[1]
        commands += [f'cd "{_restore_folder(path)}"', f'mark "{name}"']
    commands.append("done")
    if not run:
        commands.append("no")
    return commands


def _check_restore_preview(output: str, jobid: int, client: str, paths: list[str]) -> int:
    """Verify a declined restore selected every path and targets the scratch folder.

    Returns the number of files selected; raises ValueError on any mismatch.
    """
    tail = output[-1500:]
    cwds = [c.rstrip("/") for c in re.findall(r"cwd is: (.*?)\s*$", output, re.M)]
    # The first cwd is the root the file tree opens in.
    if cwds[-len(paths):] != [p.rsplit("/", 1)[0] for p in paths] or "Invalid path" in output:
        raise ValueError(f"Restore not started: a folder is not in job {jobid}.\n{tail}")
    marked = re.findall(r"^.*?(No|[\d,]+) (?:files?|director(?:y|ies)).*marked\.", output, re.M)
    if len(marked) != len(paths) or any(m in ("No", "0") for m in marked):
        raise ValueError(f"Restore not started: a path is not in job {jobid}.\n{tail}")
    fields = dict(re.findall(r"^(JobName|Where|Replace|Restore Client):\s+(.*?)\s*$", output, re.M))
    expected = {
        "JobName": RESTORE_JOB,
        "Where": _restore_where(jobid, paths),
        "Replace": "Never",
        "Restore Client": client,
    }
    if {k: v.lower() for k, v in fields.items()} != {k: v.lower() for k, v in expected.items()}:
        raise ValueError(f"Restore not started: unexpected parameters {fields}.\n{tail}")
    selected = re.search(r"([\d,]+) files? selected to be restored", output)
    if not selected:
        raise ValueError(f"Restore not started: no files selected.\n{tail}")
    return int(selected.group(1).replace(",", ""))


@mcp.tool()
def restore_files(jobid: int, client: str, paths: list[str], confirm: bool = False) -> dict:
    """Restore files from one backup job to a scratch folder on the same client.

    Files always go under /tmp/bacula-restores/job<jobid> on Linux and
    C:/Windows/Temp/bacula-restores/job<jobid> on Windows, with their full
    original path below it (C:/x becomes .../C/x). The destination, the client
    and replace=never are fixed, so originals are never overwritten. The selection
    is first run and declined to check it; the restore starts only if every path
    was found. Follow the returned job ID to its end, then compare the files.
    Restored files keep their permissions and stay there until removed.

    Args:
        jobid: Backup job to restore from. Uses this job alone, so an Incremental
            holds only the files that changed that day.
        client: Client name exactly as in the job (e.g. "SRA-IO-01")
        paths: Absolute files or folders (a folder includes everything below it),
            at most 50, no wildcards. Windows paths are written C:/Folder/file,
            with the same upper and lower case as the catalog. Get names from `list files jobid=<id>`.
        confirm: Must be true to restore. Ask the user for permission first.
    """
    _require_confirm(confirm, f"restore_files(jobid={jobid}, client={client!r})")
    if jobid <= 0:
        raise ValueError("Invalid jobid: must be positive")
    if not re.fullmatch(r"[A-Za-z0-9._-]+", client):
        raise ValueError("Invalid client: letters, digits, dot, dash and underscore only")
    if not 1 <= len(paths) <= _RESTORE_MAX_PATHS:
        raise ValueError(f"Invalid paths: give 1 to {_RESTORE_MAX_PATHS}")
    paths = [_check_restore_path(p) for p in paths]
    if len({_is_windows_path(p) for p in paths}) > 1:
        raise ValueError("Invalid paths: do not mix Linux and Windows paths")

    # The restore prompt never shows which client the backup came from.
    stdout, stderr = _run([f"llist jobid={jobid}"])
    job = dict(re.findall(r"^\s*(ClientName|Client|Type|JobStatus):\s*(\S+)\s*$", stdout, re.M | re.I))
    owner = job.get("ClientName") or job.get("Client")
    if owner != client or job.get("Type") != "B" or job.get("JobStatus") not in ("T", "W"):
        raise ValueError(
            f"Restore not started: job {jobid} is not a finished backup of {client} "
            f"(found {job or stderr[:200]})"
        )

    stdout, stderr = _run(_restore_commands(jobid, client, paths, run=False), timeout=120)
    if not stdout:
        raise ValueError(f"Restore not started: {stderr[:200]}")
    count = _check_restore_preview(stdout, jobid, client, paths)

    stdout, stderr = _run(_restore_commands(jobid, client, paths, run=True), timeout=120)
    queued = re.search(r"Job queued\. JobId=(\d+)", stdout)
    if not queued:
        raise ValueError(f"No restore job ID returned; check status_director. {stdout[-800:]} {stderr[:200]}")
    return {
        "restore_jobid": int(queued.group(1)),
        "files_selected": count,
        "client": client,
        "where": _restore_where(jobid, paths),
    }


@mcp.tool()
def reload_director(confirm: bool = False) -> str:
    """Reload the Bacula Director configuration (bconsole `reload`).

    Running jobs keep the config they started with; new jobs pick up the
    reloaded config. If the new config has an error the Director rejects the
    reload and keeps the old config, and the error text is returned.
    Validate first on the host with `bacula-dir -t -c bacula-dir.conf`.

    Args:
        confirm: Must be true to reload. Ask the user for permission first.
    """
    _require_confirm(confirm, "reload_director()")
    stdout, stderr = _run(["reload"])
    if not stdout:
        return f"Error: {stderr[:200]}"
    lines = [
        ln.strip() for ln in stdout.splitlines()
        if ln.strip() and not ln.startswith(("Connecting", "1000 OK", "Enter a period", "reload", "You have messages"))
    ]
    return "\n".join(lines) if lines else "Reload OK (no errors reported)"


@mcp.tool()
def update_volumes_from_pool(pool_name: str, confirm: bool = False) -> str:
    """Reapply a pool's settings to all its existing volumes (bconsole
    `update volume allfrompool=<pool>`).

    Needed after changing a pool resource (e.g. MaximumVolumeBytes): existing
    and recycled volumes keep their old values until this is run. Changes
    catalog volume parameters only; no data is touched.

    Args:
        pool_name: Pool name (e.g. "Wasabi-NC2-Pool")
        confirm: Must be true to run. Ask the user for permission first.
    """
    _require_confirm(confirm, f"update_volumes_from_pool({pool_name!r})")
    _reject_injection(pool_name, "pool_name")
    if " " in pool_name or "=" in pool_name:
        raise ValueError("Invalid pool_name")
    stdout, stderr = _run([f"update volume allfrompool={pool_name}"], timeout=120)
    if not stdout:
        return f"Error: {stderr[:200]}"
    lines = [
        ln.strip() for ln in stdout.splitlines()
        if ln.strip() and not ln.startswith(("Connecting", "1000 OK", "Enter a period", "update ", "You have messages", "quit"))
    ]
    return "\n".join(lines) if lines else "Update sent (no output)"


@mcp.tool()
def delete_job(jobid: int, confirm: bool = False) -> str:
    """Delete one job and its File/JobMedia records from the Bacula catalog
    (bconsole `delete jobid=<N> yes`).

    The job can no longer be restored. Volumes are not deleted or purged.
    Use for a job whose data is known to be incomplete (e.g. a truncated
    Wasabi volume) so nobody restores from it.

    Args:
        jobid: Bacula JobId
        confirm: Must be true to delete. Ask the user for permission first.
    """
    _require_confirm(confirm, f"delete_job({jobid!r})")
    jobid = int(jobid)
    if jobid <= 0:
        raise ValueError("Invalid jobid")
    stdout, stderr = _run([f"delete jobid={jobid} yes"], timeout=120)
    if not stdout:
        return f"Error: {stderr[:200]}"
    lines = [
        ln.strip() for ln in stdout.splitlines()
        if ln.strip() and not ln.startswith(("Connecting", "1000 OK", "Enter a period", "delete ", "You have messages", "quit"))
    ]
    return "\n".join(lines) if lines else f"JobId {jobid} deleted"


@mcp.tool()
def purge_volume(volume_name: str, confirm: bool = False) -> str:
    """Purge all job records for a volume from the Bacula catalog.

    Marks the volume as Purged so Bacula can recycle it. Does not delete
    the physical file. Use this to clean up volumes from incomplete/canceled jobs.

    Args:
        volume_name: Volume name (e.g. "Plastic-Full-0781")
        confirm: Must be true to purge. Ask the user for permission first.
    """
    _require_confirm(confirm, f"purge_volume({volume_name!r})")
    _reject_injection(volume_name, "volume_name")
    stdout, stderr = _run([f"purge volume={volume_name}"])
    if not stdout:
        return f"Error: {stderr[:200]}"
    for line in stdout.splitlines():
        if "purged" in line.lower() or "Marking it purged" in line or "error" in line.lower():
            return line.strip()
    return stdout.strip()


@mcp.tool()
def delete_volumes(volume_names: list[str], confirm: bool = False) -> str:
    """Delete volume records from the Bacula catalog (bconsole `delete volume=<name> yes`).

    Removes each Media record and every Job/File/JobMedia record that exists only on
    it, so those jobs can no longer be restored. The physical volume file is NOT
    touched. Use when the volume files are already gone (e.g. the storage was wiped)
    so Bacula stops trying to reuse or restore from them. Irreversible.

    Args:
        volume_names: Exact volume names, up to 500 per call (e.g. ["Full-0018", "Inc-0302"])
        confirm: Must be true to delete. Ask the user for permission first, showing
            them the volume list.
    """
    _require_confirm(confirm, f"delete_volumes({len(volume_names)} volumes)")
    if not volume_names or len(volume_names) > 500:
        raise ValueError("volume_names must contain 1 to 500 names")
    for v in volume_names:
        _reject_injection(v, "volume_name")
        if " " in v or "=" in v:
            raise ValueError(f"Invalid volume_name: {v!r}")
    stdout, stderr = _run([f"delete volume={v} yes" for v in volume_names],
                          timeout=60 + 10 * len(volume_names))
    if not stdout:
        return f"Error: {stderr[:200]}"
    if "Unable to connect" in stdout or "Connection refused" in stdout:
        return "Error: Director not reachable, nothing deleted. " + stdout.strip()[:300]
    keep = [ln.strip() for ln in stdout.splitlines()
            if any(k in ln.lower() for k in ("deleted", "error", "err=", "not found", "no volume"))]
    return f"Requested {len(volume_names)} volume deletions.\n" + "\n".join(keep[:600])


@mcp.tool()
def prune_client(client_name: str) -> dict:
    """Prune expired job and file records for a specific client.

    Removes catalog entries that have exceeded their retention period.
    Safe — only removes expired records, never touches active job data
    or physical files.

    Args:
        client_name: Bacula client name (e.g. "SteamHV1")
    """
    _reject_injection(client_name, "client_name")
    commands = [
        f"prune jobs client={client_name} yes",
        f"prune files client={client_name} yes",
    ]
    stdout, stderr = _run(commands, timeout=120)
    if not stdout:
        return {"error": f"bconsole failed: {stderr[:200]}"}

    pruned_jobs = 0
    pruned_files = 0
    for line in stdout.splitlines():
        m = re.search(r"(\d+) Job", line)
        if m and "job" in line.lower():
            pruned_jobs = int(m.group(1))
        m = re.search(r"(\d+) File", line)
        if m and "file" in line.lower():
            pruned_files = int(m.group(1))

    return {
        "client": client_name,
        "pruned_jobs": pruned_jobs,
        "pruned_files": pruned_files,
        "output": stdout.strip(),
    }


@mcp.tool()
def prune_all(confirm: bool = False) -> dict:
    """Prune expired records for all clients and volumes.

    Sweeps the full catalog — jobs, files, and volumes — removing anything
    past its retention period. Equivalent to running the weekly maintenance
    job manually. Safe to run at any time; does not touch physical files.

    Args:
        confirm: Must be true to run. Ask the user for permission first.
    """
    _require_confirm(confirm, "prune_all()")
    # Get client list from catalog
    stdout, stderr = _run(["list clients"], timeout=30)
    client_names = re.findall(r"\|\s*(\S+-fd|\S+)\s*\|", stdout)
    # Filter out header/non-client rows
    client_names = [c for c in client_names if c not in ("Name", "ClientId")]

    if not client_names:
        return {"error": "Could not retrieve client list", "detail": stderr[:200]}

    # Build prune commands for all clients + volumes
    commands = []
    for client in client_names:
        commands.append(f"prune jobs client={client} yes")
        commands.append(f"prune files client={client} yes")
    commands.append("prune volumes yes")

    stdout, stderr = _run(commands, timeout=300)
    if not stdout:
        return {"error": f"bconsole failed: {stderr[:200]}"}

    return {
        "clients_pruned": client_names,
        "client_count": len(client_names),
        "volumes_pruned": True,
        "output": stdout.strip(),
    }


@mcp.tool()
def list_purged_volumes() -> list[dict]:
    """List all volumes with Purged status across all pools.

    These volumes have had all job records removed and are ready to be
    recycled by Bacula. With ActionOnPurge = Truncate set on all pools,
    the physical files will be truncated automatically on the next prune cycle.
    """
    stdout, stderr = _run(["list volumes"], timeout=60)
    if not stdout:
        return [{"error": f"bconsole failed: {stderr[:200]}"}]

    all_volumes = _parse_volumes(stdout)
    purged = [v for v in all_volumes if v["vol_status"] == "Purged"]
    return purged


@mcp.tool()
def optimize_catalog() -> dict:
    """Run OPTIMIZE TABLE on the Bacula catalog database.

    Reclaims fragmented space and rebuilds indexes on the File, Path, Job,
    and related tables. The File table grows large over time (23M+ rows) —
    this keeps query performance healthy. Safe to run while Bacula is active.
    Typically takes 1-5 minutes depending on table size.
    Recommended cadence: monthly (also runs via scheduled Admin job).
    """
    cmd = (
        "sudo mysqlcheck --optimize --user=root bacula "
        "File Path Job JobMedia FileMedia PathHierarchy PathVisibility 2>&1"
    )
    stdout, stderr = _ssh(cmd, timeout=300)
    if not stdout and stderr:
        return {"error": stderr[:500]}

    results = {}
    for line in stdout.splitlines():
        if "." in line and ("OK" in line or "note" in line or "error" in line.lower()):
            parts = line.split(None, 1)
            if len(parts) == 2:
                results[parts[0]] = parts[1].strip()

    return {
        "status": "completed",
        "tables": results,
        "raw": stdout,
    }


@mcp.tool()
def dbcheck() -> dict:
    """Run Bacula's built-in catalog consistency checker.

    Finds and removes orphaned records: paths with no files, clients with
    no jobs, files with no valid paths, etc. Runs in batch mode — safe fixes
    only, no interactive prompts. Good to run after major config changes,
    bulk deletions, or a lot of canceled/failed jobs.
    """
    cmd = "sudo dbcheck -c /etc/bacula/bacula-dir.conf -b -v 2>&1"
    stdout, stderr = _ssh(cmd, timeout=120)
    if not stdout and stderr:
        return {"error": stderr[:500]}

    issues_found = []
    fixed = []
    for line in stdout.splitlines():
        if "found" in line.lower() or "fixing" in line.lower() or "orphan" in line.lower():
            issues_found.append(line.strip())
        if "fixed" in line.lower() or "deleted" in line.lower():
            fixed.append(line.strip())

    return {
        "status": "completed",
        "issues_found": issues_found,
        "fixed": fixed,
        "raw": stdout,
    }


# console() is a read-only escape hatch — only bconsole verbs that query state,
# never ones that mutate the catalog, storage, or run jobs. Mutating actions
# have dedicated tools above with confirm gates; this allowlist keeps console()
# from becoming a way to bypass those gates (e.g. "purge volume=...", "run job=...").
_CONSOLE_ALLOWED_VERBS = {
    "status", "list", "llist", "show", "help", "version", ".api",
    "messages", "query", "estimate",
}


@mcp.tool()
def console(command: str) -> str:
    """Run a raw, read-only bconsole command and return output.

    Escape hatch for read-only queries not covered by other tools (status,
    list, llist, show, help, version, messages, query, estimate). Mutating
    commands (run, purge, prune, cancel, delete, label, mount, sql, etc.) are
    rejected — use the dedicated tool for that action instead, which enforces
    a confirmation gate.

    Args:
        command: bconsole command string (e.g. "list volumes pool=Plastic-Full-Pool")
    """
    _reject_injection(command, "command")
    verb = command.strip().split(None, 1)[0].lower() if command.strip() else ""
    if verb not in _CONSOLE_ALLOWED_VERBS:
        raise ValueError(
            f"SECURITY: console() only allows read-only verbs {sorted(_CONSOLE_ALLOWED_VERBS)}. "
            f"'{verb}' is not permitted here. If this is a mutating action, use its "
            "dedicated tool (run_job, restore_files, reload_director, purge_volume, prune_client, prune_all, cancel_job), "
            "which requires explicit confirmation."
        )
    stdout, stderr = _run([command], timeout=60)
    if not stdout:
        return f"Error: {stderr[:200]}"
    lines = stdout.splitlines()
    body = [l for l in lines if not l.startswith("Connecting to") and
            not l.startswith("1000 OK") and
            not l.startswith("Enter a period")]
    return "\n".join(body).strip()


if __name__ == "__main__":
    mcp.run(transport="stdio")
