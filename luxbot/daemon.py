from __future__ import annotations

"""Cross-platform detached background daemon, persistent rolling log, and OS login autostart for LuxBot."""

import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from luxbot import __version__
from luxbot.paths import lock_file_permissions

LOG_MAX_BYTES = 256 * 1024
LOG_KEEP_BYTES = 180 * 1024
HEARTBEAT_STALE_SEC = 18.0


def log_file_path(data_dir: Path) -> Path:
    return data_dir / "luxbot.log"


def daemon_state_path(data_dir: Path) -> Path:
    return data_dir / "daemon.json"


def daemon_cmd_path(data_dir: Path) -> Path:
    return data_dir / "daemon.cmd"


def append_persistent_log(data_dir: Path, line: str) -> None:
    """Append one timestamped log line to `luxbot.log` with pure in-process I/O (zero subprocesses)."""
    try:
        data_dir.mkdir(parents=True, exist_ok=True)
        path = log_file_path(data_dir)
        with path.open("a", encoding="utf-8", errors="replace") as fh:
            fh.write(line.rstrip("\r\n") + "\n")
        if sys.platform != "win32":
            try:
                os.chmod(path, 0o600)
            except Exception:
                pass
        try:
            sz = path.stat().st_size
        except OSError:
            sz = 0
        if sz > LOG_MAX_BYTES:
            raw = path.read_bytes()[-LOG_KEEP_BYTES:]
            nl = raw.find(b"\n")
            if 0 <= nl < len(raw) - 1:
                raw = raw[nl + 1 :]
            tmp = path.with_name("luxbot.log.tmp")
            tmp.write_bytes(raw)
            if sys.platform != "win32":
                try:
                    os.chmod(tmp, 0o600)
                except Exception:
                    pass
            tmp.replace(path)
    except Exception:
        pass


def read_persistent_logs(data_dir: Path, limit: int = 80) -> list[str]:
    path = log_file_path(data_dir)
    if not path.is_file():
        return []
    try:
        lines = [ln.strip() for ln in path.read_text(encoding="utf-8", errors="replace").splitlines() if ln.strip()]
        return lines[-max(1, int(limit)) :]
    except Exception:
        return []


def is_pid_alive(pid: int) -> bool:
    """Fast pure-stdlib check whether `pid` is currently running."""
    if not isinstance(pid, int) or pid <= 0:
        return False
    if pid == os.getpid():
        return True
    if sys.platform == "win32":
        try:
            import ctypes
            from ctypes import wintypes

            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            STILL_ACTIVE = 259
            kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
            kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
            kernel32.OpenProcess.restype = wintypes.HANDLE
            handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
            if not handle:
                err = ctypes.get_last_error()
                # ERROR_ACCESS_DENIED (5) means process exists under another token
                return err == 5
            try:
                exit_code = wintypes.DWORD(0)
                ok = kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code))
                return bool(ok and exit_code.value == STILL_ACTIVE)
            finally:
                kernel32.CloseHandle(handle)
        except Exception:
            return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _terminate_pid(pid: int) -> None:
    if pid <= 0 or pid == os.getpid():
        return
    if sys.platform == "win32":
        try:
            import ctypes
            from ctypes import wintypes

            PROCESS_TERMINATE = 0x0001
            kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
            handle = kernel32.OpenProcess(PROCESS_TERMINATE, False, pid)
            if handle:
                try:
                    kernel32.TerminateProcess(handle, 0)
                finally:
                    kernel32.CloseHandle(handle)
        except Exception:
            pass
        return
    try:
        import signal as _sig

        os.kill(pid, _sig.SIGTERM)
    except Exception:
        pass


