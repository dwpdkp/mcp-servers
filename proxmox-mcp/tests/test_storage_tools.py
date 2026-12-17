"""Tests for the storage, backup and clone tools (mocked ProxmoxClient)."""

import pytest
from unittest.mock import AsyncMock, patch

from mcp.server.fastmcp.exceptions import ToolError

from proxmox_mcp.core.safety import check_safety
from proxmox_mcp.models import (
    ProxmoxOptionalTaskResponse,
    ProxmoxStorageConfigResponse,
    ProxmoxTaskResponse,
)
from proxmox_mcp.tools.lifecycle import clone_vm
from proxmox_mcp.tools.storage import (
    add_storage,
    backup_now,
    delete_storage_content,
    download_to_storage,
    update_storage,
)

SHA = "bd4307df32bc8af33b39ccecb1174aeb345386630f89a2b86c7a4e36b55ea650"


@pytest.fixture
def mock_client():
    mock_fav = AsyncMock(return_value={"data": "UPID:x"})
    with patch("proxmox_mcp.api.client.ProxmoxClient.fetch_and_validate", mock_fav):
        yield mock_fav


@pytest.fixture(autouse=True)
def _bypass_safety():
    with patch("proxmox_mcp.tools.PROXMOX_ALLOW_DANGER", True):
        yield


class TestDownloadToStorage:
    async def test_posts_with_checksum(self, mock_client):
        await download_to_storage(node="pve1", storage="truenas-iso", url="https://example.com/a.iso",
                                  filename="Win11.iso", sha256=SHA.upper())
        mock_client.assert_called_once_with(
            "/nodes/pve1/storage/truenas-iso/download-url", ProxmoxTaskResponse, method="POST",
            params={"url": "https://example.com/a.iso", "filename": "Win11.iso", "content": "iso",
                    "checksum": SHA, "checksum-algorithm": "sha256", "verify-certificates": 1},
        )

    @pytest.mark.parametrize("kwargs", [
        {"url": "http://example.com/a.iso"},
        {"filename": "../etc/passwd"},
        {"filename": "dir/a.iso"},
        {"sha256": "abc"},
    ])
    async def test_rejects_bad_input(self, mock_client, kwargs):
        args = {"node": "pve1", "storage": "iso", "url": "https://example.com/a.iso",
                "filename": "a.iso", "sha256": SHA} | kwargs
        with pytest.raises(ValueError):
            await download_to_storage(**args)
        mock_client.assert_not_called()


class TestAddStorage:
    async def test_nfs(self, mock_client):
        await add_storage(storage="truenas-iso", type="nfs", content="iso", server="10.100.0.36",
                          export="/mnt/data-pool/ISO-Files", options="vers=4.2")
        mock_client.assert_called_once_with(
            "/storage", ProxmoxStorageConfigResponse, method="POST",
            params={"storage": "truenas-iso", "type": "nfs", "content": "iso", "server": "10.100.0.36",
                    "export": "/mnt/data-pool/ISO-Files", "options": "vers=4.2"},
        )

    async def test_missing_required(self, mock_client):
        with pytest.raises(ValueError, match="requires: export"):
            await add_storage(storage="x", type="nfs", content="iso", server="1.2.3.4")
        mock_client.assert_not_called()

    async def test_wrong_field_for_type(self, mock_client):
        with pytest.raises(ValueError, match="Not valid for type=dir"):
            await add_storage(storage="x", type="dir", content="iso", path="/srv", server="1.2.3.4")

    async def test_bad_content(self, mock_client):
        with pytest.raises(ValueError, match="Invalid content"):
            await add_storage(storage="x", type="dir", content="iso,bogus", path="/srv")


class TestUpdateStorage:
    async def test_disable(self, mock_client):
        await update_storage(storage="local-zfs", disable=True)
        mock_client.assert_called_once_with(
            "/storage/local-zfs", ProxmoxStorageConfigResponse, method="PUT", params={"disable": 1},
        )

    async def test_content(self, mock_client):
        await update_storage(storage="local", content="iso, vztmpl,snippets")
        assert mock_client.call_args.kwargs["params"] == {"content": "iso,vztmpl,snippets"}

    async def test_nothing_to_change(self, mock_client):
        with pytest.raises(ValueError, match="Nothing to change"):
            await update_storage(storage="local")


class TestDeleteStorageContent:
    async def test_iso(self, mock_client):
        await delete_storage_content(node="pve1", storage="truenas-iso", volume="truenas-iso:iso/old.iso")
        mock_client.assert_called_once_with(
            "/nodes/pve1/storage/truenas-iso/content/truenas-iso%3Aiso%2Fold.iso",
            ProxmoxOptionalTaskResponse, method="DELETE",
        )

    @pytest.mark.parametrize("volume", [
        "local-zfs:vm-100-disk-0",          # VM disk, refused
        "other:iso/old.iso",                # wrong storage
        "truenas-iso:images/100/x.qcow2",   # images content refused
        "truenas-iso:iso/../../etc",        # traversal
    ])
    async def test_refused(self, mock_client, volume):
        storage = "local-zfs" if volume.startswith("local-zfs") else "truenas-iso"
        with pytest.raises(ValueError):
            await delete_storage_content(node="pve1", storage=storage, volume=volume)
        mock_client.assert_not_called()


