"""Summarize a completed command for the terminal's progress panel."""

import json

from .results import BACKUP_PROBLEMS, FAILURES

RESULT_LABELS = {
    "preview": "Preview",
    "applied": "Changes applied",
    "deployed": "Services deployed",
    "files-updated": "Files saved",
    "no-updates": "No updates",
    "ready": "Verified",
    "retired": "Retired",
    "absent": "Already absent",
}


def parse_report(stdout, log):
    """Prefer the dedicated output stream. Older captures also contain progress logs."""
    try:
        return json.loads(stdout if stdout is not None else log)
    except (ValueError, RecursionError):
        if stdout is None and "\n{\n" in log:
            try:
                return json.loads(log[log.rfind("\n{\n") + 1:])
            except (ValueError, RecursionError):
                pass
        return None


def valid_compose_listing(result):
    workspace, files = result.get("workspace"), result.get("files")
    return (isinstance(workspace, str) and workspace.startswith("/") and isinstance(files, list)
            and all(isinstance(path, str) and path and path.isprintable() for path in files)
            and len(files) == len(set(files)))


def valid_usb_listing(result):
    volumes = result.get("usb_devices")
    if not isinstance(volumes, list):
        return False
    paths = set()
    for disk in volumes:
        if not isinstance(disk, dict):
            return False
        path = disk.get("path")
        if (not isinstance(path, str) or not path.startswith("/dev/") or not path.isprintable() or path in paths
                or not isinstance(disk.get("size"), str) or not isinstance(disk.get("mountpoints"), list)
                or not all(key in disk and (disk[key] is None or isinstance(disk[key], str))
                           for key in ("label", "filesystem"))):
            return False
        paths.add(path)
    return True


def command_outcome(code, result, guide, *, help_requested, scan_usb, scan_compose, detail):
    """Keep process exit, report validation and the pickers' contracts together."""
    summary, message = summarize(code, result, guide)
    if help_requested or not summary.startswith("Done"):
        return summary, message
    if not isinstance(result, (dict, list)):
        return "Action required", detail or "Could not verify the command result. Review the log and host state before retrying."
    if scan_usb and (not isinstance(result, dict) or not valid_usb_listing(result)):
        return "Action required", "Invalid USB device list. Reload the devices."
    if scan_compose and (not isinstance(result, dict) or not valid_compose_listing(result)):
        return "Action required", "Invalid Compose file list. Reload the files."
    return summary, message


def summarize(code, result, guide):
    summary = "Done" if code == 0 else f"Failed · exit code {code}"
    if not isinstance(result, dict):
        return summary, ""
    blockers = result.get("blockers")
    if isinstance(blockers, list) and blockers:
        count = len(blockers)
        return f"Action required · {count} " + ("blocker" if count == 1 else "blockers"), str(blockers[0])
    status = result.get("status")
    if not isinstance(status, str):
        status = ""
    if status in FAILURES or status in BACKUP_PROBLEMS:
        checks = result.get("checks")
        if isinstance(checks, dict):
            failed = next((key for key, passed in checks.items() if passed is False), None)
            if failed:
                return "Action required", f"First failed check · {guide.get(failed, (failed,))[0]}"
        return "Action required", str(result.get("reason") or status)
    if status == "skipped" and not code:
        return "Skipped · No steps run", str(result.get("reason") or "Review the selected steps and run history.")
    if status == "applied" and result.get("selected") == ["verify"]:
        summary += " · Verified"
    elif status:
        summary += f" · {RESULT_LABELS.get(status, status)}"
    warnings = result.get("warnings")
    if isinstance(warnings, list) and warnings:
        count = len(warnings)
        return summary + f" · {count} " + ("warning" if count == 1 else "warnings"), str(warnings[0])
    return summary, ""
