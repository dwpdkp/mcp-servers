"""Exec tools — run commands inside LXC containers, or directly on a node,
via SSH.

The Proxmox REST API has no /exec endpoint for LXC containers, no QEMU
guest-agent passthrough, and no generic node shell. These tools SSH to the
Proxmox node and run the command there. Requires:
  - SSH access from the MCP server host to the Proxmox node hostname
  - PROXMOX_SSH_USER env var (default: ansible)
  - The node hostname must be resolvable / reachable via SSH
"""

from __future__ import annotations

import asyncio
import re
import shlex

from mcp.server.fastmcp.exceptions import ToolError

from proxmox_mcp.config import PROXMOX_SSH_USER
from proxmox_mcp.core.sanitization import sanitize_identifier, sanitize_vmid
from proxmox_mcp.models import ProxmoxAgentExecResponse, ProxmoxAgentExecStatusResponse
from proxmox_mcp.server import mcp
from proxmox_mcp.tools import get_client, safety_checked

# Ceiling for SSH command execution. On timeout the subprocess is killed and a
# clean ToolError is returned to the client instead of letting an unhandled
# TimeoutError propagate, which previously crashed the whole MCP server
# process (seen as "Connection closed" on the client, requiring a reconnect).
EXEC_TIMEOUT_SECONDS = 90

# node_exec is capped to read-only diagnostics — no qm/pct set, no destroy,
# no shutdown. Mutating changes go through update_instance_config or
# power_control instead, which carry their own safety tiers. Patterns are
# anchored so e.g. "qm config 115; rm -rf /" doesn't sneak past the "qm
# config" match (shlex.split below also blocks shell metacharacters entirely).
NODE_EXEC_ALLOWED_PATTERNS = [
    r"^qm\s+(status|config|list)\b",
    r"^qm\s+agent\s+\d+\s+ping$",
    r"^pct\s+(status|config|list)\b",
    r"^pvesm\s+status\b",
    r"^zpool\s+(status|list)\b",
    r"^df\s",
    r"^free\s",
    r"^uptime$",
    r"^uname\s",
]


@mcp.tool()
@safety_checked
async def execute_lxc_command(node: str, vmid: int, command: str, confirmed: bool = False) -> dict:
    """Run a shell command inside an LXC container.

    SSHes to the Proxmox node and runs `pct exec <vmid> -- <command>`.
    Requires SSH access to the node as PROXMOX_SSH_USER (default: ansible).
    """
    safe_node = sanitize_identifier(node)
    safe_vmid = sanitize_vmid(vmid)
    cmd_parts = shlex.split(command)
    # Shell-quote every token and join into a single string so SSH passes it
    # to the remote shell as one argument — prevents metacharacter injection
    # when SSH concatenates multi-arg remote commands via /bin/sh -c.
    remote_cmd = " ".join(
        shlex.quote(p) for p in ["sudo", "pct", "exec", str(safe_vmid), "--", *cmd_parts]
    )
    ssh_cmd = [
        "ssh",
        "-o", "StrictHostKeyChecking=accept-new",
        "-o", "BatchMode=yes",
        f"{PROXMOX_SSH_USER}@{safe_node}",
        remote_cmd,
    ]

    proc = await asyncio.create_subprocess_exec(
        *ssh_cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=EXEC_TIMEOUT_SECONDS)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        raise ToolError(
            f"Command timed out after {EXEC_TIMEOUT_SECONDS}s: {command!r} on vmid {safe_vmid}"
            f" ({safe_node}). Long-blocking commands, such as systemctl restart or stop against a"
            " hung unit, can exceed this. Prefer a non-blocking sequence instead, such as"
            " pkill -9 -f <proc>, then systemctl reset-failed <unit>, then systemctl start <unit>."
        ) from None

    return {
        "vmid": safe_vmid,
        "node": safe_node,
        "command": command,
        "exit_code": proc.returncode,
        "stdout": stdout.decode(errors="replace"),
        "stderr": stderr.decode(errors="replace"),
    }


