#!/usr/bin/env python3
"""Kocheng Runner — agen bot di dalam RDP Windows (stdlib saja).

Berkomunikasi keluar ke panel Kochengsdex (HTTPS polling + event
batch), menjalankan SATU project bot Node.js/Python dari direktori
project, dan hanya menerima perintah allowlist deploy/start/stop/
restart. Tidak ada endpoint shell arbitrer dan tidak ada file manager.
"""

from __future__ import annotations

import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

AGENT_VERSION = "1.1.0"
NODE_ENTRY_CANDIDATES = ("index.js", "server.js", "app.js", "main.js", "bot.js")
PYTHON_ENTRY_CANDIDATES = ("main.py", "app.py", "bot.py", "run.py")


def detect_entry(project_dir: Path, runtime_cfg: str, entry_cfg: str | None) -> tuple[str, Path] | tuple[None, None]:
    """Tentukan (runtime, entry_abs) dari isi project; (None, None) bila tak ada."""
    if not project_dir.is_dir():
        return None, None
    runtime = (runtime_cfg or "auto").strip().lower()
    has_package = (project_dir / "package.json").is_file()
    has_python = (project_dir / "requirements.txt").is_file() or any(project_dir.glob("*.py"))
    if runtime == "auto":
        runtime = "node" if has_package else "python" if has_python else None
    if runtime == "node":
        if entry_cfg:
            entry = project_dir / entry_cfg
            return runtime, entry if entry.is_file() else None
        main_entry = None
        pkg = project_dir / "package.json"
        if pkg.is_file():
            try:
                data = json.loads(pkg.read_text(encoding="utf-8", errors="ignore"))
                if isinstance(data.get("main"), str) and data["main"].strip():
                    main_entry = data["main"]
            except (ValueError, OSError):
                main_entry = None
        if main_entry:
            entry = project_dir / main_entry
            if entry.is_file():
                return runtime, entry
        for candidate in NODE_ENTRY_CANDIDATES:
            if (project_dir / candidate).is_file():
                return runtime, project_dir / candidate
        return runtime, None
    if runtime == "python":
        if entry_cfg:
            entry = project_dir / entry_cfg
            return runtime, entry if entry.is_file() else None
        for candidate in PYTHON_ENTRY_CANDIDATES:
            if (project_dir / candidate).is_file():
                return runtime, project_dir / candidate
        scripts = sorted(project_dir.glob("*.py"))
        return runtime, scripts[0] if scripts else None
    return None, None


class PanelClient:
    def __init__(self, base_url: str, token: str):
        self.base = base_url.rstrip("/")
        self.token = token

    def call(self, method: str, path: str, payload: dict | None = None, timeout: float = 20):
        data = json.dumps(payload).encode("utf-8") if payload is not None else None
        request = urllib.request.Request(f"{self.base}{path}", data=data, method=method)
        request.add_header("X-Agent-Token", self.token)
        if data is not None:
            request.add_header("Content-Type", "application/json")
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read().decode("utf-8", "replace")
            return json.loads(raw) if raw else {}

    def call401_as_none(self, method: str, path: str, payload: dict | None = None):
        try:
            return self.call(method, path, payload)
        except urllib.error.HTTPError as exc:
            if exc.code == 401:
                return None
            raise

    def download(self, path: str, dest: Path) -> str:
        """Unduh satu file project; kembalikan SHA-256 isi terunduh."""
        import hashlib
        from urllib.parse import quote

        request = urllib.request.Request(f"{self.base}/api/agent3/project/file?path={quote(path)}")
        request.add_header("X-Agent-Token", self.token)
        digest = hashlib.sha256()
        dest.parent.mkdir(parents=True, exist_ok=True)
        with urllib.request.urlopen(request, timeout=300) as response, dest.open("wb") as out:
            while True:
                chunk = response.read(256 * 1024)
                if not chunk:
                    break
                digest.update(chunk)
                out.write(chunk)
        return digest.hexdigest()


