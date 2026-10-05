#!/usr/bin/env python3
"""Start RuralConnect: the website (Flask) and the Payments & Logistics API (Node) together.

    python3 python/start.py

Both services share rural_connect.db, so every order, payment and shipment shows up
on both sides instantly. Press Ctrl+C once to stop everything.

Optional settings: FLASK_PORT (default 5000), API_PORT (default 4000), RURALCONNECT_DB.

With RURALCONNECT_ENV=production (set by the Dockerfile, e.g. on Render) the website runs
under gunicorn on 0.0.0.0:$PORT and the API only listens on 127.0.0.1, behind the website.
"""
import importlib.util
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
NODE_DIR = ROOT / "node"
PRODUCTION = os.environ.get("RURALCONNECT_ENV") == "production"
WEB_PORT = os.environ.get("FLASK_PORT") or (PRODUCTION and os.environ.get("PORT")) or "5000"
API_PORT = os.environ.get("API_PORT", "4000")
DB_PATH = os.environ.get("RURALCONNECT_DB", str(ROOT / "rural_connect.db"))

TTY = sys.stdout.isatty()
GREEN, YELLOW, BOLD, DIM, RESET = (("\033[32m", "\033[33m", "\033[1m", "\033[2m", "\033[0m") if TTY else ("",) * 5)
LABELS = {"web": f"{GREEN}[web]{RESET}", "api": f"{YELLOW}[api]{RESET}"}


def python_with_flask():
    """This Python if it has Flask installed, otherwise the project's virtual environment."""
    if importlib.util.find_spec("flask"):
        return sys.executable
    for base in (ROOT, ROOT.parent):   # a .venv inside the project, or next to it
        for folder in (".venv", "venv"):
            for candidate in (base / folder / "bin" / "python", base / folder / "Scripts" / "python.exe"):
                if candidate.exists():
                    return str(candidate)
    return None


def relay(name, proc):
    for line in iter(proc.stdout.readline, ""):
        print(f"{LABELS[name]} {line}", end="", flush=True)


def wait_until_up(url, seconds=15):
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        try:
            with opener.open(url, timeout=1):
                return True
        except OSError:
            time.sleep(0.3)
    return False


def signal_service(proc, sig):
    """Signal a service and everything it started (Flask's reloader runs a second process)."""
    try:
        if os.name == "nt":
            proc.terminate()
        else:
            os.killpg(proc.pid, sig)
    except (ProcessLookupError, PermissionError):
        pass


def stop(procs):
    # SIGINT first (what Ctrl+C sends) so Flask and Node shut down gracefully and clean up after themselves.
    for _, proc in procs:
        if proc.poll() is None:
            signal_service(proc, signal.SIGINT)
    deadline = time.monotonic() + 5
    for _, proc in procs:
        try:
            proc.wait(timeout=max(0.1, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            pass
        signal_service(proc, getattr(signal, "SIGKILL", signal.SIGTERM))   # anything still left in the group


def main():
    sys.stdout.reconfigure(line_buffering=True)   # show the banner right away, even when output is piped to a file

    def interrupt(signum, frame):
        raise KeyboardInterrupt

    # Ctrl+C, closing the terminal, or `kill` all stop both services cleanly.
    for name in ("SIGINT", "SIGTERM", "SIGHUP"):
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), interrupt)

    env = {
        **os.environ,
        "RURALCONNECT_DB": DB_PATH,
        "NODE_API_URL": f"http://127.0.0.1:{API_PORT}",
        "FLASK_PORT": WEB_PORT,
        "PYTHONUNBUFFERED": "1",
    }
    # Each service gets its own process group, so stopping it also stops anything it started.
    spawn = {"stdout": subprocess.PIPE, "stderr": subprocess.STDOUT, "text": True, "bufsize": 1,
             "start_new_session": os.name != "nt"}
    procs = []
    try:
        node = shutil.which("node")
        if node:
            npm = shutil.which("npm")
            if not (NODE_DIR / "node_modules").exists() and npm:
                print("Installing the API's packages (npm install)…")
                subprocess.run([npm, "install"], cwd=NODE_DIR, check=False)
            api_env = {**env, "PORT": API_PORT, **({"HOST": "127.0.0.1"} if PRODUCTION else {})}
            procs.append(("api", subprocess.Popen([node, "server.js"], cwd=NODE_DIR, env=api_env, **spawn)))
        else:
            print("Node.js was not found, so only the website will start. It keeps working on its own (local mode).")

        python = python_with_flask()
        if not python:
            print("Flask isn't installed. Run:\n  python3 -m venv .venv && .venv/bin/pip install -r python/requirements.txt")
            return 1
        if PRODUCTION:
            # gthread: each open page holds one thread for its live-update stream (/api/stream).
            web_cmd = [python, "-m", "gunicorn", "app:app", "--bind", f"0.0.0.0:{WEB_PORT}",
                       "--worker-class", "gthread", "--workers", "1", "--threads", "32"]
        else:
            web_cmd = [python, str(ROOT / "python" / "app.py")]
        procs.append(("web", subprocess.Popen(web_cmd, cwd=ROOT / "python", env=env, **spawn)))

        for name, proc in procs:
            threading.Thread(target=relay, args=(name, proc), daemon=True).start()

        web_url, api_url = f"http://127.0.0.1:{WEB_PORT}", f"http://127.0.0.1:{API_PORT}"
        web_up = wait_until_up(f"{web_url}/api/live")
        api_up = bool(node) and wait_until_up(f"{api_url}/api/health", seconds=5)
        print(f"\n{BOLD}  RuralConnect is running{RESET}")
        print(f"  Website       {web_url if web_up else 'did not start — see the [web] log above'}")
        print(f"  Customer shop {web_url}/shop  {DIM}(order tracking at /track){RESET}")
        print(f"  API           {api_url if api_up else 'offline — the website handles everything locally'}")
        print(f"  Database      {DB_PATH}  {DIM}(shared by both){RESET}")
        print(f"  {DIM}Press Ctrl+C to stop both.{RESET}\n")

        reported = set()
        while True:
            for name, proc in procs:
                if proc.poll() is None or name in reported:
                    continue
                reported.add(name)
                if name == "web":
                    hint = " Port busy? On macOS, AirPlay Receiver uses 5000 — try FLASK_PORT=5050 python3 python/start.py" if proc.returncode else ""
                    print(f"\nThe website stopped (exit code {proc.returncode}).{hint}")
                    return proc.returncode or 0
                print(f"\nThe API stopped (exit code {proc.returncode}). The website keeps running in local mode.")
            time.sleep(0.5)
    except KeyboardInterrupt:
        print("\nStopping RuralConnect…")
        return 0
    finally:
        stop(procs)

if __name__ == "__main__":
    sys.exit(main())