@mcp.tool()
@safety_checked
async def node_exec(node: str, command: str) -> dict:
    """Run a read-only diagnostic command directly on a Proxmox node.

    SSHes to the node as PROXMOX_SSH_USER (sudo) and runs the command as-is
    (no pct/qm exec wrapper — this targets the HOST, not a guest). Restricted
    to an allowlist of read-only diagnostics (qm/pct status|config|list, qm
    agent ping, pvesm status, zpool status|list, df, free, uptime, uname) —
    there is no `confirmed=true` override, because this tool is for
    debugging/monitoring, not for making changes. Use update_instance_config
    or power_control for anything that mutates state.
    """
    for pattern in NODE_EXEC_ALLOWED_PATTERNS:
        if re.match(pattern, command.strip()):
            break
    else:
        raise ToolError(
            f"node_exec only allows read-only diagnostic commands. "
            f"'{command}' didn't match the allowlist "
            f"({', '.join(NODE_EXEC_ALLOWED_PATTERNS)}). "
            "For anything else, SSH to the node directly or use a purpose-built tool."
        )

    safe_node = sanitize_identifier(node)
    cmd_parts = shlex.split(command)
    remote_cmd = " ".join(shlex.quote(p) for p in ["sudo", *cmd_parts])
    ssh_cmd = [
        "ssh",
        "-o", "StrictHostKeyChecking=accept-new",
        "-o", "BatchMode=yes",
        f"{PROXMOX_SSH_USER}@{safe_node}",
        remote_cmd,
    ]

    proc = await asyncio.create_subprocess_exec(
        *ssh_cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=EXEC_TIMEOUT_SECONDS)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        raise ToolError(
            f"Command timed out after {EXEC_TIMEOUT_SECONDS}s: {command!r} on {safe_node}."
        ) from None

    return {
        "node": safe_node,
        "command": command,
        "exit_code": proc.returncode,
        "stdout": stdout.decode(errors="replace"),
        "stderr": stderr.decode(errors="replace"),
    }


# Guest-agent exec polling: Proxmox starts the process and returns a PID, the
# result is fetched from exec-status until it reports exited.
VM_EXEC_MAX_SECONDS = 120
VM_EXEC_POLL_SECONDS = 1.0


@mcp.tool()
@safety_checked
async def execute_vm_command(
    node: str, vmid: int, command: str, timeout_seconds: int = 60, confirmed: bool = False
) -> dict:
    """Run a command inside a QEMU VM through the QEMU guest agent (like
    `qm guest exec`). Works with the VM's network down, as long as the guest
    agent is running. Uses the Proxmox API (agent/exec), not SSH.

    The command is split shell-style into an argv list and run directly, with
    no shell: pipes, redirects and globs are not interpreted. For those, pass
    e.g. "bash -c 'cmd1 | cmd2'" explicitly. RHEL-family guests (Rocky, Alma,
    RHEL) ship qemu-guest-agent with guest-exec blocked in /etc/sysconfig/qemu-ga,
    so this fails there with "Command guest-exec has been disabled"; that is a
    guest hardening default, leave it. Ubuntu, Debian and Windows allow it.
    Restricted tool: needs
    confirmed=true. Requires VM.Monitor (PVE 8) or VM.GuestAgent.Unrestricted
    (PVE 9) on the token.

    Args:
        node: Node the VM runs on
        vmid: VM ID
        command: Command line, e.g. "/opt/rlm/rlmutil rlmhostid"
        timeout_seconds: How long to wait for the command to finish (1-120, default 60)
    """
    argv = shlex.split(command)
    if not argv:
        raise ToolError("command is empty")
    wait = max(1, min(int(timeout_seconds), VM_EXEC_MAX_SECONDS))
    client = get_client()
    started = await client.fetch_and_validate(
        f"/nodes/{node}/qemu/{vmid}/agent/exec",
        ProxmoxAgentExecResponse, method="POST", params={"command": argv},
    )
    pid = started["data"]["pid"]
    loop = asyncio.get_running_loop()
    deadline = loop.time() + wait
    while True:
        status = await client.fetch_and_validate(
            f"/nodes/{node}/qemu/{vmid}/agent/exec-status",
            ProxmoxAgentExecStatusResponse, params={"pid": pid},
        )
        st = status["data"]
        if st.get("exited"):
            return {
                "vmid": vmid,
                "node": node,
                "command": command,
                "pid": pid,
                "exit_code": st.get("exitcode"),
                "signal": st.get("signal"),
                "stdout": st.get("out-data") or st.get("out_data") or "",
                "stderr": st.get("err-data") or st.get("err_data") or "",
                "truncated": bool(st.get("out-truncated") or st.get("err-truncated")
                                  or st.get("out_truncated") or st.get("err_truncated")),
            }
        if loop.time() >= deadline:
            raise ToolError(
                f"Command still running after {wait}s in VM {vmid} (guest pid {pid}): {command!r}. "
                "It keeps running in the guest; raise timeout_seconds or check it from the console."
            )
        await asyncio.sleep(VM_EXEC_POLL_SECONDS)