class KochRunner:
    def __init__(self, config: dict):
        self.config = config
        self.panel = PanelClient(config["panel_url"], config["token"])
        self.project_dir = Path(config.get("project_dir") or r"C:\KochengsdexData\bot-project")
        self.repo_root = Path(config.get("repo_root") or "")
        self.run_id = str(config.get("run_id") or os.environ.get("GITHUB_RUN_ID") or "")
        self.stop_file = Path(config.get("config_dir") or ".") / "stop"
        self._log_lock = threading.Lock()
        self._log_queue: list[dict] = []
        self._shutdown = threading.Event()
        self._bot_lock = threading.Lock()
        self._bot_proc: subprocess.Popen | None = None
        self._bot_status = "offline"
        self._bot_error: str | None = None
        self._bot_exit_code: int | None = None
        self._bot_started_at: str | None = None
        self._bot_runtime: str | None = None
        self._session_id = None
        self._auto_start_done = False
        self._status_file = Path(config.get("config_dir") or ".") / "status.json"

    # -- logging/events ----------------------------------------------------
    def emit(self, line: str, stream: str = "system") -> None:
        stamp = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
        with self._log_lock:
            self._log_queue.append({"ts": stamp, "stream": stream, "line": str(line)[:2000]})
            if len(self._log_queue) > 500:
                del self._log_queue[: len(self._log_queue) - 500]

    def _drain_logs(self) -> list[dict]:
        with self._log_lock:
            drained, self._log_queue = self._log_queue, []
            return drained[:200]

    def _mem_mb(self, pid: int | None) -> float | None:
        if not pid:
            return None
        try:
            out = subprocess.run(
                ["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"],
                capture_output=True,
                text=True,
                timeout=10,
            ).stdout
            # Format CSV: "node.exe","1234","Console","1","12,340 K"
            # Field terakhir berisi angka ribuan dengan koma — tangkap
            # dengan regex dari akhir string, bukan split koma mentah.
            import re

            match = re.search(r'"?([\d,]+)\s*K"?\s*$', out.strip())
            if match:
                return round(int(match.group(1).replace(",", "")) / 1024, 1)
        except Exception:
            return None
        return None

    def _status_block(self) -> dict:
        pid = self._bot_proc.pid if self._bot_proc and self._bot_proc.poll() is None else None
        return {
            "bot_status": self._bot_status,
            "pid": pid,
            "started_at": self._bot_started_at,
            "exit_code": self._bot_exit_code,
            "error": self._bot_error,
            "cpu_percent": None,
            "mem_mb": self._mem_mb(pid),
        }

    def _write_status_file(self) -> None:
        """Status lokal untuk GUI Kocheng Runner (tanpa token)."""
        try:
            payload = {
                "version": AGENT_VERSION,
                "connected": True,
                "bot_status": self._bot_status,
                "bot_pid": self._bot_proc.pid if self._bot_proc and self._bot_proc.poll() is None else None,
                "bot_runtime": self._bot_runtime,
                "session_id": self._session_id,
                "run_id": self.run_id,
                "updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            }
            tmp = self._status_file.with_suffix(".tmp")
            tmp.write_text(json.dumps(payload), encoding="utf-8")
            tmp.replace(self._status_file)
        except Exception:
            pass

    def _flush_events(self) -> bool:
        """Kirim log+status+heartbeat. False bila token ditolak (401)."""
        try:
            result = self.panel.call401_as_none(
                "POST", "/api/agent3/events", {"logs": self._drain_logs(), "status": self._status_block()}
            )
        except Exception:
            return True
        if result is not None:
            self._write_status_file()
        return result is not None

    def flusher_loop(self) -> None:
        while not self._shutdown.is_set():
            if not self._flush_events():
                self.emit("Panel menolak token agent (401); menghentikan agent.")
                self._shutdown.set()
                return
            self._shutdown.wait(3)

    # -- subprocess helpers --------------------------------------------------
    def _run_stream(self, cmd: list[str], cwd: Path, timeout: float = 900) -> int:
        self.emit("$ " + " ".join(cmd))
        proc = subprocess.Popen(
            cmd,
            cwd=str(cwd),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
        )
        deadline = time.time() + timeout
        assert proc.stdout is not None
        for line in proc.stdout:
            self.emit(line.rstrip("\n"), "stdout")
            if time.time() > deadline:
                proc.kill()
                raise TimeoutError(f"Perintah timeout setelah {int(timeout)} detik: {' '.join(cmd[:2])}")
        return proc.wait()

    def _which(self, name: str) -> str | None:
        found = shutil.which(name)
        if found:
            return found
        if name == "npm":
            return shutil.which("npm.cmd")
        return None

    def _venv_python(self) -> Path:
        return self.project_dir / ".venv" / "Scripts" / "python.exe"

    def ensure_project_files(self) -> None:
        """Deploy dari storage panel: unduh manifest + semua file.

        File Manager website adalah satu-satunya sumber project
        (storage lokal panel, bukan GitHub). Setiap file diverifikasi
        SHA-256 terhadap manifest; hasil unduhan disusun di direktori
        staging lalu ditukar atomik ke direktori kerja, sehingga
        project yang terpotong di tengah jalan tidak pernah mengganti
        project lama yang masih utuh.
        """
        self.emit("Mengunduh manifest project dari panel...")
        manifest = self.panel.call("GET", "/api/agent3/project/manifest")
        files = manifest.get("files") or []
        total = int(manifest.get("total_bytes") or 0)
        if total > 1024 * 1024 * 1024:
            raise RuntimeError(f"Ukuran project ({total} byte) melebihi batas unduh agent (1 GB).")
        staging = self.project_dir.parent / f"{self.project_dir.name}.staging-{os.getpid()}"
        if staging.exists():
            shutil.rmtree(staging)
        staging.mkdir(parents=True)
        try:
            for entry in files:
                rel = str(entry.get("path") or "").replace("\\", "/")
                parts = [p for p in rel.split("/") if p not in ("", ".")]
                if not parts or ".." in parts or rel.startswith("/"):
                    raise RuntimeError(f"Path tidak aman dalam manifest: {rel}")
                dest = staging.joinpath(*parts)
                digest = self.panel.download("/".join(parts), dest)
                if entry.get("sha256") and digest != entry["sha256"]:
                    raise RuntimeError(f"Verifikasi SHA-256 gagal untuk {rel}; deployment dibatalkan.")
        except Exception:
            shutil.rmtree(staging, ignore_errors=True)
            raise
        if self.project_dir.exists():
            shutil.rmtree(self.project_dir)
        os.replace(staging, self.project_dir)
        self.emit(f"Project tersinkron dari panel ({len(files)} file terverifikasi).")

    def ensure_deps(self, runtime: str) -> None:
        if runtime == "node":
            if not (self.project_dir / "package.json").is_file():
                return
            if (self.project_dir / "node_modules").is_dir():
                self.emit("Dependencies Node.js sudah terpasang; melewati instalasi.")
                return
            npm = self._which("npm")
            if not npm:
                raise RuntimeError("npm tidak ditemukan di PATH runner.")
            self.emit("Installing dependencies (npm install)...")
            code = self._run_stream([npm, "install"], self.project_dir)
            if code != 0:
                raise RuntimeError(f"npm install gagal dengan exit code {code}.")
        else:
            venv_python = self._venv_python()
            if not venv_python.is_file():
                self.emit("Membuat virtual environment Python project...")
                code = self._run_stream(
                    [sys.executable, "-m", "venv", str(self.project_dir / ".venv")], self.project_dir
                )
                if code != 0:
                    raise RuntimeError(f"Pembuatan venv gagal dengan exit code {code}.")
            requirements = self.project_dir / "requirements.txt"
            if requirements.is_file():
                self.emit("Installing dependencies (pip)...")
                code = self._run_stream(
                    [str(venv_python), "-m", "pip", "install", "-r", str(requirements)], self.project_dir
                )
                if code != 0:
                    raise RuntimeError(f"pip install gagal dengan exit code {code}.")

    # -- bot lifecycle ---------------------------------------------------------
    def _reader(self, stream, name: str) -> None:
        try:
            for line in stream:
                self.emit(line.rstrip("\n"), name)
        except Exception:
            pass

    def bot_running(self) -> bool:
        return self._bot_proc is not None and self._bot_proc.poll() is None

    def start_bot(self, runtime: str, entry: Path) -> None:
        with self._bot_lock:
            if self.bot_running():
                self.emit("Bot sudah berjalan; instance kedua tidak dibuat.")
                self._bot_status = "running"
                return
            if runtime == "node":
                node = self._which("node")
                if not node:
                    raise RuntimeError("Node.js tidak ditemukan di PATH runner.")
                cmd = [node, str(entry)]
            else:
                python_exe = str(self._venv_python()) if self._venv_python().is_file() else sys.executable
                cmd = [python_exe, str(entry)]
            self.emit(f"Starting {runtime} application: {entry.name}")
            proc = subprocess.Popen(
                cmd,
                cwd=str(self.project_dir),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
            )
            self._bot_proc = proc
            self._bot_runtime = runtime
            self._bot_status = "running"
            self._bot_error = None
            self._bot_exit_code = None
            self._bot_started_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
            if proc.stdout:
                threading.Thread(target=self._reader, args=(proc.stdout, "stdout"), daemon=True).start()
            if proc.stderr:
                threading.Thread(target=self._reader, args=(proc.stderr, "stderr"), daemon=True).start()
            threading.Thread(target=self._watcher, args=(proc,), daemon=True).start()
            self.emit(f"Bot is running (pid {proc.pid}).")

    def _watcher(self, proc: subprocess.Popen) -> None:
        code = proc.wait()
        with self._bot_lock:
            if self._bot_proc is proc:
                self._bot_exit_code = code
                if self._bot_status == "running":
                    self._bot_status = "crashed" if code != 0 else "offline"
                    if code != 0:
                        self._bot_error = f"Bot berhenti dengan exit code {code}."
                self._bot_proc = None
        self.emit(f"Bot process exited with code {code}.")

    def stop_bot(self) -> None:
        with self._bot_lock:
            proc = self._bot_proc
            if proc is None or proc.poll() is not None:
                self._bot_status = "offline"
                return
            self._bot_status = "stopping"
            pid = proc.pid
        self.emit(f"Stopping bot process tree (pid {pid})...")
        try:
            subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True, timeout=20)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
        try:
            proc.wait(timeout=10)
        except Exception:
            pass
        with self._bot_lock:
            if self._bot_proc is proc:
                self._bot_proc = None
            self._bot_status = "offline"
            self._bot_started_at = None
        self.emit("Bot stopped.")

    # -- commands ---------------------------------------------------------------
    def handle_deploy(self) -> tuple[bool, str | None]:
        self.emit("Preparing project...")
        self.ensure_project_files()
        return True, None

    def handle_start(self, runtime_cfg: str, entry_cfg: str | None) -> tuple[bool, str | None]:
        self.handle_deploy()
        runtime, entry = detect_entry(self.project_dir, runtime_cfg, entry_cfg)
        if runtime is None or entry is None:
            return False, "Entry point bot tidak ditemukan. Periksa isi project (package.json/main.py) di File Manager."
        self.ensure_deps(runtime)
        self.start_bot(runtime, entry)
        return True, None

    def run_command(self, command: dict, config: dict) -> None:
        ctype = command.get("type")
        ok, error = True, None
        try:
            self.emit(f"Perintah diterima: {ctype}")
            if ctype == "deploy":
                ok, error = self.handle_deploy()
                if ok:
                    runtime, entry = detect_entry(
                        self.project_dir, config.get("runtime", "auto"), config.get("entry_point")
                    )
                    if runtime and entry:
                        self.ensure_deps(runtime)
            elif ctype == "start":
                ok, error = self.handle_start(config.get("runtime", "auto"), config.get("entry_point"))
            elif ctype == "restart":
                self.stop_bot()
                ok, error = self.handle_start(config.get("runtime", "auto"), config.get("entry_point"))
            elif ctype == "stop":
                self.stop_bot()
            else:
                ok, error = False, f"Perintah tidak dikenal: {ctype}"
        except Exception as exc:  # kegagalan perintah tidak boleh mematikan agent
            ok, error = False, f"{type(exc).__name__}: {exc}"
            self.emit(f"Perintah {ctype} gagal: {error}", "stderr")
        try:
            self.panel.call401_as_none(
                "POST",
                "/api/agent3/result",
                {"command_id": command.get("id"), "ok": ok, "error": error, "status": self._status_block()},
            )
        except Exception:
            pass
        self._flush_events()

    # -- main loop ----------------------------------------------------------------
    def request_shutdown(self, *_args) -> None:
        self._shutdown.set()

    def run(self) -> int:
        for sig_name in ("SIGTERM", "SIGINT"):
            sig = getattr(signal, sig_name, None)
            if sig is not None:
                try:
                    signal.signal(sig, self.request_shutdown)
                except Exception:
                    pass
        self.emit("Kocheng Runner starting...")
        registered = None
        for attempt in range(12):
            try:
                registered = self.panel.call(
                    "POST",
                    "/api/agent3/register",
                    {"hostname": socket.gethostname(), "run_id": self.run_id, "agent_version": AGENT_VERSION},
                )
                break
            except Exception as exc:
                self.emit(f"Registrasi agent gagal (percobaan {attempt + 1}): {exc}", "stderr")
                if self._shutdown.wait(5):
                    return 0
        if registered is None:
            self.emit("Registrasi agent gagal; agent berhenti.", "stderr")
            return 1
        config = (registered or {}).get("config") or {}
        self._session_id = (registered or {}).get("session_id")
        self.emit("Kocheng Runner connected.")
        flusher = threading.Thread(target=self.flusher_loop, daemon=True)
        flusher.start()
        backoff = 3
        while not self._shutdown.is_set():
            if self.stop_file.is_file():
                self.emit("Stop file detected; shutting down.")
                break
            try:
                result = self.panel.call401_as_none("GET", "/api/agent3/poll")
                backoff = 3
            except Exception as exc:
                self.emit(f"Poll ke panel gagal: {exc}", "stderr")
                result = False
                if self._shutdown.wait(backoff):
                    break
                backoff = min(30, backoff * 2)
                continue
            if result is None:
                self.emit("Token agent ditolak panel (401); agent berhenti.")
                break
            config = result.get("config") or config
            for command in result.get("commands") or []:
                self.run_command(command, config)
                if self._shutdown.is_set():
                    break
            if not self._auto_start_done and config.get("auto_start") and not self.bot_running():
                self._auto_start_done = True
                self.emit("Auto Start aktif: menjalankan bot...")
                ok, error = True, None
                try:
                    ok, error = self.handle_start(config.get("runtime", "auto"), config.get("entry_point"))
                except Exception as exc:
                    ok, error = False, f"{type(exc).__name__}: {exc}"
                if not ok:
                    self._bot_status = "error"
                    self._bot_error = error
                    self.emit(f"Auto Start gagal: {error}", "stderr")
            self._shutdown.wait(3)
        self.stop_bot()
        self._flush_events()
        return 0


def main(argv: list[str]) -> int:
    config_path = Path(argv[1]) if len(argv) > 1 else Path(r"C:\ProgramData\Kochengsdex\bot-agent\config.json")
    config = json.loads(config_path.read_text(encoding="utf-8-sig"))
    config.setdefault("config_dir", str(config_path.parent))
    runner = KochRunner(config)
    # PID file untuk deteksi instance ganda di sisi setup.ps1.
    pid_file = Path(config["config_dir"]) / "koch-runner.pid"
    try:
        pid_file.write_text(str(os.getpid()), encoding="utf-8")
    except OSError:
        pass
    return runner.run()


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
