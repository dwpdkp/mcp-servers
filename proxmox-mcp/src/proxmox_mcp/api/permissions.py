import re

PERMISSION_MAP = {
    ("GET", "/nodes$"): "Sys.Audit",
    ("GET", "/cluster/status$"): "Sys.Audit",
    ("POST", "/nodes/[^/]+/status$"): "Sys.PowerMgmt",
    ("GET", "/nodes/.*/lxc$"): "VM.Audit",
    ("GET", "/nodes/.*/qemu$"): "VM.Audit",
    ("GET", "/nodes/.*/lxc/.*/config$"): "VM.Audit",
    ("GET", "/nodes/.*/qemu/.*/config$"): "VM.Audit",
    ("GET", "/nodes/.*/lxc/.*/interfaces$"): "VM.Audit",
    ("POST", "/nodes/.*/lxc/.*/status/.*$"): "VM.PowerMgmt",
    ("POST", "/nodes/.*/qemu/.*/status/.*$"): "VM.PowerMgmt",
    ("GET", "/nodes/.*/storage$"): "Datastore.Audit",
    ("GET", "/nodes/.*/storage/.*/content$"): "Datastore.Audit",
    ("GET", "/nodes/.*/tasks/.*/status$"): "Sys.Audit",
    ("GET", "/nodes/.*/tasks/.*/log$"): "Sys.Audit",
    ("POST", "/nodes/.*/lxc$"): "VM.Allocate, Datastore.AllocateSpace",
    ("POST", "/nodes/.*/lxc/.*/exec$"): "VM.Console",
    ("POST", "/nodes/.*/qemu$"): "VM.Allocate, Datastore.AllocateSpace",
    # Shared by set_vm_cloudinit and update_instance_config — actual privilege
    # depends on which key is being changed (VM.Config.Memory, .CPU, .Disk,
    # .Network, .Cloudinit, .Options, etc.), so this is a representative hint,
    # not exhaustive. Proxmox itself will reject with a precise message.
    ("PUT", "/nodes/.*/qemu/.*/config$"): "VM.Config.* (varies by key — Memory/CPU/Disk/Network/Cloudinit/Options)",
    ("PUT", "/nodes/.*/lxc/.*/config$"): "VM.Config.* (varies by key — Memory/CPU/Disk/Network/Options)",
    ("GET", "/nodes/.*/lxc/.*/snapshot$"): "VM.Audit",
    ("GET", "/nodes/.*/qemu/.*/snapshot$"): "VM.Audit",
    ("POST", "/nodes/.*/lxc/.*/snapshot$"): "VM.Snapshot",
    ("POST", "/nodes/.*/qemu/.*/snapshot$"): "VM.Snapshot",
    ("POST", "/nodes/.*/lxc/.*/snapshot/.*/rollback$"): "VM.Snapshot",
    ("POST", "/nodes/.*/qemu/.*/snapshot/.*/rollback$"): "VM.Snapshot",
    ("GET", "/nodes/.*/lxc/.*/rrddata$"): "VM.Audit",
    ("GET", "/nodes/.*/qemu/.*/rrddata$"): "VM.Audit",
    ("POST", "/nodes/.*/storage/.*/download-url$"): "Sys.Audit, Sys.Modify, Datastore.AllocateTemplate",
    ("POST", "/storage$"): "Datastore.Allocate",
    ("PUT", "/storage/[^/]+$"): "Datastore.Allocate",
    ("PUT", "/nodes/.*/storage/.*/content/.*$"): "Datastore.Allocate (change backup protection/notes)",
    ("DELETE", "/nodes/.*/storage/.*/content/.*$"): "Datastore.Allocate (or Datastore.AllocateSpace on own backups)",
    ("POST", "/nodes/.*/vzdump$"): "VM.Backup, Datastore.AllocateSpace",
    ("POST", "/nodes/.*/qemu/.*/clone$"): "VM.Clone, VM.Allocate, Datastore.AllocateSpace",
    ("POST", "/nodes/.*/qemu/.*/agent/exec$"): "VM.Monitor (PVE 8) or VM.GuestAgent.Unrestricted (PVE 9)",
    ("GET", "/nodes/.*/qemu/.*/agent/exec-status$"): "VM.Monitor (PVE 8) or VM.GuestAgent.Unrestricted (PVE 9)",
    # Must precede the instance DELETE patterns below, which also match this path
    ("DELETE", "/nodes/.*/lxc/.*/snapshot/[^/]+$"): "VM.Snapshot",
    ("DELETE", "/nodes/.*/qemu/.*/snapshot/[^/]+$"): "VM.Snapshot",
    ("DELETE", "/nodes/.*/lxc/.*$"): "VM.Allocate",
    ("DELETE", "/nodes/.*/qemu/.*$"): "VM.Allocate",
}


def get_required_permission(method: str, url: str, base_url: str) -> str:
    """Helper to find matching permission requirement for a URL."""
    path = url.replace(base_url, "")
    for (m, pattern), permission in PERMISSION_MAP.items():
        if m == method and re.match(pattern, path):
            return permission
    return "Required privileges (Unknown endpoint)"
