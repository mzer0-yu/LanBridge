"""Fast recovery of a dead core, without replacing healthy Web/SSH/Tunnel."""
import math
import os
import subprocess
import threading
import time

from lbc.lifecycle import record
from lbc.local_runtime import _atomic, _read_json
from lbc.security import Error
from .supervisor import control


RESTART_LIMIT = 5
RESTART_WINDOW = 600


def restart_history(path, now):
    try:
        saved = _read_json(path).get("attempts")
    except (Error, FileNotFoundError, ValueError):
        saved = None
    valid = [
        stamp for stamp in saved if type(stamp) in (float, int)
        and now - RESTART_WINDOW < stamp <= 2**53 and math.isfinite(stamp)
    ] if isinstance(saved, list) else []
    # Keep recent attempts after a wall-clock correction and anchor them once.
    attempts = sorted(min(stamp, now) for stamp in valid)[-RESTART_LIMIT:]
    return attempts, any(stamp > now for stamp in valid)


class Recovery:
    def __init__(self, manager):
        self.manager = manager
        self.folder = manager.folder
        self.stop = threading.Event()
        self.thread = None
        self.phase = "starting"
        self.recoveries = 0
        self.initial = True
        self.down = None
        self.retry_at = 0
        self.last_start_ms = None
        self.last_recovery_ms = None

    def start(self):
        self.thread = threading.Thread(target=self.run, name="lbc-core-recovery", daemon=True)
        self.thread.start()
        return self

    def close(self):
        self.stop.set()
        if self.thread:
            self.thread.join(timeout=6)

    @property
    def next_retry(self):
        remaining = self.retry_at - time.monotonic()
        return time.time() + remaining if remaining > 0 else 0

    def snapshot(self):
        return {
            "running": bool(self.thread and self.thread.is_alive()), "phase": self.phase,
            "recoveries": self.recoveries, "next_retry_at": self.next_retry or None,
            "last_start_ms": self.last_start_ms, "last_recovery_ms": self.last_recovery_ms,
        }

    def allowed(self):
        cfg = control(self.folder)
        if not cfg["web_desired"] or not cfg["connection_desired"]:
            self.phase = "idle"
            self.down = None
            return False
        if not self.initial and not cfg["enabled"]:
            self.phase = "disabled"
            return False
        return not self.stop.is_set()

    def candidate(self):
        current = self.manager.state()
        if (not current.get("credential_ready") or current.get("state") == "revoked"
                or current.get("error_code") == "identity-rejected"):
            self.phase = "blocked"
            self.down = None
            return False, None
        child = self.manager.child
        alive = child is not None and child.poll() is None
        if current.get("running") and current.get("state") == "unresponsive":
            if alive and type(getattr(child, "pid", None)) is int and child.pid == current.get("pid"):
                return True, child
            self.phase = "unresponsive"
            return False, None
        if alive or current.get("running"):
            self.phase = "healthy"
            self.initial = False
            self.down = None
            self.retry_at = 0
            return False, None
        return True, None

    def step(self):
        if not self.allowed():
            return
        path = self.folder / "watch-status.json"
        if path.exists():
            parent = _read_json(path)
            if parent.get("worker_pid") == os.getpid() and parent.get("components_ready") is False:
                from lbc.ssh_component import managed as ssh_managed
                from lbc.tunnel_component import managed as tunnel_managed

                if not (ssh_managed(self.folder) and tunnel_managed(self.folder)):
                    self.phase = "components"
                    return
        needed, _ = self.candidate()
        if not needed:
            return
        if self.down is None:
            self.down = time.monotonic()
            child = self.manager.child
            record(self.folder, "core-exit-observed", exit_code=child.poll() if child else None)
        if time.monotonic() < self.retry_at:
            self.phase = "backoff"
            return
        if not self.manager.operation.acquire(blocking=False):
            return
        try:
            if not self.allowed():
                return
            needed, owned_hang = self.candidate()
            if needed:
                self.recover(owned_hang)
        finally:
            self.manager.operation.release()

    def recover(self, owned_hang):
        path = self.folder / "core-recovery.json"
        now = time.time()
        attempts, clock_corrected = restart_history(path, now)
        try:
            if len(attempts) >= RESTART_LIMIT:
                if clock_corrected:
                    _atomic(path, {"attempts": attempts})
                self.phase = "backoff"
                self.retry_at = time.monotonic() + max(0, attempts[0] + RESTART_WINDOW - now)
                return
            if owned_hang is not None and owned_hang.poll() is not None:
                return
            attempts.append(now)
            _atomic(path, {"attempts": attempts})
            self.phase = "starting"
            if owned_hang is not None:
                record(self.folder, "core-unresponsive", worker_pid=owned_hang.pid)
                owned_hang.kill()
                owned_hang.wait(timeout=5)
            start = time.monotonic()
            self.manager.connect()
            self.last_start_ms = round((time.monotonic() - start) * 1000, 2)
            if not self.initial:
                self.recoveries += 1
            self.last_recovery_ms = round((time.monotonic() - self.down) * 1000, 2)
            record(self.folder, "core-ready", duration_ms=self.last_recovery_ms, recoveries=self.recoveries)
            self.phase = "healthy"
            self.retry_at = 0
            self.down = None
        except (Error, OSError, ValueError, KeyError, subprocess.TimeoutExpired):
            self.phase = "backoff"
            self.retry_at = time.monotonic() + min(30, 2**max(0, len(attempts)-1))
            record(self.folder, "core-start-failed", reason="start-not-confirmed")
        finally:
            self.initial = False

    def run(self):
        while not self.stop.is_set():
            try:
                self.step()
            except (Error, OSError, ValueError, KeyError):
                self.phase = "state-unavailable"
            self.stop.wait(.25)


