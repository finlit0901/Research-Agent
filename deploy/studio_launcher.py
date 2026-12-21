"""Start the private Studio server with a shared KST daily budget."""

import os
import shutil
from uuid import UUID, uuid4

from filelock import FileLock

from research.api_scope import DAILY_USD
from research.config import Settings
from research.storage import read_json, save_json


def configure_session(cfg):
    studio = cfg.data_dir / "studio"
    studio.mkdir(parents=True, exist_ok=True)
    with FileLock(str(studio / "server-session.lock"), timeout=10):
        saved = read_json(studio / "server-session.json")
        session = str(UUID(saved["session"])) if saved else str(uuid4())
        directory = studio / "sessions" / session
        directory.mkdir(parents=True, exist_ok=True)
        policy_file = directory / "policy.json"
        policy = read_json(policy_file)
        if not policy_file.exists():
            save_json(policy_file, {"enabled": True, "daily_usd": DAILY_USD})
        elif "daily_usd" not in policy:
            # Migrate the original server default once. Keep custom lower budgets and STOP.
            default = policy.get("max_calls") == 60 and policy.get("max_usd") == 1.0
            limit = DAILY_USD if default else min(policy.get("max_usd", DAILY_USD), DAILY_USD)
            save_json(policy_file, {"enabled": policy.get("enabled", False), "daily_usd": limit})
        if not saved:
            save_json(studio / "server-session.json", {"session": session})
        os.environ["RESEARCH_STUDIO_SESSION"] = session
        return directory


def main():
    cfg = Settings.load()
    # Preserve global API pause for other jobs; only manual Studio runs get a scope.
    pause = cfg.data_dir / "api_paused.json"
    if not pause.exists():
        save_json(pause, {"reason": "Only bounded manual Studio runs are enabled on this server."})
    configure_session(cfg)
    executable = shutil.which("langgraph")
    if not executable:
        raise RuntimeError("langgraph CLI is not installed")
    os.execv(executable, [executable, "dev", "--host", os.getenv("RESEARCH_STUDIO_HOST", "127.0.0.1"),
                          "--port", os.getenv("RESEARCH_STUDIO_PORT", "12024"), "--no-reload",
                          "--no-browser", "--allow-blocking", "--n-jobs-per-worker", "1"])


if __name__ == "__main__":
    main()
