"""Inspect or transfer a Linux hardware watchdog without opening its device."""

import json
import os
import stat
import subprocess
import sys
import time
from pathlib import Path
from tempfile import NamedTemporaryFile

DEVICE = Path("/dev/watchdog0")
SYSFS = Path("/sys/class/watchdog/watchdog0")
SYSTEMD = Path("/etc/systemd/system.conf.d/90-authentik-patroni-watchdog.conf")
UDEV = Path("/etc/udev/rules.d/99-authentik-patroni-watchdog.rules")
PATRONI_GID = 1000
OVERRIDES = {
    SYSTEMD: "[Manager]\nRuntimeWatchdogSec=0\n",
    UDEV: 'SUBSYSTEM=="watchdog", KERNEL=="watchdog0", GROUP="1000", MODE="0660"\n',
}


def command(*args):
    result = subprocess.run(args, text=True, capture_output=True, timeout=20, check=False)
    if result.returncode:
        raise ValueError(f"{args[0]} could not complete its watchdog operation.")
    return result.stdout.strip()


def override_status(path, contents):
    if not os.path.lexists(path):
        return "missing"
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022
            or path.read_text().strip() != contents.strip()):
        return "conflicting"
    return "installed"


def inspect():
    report = {"device": str(DEVICE), "ready": False, "blockers": [], "pending": []}
    try:
        device = DEVICE.stat()
        if DEVICE.is_symlink() or not stat.S_ISCHR(device.st_mode):
            raise ValueError(f"{DEVICE} must be a hardware watchdog character device.")
        driver = (SYSFS / "identity").read_text().strip()
        if not driver or any(word in driver.lower() for word in ("softdog", "software")):
            raise ValueError("Patroni requires a hardware watchdog.")
        if (SYSFS / "nowayout").read_text().strip() != "0":
            raise ValueError("The watchdog must support disarming. Check the kernel nowayout setting.")
        state = (SYSFS / "state").read_text().strip()
        if state not in {"active", "inactive"}:
            raise ValueError("The kernel did not report a usable hardware watchdog state.")
        runtime = command("systemctl", "show", "--property=RuntimeWatchdogUSec", "--value")
        if not runtime:
            raise ValueError("Could not verify the systemd runtime watchdog setting.")
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        report["blockers"].append(str(error) if type(error) is ValueError
                                  else "The Linux hardware watchdog is unavailable.")
        return report
    report.update(driver=driver, state=state, systemd_runtime=runtime,
                  group=device.st_gid, mode=f"{stat.S_IMODE(device.st_mode):04o}")
    for path, contents in OVERRIDES.items():
        result = override_status(path, contents)
        if result == "conflicting":
            report["blockers"].append(f"Review the existing watchdog override at {path}.")
        elif result == "missing":
            report["pending"].append(f"Install {path}.")
    if runtime not in {"0", "0us", "0s", "off"}:
        report["pending"].append("Hand runtime watchdog ownership from systemd to Patroni.")
    if device.st_gid != PATRONI_GID or stat.S_IMODE(device.st_mode) != 0o660:
        report["pending"].append("Grant the Patroni group read and write access to the device.")
    report["ready"] = not (report["blockers"] or report["pending"])
    return report


def pid_one_owns(device):
    for fd in Path("/proc/1/fd").iterdir():
        try:
            candidate = fd.stat()
        except FileNotFoundError:
            continue
        if stat.S_ISCHR(candidate.st_mode) and candidate.st_rdev == device.st_rdev:
            return True
    return False


def install_override(path, contents):
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as staged:
        pending = Path(staged.name)
        try:
            staged.write(contents)
            staged.flush()
            os.fchmod(staged.fileno(), 0o644)
            os.fsync(staged.fileno())
            os.link(pending, path)
        finally:
            pending.unlink(missing_ok=True)


def reload_device():
    command("udevadm", "control", "--reload")
    command("udevadm", "trigger", "--action=change", "--subsystem-match=watchdog",
            "--sysname-match=watchdog0", "--settle")


def prepare():
    initial = inspect()
    if initial["ready"] or initial["blockers"]:
        return initial
    if os.geteuid() != 0:
        raise ValueError("Watchdog preparation requires sudo on the target.")
    device = DEVICE.stat()
    handoff = initial["systemd_runtime"] not in {"0", "0us", "0s", "off"}
    if handoff and not pid_one_owns(device):
        raise ValueError(f"Systemd's runtime watchdog ownership does not match {DEVICE}.")
    if initial["state"] == "active" and not handoff:
        raise ValueError("An existing service holds the active watchdog. Prepare a standby before changing ownership.")

    installed = []
    reexecuted = False
    try:
        for path, contents in OVERRIDES.items():
            state = override_status(path, contents)
            if state == "conflicting":
                raise ValueError("A watchdog override changed during preparation.")
            if state == "missing":
                install_override(path, contents)
                installed.append(path)
        if handoff:
            reexecuted = True
            command("systemctl", "daemon-reexec")
        reload_device()
        deadline = time.monotonic() + 8
        report = inspect()
        while not (report["ready"] and report["state"] == "inactive") and time.monotonic() < deadline:
            time.sleep(0.5)
            report = inspect()
        if not report["ready"] or report["state"] != "inactive":
            raise ValueError("The watchdog did not become available to Patroni.")
    except (OSError, ValueError, subprocess.SubprocessError):
        try:
            for path in reversed(installed):
                if override_status(path, OVERRIDES[path]) != "installed":
                    raise ValueError("A watchdog override changed during rollback.")
                path.unlink()
            if reexecuted:
                command("systemctl", "daemon-reexec")
            reload_device()
            current = DEVICE.stat()
            if current.st_rdev != device.st_rdev:
                raise ValueError("The watchdog device changed during rollback.")
            os.chown(DEVICE, device.st_uid, device.st_gid)
            os.chmod(DEVICE, stat.S_IMODE(device.st_mode))
            restored = inspect()
            if (restored.get("systemd_runtime") != initial["systemd_runtime"]
                    or restored.get("group") != initial["group"] or restored.get("mode") != initial["mode"]):
                raise ValueError("The previous watchdog settings did not take effect.")
        except (OSError, ValueError, subprocess.SubprocessError):
            raise ValueError("Watchdog preparation failed and rollback could not be verified.") from None
        raise ValueError("Watchdog preparation failed. The previous host settings were restored.") from None
    return {**report, "changed": True}


if __name__ == "__main__":
    try:
        print(json.dumps(prepare() if sys.argv[1:] == ["--apply"] else inspect()))
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        print(json.dumps({"ready": False, "blockers": [str(error) if type(error) is ValueError
                                                     else "Could not verify watchdog ownership."]}))