def write_daemon_state(data_dir: Path, state: dict[str, Any]) -> None:
    """Pure in-process atomic write of non-secret daemon metadata (never spawns subprocesses)."""
    try:
        data_dir.mkdir(parents=True, exist_ok=True)
        path = daemon_state_path(data_dir)
        tmp = path.with_name(f"daemon.json.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        if sys.platform != "win32":
            try:
                os.chmod(tmp, 0o600)
            except Exception:
                pass
        tmp.replace(path)
    except Exception:
        pass


def clear_daemon_state(data_dir: Path, *, expected_pid: int | None = None) -> None:
    path = daemon_state_path(data_dir)
    if not path.is_file():
        return
    try:
        if expected_pid is not None:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(raw, dict) and int(raw.get("pid") or 0) not in (0, expected_pid):
                return
        path.unlink(missing_ok=True)
    except Exception:
        try:
            path.unlink(missing_ok=True)
        except Exception:
            pass


def get_daemon_state(data_dir: Path) -> dict[str, Any] | None:
    """Return the active background daemon state dict if running & alive, else clean up stale state and return None."""
    path = daemon_state_path(data_dir)
    if not path.is_file():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None
    if not isinstance(raw, dict):
        return None
    pid = int(raw.get("pid") or 0)
    hb = float(raw.get("heartbeat_at") or 0.0)
    if pid <= 0 or not is_pid_alive(pid):
        clear_daemon_state(data_dir, expected_pid=pid)
        return None
    # Guard against recycled OS PIDs after a sudden reboot when heartbeat hasn't updated for >60s
    if hb > 0 and (time.time() - hb) > max(60.0, HEARTBEAT_STALE_SEC * 4):
        clear_daemon_state(data_dir, expected_pid=pid)
        return None
    return raw


def send_daemon_command(data_dir: Path, action: str) -> bool:
    """Send 'stop' or 'reload' command to the running background daemon."""
    if get_daemon_state(data_dir) is None:
        return False
    try:
        data_dir.mkdir(parents=True, exist_ok=True)
        cmd_p = daemon_cmd_path(data_dir)
        tmp = cmd_p.with_name(f"daemon.cmd.{os.getpid()}.tmp")
        tmp.write_text(json.dumps({"action": action, "ts": time.time()}) + "\n", encoding="utf-8")
        if sys.platform != "win32":
            try:
                os.chmod(tmp, 0o600)
            except Exception:
                pass
        tmp.replace(cmd_p)
        return True
    except Exception:
        return False


def pop_daemon_command(data_dir: Path) -> str:
    cmd_p = daemon_cmd_path(data_dir)
    if not cmd_p.is_file():
        return ""
    try:
        raw = json.loads(cmd_p.read_text(encoding="utf-8"))
        cmd_p.unlink(missing_ok=True)
        if isinstance(raw, dict):
            return str(raw.get("action") or "").strip().lower()
    except Exception:
        try:
            cmd_p.unlink(missing_ok=True)
        except Exception:
            pass
    return ""


def _resolve_background_python() -> str:
    exe = Path(sys.executable)
    if sys.platform == "win32":
        pyw = exe.with_name("pythonw.exe")
        if pyw.is_file():
            return str(pyw)
    return str(exe)


def _package_parent_dir() -> Path:
    return Path(__file__).resolve().parent.parent


def start_background_daemon(
    config_path: Path,
    *,
    force_arm: bool = False,
    wait_sec: float = 4.0,
) -> tuple[bool, int, str]:
    """Spawn a detached background LuxBot worker process. Returns (ok, pid, status_tag)."""
    cfg_p = Path(config_path).expanduser().resolve()
    data_dir = cfg_p.parent
    data_dir.mkdir(parents=True, exist_ok=True)

    existing = get_daemon_state(data_dir)
    if existing is not None:
        pid = int(existing.get("pid") or 0)
        if force_arm:
            send_daemon_command(data_dir, "arm")
        return True, pid, "already_running"

    # Clear any leftover stop command before spawning
    try:
        daemon_cmd_path(data_dir).unlink(missing_ok=True)
    except Exception:
        pass

    py_bin = _resolve_background_python()
    pkg_parent = str(_package_parent_dir())
    env = dict(os.environ)
    cur_pp = env.get("PYTHONPATH") or ""
    env["PYTHONPATH"] = f"{pkg_parent}{os.pathsep}{cur_pp}" if cur_pp else pkg_parent
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"

    cmd = [py_bin, "-m", "luxbot", "--daemon-worker", "--config", str(cfg_p)]
    if force_arm:
        cmd.append("--arm")

    err_log = data_dir / "daemon_err.log"
    err_fh = err_log.open("a", encoding="utf-8", errors="replace")
    try:
        kwargs: dict[str, Any] = {
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.DEVNULL,
            "stderr": err_fh,
            "cwd": str(data_dir),
            "env": env,
            "close_fds": True,
        }
        if sys.platform == "win32":
            DETACHED_PROCESS = 0x00000008
            CREATE_NEW_PROCESS_GROUP = 0x00000200
            CREATE_NO_WINDOW = 0x08000000
            si = subprocess.STARTUPINFO()
            si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
            si.wShowWindow = 0
            kwargs["startupinfo"] = si
            kwargs["creationflags"] = DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW
        else:
            kwargs["start_new_session"] = True

        proc = subprocess.Popen(cmd, **kwargs)
    except Exception as exc:
        err_fh.close()
        return False, 0, f"spawn_error: {exc}"
    finally:
        try:
            err_fh.close()
        except Exception:
            pass

    deadline = time.time() + max(0.8, float(wait_sec))
    while time.time() < deadline:
        st = get_daemon_state(data_dir)
        if st is not None and int(st.get("pid") or 0) > 0:
            return True, int(st["pid"]), "started"
        if proc.poll() is not None:
            break
        time.sleep(0.1)

    if is_pid_alive(proc.pid):
        return True, int(proc.pid), "started"
    return False, 0, "exited_early"


def stop_background_daemon(data_dir: Path, *, timeout_sec: float = 3.5) -> tuple[bool, int]:
    """Cleanly stop the running background daemon. Returns (was_running, stopped_pid)."""
    st = get_daemon_state(data_dir)
    if st is None:
        clear_daemon_state(data_dir)
        return False, 0
    pid = int(st.get("pid") or 0)
    send_daemon_command(data_dir, "stop")
    deadline = time.time() + max(0.6, float(timeout_sec))
    while time.time() < deadline:
        if not is_pid_alive(pid):
            clear_daemon_state(data_dir)
            return True, pid
        time.sleep(0.1)
    _terminate_pid(pid)
    time.sleep(0.15)
    clear_daemon_state(data_dir)
    return True, pid


# ── Optional OS Login Auto-Start (Zero Admin Required) ───────────────────────


def _win_startup_vbs_path() -> Path:
    appdata = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
    return Path(appdata) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup" / "LuxBot-Background.vbs"


def _mac_launchagent_path() -> Path:
    return Path.home() / "Library" / "LaunchAgents" / "org.luxbot.daemon.plist"


def _linux_autostart_service_path() -> Path:
    return Path.home() / ".config" / "systemd" / "user" / "luxbot.service"


def is_autostart_enabled() -> bool:
    if sys.platform == "win32":
        return _win_startup_vbs_path().is_file()
    if sys.platform == "darwin":
        return _mac_launchagent_path().is_file()
    return _linux_autostart_service_path().is_file()


def set_autostart(enabled: bool, config_path: Path) -> tuple[bool, str]:
    """Enable or disable automatic background daemon launch on OS user login."""
    cfg_p = Path(config_path).expanduser().resolve()
    pkg_parent = str(_package_parent_dir())
    py_bin = _resolve_background_python()

    try:
        if sys.platform == "win32":
            vbs = _win_startup_vbs_path()
            if not enabled:
                vbs.unlink(missing_ok=True)
                return True, str(vbs)
            vbs.parent.mkdir(parents=True, exist_ok=True)
            # Launch via pythonw.exe / hidden cmd with PYTHONPATH set
            cmd_line = (
                f'cmd /c "set PYTHONUTF8=1&& set PYTHONPATH={pkg_parent}&& '
                f'""{py_bin}"" -m luxbot --bg --config ""{cfg_p}"""'
            )
            vbs_escaped = cmd_line.replace('"', '""')
            content = (
                "' LuxBot Background Auto-Start on Windows Login\r\n"
                'Set WshShell = CreateObject("WScript.Shell")\r\n'
                f'WshShell.Run "{vbs_escaped}", 0, False\r\n'
            )
            vbs.write_text(content, encoding="utf-8")
            return True, str(vbs)

        if sys.platform == "darwin":
            plist = _mac_launchagent_path()
            if not enabled:
                plist.unlink(missing_ok=True)
                return True, str(plist)
            plist.parent.mkdir(parents=True, exist_ok=True)
            xml = f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>org.luxbot.daemon</string>
  <key>EnvironmentVariables</key>
  <dict>
    <key>PYTHONPATH</key><string>{pkg_parent}</string>
    <key>PYTHONUTF8</key><string>1</string>
  </dict>
  <key>ProgramArguments</key>
  <array>
    <string>{py_bin}</string>
    <string>-m</string>
    <string>luxbot</string>
    <string>--daemon-worker</string>
    <string>--config</string>
    <string>{cfg_p}</string>
  </array>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
</dict>
</plist>
"""
            plist.write_text(xml, encoding="utf-8")
            return True, str(plist)

        svc = _linux_autostart_service_path()
        if not enabled:
            subprocess.run(["systemctl", "--user", "disable", "--now", "luxbot.service"], capture_output=True, check=False)
            svc.unlink(missing_ok=True)
            return True, str(svc)
        svc.parent.mkdir(parents=True, exist_ok=True)
        unit = f"""[Unit]
Description=LuxBot Local Futures Execution Daemon
After=network-online.target

[Service]
Type=simple
Environment="PYTHONPATH={pkg_parent}"
Environment="PYTHONUTF8=1"
ExecStart="{py_bin}" -m luxbot --daemon-worker --config "{cfg_p}"
Restart=on-failure
RestartSec=5

[Install]
WantedBy=default.target
"""
        svc.write_text(unit, encoding="utf-8")
        subprocess.run(["systemctl", "--user", "daemon-reload"], capture_output=True, check=False)
        subprocess.run(["systemctl", "--user", "enable", "luxbot.service"], capture_output=True, check=False)
        return True, str(svc)
    except Exception as exc:
        return False, str(exc)


def format_uptime(started_at: float | None, *, vi: bool = False) -> str:
    if not started_at or started_at <= 0:
        return "0s"
    sec = max(0, int(time.time() - float(started_at)))
    if sec < 60:
        return f"{sec} giây" if vi else f"{sec}s"
    if sec < 3600:
        m, s = divmod(sec, 60)
        return f"{m}p {s:02d}s" if vi else f"{m}m {s:02d}s"
    h, rem = divmod(sec, 3600)
    m = rem // 60
    return f"{h}g {m:02d}p" if vi else f"{h}h {m:02d}m"
