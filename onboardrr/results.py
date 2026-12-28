"""Interpret command outcomes consistently in the CLI and automated workflows."""

BACKUP_PROBLEMS = frozenset({"source-required", "repository-unavailable", "unavailable"})
FAILURES = frozenset({"blocked", "failed", "incomplete", "deployment-incomplete", "files-incomplete"})


def command_failed(command, report, *, apply):
    if not isinstance(report, dict) or command == "run":
        return False
    status = report.get("status")
    if status in FAILURES or (command in {"verify", "reconcile"} and status != "ready"):
        return True
    if not apply:
        return False
    if report.get("blockers") or any(passed is False for passed in (report.get("checks") or {}).values()):
        return True
    if command == "compose-update" and status == "partial":
        return any(item.get("status") == "failed" for item in report["projects"].values())
    if command == "zerobyte-sync":
        return status in BACKUP_PROBLEMS
    if command == "portabase-sync":
        return bool(report.get("backup_jobs_active") or report.get("backup_cleanup_unavailable"))
    if command == "retire-shell":
        return status == "review"
    if command == "retire-smb-credentials":
        return status not in {"removed", "absent"}
    if command == "retire-goku-files":
        return any(item["status"] in {"changed", "unverified"} for item in report["files"])
    return False


def surface_warnings(report):
    """Keep optional backup failures visible without undoing a healthy deployment."""
    if not isinstance(report, dict):
        return report
    baseline = report.get("baseline")
    if isinstance(baseline, dict) and isinstance(baseline.get("zerobyte"), dict):
        report.setdefault("zerobyte", baseline["zerobyte"])
    backup = report.get("zerobyte")
    if not isinstance(backup, dict):
        return report
    warnings = list(report.get("warnings") or ())
    if backup.get("status") in BACKUP_PROBLEMS:
        warnings.append("Zerobyte · " + (backup.get("reason") or "Backup registration needs attention."))
    warnings.extend(backup.get("warnings") or ())
    if warnings:
        report["warnings"] = list(dict.fromkeys(warnings))
    return report
