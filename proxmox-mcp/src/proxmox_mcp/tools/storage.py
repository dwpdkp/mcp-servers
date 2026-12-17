"""Storage and backup tools: download to storage, add/update storages,
delete storage content, and on-demand vzdump backups.

Every tool here changes state, so none are in safe_tools: each needs
confirmed=true (or PROXMOX_ALLOW_DANGER).
"""

from __future__ import annotations

import re
from typing import Literal, Optional
from urllib.parse import quote, urlparse

from proxmox_mcp.server import mcp
from proxmox_mcp.tools import safety_checked, get_client
from proxmox_mcp.models import (
    ProxmoxOptionalTaskResponse,
    ProxmoxStorageConfigResponse,
    ProxmoxTaskResponse,
)

_SHA256 = re.compile(r"^[0-9a-fA-F]{64}$")
_FILENAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+\-]*$")
# Content types delete_storage_content may remove. VM and container disks
# (images, rootdir) are excluded on purpose: remove those with delete_instance.
_DELETABLE_CONTENT = ("iso", "vztmpl", "backup", "snippets", "import")
_CONTENT_TYPES = {"iso", "vztmpl", "backup", "snippets", "images", "rootdir", "import"}


def _content_list(content: str) -> str:
    items = [c.strip() for c in content.split(",") if c.strip()]
    bad = [c for c in items if c not in _CONTENT_TYPES]
    if not items or bad:
        raise ValueError(
            f"Invalid content list '{content}'. Allowed: {', '.join(sorted(_CONTENT_TYPES))}"
        )
    return ",".join(items)


@mcp.tool()
@safety_checked
async def download_to_storage(
    node: str,
    storage: str,
    url: str,
    filename: str,
    sha256: str,
    content: Literal["iso", "vztmpl", "import"] = "iso",
    confirmed: bool = False,
) -> dict:
    """Have a node download a file from a URL straight into a storage, verified
    against a SHA256 checksum (Proxmox deletes the file if it does not match).

    Args:
        node: Node that performs the download
        storage: Target storage (must allow the content type)
        url: https URL of the file (vendor download links may expire)
        filename: File name to save as (no paths)
        sha256: Expected SHA256 checksum, 64 hex characters (required)
        content: iso, vztmpl (container template) or import (disk image)
    """
    if urlparse(url).scheme != "https":
        raise ValueError("Only https URLs are accepted")
    if not _FILENAME.match(filename):
        raise ValueError(f"Invalid filename '{filename}': letters, digits, . _ + - only, no paths")
    if not _SHA256.match(sha256):
        raise ValueError("sha256 must be 64 hex characters")
    params = {
        "url": url,
        "filename": filename,
        "content": content,
        "checksum": sha256.lower(),
        "checksum-algorithm": "sha256",
        "verify-certificates": 1,
    }
    return await get_client().fetch_and_validate(
        f"/nodes/{node}/storage/{storage}/download-url",
        ProxmoxTaskResponse, method="POST", params=params,
    )


@mcp.tool()
@safety_checked
async def add_storage(
    storage: str,
    type: Literal["nfs", "dir", "pbs"],
    content: str,
    path: Optional[str] = None,
    server: Optional[str] = None,
    export: Optional[str] = None,
    options: Optional[str] = None,
    datastore: Optional[str] = None,
    username: Optional[str] = None,
    password: Optional[str] = None,
    fingerprint: Optional[str] = None,
    nodes: Optional[str] = None,
    confirmed: bool = False,
) -> dict:
    """Add a storage to the datacenter storage config (like `pvesm add`).

    Args:
        storage: New storage ID
        type: nfs, dir or pbs
        content: Comma-separated content types (iso, vztmpl, backup, snippets, images, rootdir, import)
        path: dir only, the local directory
        server: nfs/pbs, server address
        export: nfs only, the export path
        options: nfs only, mount options (e.g. vers=4.2)
        datastore: pbs only, the datastore name
        username: pbs only, e.g. backup@pbs or a token user@realm!token
        password: pbs only, password or token secret (redacted in logs)
        fingerprint: pbs only, server certificate SHA256 fingerprint
        nodes: Optional comma-separated node list to restrict the storage to
    """
    params: dict = {"storage": storage, "type": type, "content": _content_list(content)}
    required = {"dir": ["path"], "nfs": ["server", "export"], "pbs": ["server", "datastore", "username", "password"]}
    given = {"path": path, "server": server, "export": export, "options": options,
             "datastore": datastore, "username": username, "password": password,
             "fingerprint": fingerprint, "nodes": nodes}
    missing = [k for k in required[type] if not given[k]]
    if missing:
        raise ValueError(f"type={type} requires: {', '.join(missing)}")
    allowed = {"dir": {"path", "nodes"},
               "nfs": {"server", "export", "options", "nodes"},
               "pbs": {"server", "datastore", "username", "password", "fingerprint", "nodes"}}[type]
    extra = [k for k, v in given.items() if v and k not in allowed]
    if extra:
        raise ValueError(f"Not valid for type={type}: {', '.join(extra)}")
    params.update({k: v for k, v in given.items() if v})
    return await get_client().fetch_and_validate(
        "/storage", ProxmoxStorageConfigResponse, method="POST", params=params,
    )