class TestDeleteProtectedBackup:
    async def test_unprotect_then_delete(self, mock_client):
        vol = "pbs:backup/vm/200/2026-10-27T19:59:14Z"
        await delete_storage_content(node="pve1", storage="pbs", volume=vol, unprotect=True)
        ep = "/nodes/pve1/storage/pbs/content/pbs%3Abackup%2Fvm%2F200%2F2026-10-27T19%3A59%3A14Z"
        assert mock_client.call_args_list[0].args == (ep, ProxmoxOptionalTaskResponse)
        assert mock_client.call_args_list[0].kwargs == {"method": "PUT", "params": {"protected": 0}}
        assert mock_client.call_args_list[1].kwargs == {"method": "DELETE"}

    async def test_unprotect_refused_for_iso(self, mock_client):
        with pytest.raises(ValueError, match="backup volumes only"):
            await delete_storage_content(node="pve1", storage="iso", volume="iso:iso/a.iso", unprotect=True)
        mock_client.assert_not_called()


class TestBackupNow:
    async def test_defaults(self, mock_client):
        await backup_now(node="pve1", vmid=114, storage="pbs01")
        mock_client.assert_called_once_with(
            "/nodes/pve1/vzdump", ProxmoxTaskResponse, method="POST",
            params={"vmid": 114, "storage": "pbs01", "mode": "snapshot"},
        )

    async def test_compress_and_notes(self, mock_client):
        await backup_now(node="pve1", vmid=114, storage="area-a-data", compress="zstd", notes="pre-migration")
        assert mock_client.call_args.kwargs["params"]["compress"] == "zstd"
        assert mock_client.call_args.kwargs["params"]["notes-template"] == "pre-migration"


class TestCloneVm:
    async def test_full_clone(self, mock_client):
        await clone_vm(node="pve1", vmid=9000, newid=120, name="test-vm", target_storage="local-lvm")
        mock_client.assert_called_once_with(
            "/nodes/pve1/qemu/9000/clone", ProxmoxTaskResponse, method="POST",
            params={"newid": 120, "name": "test-vm", "full": 1, "storage": "local-lvm"},
        )

    async def test_linked_rejects_storage(self, mock_client):
        with pytest.raises(ValueError, match="full clones"):
            await clone_vm(node="pve1", vmid=9000, newid=120, name="t", full=False, target_storage="x")

    async def test_same_id(self, mock_client):
        with pytest.raises(ValueError, match="must differ"):
            await clone_vm(node="pve1", vmid=9000, newid=9000, name="t")

    async def test_bad_name(self, mock_client):
        with pytest.raises(ValueError):
            await clone_vm(node="pve1", vmid=9000, newid=120, name="bad name;rm")


class TestSafetyTier:
    """New tools are not in safe_tools, so they need confirmed=true."""

    @pytest.mark.parametrize("tool", ["download_to_storage", "add_storage", "update_storage",
                                      "delete_storage_content", "backup_now", "clone_vm"])
    def test_restricted(self, tool):
        import json
        from proxmox_mcp.config import PROJECT_ROOT
        policy = json.load(open(f"{PROJECT_ROOT}/config/safety_policy.json"))
        with pytest.raises(ToolError):
            check_safety(tool, {}, False, policy, False)
        check_safety(tool, {}, True, policy, False)


class TestExecuteVmCommand:
    async def test_runs_and_polls_until_exited(self):
        from proxmox_mcp.tools.exec import execute_vm_command
        from proxmox_mcp.models import ProxmoxAgentExecResponse, ProxmoxAgentExecStatusResponse
        calls = []

        async def fake(endpoint, model, method="GET", params=None):
            calls.append((endpoint, model, method, params))
            if endpoint.endswith("/agent/exec"):
                return {"data": {"pid": 42}}
            if len(calls) < 3:
                return {"data": {"exited": 0}}
            return {"data": {"exited": 1, "exitcode": 0, "out_data": "Hostid of this machine: 00155d7b930b\n"}}

        with patch("proxmox_mcp.api.client.ProxmoxClient.fetch_and_validate", AsyncMock(side_effect=fake)), \
             patch("proxmox_mcp.tools.exec.VM_EXEC_POLL_SECONDS", 0):
            out = await execute_vm_command(node="pve1", vmid=121, command="/root/rlmutil rlmhostid")
        assert calls[0] == ("/nodes/pve1/qemu/121/agent/exec", ProxmoxAgentExecResponse, "POST",
                            {"command": ["/root/rlmutil", "rlmhostid"]})
        assert calls[1][0] == "/nodes/pve1/qemu/121/agent/exec-status"
        assert calls[1][1] is ProxmoxAgentExecStatusResponse and calls[1][3] == {"pid": 42}
        assert out["exit_code"] == 0 and "00155d7b930b" in out["stdout"]

    async def test_times_out(self):
        from proxmox_mcp.tools.exec import execute_vm_command

        async def fake(endpoint, model, method="GET", params=None):
            return {"data": {"pid": 7}} if endpoint.endswith("/agent/exec") else {"data": {"exited": 0}}

        with patch("proxmox_mcp.api.client.ProxmoxClient.fetch_and_validate", AsyncMock(side_effect=fake)), \
             patch("proxmox_mcp.tools.exec.VM_EXEC_POLL_SECONDS", 0.01):
            with pytest.raises(ToolError, match="still running"):
                await execute_vm_command(node="pve1", vmid=121, command="sleep 999", timeout_seconds=1)

    def test_model_accepts_hyphenated_keys(self):
        from proxmox_mcp.models import ProxmoxAgentExecStatusResponse
        m = ProxmoxAgentExecStatusResponse(**{"data": {"exited": 1, "exitcode": 0, "out-data": "x"}})
        assert m.model_dump()["data"]["out_data"] == "x"

    def test_is_restricted(self):
        import json
        from proxmox_mcp.config import PROJECT_ROOT
        policy = json.load(open(f"{PROJECT_ROOT}/config/safety_policy.json"))
        with pytest.raises(ToolError):
            check_safety("execute_vm_command", {"command": "cat /etc/os-release"}, False, policy, False)
