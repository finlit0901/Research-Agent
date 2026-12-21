"""Runtime options, process locks and background jobs shared by CLI and Studio."""

import os
import subprocess
import sys
from datetime import datetime

from filelock import FileLock, Timeout

from .config import KST, ROOT, require_api_enabled
from .storage import read_json

WORKER_LOCKS = ("automation.lock", "analysis.lock", "publication.lock")


def now():
    return datetime.now(KST)


def lock_active(cfg, name):
    try:
        with FileLock(str(cfg.data_dir / name), timeout=0):
            return False
    except Timeout:
        return True


def worker_busy(cfg):
    return any(lock_active(cfg, name) for name in WORKER_LOCKS)


def load_options():
    options = {"download_workers": 3, "analysis_workers": 8, "analysis_budget_usd": 15}
    options.update(read_json(ROOT / "config" / "collection_jobs.json"))
    for key, low, high in [("download_workers", 1, 3), ("analysis_workers", 1, 12)]:
        if type(options[key]) is not int or not low <= options[key] <= high:
            raise ValueError("Invalid service configuration: " + key)
    budget = options["analysis_budget_usd"]
    if type(budget) not in (int, float) or not 0 < budget <= 100:
        raise ValueError("Invalid analysis budget")
    return options


def service_log(data_dir):
    folder = data_dir / "runs" / "logs"
    folder.mkdir(parents=True, exist_ok=True)
    return (folder / "service.log").open("a", encoding="utf-8")


def launch_update(cfg, month=None):
    require_api_enabled(cfg)
    if lock_active(cfg, "service.lock") or worker_busy(cfg):
        return None
    executable = ROOT / ".venv" / "Scripts" / "pythonw.exe"
    if not executable.exists():
        executable = sys.executable
    with service_log(cfg.data_dir) as log:
        command = [str(executable), "-m", "scripts.service", "update"]
        if month:
            from datetime import date

            date.fromisoformat(month + "-01")
            command += ["--month", month]
        process = subprocess.Popen(
            command,
            cwd=str(ROOT),
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=log,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
    return process.pid