@mcp.tool()
@safety_checked
async def update_storage(
    storage: str,
    content: Optional[str] = None,
    disable: Optional[bool] = None,
    nodes: Optional[str] = None,
    confirmed: bool = False,
) -> dict:
    """Change a storage's content types, enable/disable it, or limit it to nodes
    (like `pvesm set`). Data on the storage is not touched.

    Args:
        storage: Storage ID
        content: New comma-separated content list (replaces the current list)
        disable: true to disable the storage, false to enable it
        nodes: Comma-separated node list the storage is available on
    """
    params: dict = {}
    if content is not None:
        params["content"] = _content_list(content)
    if disable is not None:
        params["disable"] = 1 if disable else 0
    if nodes is not None:
        params["nodes"] = nodes
    if not params:
        raise ValueError("Nothing to change: give content, disable or nodes")
    return await get_client().fetch_and_validate(
        f"/storage/{storage}", ProxmoxStorageConfigResponse, method="PUT", params=params,
    )


@mcp.tool()
@safety_checked
async def delete_storage_content(
    node: str,
    storage: str,
    volume: str,
    unprotect: bool = False,
    confirmed: bool = False,
) -> dict:
    """Delete one ISO, container template, backup, snippet or import file from a
    storage. VM and container disks are refused (use delete_instance).

    Args:
        node: Node name
        storage: Storage ID
        volume: Volume ID as listed by list_storage_content, e.g. truenas-iso:iso/old.iso
        unprotect: Backups only. Clear the backup's protected flag first; Proxmox
            refuses to delete a protected backup otherwise.
    """
    vol_storage, sep, rest = volume.partition(":")
    if not sep or vol_storage != storage:
        raise ValueError(f"Volume '{volume}' is not on storage '{storage}'")
    ctype = rest.split("/", 1)[0]
    if ctype not in _DELETABLE_CONTENT:
        raise ValueError(
            f"Refusing to delete '{volume}': only {', '.join(_DELETABLE_CONTENT)} volumes can be "
            "deleted here. Remove VM or container disks with delete_instance."
        )
    if ".." in rest:
        raise ValueError("Invalid volume path")
    endpoint = f"/nodes/{node}/storage/{storage}/content/{quote(volume, safe='')}"
    if unprotect:
        if ctype != "backup":
            raise ValueError("unprotect applies to backup volumes only")
        await get_client().fetch_and_validate(
            endpoint, ProxmoxOptionalTaskResponse, method="PUT", params={"protected": 0},
        )
    return await get_client().fetch_and_validate(endpoint, ProxmoxOptionalTaskResponse, method="DELETE")


@mcp.tool()
@safety_checked
async def backup_now(
    node: str,
    vmid: int,
    storage: str,
    mode: Literal["snapshot", "suspend", "stop"] = "snapshot",
    compress: Optional[Literal["zstd", "lzo", "gzip"]] = None,
    notes: Optional[str] = None,
    confirmed: bool = False,
) -> dict:
    """Run an on-demand vzdump backup of one VM or container to a storage
    (for example before a migration). Returns the task UPID.

    Args:
        node: Node the instance runs on
        vmid: Instance ID
        storage: Backup storage (a PBS storage or one with 'backup' content)
        mode: snapshot (no downtime, default), suspend, or stop
        compress: zstd/lzo/gzip for file storages; leave unset for PBS
        notes: Optional note stored with the backup
    """
    params: dict = {"vmid": vmid, "storage": storage, "mode": mode}
    if compress:
        params["compress"] = compress
    if notes:
        params["notes-template"] = notes
    return await get_client().fetch_and_validate(
        f"/nodes/{node}/vzdump", ProxmoxTaskResponse, method="POST", params=params,
    )