def recovery_readiness(folder):
    """Read node binding and local recovery prerequisites without changing trust."""
    import asyncssh
    from pathlib import Path
    from lbc.identity import read_device, revoked_device
    from lbc.updater import installation, release_trust
    from .host_maintenance import restart_task_installed
    from .supervisor import snapshot as watchdog_snapshot

    folder = Path(folder)
    result = {
        "identity": "unavailable", "device_id": None, "lbs_fingerprint": None,
        "maintenance_tasks_installed": False, "restart_task_installed": False, "release_key_installed": False,
        "independent_access": "not_tested",
        "guardian_phase": "unknown", "lifeline_phase": "unknown",
    }
    try:
        device = read_device(folder / "device.secret")
        result["device_id"] = device["device_id"]
        result["lbs_fingerprint"] = asyncssh.import_public_key(device["lbs_ssh_public_key"]).get_fingerprint()
        result["identity"] = "revoked" if revoked_device(folder, device) else "configured"
    except (Error, OSError, ValueError, KeyError, asyncssh.Error):
        pass
    try:
        root, _ = installation()
        result["maintenance_tasks_installed"] = (root / "bin" / "maintenance-tasks.marker").is_file()
        result["restart_task_installed"] = result["maintenance_tasks_installed"] or restart_task_installed(root)
        result["release_key_installed"] = bool(release_trust(root))
    except (Error, OSError, ValueError):
        pass
    try:
        phase = watchdog_snapshot(folder).get("phase")
        if phase in ("not_running", "starting", "healthy", "recovering", "backoff", "disabled", "stale"):
            result["guardian_phase"] = phase
    except (Error, OSError, ValueError, TypeError):
        pass
    try:
        heartbeat = _read_json(folder / "lifeline-status.json")
        age = time.time() - heartbeat["updated_at"]
        phase = heartbeat.get("phase")
        if 0 <= age <= 10 and phase in ("starting", "healthy", "backoff", "disabled"):
            result["lifeline_phase"] = phase
        elif age > 10:
            result["lifeline_phase"] = "stale"
    except (Error, OSError, ValueError, TypeError, KeyError):
        pass
    return result
