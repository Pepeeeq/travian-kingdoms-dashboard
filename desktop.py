"""Native desktop launcher for the Travian Kingdoms dashboard.

The launcher starts the local FastAPI/uvicorn server in a background thread and
opens the dashboard in a native pywebview window (Microsoft Edge WebView2).
It can also run the server only (``--server-only``) for automated checks.
The dashboard itself stays passive: this launcher never sends game actions.
"""
from __future__ import annotations

import argparse
import ctypes
import json
import logging
import os
import secrets
import socket
import subprocess
import sys
import threading
import time
import urllib.request
import webbrowser
from logging.handlers import RotatingFileHandler
from pathlib import Path

DEFAULT_PORT = 8000
WINDOW_TITLE = "Travian Kingdoms – Dashboard"
LOG: logging.Logger = logging.getLogger("tkdesktop")
LOG_FILE: Path | None = None
_STREAM_HANDLE = None


def app_data_dir() -> Path:
    base = os.environ.get("LOCALAPPDATA") or str(Path.home())
    path = Path(base) / "TravianKingdomsDashboard"
    path.mkdir(parents=True, exist_ok=True)
    return path


def setup_logging(log_path: str | None = None) -> Path:
    global LOG, LOG_FILE, _STREAM_HANDLE
    path = Path(log_path).expanduser() if log_path else app_data_dir() / "desktop.log"
    path.parent.mkdir(parents=True, exist_ok=True)
    handler = RotatingFileHandler(path, maxBytes=1_000_000, backupCount=2, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    root.addHandler(handler)
    LOG_FILE = path
    # A windowed PyInstaller build has no stdout/stderr; point them at the log
    # file so uvicorn's default logging cannot fail on a missing stream.
    for name in ("stdout", "stderr"):
        if getattr(sys, name) is None:
            if _STREAM_HANDLE is None:
                _STREAM_HANDLE = open(path, "a", encoding="utf-8", buffering=1)
            setattr(sys, name, _STREAM_HANDLE)
    return path


def show_error(title: str, message: str) -> None:
    try:
        ctypes.windll.user32.MessageBoxW(0, str(message), str(title), 0x10)
    except Exception:
        LOG.exception("Could not show error dialog")


def install_excepthooks() -> None:
    def handle_exception(exc_type, exc_value, exc_traceback):
        if issubclass(exc_type, KeyboardInterrupt):
            return
        LOG.error("Unhandled exception", exc_info=(exc_type, exc_value, exc_traceback))
        show_error(
            "Travian Kingdoms",
            f"Nastala neočekávaná chyba:\n{exc_value}\n\nPodrobnosti najdeš v logu:\n{LOG_FILE}",
        )

    sys.excepthook = handle_exception
    threading.excepthook = lambda args: LOG.error(
        "Unhandled thread exception",
        exc_info=(args.exc_type, args.exc_value, args.exc_traceback),
    )


def resource_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(getattr(sys, "_MEIPASS", Path(sys.executable).resolve().parent))
    return Path(__file__).resolve().parent


def app_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


def config_path() -> Path:
    return app_data_dir() / "config.json"


def resolve_db_path(explicit: str | None) -> Path:
    """Pick the SQLite database without ever guessing user data."""
    if explicit:
        return Path(explicit).expanduser().resolve()
    env_value = os.environ.get("TK_DASHBOARD_DB")
    if env_value:
        return Path(env_value).expanduser().resolve()
    env_data = os.environ.get("TK_DASHBOARD_DATA_DIR")
    if env_data:
        return (Path(env_data).expanduser().resolve() / "tk_dashboard.db")
    candidates: list[Path] = []
    try:
        config = json.loads(config_path().read_text(encoding="utf-8"))
        if isinstance(config, dict) and config.get("data_dir"):
            candidates.append(Path(str(config["data_dir"])))
    except Exception:
        pass
    candidates.extend([app_dir(), Path.cwd(), app_dir().parent])
    seen: set[str] = set()
    for folder in candidates:
        key = str(folder).lower()
        if key in seen:
            continue
        seen.add(key)
        candidate = folder / "tk_dashboard.db"
        if candidate.is_file():
            return candidate.resolve()
    return (app_dir() / "tk_dashboard.db").resolve()


def remember_data_dir(db_path: Path) -> None:
    if os.environ.get("TK_DASHBOARD_DB") or os.environ.get("TK_DASHBOARD_DATA_DIR"):
        return
    try:
        config_path().write_text(
            json.dumps({"data_dir": str(db_path.parent)}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    except Exception:
        LOG.warning("Could not save launcher config", exc_info=True)


def port_open(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.4)
        return sock.connect_ex(("127.0.0.1", port)) == 0


def probe_health(port: int, timeout: float = 1.2) -> dict | None:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/health", timeout=timeout) as response:
            data = json.loads(response.read().decode("utf-8"))
            return data if isinstance(data, dict) else None
    except Exception:
        return None


def looks_like_dashboard(port: int, timeout: float = 5.0) -> bool:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/state", timeout=timeout) as response:
            data = json.loads(response.read().decode("utf-8"))
            return isinstance(data, dict) and "villages" in data and "optimizer" in data
    except Exception:
        return False


def listening_process(port: int) -> tuple[int | None, str]:
    if os.name != "nt":
        return None, ""
    script = (
        f"$p = Get-NetTCPConnection -LocalPort {int(port)} -State Listen -ErrorAction SilentlyContinue | "
        "Select-Object -First 1 -ExpandProperty OwningProcess; "
        "if ($p) { $c = (Get-CimInstance Win32_Process -Filter \"ProcessId=$p\" -ErrorAction SilentlyContinue).CommandLine; "
        "Write-Output $p; Write-Output $c }"
    )
    try:
        result = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
            capture_output=True, text=True, timeout=10,
        )
    except Exception:
        LOG.exception("Port owner probe failed")
        return None, ""
    lines = [line.strip() for line in result.stdout.splitlines() if line.strip()]
    if not lines:
        return None, ""
    pid = int(lines[0]) if lines[0].isdigit() else None
    return pid, " ".join(lines[1:])


def is_own_legacy_dashboard(pid: int | None, command: str, port: int) -> bool:
    if not pid or pid == os.getpid():
        return False
    low = command.lower()
    return (
        "python" in low
        and "uvicorn" in low
        and "server:app" in low
        and (f"--port {port}" in low or f"--port={port}" in low)
    )


def stop_process(pid: int) -> None:
    try:
        subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True, timeout=15)
    except Exception:
        LOG.exception("Could not stop legacy process %s", pid)


def wait_port_free(port: int, timeout: float = 8.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not port_open(port):
            return True
        time.sleep(0.2)
    return not port_open(port)


def prepare_endpoint(requested_port: int, explicit_port: bool, allow_legacy_stop: bool) -> dict:
    """Return {"mode": "reuse"|"start", "port": int, ...}."""
    port = requested_port
    if port_open(port):
        health = probe_health(port)
        if health and health.get("app") == "tk-dashboard" and health.get("night_plan"):
            LOG.info("Reusing compatible dashboard server on port %s (pid=%s)", port, health.get("pid"))
            return {"mode": "reuse", "port": port, "health": health}
        if looks_like_dashboard(port) and allow_legacy_stop:
            pid, command = listening_process(port)
            if is_own_legacy_dashboard(pid, command, port):
                LOG.info("Stopping legacy dashboard uvicorn process pid=%s on port %s", pid, port)
                stop_process(pid)
                if wait_port_free(port):
                    return {"mode": "start", "port": port, "stopped_legacy": pid}
                LOG.warning("Legacy process did not release port %s", port)
        if explicit_port:
            raise RuntimeError(f"Port {port} je obsazený jinou aplikací než tímto dashboardem.")
        for candidate in range(port + 1, port + 21):
            if not port_open(candidate):
                LOG.warning("Port %s is busy; starting dashboard on port %s", port, candidate)
                return {"mode": "start", "port": candidate}
        raise RuntimeError("Není dostupný žádný volný lokální port.")
    return {"mode": "start", "port": port}


def start_server(port: int, instance_token: str):
    """Import server after env vars are set, then start uvicorn in a daemon thread."""
    os.environ["TK_DESKTOP_INSTANCE"] = instance_token
    os.environ["TK_DESKTOP_MODE"] = "1"
    import uvicorn
    from server import app

    config = uvicorn.Config(
        app,
        host="127.0.0.1",
        port=port,
        log_level="info",
        access_log=False,
        lifespan="on",
    )
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, name="tk-uvicorn", daemon=True)
    thread.start()
    return server, thread


def wait_ready(port: int, instance_token: str, server_thread: threading.Thread, timeout: float = 45.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not server_thread.is_alive():
            raise RuntimeError("Lokální server se ukončil během spouštění. Podrobnosti jsou v logu.")
        health = probe_health(port, timeout=0.8)
        if (
            health
            and health.get("app") == "tk-dashboard"
            and health.get("night_plan")
            and health.get("instance") == instance_token
        ):
            return
        time.sleep(0.15)
    raise RuntimeError(f"Lokální server neodpověděl do {int(timeout)} sekund. Podrobnosti jsou v logu.")


def run_server_only(args, db_path: Path) -> int:
    os.environ["TK_DASHBOARD_DB"] = str(db_path)
    port = int(args.port)
    if port_open(port):
        raise RuntimeError(f"Port {port} je už obsazený.")
    token = secrets.token_hex(8)
    server, thread = start_server(port, token)
    try:
        wait_ready(port, token, thread, timeout=45.0)
        LOG.info("Server-only mode ready on port %s pid=%s db=%s", port, os.getpid(), db_path)
        while thread.is_alive():
            time.sleep(0.5)
    except KeyboardInterrupt:
        pass
    finally:
        server.should_exit = True
        thread.join(timeout=8.0)
    return 0


def recommended_window_size() -> tuple[int, int]:
    """Window size in pywebview's logical pixels that fits the current screen."""
    try:
        class Rect(ctypes.Structure):
            _fields_ = [("left", ctypes.c_long), ("top", ctypes.c_long), ("right", ctypes.c_long), ("bottom", ctypes.c_long)]
        rect = Rect()
        if ctypes.windll.user32.SystemParametersInfoW(0x0030, 0, ctypes.byref(rect), 0):
            width = int(rect.right - rect.left)
            height = int(rect.bottom - rect.top)
            if width > 400 and height > 300:
                return max(900, min(1440, width - 80)), max(600, min(960, height - 70))
    except Exception:
        LOG.debug("Could not read work area", exc_info=True)
    return 1280, 860


def edge_executable() -> Path | None:
    candidates = [
        Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")) / "Microsoft" / "Edge" / "Application" / "msedge.exe",
        Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Microsoft" / "Edge" / "Application" / "msedge.exe",
    ]
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return None


def run_browser_fallback(url: str) -> bool:
    """Fallback when pywebview/WebView2 is unavailable. Returns True when a window was waited on."""
    edge = edge_executable()
    if edge is not None:
        profile = app_data_dir() / "edge-app"
        profile.mkdir(parents=True, exist_ok=True)
        try:
            LOG.warning("Falling back to Edge app window")
            process = subprocess.Popen([
                str(edge), f"--app={url}", f"--user-data-dir={profile}",
                "--window-size=1440,960", f"--app-window-size=1440,960",
            ])
            process.wait()
            return True
        except Exception:
            LOG.exception("Edge app fallback failed")
    webbrowser.open(url)
    return False


def run_desktop(args, db_path: Path) -> int:
    os.environ["TK_DASHBOARD_DB"] = str(db_path)
    if not args.db:
        remember_data_dir(db_path)
    endpoint = prepare_endpoint(int(args.port), bool(args.port_explicit), not args.no_stop_legacy)
    port = int(endpoint["port"])
    url = f"http://127.0.0.1:{port}"
    owns_server = endpoint["mode"] == "start"
    server = None
    thread = None
    if owns_server:
        token = secrets.token_hex(8)
        server, thread = start_server(port, token)
        wait_ready(port, token, thread, timeout=45.0)
        LOG.info("Dashboard server ready on %s pid=%s db=%s", url, os.getpid(), db_path)
    storage = app_data_dir() / "webview"
    storage.mkdir(parents=True, exist_ok=True)
    try:
        import webview
    except Exception:
        LOG.exception("pywebview is not available; using browser window fallback")
        if run_browser_fallback(url):
            if owns_server and server is not None:
                server.should_exit = True
                if thread is not None:
                    thread.join(timeout=8.0)
            return 0
        show_error(
            "Travian Kingdoms",
            f"Dashboard běží na {url}, ale nativní okno nebylo dostupné. Otevřel se prohlížeč; aplikaci pak ukonči ve Správci úloh.",
        )
        if owns_server and thread is not None:
            while thread.is_alive():
                time.sleep(1.0)
        return 1
    title = WINDOW_TITLE if port == DEFAULT_PORT else f"{WINDOW_TITLE} (port {port})"
    window_width, window_height = recommended_window_size()
    LOG.info("Opening native window %sx%s on port %s", window_width, window_height, port)
    try:
        webview.create_window(
            title,
            url,
            width=window_width,
            height=window_height,
            min_size=(900, 600),
            background_color="#070a12",
            text_select=True,
        )
        webview.start(
            gui="edgechromium",
            private_mode=False,
            storage_path=str(storage),
            debug=bool(args.debug),
        )
    except Exception:
        LOG.exception("Native WebView window failed; trying browser window fallback")
        if not run_browser_fallback(url):
            show_error(
                "Travian Kingdoms",
                f"Dashboard běží na {url}, ale nativní okno nebylo dostupné. Otevřel se prohlížeč; aplikaci pak ukonči ve Správci úloh.",
            )
            if owns_server and thread is not None:
                while thread.is_alive():
                    time.sleep(1.0)
    finally:
        if owns_server and server is not None:
            server.should_exit = True
            if thread is not None:
                thread.join(timeout=8.0)
            LOG.info("Dashboard server stopped")
    return 0


def parse_args(argv: list[str] | None = None):
    parser = argparse.ArgumentParser(description="Travian Kingdoms desktop dashboard")
    parser.add_argument("--server-only", action="store_true", help="Run only the local server (no window)")
    parser.add_argument("--port", type=int, default=None, help="Local port (default 8000 or TK_DASHBOARD_PORT)")
    parser.add_argument("--db", default=None, help="Path to tk_dashboard.db")
    parser.add_argument("--no-stop-legacy", action="store_true", help="Never stop an older dashboard server on the port")
    parser.add_argument("--debug", action="store_true", help="Enable WebView developer tools")
    parser.add_argument("--log-file", default=None, help="Log file path")
    parsed = parser.parse_args(argv)
    env_port = os.environ.get("TK_DASHBOARD_PORT")
    parsed.port_explicit = parsed.port is not None or bool(env_port)
    if parsed.port is None:
        try:
            parsed.port = int(env_port) if env_port else DEFAULT_PORT
        except ValueError:
            parsed.port = DEFAULT_PORT
    return parsed


def main(argv: list[str] | None = None) -> int:
    if os.name == "nt":
        try:
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("Pepeeeq.TravianKingdomsDashboard")
        except Exception:
            pass
    args = parse_args(argv)
    setup_logging(args.log_file)
    install_excepthooks()
    LOG.info("Desktop launcher starting (frozen=%s, pid=%s, argv=%s)", getattr(sys, "frozen", False), os.getpid(), sys.argv[1:])
    db_path = resolve_db_path(args.db)
    LOG.info("Using database %s", db_path)
    server_only = bool(args.server_only) or os.environ.get("TK_DESKTOP_SERVER_ONLY") == "1"
    if server_only:
        return run_server_only(args, db_path)
    return run_desktop(args, db_path)


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except SystemExit:
        raise
    except Exception as exc:  # pragma: no cover - last-resort guard for the windowed build
        try:
            LOG.error("Fatal launcher error", exc_info=True)
        except Exception:
            pass
        show_error("Travian Kingdoms", f"Aplikaci se nepodařilo spustit:\n{exc}\n\nLog: {LOG_FILE}")
        raise SystemExit(1)
