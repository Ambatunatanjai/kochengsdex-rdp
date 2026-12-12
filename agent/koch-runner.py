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
import platform
import re
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timezone
from pathlib import Path

AGENT_VERSION = "1.11.1"
NODE_ENTRY_CANDIDATES = ("index.js", "server.js", "app.js", "main.js", "bot.js")
PYTHON_ENTRY_CANDIDATES = ("main.py", "app.py", "bot.py", "run.py")


def detect_entry(project_dir: Path, runtime_cfg: str, entry_cfg: str | None) -> tuple[str, Path] | tuple[None, None]:
    """Tentukan (runtime, entry_abs) dari isi project; (None, None) bila tak ada.

    Bila root tidak mengandung entry tetapi project hasil ekstraksi ZIP
    memiliki tepat SATU subfolder yang mengandungnya (pola umum ZIP
    berekstrak), deteksi dilakukan di subfolder tersebut.
    """
    result = _detect_entry_in(project_dir, runtime_cfg, entry_cfg)
    if result[1] is not None:
        return result
    if entry_cfg or not project_dir.is_dir():
        return result
    subdirs = [d for d in project_dir.iterdir() if d.is_dir() and d.name not in {"node_modules", ".venv", ".git"}]
    if len(subdirs) == 1:
        nested = _detect_entry_in(subdirs[0], runtime_cfg, None)
        if nested[1] is not None:
            return nested
    return result


def effective_project_dir(project_dir: Path, runtime_cfg: str, entry_cfg: str | None) -> Path:
    """Direktori aplikasi efektif (root atau subfolder tunggal berisi entry)."""
    _runtime, entry = detect_entry(project_dir, runtime_cfg, entry_cfg)
    if entry is None:
        return project_dir
    # Entry di subfolder: akar aplikasi mengikuti package.json/requirements
    # terdekat di atas entry (maksimal satu tingkat untuk pola ZIP).
    for parent in (entry.parent, entry.parent.parent):
        if (
            (parent / "package.json").is_file()
            or (parent / "requirements.txt").is_file()
            or (parent / "pyproject.toml").is_file()
        ):
            return parent
    return project_dir


def _detect_entry_in(
    project_dir: Path, runtime_cfg: str, entry_cfg: str | None
) -> tuple[str, Path] | tuple[None, None]:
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


class PanelHttpError(RuntimeError):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


def detect_package_manager(project_dir: Path) -> tuple[str, str | None]:
    """Pilih package manager dari lockfile yang tersedia."""
    for pm, lockfile in (
        ("pnpm", "pnpm-lock.yaml"),
        ("yarn", "yarn.lock"),
        ("npm", "package-lock.json"),
        ("npm", "npm-shrinkwrap.json"),
    ):
        if (project_dir / lockfile).is_file():
            return pm, lockfile
    return "npm", None


def package_start_script(project_dir: Path) -> str | None:
    pkg = project_dir / "package.json"
    if not pkg.is_file():
        return None
    try:
        data = json.loads(pkg.read_text(encoding="utf-8", errors="ignore"))
        script = (data.get("scripts") or {}).get("start")
        return script if isinstance(script, str) and script.strip() else None
    except (ValueError, OSError):
        return None


def package_named_script(project_dir: Path, name: str) -> str | None:
    pkg = project_dir / "package.json"
    if not pkg.is_file():
        return None
    try:
        data = json.loads(pkg.read_text(encoding="utf-8", errors="ignore"))
        script = (data.get("scripts") or {}).get(name)
        return script if isinstance(script, str) and script.strip() else None
    except (ValueError, OSError):
        return None


def parse_env_prefixed_command(script: str) -> tuple[dict[str, str], list[str]] | None:
    """Uraikan perintah start berprefiks env POSIX / cross-env.

    Contoh: "NODE_ENV=development node index.js" atau
    "cross-env NODE_ENV=production node server.js" →
    ({"NODE_ENV": "development"}, ["node", "index.js"]).
    Mengembalikan None bila script tidak berbentuk itu (perintah biasa
    lewat npm start tetap dipakai apa adanya).
    """
    try:
        tokens = shlex.split(script, posix=True)
    except ValueError:
        return None
    if not tokens:
        return None
    idx = 0
    used_cross_env = tokens[0] == "cross-env"
    if used_cross_env:
        idx = 1
    env: dict[str, str] = {}
    while idx < len(tokens):
        match = re.match(r"^([A-Za-z_][A-Za-z0-9_]*)=(.*)$", tokens[idx])
        if not match:
            break
        env[match.group(1)] = match.group(2)
        idx += 1
    rest = tokens[idx:]
    if not rest or rest[0] != "node":
        return None
    if not env and not used_cross_env:
        return None
    return env, rest


def _building_wheel_target(lines: list[str]) -> str | None:
    """Nama package yang sedang dibangun pip dari source (baris terakhir).

    Pada kegagalan build, pip mencetak "Building wheel for <nama> ..."
    sebelum error compiler; nama itulah penyebab sebenarnya — sering
    package turunan dari package yang diminta langsung.
    """
    target: str | None = None
    for raw in lines:
        match = re.match(r"Building wheel for (\S+)", str(raw).strip())
        if match:
            target = match.group(1)
    return target


def parse_requirement_line(line: str) -> tuple[str, str] | None:
    """Uraikan satu baris requirements.txt → (nama distribusi, spec mentah).

    Baris kosong/komentar/opsi pip (-r, --index-url, ...) dikembalikan
    None; pemanggil menangani -r secara rekursif. Komentar inline
    (didahului spasi) dibuang; extras [..], specifier versi, marker
    environment (; ...) dibuang dari nama distribusi.
    """
    raw = str(line or "").strip()
    if not raw or raw.startswith("#") or raw.startswith("-"):
        return None
    if " #" in raw:
        raw = raw.split(" #", 1)[0].strip()
    if "://" in raw or raw.startswith(("git+", "hg+", "svn+", "bzr+")):
        # URL/VCS requirement: nama dari fragmen egg= bila ada, selainnya
        # baris mentah dipakai pip apa adanya dengan nama kosong.
        match = re.search(r"[#&]egg=([A-Za-z0-9_.-]+)", raw)
        return ((match.group(1) if match else ""), raw)
    match = re.match(r"^([A-Za-z0-9][A-Za-z0-9._-]*[A-Za-z0-9]|[A-Za-z0-9])(\s*\[[^\]]*\])?", raw)
    if not match:
        return None
    return (match.group(1), raw)


def pyproject_dependency_names(project_dir: Path) -> list[str]:
    """Nama distribusi dari deklarasi dependencies pyproject/poetry.

    Kosong berarti project tidak mendeklarasikan dependency di sana —
    pemanggil tidak boleh mengarang daftar package.
    """
    path = project_dir / "pyproject.toml"
    try:
        import tomllib

        with open(path, "rb") as fh:
            data = tomllib.load(fh)
    except (OSError, ValueError, ModuleNotFoundError):
        return []
    specs: list[str] = []
    project = data.get("project") or {}
    if isinstance(project, dict):
        specs += [str(s) for s in (project.get("dependencies") or [])]
    poetry = ((data.get("tool") or {}).get("poetry") or {})
    poetry_deps = poetry.get("dependencies") if isinstance(poetry, dict) else None
    if isinstance(poetry_deps, dict):
        specs += [f"{name}" for name in poetry_deps.keys() if str(name).lower() != "python"]
    names: list[str] = []
    for spec in specs:
        parsed = parse_requirement_line(spec)
        if parsed is not None and parsed[0]:
            names.append(parsed[0])
    return names


def parse_requirements_file(path: Path, _seen: set[Path] | None = None, _depth: int = 0) -> list[tuple[str, str]]:
    """Semua requirement (nama, spec) dari file + include -r rekursif."""
    if _depth > 5:
        return []
    seen = _seen if _seen is not None else set()
    try:
        resolved = path.resolve()
    except OSError:
        resolved = path
    if resolved in seen:
        return []
    seen.add(resolved)
    try:
        lines = path.read_text(encoding="utf-8", errors="ignore").splitlines()
    except OSError:
        return []
    out: list[tuple[str, str]] = []
    for line in lines:
        stripped = line.strip()
        if stripped.startswith(("-r ", "--requirement ")):
            target = stripped.split(None, 1)[1].strip().strip('"').strip("'")
            included = Path(target)
            if not included.is_absolute():
                included = path.parent / included
            out += parse_requirements_file(included, seen, _depth + 1)
            continue
        parsed = parse_requirement_line(line)
        if parsed is not None:
            out.append(parsed)
    return out


_MSVC_CHECKED = False
_MSVC_AVAILABLE = False


def _has_windows_compiler() -> bool:
    """True bila C++ compiler tersedia untuk node-gyp di host ini.

    Di luar Windows selalu True (gcc/clang umumnya ada; jangan lewati
    rebuild native di Linux berdasarkan tebakan).
    """
    global _MSVC_CHECKED, _MSVC_AVAILABLE
    if not sys.platform.startswith("win"):
        return True
    if _MSVC_CHECKED:
        return _MSVC_AVAILABLE
    _MSVC_CHECKED = True
    if shutil.which("cl"):
        _MSVC_AVAILABLE = True
        return True
    vs_root = Path(r"C:\Program Files\Microsoft Visual Studio")
    try:
        _MSVC_AVAILABLE = vs_root.is_dir() and any(vs_root.iterdir())
    except OSError:
        _MSVC_AVAILABLE = False
    return _MSVC_AVAILABLE


def deps_manifest_hash(project_dir: Path, runtime: str) -> str:
    """Hash isi manifest dependency (package/lock atau requirements/pyproject)."""
    import hashlib

    digest = hashlib.sha256()
    if runtime == "node":
        names = ["package.json", "package-lock.json", "npm-shrinkwrap.json", "yarn.lock", "pnpm-lock.yaml"]
    else:
        names = ["requirements.txt", "pyproject.toml", "Pipfile"]
    for name in names:
        path = project_dir / name
        digest.update(name.encode())
        if path.is_file():
            digest.update(path.read_bytes())
    return digest.hexdigest()


# ---------------------------------------------------------------------------
# Progres instalasi dependency yang NYATA (bukan animasi/persentase palsu).
#
# npm/pip yang berjalan di pipe tidak men-stream daftar paket per paket,
# jadi progres diukur dari filesystem: jumlah paket top-level yang sudah
# terpasang dibandingkan total paket dari lockfile/manifest. Persentase
# hanya dihitung bila total diketahui; selain itu UI menampilkan jumlah
# paket terpasang tanpa persen dan ETA null ("Estimasi belum tersedia").
# ---------------------------------------------------------------------------

def _lockfile_total_packages(project_dir: Path, runtime: str) -> tuple[int | None, str | None]:
    """Total paket dari lockfile/manifest; (None, None) bila tak diketahui."""
    if runtime == "node":
        lock = project_dir / "package-lock.json"
        if not lock.is_file():
            lock = project_dir / "npm-shrinkwrap.json"
        if lock.is_file():
            try:
                data = json.loads(lock.read_text(encoding="utf-8", errors="ignore"))
                packages = data.get("packages") or {}
                # Total harus memakai basis yang SAMA dengan penghitung
                # terpasang (_installed_package_names: paket top-level di
                # node_modules). Menghitung semua kunci unik termasuk
                # nested membuat 'done == total' tercapai jauh sebelum
                # npm selesai (linking/bin/audit masih berjalan) — pola
                # persis screenshot "1475/1475 tetapi masih memasang".
                names: set[str] = set()
                for key in packages:
                    if not key or not key.startswith("node_modules/"):
                        continue
                    tail = key[len("node_modules/"):].strip("/")
                    if tail and "/node_modules/" not in tail:
                        names.add(tail)
                if names:
                    return len(names), "package-lock.json"
            except (ValueError, OSError):
                pass
        yarn = project_dir / "yarn.lock"
        if yarn.is_file():
            try:
                names = set()
                for line in yarn.read_text(encoding="utf-8", errors="ignore").splitlines():
                    if not line or line[0].isspace() or not line.rstrip().endswith(":"):
                        continue
                    header = line.rstrip().rstrip(":").strip().strip('"')
                    at = header.find("@", 1)
                    name = header[:at].strip() if at > 0 else ""
                    if name:
                        names.add(name)
                if names:
                    return len(names), "yarn.lock"
            except OSError:
                pass
        # pnpm-lock.yaml dan package.json langsung tidak mempunyai basis
        # hitung top-level yang dapat dibandingkan secara jujur dengan
        # isi node_modules (package.json hanya dependency langsung);
        # total tidak diketahui lebih baik daripada angka yang menyesatkan.
        return None, None
    # Python
    req = project_dir / "requirements.txt"
    if req.is_file():
        try:
            count = 0
            for raw in req.read_text(encoding="utf-8", errors="ignore").splitlines():
                line = raw.strip()
                if line and not line.startswith("#") and not line.startswith("-"):
                    count += 1
            if count:
                return count, "requirements.txt"
        except OSError:
            pass
        return None, None
    pyproject = project_dir / "pyproject.toml"
    if pyproject.is_file():
        try:
            import tomllib

            data = tomllib.loads(pyproject.read_text(encoding="utf-8", errors="ignore"))
            deps = ((data.get("project") or {}).get("dependencies")) or []
            extra = 0
            for group in ((data.get("project") or {}).get("optional-dependencies") or {}).values():
                extra += len(group or [])
            total = len(deps) + extra
            if total:
                return total, "pyproject.toml"
        except Exception:
            pass
    return None, None


_REGENERABLE_DIRS = {"node_modules", ".venv", "__pycache__", ".cache"}

# Direktori/file state runtime bot yang dihasilkan aplikasi saat berjalan
# (bukan bagian dari project di File Manager) dan harus dipertahankan
# melewati deploy: sesi WhatsApp/Baileys, auth state, database lokal.
_RUNTIME_STATE_DIRS = {
    ".wwebjs_auth",
    ".wwebjs_store",
    "auth_info",
    "auth_info_baileys",
    "session",
    "sessions",
    ".session",
    ".sessions",
}
_RUNTIME_STATE_SUFFIXES = (".db", ".sqlite", ".sqlite3")


def _is_runtime_state_path(rel_posix: str) -> bool:
    parts = [p for p in rel_posix.replace("\\", "/").split("/") if p and p != "."]
    if not parts or any(p.lower() in _REGENERABLE_DIRS for p in parts):
        return False
    if any(p.lower() in _RUNTIME_STATE_DIRS for p in parts):
        return True
    return parts[-1].lower().endswith(_RUNTIME_STATE_SUFFIXES)


def _installed_package_names(project_dir: Path, runtime: str) -> set[str]:
    """Nama paket top-level yang sudah terpasang di disk (snapshot nyata)."""
    names: set[str] = set()
    if runtime == "node":
        root = project_dir / "node_modules"
        if not root.is_dir():
            return names
        try:
            entries = list(root.iterdir())
        except OSError:
            return names
        for entry in entries:
            if entry.name in {".bin", ".package-lock.json"}:
                continue
            if entry.is_dir() and entry.name.startswith("@"):
                try:
                    for sub in entry.iterdir():
                        if sub.is_dir():
                            names.add(f"{entry.name}/{sub.name}")
                except OSError:
                    continue
            elif entry.is_dir():
                names.add(entry.name)
        return names
    # Python: venv site-packages (Windows: Lib, POSIX: lib/pythonX.Y)
    candidates = [
        project_dir / ".venv" / "Lib" / "site-packages",
        project_dir / ".venv" / "lib",
    ]
    site_packages: Path | None = None
    for candidate in candidates[:1]:
        if candidate.is_dir():
            site_packages = candidate
            break
    if site_packages is None and candidates[1].is_dir():
        for child in candidates[1].iterdir():
            if child.is_dir() and (child / "site-packages").is_dir():
                site_packages = child / "site-packages"
                break
    if site_packages is None:
        return names
    try:
        entries = list(site_packages.iterdir())
    except OSError:
        return names
    for entry in entries:
        if entry.name in {"__pycache__", "_distutils_hack"}:
            continue
        if entry.name.endswith(".dist-info"):
            names.add(entry.name[: -len(".dist-info")].rsplit("-", 1)[0])
        elif entry.is_dir():
            names.add(entry.name)
        elif entry.suffix == ".pth":
            continue
    return names


def _normalize_dist_name(name: str) -> str:
    return name.strip().lower().replace("_", "-").replace(".", "-")


def _expected_package_names(project_dir: Path, runtime: str) -> set[str] | None:
    """Nama paket yang diharapkan (basis hitung Python yang sebanding)."""
    names: set[str] = set()
    if runtime != "python":
        return None
    req = project_dir / "requirements.txt"
    if req.is_file():
        try:
            for raw in req.read_text(encoding="utf-8", errors="ignore").splitlines():
                line = raw.strip()
                if not line or line.startswith("#") or line.startswith("-"):
                    continue
                head = re.split(r"[\[<>=!~; \t]", line, maxsplit=1)[0]
                if head:
                    names.add(_normalize_dist_name(head))
        except OSError:
            pass
        return names or None
    pyproject = project_dir / "pyproject.toml"
    if pyproject.is_file():
        try:
            import tomllib

            data = tomllib.loads(pyproject.read_text(encoding="utf-8", errors="ignore"))
            deps = list(((data.get("project") or {}).get("dependencies")) or [])
            for group in ((data.get("project") or {}).get("optional-dependencies") or {}).values():
                deps += list(group or [])
            for dep in deps:
                head = re.split(r"[\[<>=!~; \t]", str(dep), maxsplit=1)[0]
                if head:
                    names.add(_normalize_dist_name(head))
        except Exception:
            pass
        return names or None
    return None


def _done_package_count(base: Path, runtime: str, expected: set[str] | None) -> int:
    installed = _installed_package_names(base, runtime)
    if expected:
        normalized = {_normalize_dist_name(n) for n in installed}
        return len(expected & normalized)
    return len(installed)


def _host_platform_arch() -> tuple[str, str]:
    """(os, arch) gaya npm untuk host ini: win32/linux/darwin + x64/arm64/ia32."""
    plat = sys.platform  # 'win32' | 'linux' | 'darwin'
    mach = platform.machine().lower()
    arch = {
        "amd64": "x64",
        "x86_64": "x64",
        "x64": "x64",
        "arm64": "arm64",
        "aarch64": "arm64",
        "i386": "ia32",
        "i686": "ia32",
        "ia32": "ia32",
    }.get(mach, mach)
    return plat, arch


def _meta_matches_platform(meta: dict) -> bool:
    """True bila entri lockfile/package.json berlaku untuk platform aktif.

    Paket binary lintas-platform (mis. @ffmpeg-installer/linux-arm64 di
    lockfile project Windows) mencantumkan os/cpu khusus; parent package
    memilih binary yang benar saat runtime. Paket seperti itu tidak boleh
    di-rebuild manual di platform lain — npm ci sendiri melewatkannya.
    """
    plat, arch = _host_platform_arch()
    for field, host in (("os", plat), ("cpu", arch)):
        vals = meta.get(field) if isinstance(meta, dict) else None
        if not vals:
            continue
        if isinstance(vals, str):
            vals = [vals]
        if f"!{host}" in vals:
            return False
        positives = [v for v in vals if not str(v).startswith("!")]
        if positives and host not in positives:
            return False
    return True


def engines_min_node_major(project_dir: Path) -> int | None:
    """Major Node minimum dari engines.node package.json (None bila tak ada)."""
    pkg = project_dir / "package.json"
    if not pkg.is_file():
        return None
    try:
        data = json.loads(pkg.read_text(encoding="utf-8", errors="ignore"))
    except (ValueError, OSError):
        return None
    spec = str(((data.get("engines") or {}).get("node")) or "")
    if not spec:
        return None
    minimums = [int(n) for n in re.findall(r">=\s*(\d+)", spec)]
    if not minimums:
        match = re.match(r"\s*[\^~v=]*\s*(\d+)", spec)
        if match:
            minimums = [int(match.group(1))]
    return max(minimums) if minimums else None


def parse_node_version(text: str) -> tuple[int, int, int] | None:
    match = re.search(r"v?(\d+)\.(\d+)\.(\d+)", text or "")
    if not match:
        return None
    return (int(match.group(1)), int(match.group(2)), int(match.group(3)))


def lockfile_in_sync(project_dir: Path) -> bool | None:
    """Periksa package.json vs lockfile npm; None bila tak dapat dinilai.

    npm ci menolak jalan bila lockfile dan manifest tidak sinkron
    (EUSAGE). Deteksi dini di Runner memungkinkan pemulihan terkontrol
    (regen lockfile saja) dengan pesan yang jelas, bukan kegagalan
    generik 'exit code 1' di tengah instalasi.
    """
    pkg = project_dir / "package.json"
    lock = project_dir / "package-lock.json"
    if not lock.is_file():
        lock = project_dir / "npm-shrinkwrap.json"
    if not pkg.is_file() or not lock.is_file():
        return None
    try:
        manifest = json.loads(pkg.read_text(encoding="utf-8", errors="ignore"))
        data = json.loads(lock.read_text(encoding="utf-8", errors="ignore"))
    except (ValueError, OSError):
        return None
    wanted: dict[str, str] = {}
    for field in ("dependencies", "devDependencies", "peerDependencies", "optionalDependencies"):
        for name, spec in (manifest.get(field) or {}).items():
            wanted[str(name)] = str(spec)
    packages = data.get("packages") or {}
    root = packages.get("") if isinstance(packages, dict) else None
    if isinstance(root, dict):
        locked: dict[str, str] = {}
        for field in ("dependencies", "devDependencies", "peerDependencies", "optionalDependencies"):
            for name, spec in (root.get(field) or {}).items():
                locked[str(name)] = str(spec)
        return wanted == locked
    legacy = data.get("dependencies") or {}
    if isinstance(legacy, dict) and legacy:
        return set(wanted).issubset(set(legacy.keys()))
    return None


def summarize_install_failure(lines: list[str]) -> str:
    """Ringkasan error fatal pertama dari output package manager.

    Panel/console tetap menyimpan output lengkap (streaming), tetapi
    pesan kegagalan untuk pengguna harus menunjuk baris penyebabnya —
    bukan sekadar 'gagal dengan exit code 1'.
    """
    germane: list[str] = []
    for raw in lines:
        line = str(raw).strip()
        if line.startswith("npm error"):
            germane.append(line)
    if not germane:
        # pip (Python): kegagalan fatal diawali "ERROR:" / berisi traceback akhir.
        # Baris "Building wheel for X" ikut diambil agar kegagalan build
        # package TURUNAN (mis. aiohttp dari aiogram 2.x) teratribusi ke
        # package yang benar-benar dikompilasi, bukan package langsungnya.
        for raw in lines:
            line = str(raw).strip()
            if line.startswith("ERROR:") or "error:" in line.lower() or line.startswith("Building wheel for"):
                germane.append(line)
    picked: list[str] = []
    for prefix in ("npm error code", "npm error path", "npm error command"):
        for line in germane:
            if (
                line.startswith(prefix)
                and not line.startswith("npm error command failed")
                and line not in picked
                and len(line) > len(prefix)
            ):
                picked.append(line)
                break
    markers = ("ERR!", "404", "Visual Studio", "Pre-built", "not installable", "EACCES", "ENOTFOUND", "ETIMEDOUT", "CERT_", "ENOENT", "cl.exe", "Failed building wheel", "subprocess-exited-with-error", "Could not find a version", "No matching distribution")
    for line in germane:
        if len(picked) >= 4:
            break
        if line in picked or line.startswith(("npm error command failed", "npm error A complete log")):
            continue
        if any(marker in line for marker in markers):
            picked.append(line)
    for line in germane:
        if len(picked) >= 4:
            break
        if line in picked or line.startswith(("npm error command failed", "npm error A complete log")):
            continue
        picked.append(line)
    text = " | ".join(picked)[:450]
    joined = "\n".join(lines)
    if "Pre-built binaries not installable" in joined:
        text += " | Prebuilt binary tidak tersedia untuk versi Node ini; periksa kompatibilitas versi Node."
    elif "404 Not Found on " in joined:
        text += " | Salah satu URL unduhan paket mengembalikan 404."
    elif "node-gyp" in joined and "Could not find any Python" in joined:
        text += " | Build native gagal: Python/Build Tools tidak tersedia untuk kompilasi dari source."
    return text or "output package manager tidak memuat baris error yang dikenal; lihat Console untuk output lengkap"


def deps_progress_payload(
    runtime: str,
    done: int,
    total: int | None,
    current_package: str | None,
    elapsed_s: float,
    status: str,
    exit_code: int | None = None,
    error: str | None = None,
) -> dict:
    """Payload progres jujur: persen hanya dari total nyata; cap 99 saat
    masih memasang (100% hanya dari status akhir sukses). ETA hanya dari
    laju aktual (elapsed/done × sisa), None bila belum bisa dihitung.
    Status 'interrupted' berarti proses berhenti sebelum package manager
    selesai (shutdown/sesi berakhir) — tidak pernah dilaporkan sukses."""
    eta_s: float | None = None
    if total is not None and done > total:
        done = total
    if status in {"preparing", "validating"}:
        # Fase di antara instalasi: persen nyata terakhir (cap 99), tanpa ETA karangan.
        percent = None if total is None else min(99, int(done * 100 / total)) if total else None
    elif status == "installing":
        if total is not None and done > 0 and total > done and elapsed_s > 0:
            eta_s = round(elapsed_s / done * (total - done))
        percent = None if total is None else min(99, int(done * 100 / total)) if total else None
    elif status == "success":
        percent = 100
        eta_s = 0
    else:  # failed/interrupted: persen nyata dari paket di disk, tidak pernah 100
        percent = None if total is None else min(99, int(done * 100 / total)) if total else None
    return {
        "runtime": runtime,
        "status": status,
        "done_packages": int(done),
        "total_packages": total,
        "percent": percent,
        "current_package": current_package,
        "elapsed_s": int(elapsed_s),
        "eta_s": eta_s,
        "exit_code": exit_code,
        "error": (str(error)[:500] if error else None),
    }


class PanelClient:
    def __init__(self, base_url: str, token: str, instance_id: str = ""):
        self.base = base_url.rstrip("/")
        self.token = token
        self.instance_id = instance_id or ""

    def call(self, method: str, path: str, payload: dict | None = None, timeout: float = 20):
        data = json.dumps(payload).encode("utf-8") if payload is not None else None
        request = urllib.request.Request(f"{self.base}{path}", data=data, method=method)
        request.add_header("X-Agent-Token", self.token)
        if self.instance_id:
            request.add_header("X-Agent-Instance-Id", self.instance_id)
        if data is not None:
            request.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                raw = response.read().decode("utf-8", "replace")
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as exc:
            snippet = ""
            try:
                snippet = exc.read().decode("utf-8", "replace")[:200]
            except Exception:
                pass
            raise PanelHttpError(exc.code, f"Panel HTTP {exc.code} pada {path}: {snippet}") from exc
        except urllib.error.URLError as exc:
            raise PanelHttpError(0, f"Koneksi panel gagal pada {path}: {exc.reason}") from exc

    def call401_as_none(self, method: str, path: str, payload: dict | None = None):
        try:
            return self.call(method, path, payload)
        except PanelHttpError as exc:
            if exc.status == 401:
                return None
            raise

    def download(self, path: str, dest: Path) -> str:
        """Unduh satu file project; kembalikan SHA-256 isi terunduh."""
        import hashlib
        from urllib.parse import quote

        request = urllib.request.Request(f"{self.base}/api/agent3/project/file?path={quote(path)}")
        request.add_header("X-Agent-Token", self.token)
        if self.instance_id:
            request.add_header("X-Agent-Instance-Id", self.instance_id)
        digest = hashlib.sha256()
        dest.parent.mkdir(parents=True, exist_ok=True)
        try:
            response_ctx = urllib.request.urlopen(request, timeout=300)
        except urllib.error.HTTPError as exc:
            raise PanelHttpError(exc.code, f"Panel HTTP {exc.code} saat mengunduh {path}.") from exc
        except urllib.error.URLError as exc:
            raise PanelHttpError(0, f"Koneksi panel gagal saat mengunduh {path}: {exc.reason}") from exc
        with response_ctx as response, dest.open("wb") as out:
            while True:
                chunk = response.read(256 * 1024)
                if not chunk:
                    break
                digest.update(chunk)
                out.write(chunk)
        return digest.hexdigest()

    def download_to(self, url_path: str, dest: Path, on_progress=None, should_abort=None) -> None:
        """Unduh satu arsip besar secara streaming dengan progres."""
        request = urllib.request.Request(f"{self.base}{url_path}")
        request.add_header("X-Agent-Token", self.token)
        if self.instance_id:
            request.add_header("X-Agent-Instance-Id", self.instance_id)
        dest.parent.mkdir(parents=True, exist_ok=True)
        try:
            response_ctx = urllib.request.urlopen(request, timeout=600)
        except urllib.error.HTTPError as exc:
            raise PanelHttpError(exc.code, f"Panel HTTP {exc.code} saat mengunduh {url_path}.") from exc
        except urllib.error.URLError as exc:
            raise PanelHttpError(0, f"Koneksi panel gagal saat mengunduh {url_path}: {exc.reason}") from exc
        done = 0
        with response_ctx as response, dest.open("wb") as out:
            total = int(response.headers.get("Content-Length") or 0) or None
            while True:
                if should_abort and should_abort():
                    raise RuntimeError("Transfer project dibatalkan (Stop/shutdown).")
                chunk = response.read(256 * 1024)
                if not chunk:
                    break
                out.write(chunk)
                done += len(chunk)
                if on_progress:
                    on_progress(done, total)


def _load_or_create_instance_id(config_dir: Path) -> str:
    """Instance id stabil per instalasi Runner di VM ini.

    Dibuat sekali lalu disimpan di config_dir; restart proses memakai id
    yang sama, jadi panel dapat membedakan "instance lama reconnect"
    dari "instance baru". Diatur sebelum PanelClient agar semua request
    (register/poll/events/download) membawa identitas yang sama.
    """
    path = config_dir / "instance-id"
    try:
        existing = path.read_text(encoding="utf-8").strip()
        if 8 <= len(existing) <= 64:
            return existing
    except OSError:
        pass
    new_id = uuid.uuid4().hex
    try:
        config_dir.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(new_id, encoding="utf-8")
        tmp.replace(path)
    except OSError:
        pass
    return new_id


def coerce_node_major(value) -> int | None:
    """Major Node.js dari config panel (20..25); None bila otomatis/tidak valid."""
    try:
        major = int(value) if value is not None else None
    except (TypeError, ValueError):
        return None
    return major if major in {20, 21, 22, 23, 24, 25} else None


def cpu_percent_from_samples(prev_ticks: int, cur_ticks: int, elapsed_s: float, cpu_count: int) -> float | None:
    """Persentase CPU (kapasitas total mesin) dari dua sampel waktu proses.

    Ticks adalah satuan 100ns (FILETIME Windows). Hasil dibulatkan 1
    desimal. Sampel mundur/0 → None.
    """
    if elapsed_s <= 0 or cpu_count <= 0:
        return None
    delta_s = (cur_ticks - prev_ticks) / 10_000_000.0
    if delta_s < 0:
        return None
    return round(min(100.0, delta_s / elapsed_s / cpu_count * 100.0), 1)


def _process_time_ticks(pid: int) -> int | None:
    """Kernel+user time proses (satuan 100ns) via GetProcessTimes, Windows."""
    if not sys.platform.startswith("win"):
        return None
    try:
        import ctypes

        class FILETIME(ctypes.Structure):
            _fields_ = [("dwLowDateTime", ctypes.c_ulong), ("dwHighDateTime", ctypes.c_ulong)]

        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return None
        try:
            creation, exit_t, kernel_t, user_t = FILETIME(), FILETIME(), FILETIME(), FILETIME()
            ok = kernel32.GetProcessTimes(
                handle, ctypes.byref(creation), ctypes.byref(exit_t), ctypes.byref(kernel_t), ctypes.byref(user_t)
            )
            if not ok:
                return None
            total = 0
            for ft in (kernel_t, user_t):
                total += (ft.dwHighDateTime << 32) | ft.dwLowDateTime
            return total
        finally:
            kernel32.CloseHandle(handle)
    except Exception:
        return None


class KochRunner:
    def __init__(self, config: dict):
        self.config = config
        self.instance_id = _load_or_create_instance_id(Path(config.get("config_dir") or "."))
        self.panel = PanelClient(config["panel_url"], config["token"], instance_id=self.instance_id)
        self._auth_fatal = False
        self._command_thread: threading.Thread | None = None
        self.project_dir = Path(config.get("project_dir") or r"C:\KochengsdexData\bot-project")
        self.repo_root = Path(config.get("repo_root") or "")
        self.run_id = str(config.get("run_id") or os.environ.get("GITHUB_RUN_ID") or "")
        self.stop_file = Path(config.get("config_dir") or ".") / "stop"
        self._log_lock = threading.Lock()
        self._log_queue: list[dict] = []
        self._shutdown = threading.Event()
        self._install_lock = threading.Lock()
        self._output_tail: list[str] = []
        self._node_version_cache: dict[str, str | None] = {}
        self._python_version_cache: dict[str, str | None] = {}
        self._node_selection_cache: dict[str, str | None] = {}
        self._bot_lock = threading.Lock()
        self._bot_proc: subprocess.Popen | None = None
        self._bot_status = "offline"
        self._bot_error: str | None = None
        self._bot_exit_code: int | None = None
        self._bot_started_at: str | None = None
        self._bot_runtime: str | None = None
        self._bot_output_tail: list[str] = []
        self._bot_reader_threads: list[threading.Thread] = []
        self._start_env_overrides: dict[str, str] = {}
        self._prestart_pending: bool = False
        self._preferred_node_major: int | None = None
        self._preferred_python_version: str | None = None
        self._cpu_sample: tuple[int, float, int] | None = None  # (pid, monotonic, ticks 100ns)
        self._stdin_lock = threading.Lock()
        self._session_id = None
        self._exit_reason = "shutdown"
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
            drained = self._log_queue[:200]
            # Sisanya tetap di antrean untuk flush berikutnya — membuang
            # baris di atas batas batch menghilangkan output bot persis
            # saat proses mati cepat dan menghasilkan banyak baris.
            self._log_queue = self._log_queue[200:]
            return drained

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
            "cpu_percent": self._cpu_percent(pid),
            "mem_mb": self._mem_mb(pid),
            "mem_percent": self._mem_percent(),
        }

    def _cpu_percent(self, pid: int | None) -> float | None:
        """CPU proses bot (%) dari delta waktu proses antar-sampel.

        Sampling mengikuti nhịp flush status (~3 dtk): baca kernel+user
        time proses lewat GetProcessTimes (Windows), hitung delta.
        Nilai pertama / proses baru / platform non-Windows → None
        (panel menampilkan "—", bukan angka palsu).
        """
        if not pid:
            self._cpu_sample = None
            return None
        ticks = _process_time_ticks(pid)
        now = time.monotonic()
        prev = self._cpu_sample
        self._cpu_sample = (pid, now, ticks) if ticks is not None else None
        if ticks is None or prev is None or prev[0] != pid:
            return None
        elapsed = now - prev[1]
        if elapsed <= 0:
            return None
        return cpu_percent_from_samples(prev[2], ticks, elapsed, os.cpu_count() or 1)

    def _mem_percent(self) -> float | None:
        """Persentase RAM mesin yang dipakai (untuk konteks metrik bot)."""
        if not sys.platform.startswith("win"):
            return None
        try:
            import ctypes

            class MEMORYSTATUSEX(ctypes.Structure):
                _fields_ = [
                    ("dwLength", ctypes.c_ulong),
                    ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong),
                    ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong),
                    ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong),
                    ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
                ]

            stat = MEMORYSTATUSEX()
            stat.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
            if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat)):
                return None
            if not stat.ullTotalPhys:
                return None
            used = stat.ullTotalPhys - stat.ullAvailPhys
            return round(used * 100.0 / stat.ullTotalPhys, 1)
        except Exception:
            return None

    def _write_status_file(self) -> None:
        """Status lokal untuk GUI Kocheng Runner (tanpa token)."""
        try:
            payload = {
                "version": AGENT_VERSION,
                "instance_id": self.instance_id,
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
                "POST",
                "/api/agent3/events",
                {"instance_id": self.instance_id, "logs": self._drain_logs(), "status": self._status_block()},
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
                self._auth_fatal = True
                self._shutdown.set()
                return
            self._shutdown.wait(3)

    # -- subprocess helpers --------------------------------------------------
    def _child_env(self) -> dict[str, str]:
        """Env proses anak: cache browser persisten di akar data sesi."""
        env = dict(os.environ)
        try:
            browser_root = self.project_dir.parent / "browser-cache"
            env["PUPPETEER_CACHE_DIR"] = str(browser_root / "puppeteer")
            env["PLAYWRIGHT_BROWSERS_PATH"] = str(browser_root / "playwright")
            env["PIP_CACHE_DIR"] = str(self.project_dir.parent / "pip-cache")
        except Exception:
            pass
        return env

    def _run_stream(self, cmd: list[str], cwd: Path, timeout: float = 900, on_proc=None, env=None) -> int:
        """Jalankan perintah dengan output streaming DAN deadline nyata.

        Deadline tidak boleh hanya diperiksa saat ada baris output: proses
        yang diam (mis. transfer menggantung tanpa output) harus tetap
        di-kill saat timeout tercapai. Reader dipindah ke thread dengan
        queue; loop utama menunggu dengan timeout singkat.
        """
        import queue as _queue

        self.emit("$ " + " ".join(cmd))
        self._output_tail = []
        proc = subprocess.Popen(
            cmd,
            cwd=str(cwd),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            env=env,
        )
        if on_proc is not None:
            try:
                on_proc(proc)
            except Exception:
                pass
        lines: _queue.Queue[str | None] = _queue.Queue()

        def _reader() -> None:
            try:
                assert proc.stdout is not None
                for line in proc.stdout:
                    lines.put(line)
            except Exception:
                pass
            finally:
                lines.put(None)

        threading.Thread(target=_reader, daemon=True).start()
        deadline = time.monotonic() + timeout
        while True:
            if self._shutdown.is_set():
                # Sesi berakhir/shutdown di tengah proses anak: jangan
                # biarkan anak yatim dan jangan laporkan seolah selesai.
                # Matikan pohon proses, lalu laporkan interrupted; status
                # akhir ditulis pemanggil dari exception ini.
                self._terminate_proc_tree(proc)
                raise InterruptedError(f"Proses dihentikan karena sesi berakhir/shutdown: {' '.join(map(str, cmd[:2]))}")
            if time.monotonic() > deadline:
                try:
                    proc.kill()
                except Exception:
                    pass
                try:
                    proc.wait(timeout=10)
                except Exception:
                    pass
                raise TimeoutError(f"Perintah timeout setelah {int(timeout)} detik: {' '.join(cmd[:2])}")
            try:
                item = lines.get(timeout=1)
            except _queue.Empty:
                if proc.poll() is not None:
                    # Proses selesai; reader akan mengirim None sebentar.
                    try:
                        item = lines.get(timeout=2)
                    except _queue.Empty:
                        break
                else:
                    continue
            if item is None:
                break
            clean = item.rstrip("\n")
            self._output_tail.append(clean)
            if len(self._output_tail) > 120:
                del self._output_tail[: len(self._output_tail) - 120]
            self.emit(clean, "stdout")
        return proc.wait(timeout=30)

    @staticmethod
    def _terminate_proc_tree(proc: subprocess.Popen) -> None:
        """Matikan proses anak beserta pohonnya (npm/pip di Windows)."""
        try:
            if proc.poll() is not None:
                return
        except Exception:
            return
        if sys.platform.startswith("win"):
            try:
                subprocess.run(
                    ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                    capture_output=True,
                    timeout=15,
                )
            except Exception:
                pass
        try:
            if proc.poll() is None:
                proc.kill()
        except Exception:
            pass
        try:
            proc.wait(timeout=10)
        except Exception:
            pass

    def _which(self, name: str) -> str | None:
        found = shutil.which(name)
        if found:
            return found
        if name == "npm":
            return shutil.which("npm.cmd")
        return None

    def _venv_python(self, base: Path | None = None) -> Path:
        return (base or self.project_dir) / ".venv" / "Scripts" / "python.exe"

    def _pip_cache_dir(self) -> Path:
        """Cache pip persisten sesi (ikut snapshot panel)."""
        cache = self.project_dir.parent / "pip-cache"
        try:
            cache.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
        return cache

    def _python_version_of(self, exe: str | Path) -> str | None:
        key = str(exe)
        if key in self._python_version_cache:
            return self._python_version_cache[key]
        version: str | None = None
        try:
            out = subprocess.run([key, "--version"], capture_output=True, text=True, timeout=20)
            parsed = parse_node_version((out.stdout or "") + (out.stderr or ""))
            if parsed is not None:
                version = f"{parsed[0]}.{parsed[1]}.{parsed[2]}"
        except Exception:
            version = None
        self._python_version_cache[key] = version
        return version

    def _validate_python_deps(
        self, venv_python: Path, dist_names: list[str], degraded: set[str]
    ) -> tuple[str | None, list[str]]:
        """Distribusi wajib harus benar-benar terpasang DAN bisa di-import.

        Nama modul import dicari dari metadata distribusi
        (packages_distributions: modul→distribusi), bukan diasumsikan
        sama dengan nama PyPI (Pillow→PIL, PyYAML→yaml, dst). Distribusi
        yang hilang/gagal import SELALU kegagalan — termasuk yang masuk
        daftar `degraded` (alasan degradasi dari fase instalasi dicantumkan
        pada pesan); degradasi tidak pernah mengubah package wajib
        menjadi opsional. Hasil `pip check` dilaporkan sebagai peringatan.
        """
        names = [n for n in dict.fromkeys(dist_names) if n]
        if not names:
            return None, []
        script = (
            "import json,subprocess,sys\n"
            "from importlib import metadata\n"
            "missing=[]; import_errors=[]\n"
            "try:\n"
            " dist_map=metadata.packages_distributions()\n"
            "except Exception:\n"
            " dist_map={}\n"
            "mods_by_dist={}\n"
            "for _mod,_dists in dist_map.items():\n"
            " for _d in _dists:\n"
            "  mods_by_dist.setdefault(str(_d).lower(),[]).append(_mod)\n"
            "for name in json.loads(sys.argv[1]):\n"
            " try:\n"
            "  metadata.version(name)\n"
            " except Exception:\n"
            "  missing.append(name); continue\n"
            " candidates=mods_by_dist.get(name.lower()) or [name.replace('-','_').replace('.','_')]\n"
            " ok=False; last=''\n"
            " for cand in candidates:\n"
            "  try:\n"
            "   __import__(cand); ok=True; break\n"
            "  except Exception as exc:\n"
            "   last=f'{cand}: {type(exc).__name__}: {exc}'\n"
            " if not ok:\n"
            "  import_errors.append(f'{name} ({last})')\n"
            "pip_lines=[]\n"
            "try:\n"
            " _r=subprocess.run([sys.executable,'-m','pip','check'],capture_output=True,text=True,timeout=60)\n"
            " pip_lines=[ln for ln in ((_r.stdout or '')+(_r.stderr or '')).splitlines() if ln.strip()]\n"
            " pip_ok=(_r.returncode==0)\n"
            "except Exception as _e:\n"
            " pip_lines=[f'pip check gagal dijalankan: {_e}']; pip_ok=False\n"
            "print('VALIDATION_JSON '+json.dumps({'missing':missing,'importErrors':import_errors,'pipCheckOk':pip_ok,'pipCheck':pip_lines[:8]}))\n"
        )
        script_path = Path(self.config.get("config_dir") or ".") / "validate-python-deps.py"
        try:
            script_path.parent.mkdir(parents=True, exist_ok=True)
            script_path.write_text(script, encoding="utf-8")
            out = subprocess.run(
                [str(venv_python), str(script_path), json.dumps(names)],
                capture_output=True,
                text=True,
                timeout=120,
            )
        except Exception as exc:
            return f"Validasi dependency Python gagal dijalankan: {exc}", []
        result_line = None
        for line in (out.stdout or "").splitlines():
            if line.startswith("VALIDATION_JSON "):
                result_line = line[len("VALIDATION_JSON "):]
        if result_line is None:
            snippet = ((out.stderr or "") + (out.stdout or "")).strip().splitlines()
            return "Validasi dependency Python tidak menghasilkan laporan: " + (
                snippet[-1][:300] if snippet else f"exit {out.returncode}"
            ), []
        try:
            report = json.loads(result_line)
        except ValueError:
            return "Laporan validasi dependency Python rusak.", []
        missing = [str(m) for m in (report.get("missing") or [])]
        import_errors = [str(m) for m in (report.get("importErrors") or [])]
        warnings: list[str] = []
        if not report.get("pipCheckOk", True):
            warnings += [f"pip check venv: {ln}" for ln in (report.get("pipCheck") or [])]
        hard_names = list(dict.fromkeys([*missing, *[e.split(" (", 1)[0] for e in import_errors]]))
        if hard_names:
            pyver = self._python_version_of(venv_python) or "?"
            reasons = []
            degraded_lower = {str(d).lower(): str(d) for d in degraded}
            for entry in import_errors:
                if entry.split(" (", 1)[0].lower() in degraded_lower:
                    reasons.append(entry)
            parts = [
                f"Dependency Python wajib gagal divalidasi di venv (Python {pyver}): "
                + ", ".join(sorted(hard_names)[:12])
            ]
            if reasons:
                parts.append("Penyebab import: " + "; ".join(reasons[:4])[:300])
            degraded_hits = [str(degraded[k]) for k in degraded if str(k).lower() in {h.lower() for h in hard_names}]
            if degraded_hits:
                parts.append("Penyebab instalasi: " + "; ".join(degraded_hits[:4])[:300])
            return " | ".join(parts), warnings
        return None, warnings

    def _fetch_manifest(self) -> dict:
        """Minta manifest dengan retry terbatas (timeout per percobaan)."""
        last_exc: Exception | None = None
        for attempt in range(3):
            try:
                return self.panel.call("GET", "/api/agent3/project/manifest", timeout=30)
            except PanelHttpError as exc:
                if exc.status == 401:
                    raise
                last_exc = exc
                self.emit(f"Permintaan manifest gagal (percobaan {attempt + 1}/3): {exc}", "stderr")
                if attempt < 2:
                    self._shutdown.wait(2 * (attempt + 1))
        raise RuntimeError(f"Manifest project tidak dapat diterima setelah 3 percobaan: {last_exc}")

    def ensure_project_files(self) -> None:
        """Deploy dari storage panel: manifest -> arsip -> verifikasi -> swap.

        File Manager website adalah satu-satunya sumber project
        (storage lokal panel, bukan GitHub — tidak ada git pull di jalur
        ini). Transfer utama memakai SATU arsip ZIP dari panel (bukan
        satu request HTTPS per file); bila endpoint arsip tidak ada
        (panel lama), fallback ke unduhan per file. Setiap file
        diverifikasi SHA-256 terhadap manifest; hasil disusun di
        staging lalu ditukar atomik, sehingga transfer terputus tidak
        pernah mengganti project lama yang masih utuh.
        """
        import hashlib
        import zipfile as _zipfile

        self.emit("Meminta manifest project...")
        started = time.monotonic()
        manifest = self._fetch_manifest()
        files = manifest.get("files") or []
        total = int(manifest.get("total_bytes") or 0)
        if total > 1024 * 1024 * 1024:
            raise RuntimeError(f"Ukuran project ({total} byte) melebihi batas unduh agent (1 GB).")
        version_id = str(manifest.get("version_id") or "")
        self.emit(
            f"Manifest diterima dalam {time.monotonic() - started:.1f} detik: {len(files)} file "
            f"({total / 1048576:.2f} MB)" + (f", versi project {version_id[:12]}" if version_id else "") + "."
        )
        self.emit("Menyiapkan direktori project...")
        staging = self.project_dir.parent / f"{self.project_dir.name}.staging-{os.getpid()}"
        if staging.exists():
            shutil.rmtree(staging)
        staging.mkdir(parents=True)
        try:
            transferred = False
            try:
                self.emit("Mengunduh arsip project dari panel...")
                zip_path = self.project_dir.parent / f"{self.project_dir.name}.zip-{os.getpid()}"
                last_pct = [-1]

                def _progress(done: int, total_bytes: int | None) -> None:
                    if total_bytes:
                        pct = int(done * 100 / total_bytes)
                        if pct // 10 != last_pct[0] // 10:
                            last_pct[0] = pct
                            self.emit(f"Transfer project: {pct}% ({done / 1048576:.1f}/{total_bytes / 1048576:.1f} MB)")

                for attempt in range(2):
                    try:
                        self.panel.download_to(
                            "/api/agent3/project/archive",
                            zip_path,
                            on_progress=_progress,
                            should_abort=lambda: self.stop_file.is_file() or self._shutdown.is_set(),
                        )
                        break
                    except PanelHttpError as exc:
                        if exc.status == 404 or attempt == 1 or not (exc.status == 0 or exc.status >= 500):
                            raise
                        self.emit(f"Unduhan arsip gagal (percobaan {attempt + 1}/2): {exc}; mencoba lagi...", "stderr")
                        self._shutdown.wait(3)
                self.emit("File project berhasil diterima.")
                self.emit("Mengekstrak arsip project...")
                with _zipfile.ZipFile(zip_path) as archive:
                    for info in archive.infolist():
                        arc = info.filename.replace("\\", "/")
                        parts = [p for p in arc.split("/") if p not in ("", ".")]
                        if ".." in parts or arc.startswith("/"):
                            raise RuntimeError(f"Arsip berisi path tidak aman: {info.filename}")
                    archive.extractall(staging)
                zip_path.unlink(missing_ok=True)
                self.emit("Memverifikasi file project...")
                for entry in files:
                    rel = str(entry.get("path") or "").replace("\\", "/")
                    parts = [p for p in rel.split("/") if p not in ("", ".")]
                    extracted = staging.joinpath(*parts)
                    if not extracted.is_file():
                        raise RuntimeError(f"File hilang setelah ekstraksi: {rel}")
                    digest = hashlib.sha256(extracted.read_bytes()).hexdigest()
                    if entry.get("sha256") and digest != entry["sha256"]:
                        raise RuntimeError(f"Verifikasi SHA-256 gagal untuk {rel}; deployment dibatalkan.")
                self.emit(f"Transfer file selesai: {len(files)} file terverifikasi.")
                transferred = True
            except PanelHttpError as exc:
                if exc.status != 404:
                    raise
                self.emit("Endpoint arsip panel belum tersedia; beralih ke unduhan per file.")
            if not transferred:
                for index, entry in enumerate(files, start=1):
                    rel = str(entry.get("path") or "").replace("\\", "/")
                    parts = [p for p in rel.split("/") if p not in ("", ".")]
                    if not parts or ".." in parts or rel.startswith("/"):
                        raise RuntimeError(f"Path tidak aman dalam manifest: {rel}")
                    if len(files) <= 50 or index % 25 == 0 or index == len(files):
                        pct = int(index * 100 / max(1, len(files)))
                        self.emit(f"Mengunduh file project {index}/{len(files)} ({pct}%): {'/'.join(parts)}")
                    dest = staging.joinpath(*parts)
                    digest = self.panel.download("/".join(parts), dest)
                    if entry.get("sha256") and digest != entry["sha256"]:
                        raise RuntimeError(f"Verifikasi SHA-256 gagal untuk {rel}; deployment dibatalkan.")
                self.emit("File project berhasil diterima.")
        except Exception:
            shutil.rmtree(staging, ignore_errors=True)
            raise
        # Pertahankan dependency terpasang (root dan subfolder aplikasi)
        # agar Start berikutnya tidak menginstal ulang tanpa kebutuhan;
        # kecocokan manifest diperiksa ensure_deps via state-hash.
        preserved: list[str] = []
        roots = [self.project_dir]
        if self.project_dir.is_dir():
            roots += [d for d in self.project_dir.iterdir() if d.is_dir() and d.name not in {"node_modules", ".venv"}]
        for old_base in roots:
            rel_base = old_base.relative_to(self.project_dir)
            for dirname in ("node_modules", ".venv"):
                carried = old_base / dirname
                target = staging / rel_base / dirname
                if carried.is_dir() and not target.exists():
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.move(str(carried), str(target))
                    preserved.append(str(rel_base / dirname).replace("\\", "/"))
        self._preserve_runtime_state(
            staging,
            {str(entry.get("path") or "").replace("\\", "/") for entry in files},
        )
        if self.project_dir.exists():
            shutil.rmtree(self.project_dir)
        os.replace(staging, self.project_dir)
        if preserved:
            self.emit(f"Dependency sesi ini dipertahankan: {', '.join(preserved)}.")
        self.emit(
            f"Project tersinkron dari panel ({len(files)} file terverifikasi) dalam {time.monotonic() - started:.1f} detik."
        )

    def _preserve_runtime_state(self, staging: Path, manifest_paths: set[str]) -> list[str]:
        """Pertahankan state runtime bot dari project lama ke staging baru.

        File yang ada di manifest panel selalu menang (versi File Manager
        yang dipakai). State yang hanya ada di disk VM — sesi WhatsApp,
        auth, database — dibawa agar deploy tidak menghapus login bot.
        File project biasa yang sudah dihapus dari File Manager TIDAK
        ikut dibawa. Mengembalikan daftar path relatif yang dipertahankan.
        """
        preserved: list[str] = []
        if not self.project_dir.is_dir():
            return preserved
        for root, dirs, filenames in os.walk(self.project_dir):
            dirs[:] = [d for d in dirs if d.lower() not in _REGENERABLE_DIRS]
            for name in filenames:
                source = Path(root) / name
                rel = source.relative_to(self.project_dir).as_posix()
                if rel in manifest_paths or not _is_runtime_state_path(rel):
                    continue
                target = staging.joinpath(*rel.split("/"))
                if target.exists():
                    continue
                try:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.move(str(source), str(target))
                    preserved.append(rel)
                except OSError as exc:
                    self.emit(f"State runtime {rel} gagal dipertahankan saat deploy: {exc}", "stderr")
        if preserved:
            shown = ", ".join(preserved[:10])
            extra = f" (+{len(preserved) - 10} lainnya)" if len(preserved) > 10 else ""
            self.emit(f"State runtime bot dipertahankan melewati deploy ({len(preserved)} file): {shown}{extra}")
        return preserved

    def _deps_state_file(self, runtime: str, base: Path | None = None) -> Path:
        base = base or self.project_dir
        if runtime == "node":
            return base / "node_modules" / ".koch-state.json"
        return base / ".venv" / ".koch-state.json"

    def _node_version_of(self, node_exe: str | None) -> str | None:
        if not node_exe:
            return None
        if node_exe in self._node_version_cache:
            return self._node_version_cache[node_exe]
        version: str | None = None
        try:
            out = subprocess.run([node_exe, "--version"], capture_output=True, text=True, timeout=20)
            parsed = parse_node_version(out.stdout or "")
            if parsed is not None:
                version = f"{parsed[0]}.{parsed[1]}.{parsed[2]}"
        except Exception:
            version = None
        self._node_version_cache[node_exe] = version
        return version

    def _toolcache_node_candidates(self) -> list[tuple[tuple[int, int, int], Path]]:
        """Node dari toolcache GitHub ((versi), node.exe), terurut naik."""
        candidates: list[tuple[tuple[int, int, int], Path]] = []
        roots: list[Path] = []
        tool_cache = (os.environ.get("RUNNER_TOOL_CACHE") or "").strip()
        if tool_cache:
            roots.append(Path(tool_cache) / "node")
        roots.append(Path(r"C:\hostedtoolcache\windows\node"))
        for root in roots:
            try:
                if not root.is_dir():
                    continue
                for version_dir in root.iterdir():
                    parsed = parse_node_version(version_dir.name)
                    if parsed is None:
                        continue
                    for exe in (version_dir / "x64" / ("node.exe" if sys.platform.startswith("win") else "node"),):
                        if exe.is_file():
                            candidates.append((parsed, exe))
            except OSError:
                continue
        candidates.sort(key=lambda item: item[0])
        return candidates

    def _select_node_executable(self, base: Path) -> str | None:
        """Node yang dipakai project ini, memenuhi engines bila tersedia.

        Runner GitHub menyediakan beberapa Node di toolcache tetapi PATH
        default bisa lebih lama dari yang diminta project (mis. engines
        >=22 sementara PATH masih Node 20) — prebuilt binary native
        (tfjs-node/sharp/canvas) lalu 404/fallback-compile dan seluruh
        npm ci gagal. Bila versi PATH tidak memenuhi minimum engines,
        pilih Node toolcache tertinggi yang memenuhi.
        """
        cache_key = f"{base}|{self._preferred_node_major or 'auto'}"
        if cache_key in self._node_selection_cache:
            return self._node_selection_cache[cache_key]
        selected = self._which("node")
        preferred = self._preferred_node_major
        if preferred is not None:
            # Pilihan eksplisit pengguna per bot menang atas engines/PATH.
            # Urutan: toolcache major yang sama → runtime tersimpan di
            # cache persisten → unduh sekali sesuai kebutuhan.
            exact = [
                (version, exe)
                for version, exe in self._toolcache_node_candidates()
                if version[0] == preferred
            ]
            if exact:
                selected = str(exact[-1][1])
                self._node_selection_cache[cache_key] = selected
                return selected
            downloaded = self._ensure_node_runtime(preferred)
            if downloaded:
                self._node_selection_cache[cache_key] = downloaded
                return downloaded
            self.emit(
                f"Node.js {preferred}.x yang dipilih belum tersedia di runner dan tidak dapat diunduh; "
                "menggunakan Node.js yang tersedia sebagai fallback.",
                "stderr",
            )
        minimum = engines_min_node_major(base)
        if minimum is not None:
            current = parse_node_version(self._node_version_of(selected) or "")
            if current is None or current[0] < minimum:
                satisfying = [
                    (version, exe)
                    for version, exe in self._toolcache_node_candidates()
                    if version[0] >= minimum
                ]
                if satisfying:
                    selected = str(satisfying[-1][1])
        self._node_selection_cache[cache_key] = selected
        return selected

    def _ensure_node_runtime(self, major: int) -> str | None:
        """Unduh Node.js major tertentu ke cache persisten sesi (Windows).

        Hanya dipanggil bila toolcache tidak punya major itu. Cache di
        KochengsdexData\\node-runtimes ikut snapshot panel, jadi versi yang
        sama tidak diunduh ulang antar-sesi. Mengembalikan path node.exe
        atau None bila unduhan/ekstraksi gagal.
        """
        if not sys.platform.startswith("win"):
            return None
        import urllib.request
        import zipfile

        cache_root = self.project_dir.parent / "node-runtimes"
        exe_name = "node.exe"
        try:
            if cache_root.is_dir():
                for candidate in sorted(cache_root.glob(f"node-v{major}.*-win-x64/{exe_name}")):
                    return str(candidate)
        except OSError:
            pass
        try:
            self.emit(f"Mengunduh Node.js {major}.x untuk bot (sekali per sesi runtime)...")
            with urllib.request.urlopen("https://nodejs.org/dist/index.json", timeout=30) as resp:
                index = json.loads(resp.read().decode("utf-8", errors="ignore"))
            version = None
            for entry in index:
                ver = str(entry.get("version") or "")
                parsed = parse_node_version(ver)
                if parsed is not None and parsed[0] == major and "win-x64" in (entry.get("files") or []):
                    version = ver.lstrip("v")
                    break
            if not version:
                return None
            zip_name = f"node-v{version}-win-x64.zip"
            url = f"https://nodejs.org/dist/v{version}/{zip_name}"
            cache_root.mkdir(parents=True, exist_ok=True)
            zip_path = cache_root / zip_name
            if not zip_path.is_file():
                tmp_zip = zip_path.with_suffix(".zip.tmp")
                with urllib.request.urlopen(url, timeout=300) as resp, open(tmp_zip, "wb") as fh:
                    shutil.copyfileobj(resp, fh, length=1024 * 256)
                tmp_zip.replace(zip_path)
            with zipfile.ZipFile(zip_path) as zf:
                zf.extractall(cache_root)
            exe = cache_root / f"node-v{version}-win-x64" / exe_name
            return str(exe) if exe.is_file() else None
        except Exception as exc:
            self.emit(f"Unduhan Node.js {major}.x gagal: {type(exc).__name__}: {exc}", "stderr")
            return None

    def _select_python_executable(self, base: Path) -> str:
        """Interpreter Python pilihan bot (toolcache), fallback bawaan.

        Versi pilihan hanya dicari di toolcache runner
        (Python/<major.minor>/x64) — tidak ada unduhan Python diam-diam.
        Bila tidak tersedia, istirahat ke interpreter runner dengan
        peringatan terbuka, bukan gagal diam-diam.
        """
        preferred = self._preferred_python_version
        if preferred:
            roots: list[Path] = []
            tool_cache = (os.environ.get("RUNNER_TOOL_CACHE") or "").strip()
            if tool_cache:
                roots.append(Path(tool_cache) / "Python")
            roots.append(Path(r"C:\hostedtoolcache\windows\Python"))
            exe_name = "python.exe" if sys.platform.startswith("win") else "python"
            arch_dir = "x64" if sys.platform.startswith("win") else "x64"
            for root in roots:
                try:
                    if not root.is_dir():
                        continue
                    for version_dir in sorted(root.iterdir()):
                        parsed = parse_node_version(version_dir.name)
                        if parsed is None:
                            continue
                        if f"{parsed[0]}.{parsed[1]}" != preferred:
                            continue
                        exe = version_dir / arch_dir / exe_name
                        if exe.is_file():
                            return str(exe)
                except OSError:
                    continue
            self.emit(
                f"Python {preferred} yang dipilih tidak tersedia di toolcache runner ini; "
                "menggunakan interpreter bawaan runner.",
                "stderr",
            )
        return sys.executable

    def _pm_for_node(self, node_exe: str | None, pm: str) -> str | None:
        """Executable package manager yang sebungkus dengan Node terpilih."""
        if node_exe:
            sibling = Path(node_exe).parent / (pm + ".cmd" if sys.platform.startswith("win") else pm)
            if sibling.is_file():
                return str(sibling)
            plain = Path(node_exe).parent / pm
            if plain.is_file():
                return str(plain)
        return self._pm_executable(pm)

    def _deps_state_matches(self, runtime: str, base: Path | None = None) -> bool:
        base = base or self.project_dir
        state_file = self._deps_state_file(runtime, base)
        if not state_file.is_file():
            return False
        try:
            data = json.loads(state_file.read_text(encoding="utf-8"))
            if data.get("hash") != deps_manifest_hash(base, runtime):
                return False
            if runtime == "node":
                # node_modules hasil Node lain (major berbeda) tidak boleh
                # dipakai ulang: ABI native bisa tidak cocok. State lama
                # tanpa versi Node dianggap tidak cocok (instalasi ulang
                # sekali) demi kebenaran.
                recorded = data.get("node_version")
                current = self._node_version_of(self._select_node_executable(base))
                if not recorded or recorded != current:
                    return False
            elif runtime == "python":
                # venv dari versi Python lain tidak boleh dipakai ulang
                # secara diam-diam (wheel/ABI native bisa tidak cocok).
                recorded_ver = data.get("python_version")
                venv_py = self._venv_python(base)
                current_ver = self._python_version_of(venv_py) if venv_py.is_file() else None
                if not recorded_ver or recorded_ver != current_ver:
                    return False
            return True
        except (ValueError, OSError):
            return False

    def _write_deps_state(self, runtime: str, base: Path | None = None) -> None:
        base = base or self.project_dir
        state_file = self._deps_state_file(runtime, base)
        try:
            state_file.parent.mkdir(parents=True, exist_ok=True)
            payload: dict = {"hash": deps_manifest_hash(base, runtime), "runtime": runtime}
            if runtime == "node":
                payload["node_version"] = self._node_version_of(self._select_node_executable(base))
                payload["platform"] = sys.platform
            elif runtime == "python":
                venv_py = self._venv_python(base)
                payload["python_version"] = self._python_version_of(venv_py) if venv_py.is_file() else None
                payload["platform"] = sys.platform
            state_file.write_text(json.dumps(payload), encoding="utf-8")
        except OSError:
            pass

    def _pm_executable(self, pm: str) -> str | None:
        return self._which(pm) or self._which(pm + ".cmd")

    def _emit_deps_progress(self, payload: dict) -> None:
        self.emit("[DEPS-PROGRESS] " + json.dumps(payload), "system")
        # Status lokal untuk setup.ps1: dipakai memutuskan grace period
        # sesi saat masa aktif habis di tengah instalasi. Best-effort.
        try:
            config_dir = Path(self.config.get("config_dir") or ".")
            status_path = config_dir / "deps-status.json"
            local = dict(payload)
            local["updated_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
            tmp = status_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(local), encoding="utf-8")
            tmp.replace(status_path)
        except Exception:
            pass

    def _newest_package_name(self, base: Path, runtime: str, new_names: list[str]) -> str | None:
        """Paket yang paling baru muncul di disk (mtime direktori terbesar).

        Menggantikan tebakan alfabetis lama yang menampilkan nama tak
        relevan (mis. 'nakano') sebagai paket yang sedang dipasang.
        """
        best: str | None = None
        best_mtime = -1.0
        for name in new_names:
            try:
                if runtime == "node":
                    candidate = base / "node_modules" / Path(*name.split("/"))
                else:
                    candidate = base / ".venv" / "Lib" / "site-packages" / name
                mtime = candidate.stat().st_mtime if candidate.exists() else 0.0
            except OSError:
                mtime = 0.0
            if mtime > best_mtime:
                best_mtime = mtime
                best = name
        return best

    def _npm_cache_dir(self) -> Path:
        """Cache npm persisten di akar data sesi (ikut snapshot panel).

        project_dir = C:\\KochengsdexData\\bot-project, jadi cache berada
        di C:\\KochengsdexData\\npm-cache — termasuk sumber persistent
        snapshot (bukan folder regenerable yang dibuang), sehingga
        pergantian runner tidak mengunduh ulang semua tarball.
        """
        cache = self.project_dir.parent / "npm-cache"
        try:
            cache.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
        return cache

    def _validate_node_deps(
        self, base: Path, node_exe: str | None, degraded: set[str] | None = None
    ) -> tuple[str | None, list[str]]:
        """Validasi dependency Node benar-benar dapat dipakai setelah instalasi.

        Memeriksa setiap dependency langsung: direktori + package.json ada
        di node_modules, dapat di-resolve, dan dapat dimuat sesuai
        formatnya — CommonJS lewat require(), ESM (termasuk top-level
        await, mis. mupdf) lewat dynamic import(). Kegagalan require()
        pada paket ESM bukan kegagalan instalasi.
        Paket yang script instalasinya gagal di fase rebuild masuk daftar
        `degraded`: kegagalan muatnya dilaporkan sebagai peringatan,
        bukan kegagalan total (instalasi paket lain tetap sah).
        Mengembalikan (error, warnings).
        """
        degraded = set(degraded or [])
        if not node_exe:
            return "Node.js tidak ditemukan untuk validasi dependency.", []
        try:
            manifest = json.loads((base / "package.json").read_text(encoding="utf-8", errors="ignore"))
        except (ValueError, OSError) as exc:
            return f"package.json tidak dapat dibaca untuk validasi: {exc}", []
        deps: list[str] = []
        for field in ("dependencies", "devDependencies"):
            deps += [str(k) for k in (manifest.get(field) or {}).keys()]
        # optionalDependencies dipisahkan: tidak terpasangnya paket
        # opsional (mis. binary platform lain) adalah peringatan, bukan
        # kegagalan — dan tidak boleh membuat validasi selalu gagal
        # sehingga instalasi terulang setiap Start.
        optional_deps: list[str] = [
            str(k)
            for k in (manifest.get("optionalDependencies") or {}).keys()
            if str(k) not in deps
        ]
        if not deps and not optional_deps:
            return None, []
        # Validasi mengikuti format paket: paket CommonJS di-require, paket
        # ESM (termasuk yang memakai top-level await, mis. mupdf) divalidasi
        # lewat dynamic import() — require() pada ESM graph ber-TLA
        # melempar ERR_REQUIRE_ASYNC_MODULE dan BUKAN kegagalan instalasi.
        script = (
            "const fs=require('fs'),path=require('path');\n"
            "const {pathToFileURL}=require('url');\n"
            "const base=process.argv[2]; const spec=JSON.parse(process.argv[3]);\n"
            "const {createRequire}=require('module'); const req=createRequire(path.join(base,'package.json'));\n"
            "const missing=[]; const loadErrors=[]; const softMissing=[]; const softLoadErrors=[];\n"
            "const all=[];\n"
            "for(const d of (spec.required||[])){all.push({dep:d,optional:false});}\n"
            "for(const d of (spec.optional||[])){all.push({dep:d,optional:true});}\n"
            "(async()=>{\n"
            " for(const item of all){const dep=item.dep; const dir=path.join(base,'node_modules',...dep.split('/'));\n"
            "  const miss=()=>{(item.optional?softMissing:missing).push(dep);};\n"
            "  if(!fs.existsSync(path.join(dir,'package.json'))){miss();continue;}\n"
            "  let entry=null; let restricted=false;\n"
            "  try{entry=req.resolve(dep);}catch(e){if(e.code==='ERR_PACKAGE_PATH_NOT_EXPORTED'){restricted=true;}else{miss();continue;}}\n"
            "  if(restricted){continue;}\n"
            "  const failLoad=(msg)=>{(item.optional?softLoadErrors:loadErrors).push(msg);};\n"
            "  try{req(dep);}catch(e){\n"
            "   if(e.code==='ERR_REQUIRE_ESM'||e.code==='ERR_REQUIRE_ASYNC_MODULE'){\n"
            "    try{await import(pathToFileURL(entry).href);}catch(e2){failLoad(dep+': '+(e2.code||'')+' '+String(e2.message||e2).split('\\n')[0]);}\n"
            "   }else{failLoad(dep+': '+(e.code||'')+' '+String(e.message||e).split('\\n')[0]);}\n"
            "  }\n"
            " }\n"
            " console.log('VALIDATION_JSON '+JSON.stringify({missing,loadErrors,softMissing,softLoadErrors}));\n"
            "})().catch(e=>{console.log('VALIDATION_JSON '+JSON.stringify({missing:[],loadErrors:['validator: '+String((e&&e.message)||e).split('\\n')[0]],softMissing:[],softLoadErrors:[]}));});\n"
        )
        script_path = Path(self.config.get("config_dir") or ".") / "validate-deps.js"
        try:
            script_path.parent.mkdir(parents=True, exist_ok=True)
            script_path.write_text(script, encoding="utf-8")
            out = subprocess.run(
                [
                    node_exe,
                    str(script_path),
                    str(base),
                    json.dumps({"required": deps, "optional": optional_deps}),
                ],
                cwd=str(base), capture_output=True, text=True, timeout=300,
            )
        except Exception as exc:
            return f"Validasi dependency gagal dijalankan: {exc}", []
        result_line = None
        for line in (out.stdout or "").splitlines():
            if line.startswith("VALIDATION_JSON "):
                result_line = line[len("VALIDATION_JSON "):]
        if result_line is None:
            snippet = ((out.stderr or "") + (out.stdout or "")).strip().splitlines()
            return "Validasi dependency tidak menghasilkan laporan: " + (snippet[-1][:300] if snippet else f"exit {out.returncode}"), []
        try:
            report = json.loads(result_line)
        except ValueError:
            return "Laporan validasi dependency rusak.", []
        missing = report.get("missing") or []
        load_errors = report.get("loadErrors") or []
        hard_load_errors = [e for e in load_errors if e.split(":", 1)[0] not in degraded]
        warnings = [e for e in load_errors if e.split(":", 1)[0] in degraded]
        # Dependency opsional yang tidak ada/gagal muat: peringatan saja.
        for name in report.get("softMissing") or []:
            warnings.append(f"opsional tidak terpasang di platform ini: {name}")
        warnings += list(report.get("softLoadErrors") or [])
        if missing:
            return "Dependency tidak ditemukan di node_modules setelah instalasi: " + ", ".join(missing[:12]), warnings
        if hard_load_errors:
            message = "Dependency gagal dimuat setelah instalasi: " + "; ".join(hard_load_errors[:6])
            native_hints = self._native_load_hints(base, node_exe, hard_load_errors)
            if native_hints:
                message += " | " + native_hints
            return message, warnings
        self.emit(f"Validasi dependency lolos ({len(deps)} dependency langsung dapat dimuat).")
        return None, warnings

    def _native_load_hints(self, base: Path, node_exe: str | None, load_errors: list[str]) -> str:
        """Petunjuk diagnostik untuk kegagalan modul native (ERR_DLOPEN_FAILED).

        Hanya untuk error yang berbau native (.node/ABI/DLL): sertakan
        versi Node aktif + ABI-nya, versi package terpasang, dan arah
        perbaikan yang benar — tanpa mengganti versi runtime pengguna
        secara diam-diam dan tanpa mengklaim DLL tertentu hilang.
        """
        native_markers = ("ERR_DLOPEN_FAILED", "NODE_MODULE_VERSION", ".node", "different Node.js version")
        hints: list[str] = []
        node_version = self._node_version_of(node_exe) if node_exe else None
        major = None
        if node_version:
            parsed = parse_node_version(node_version)
            major = parsed[0] if parsed else None
        abi_by_major = {16: 93, 18: 108, 20: 115, 21: 120, 22: 127, 23: 131, 24: 137, 25: 141}
        for entry in load_errors[:3]:
            if not any(marker in entry for marker in native_markers):
                continue
            dep = entry.split(":", 1)[0].strip()
            pkg_meta: dict = {}
            if dep:
                pkg_file = base.joinpath("node_modules", *dep.split("/"), "package.json")
                try:
                    pkg_meta = json.loads(pkg_file.read_text(encoding="utf-8", errors="ignore"))
                except (ValueError, OSError):
                    pkg_meta = {}
            version = str(pkg_meta.get("version") or "?")
            parts = [
                f"{dep}@{version}",
                f"Node aktif {node_version or '?'} (ABI {abi_by_major.get(major, '?') if major else '?'})",
            ]
            if dep.startswith("@tensorflow/tfjs-node"):
                parts.append(
                    "prebuild tfjs-node 4.x umumnya tersedia untuk Node 18/20/22; "
                    "pada Node 24/25 binary biasanya tidak tersedia (fallback kompilasi membutuhkan "
                    "C++ toolchain) — pilih Node.js 22 untuk bot ini atau perbarui package tfjs-node"
                )
            parts.append(
                "periksa binary .node sesuai platform/ABI dan Visual C++ Redistributable Windows"
            )
            hints.append("; ".join(parts))
        return " | ".join(hints)[:450]

    def _packages_with_install_scripts(self, base: Path) -> list[str]:
        """Nama paket top-level yang memiliki lifecycle install script."""
        lock = base / "package-lock.json"
        if not lock.is_file():
            lock = base / "npm-shrinkwrap.json"
        names: list[str] = []
        if lock.is_file():
            try:
                data = json.loads(lock.read_text(encoding="utf-8", errors="ignore"))
                seen_names: set[str] = set()
                for key, meta in (data.get("packages") or {}).items():
                    if not key.startswith("node_modules/") or not isinstance(meta, dict) or not meta.get("hasInstallScript"):
                        continue
                    # Hanya paket platform ini yang benar-benar terinstal.
                    # Lockfile memuat SEMUA varian binary lintas-platform
                    # (mis. @ffmpeg-installer/linux-arm64 pada project
                    # Windows); me-rebuild paket yang dilewati npm ci di
                    # platform ini hanya mencetak "rebuilt successfully"
                    # tanpa kerja nyata — dan tampak seperti instalasi
                    # mengulang tanpa selesai.
                    if not _meta_matches_platform(meta):
                        continue
                    pkg_dir = base.joinpath(*key.split("/"))
                    if not (pkg_dir / "package.json").is_file():
                        continue
                    # Semua tingkat tree: paket nested (node_modules/a/node_modules/b)
                    # yang script-nya dilewati fase 1 tetap harus di-rebuild walau
                    # namanya sudah muncul sebagai top-level — npm rebuild <nama>
                    # menangani instance bernama sama di seluruh tree.
                    tail = key.rsplit("node_modules/", 1)[-1].strip("/")
                    # Nama tidak valid tidak pernah masuk command builder:
                    # `npm rebuild <nama>` hanya menerima nama package
                    # bersih — tidak ada argumen "-" atau kosong liar.
                    if not tail or tail == "-" or any(ch.isspace() for ch in tail):
                        continue
                    # Paket yang berstatus optional di lockfile tidak
                    # di-rebuild: ketiadaannya adalah degradasi fitur
                    # opsional, bukan alasan instalasi diulang.
                    if meta.get("optional"):
                        continue
                    # Script node-gyp tanpa compiler C++ hanya menghasilkan
                    # kompilasi gagal berulang (kelas cpu-features). Lewati
                    # secara terbuka; validator tetap menilai paket sesuai
                    # sifat wajib/opsionalnya setelah instalasi.
                    try:
                        installed_meta = json.loads(
                            (pkg_dir / "package.json").read_text(encoding="utf-8", errors="ignore")
                        )
                    except (ValueError, OSError):
                        installed_meta = {}
                    scripts_map = installed_meta.get("scripts") or {}
                    if any("node-gyp" in str(v) for v in scripts_map.values()) and not _has_windows_compiler():
                        self.emit(
                            f"Melewati rebuild {tail}: script node-gyp membutuhkan C++ compiler "
                            "yang tidak tersedia di runner ini."
                        )
                        continue
                    if tail not in seen_names:
                        seen_names.add(tail)
                        names.append(tail)
                return names
            except (ValueError, OSError):
                pass
        # Fallback tanpa lockfile: pindai package.json top-level terpasang.
        root = base / "node_modules"
        try:
            entries = list(root.iterdir()) if root.is_dir() else []
        except OSError:
            return names
        for entry in entries:
            candidates = [entry] if not entry.name.startswith("@") else []
            if entry.name.startswith("@"):
                try:
                    candidates = [s for s in entry.iterdir() if s.is_dir()]
                except OSError:
                    candidates = []
            for cand in candidates:
                pkg_file = cand / "package.json"
                if not pkg_file.is_file():
                    continue
                try:
                    meta = json.loads(pkg_file.read_text(encoding="utf-8", errors="ignore"))
                except (ValueError, OSError):
                    continue
                if not _meta_matches_platform(meta):
                    continue
                scripts = meta.get("scripts") or {}
                if any("node-gyp" in str(v) for v in scripts.values()) and not _has_windows_compiler():
                    continue
                if any(k in scripts for k in ("preinstall", "install", "postinstall")):
                    names.append(cand.name if cand.parent == root else f"{cand.parent.name}/{cand.name}")
        return names

    def _emit_deps_final(
        self,
        runtime: str,
        base: Path,
        status: str,
        *,
        started: float,
        exit_code: int | None = None,
        error: str | None = None,
        current: str | None = None,
    ) -> None:
        total, _kind = _lockfile_total_packages(base, runtime)
        self._emit_deps_progress(
            deps_progress_payload(
                runtime,
                _done_package_count(base, runtime, _expected_package_names(base, runtime)),
                total,
                current,
                max(0.0, time.monotonic() - started),
                status,
                exit_code=exit_code,
                error=error,
            )
        )

    def _run_install_with_progress(
        self, cmd: list[str], base: Path, runtime: str, timeout: float = 1800, validator=None,
        defer_final_success: bool = False, env=None,
    ) -> int:
        """Jalankan installer sambil men-stream progres nyata ke panel.

        Total paket berasal dari lockfile pada basis hitung top-level;
        jumlah terpasang dihitung dari filesystem (node_modules /
        site-packages) oleh watcher thread selama installer berjalan.
        Payload dikirim sebagai baris sistem `[DEPS-PROGRESS] {...}`
        (maks 1×/1.5 dtk, hanya saat berubah atau tiap ≥3 dtk) sehingga
        console web bisa merender progress bar tanpa mengarang angka.
        Status akhir HANYA 'success' bila package manager keluar dengan
        exit code 0 tanpa exception; timeout/interupsi menghasilkan
        'failed'/'interrupted' dengan exit_code dan error yang jelas.
        Timeout default 1800 detik: instalasi besar (ribuan paket) pada
        runner dingin dapat melewati batas lama 900 detik.
        """
        total, total_kind = _lockfile_total_packages(base, runtime)
        expected = _expected_package_names(base, runtime)
        if total is not None:
            self.emit(f"Total paket terdeteksi dari {total_kind}: {total} paket.")
        else:
            self.emit("Total paket tidak diketahui dari lockfile/manifest; progres ditampilkan dari jumlah paket terpasang tanpa persentase.")
        initial = _installed_package_names(base, runtime)
        started = time.monotonic()
        self._emit_deps_progress(
            deps_progress_payload(runtime, _done_package_count(base, runtime, expected), total, None, 0, "installing")
        )
        holder: dict[str, subprocess.Popen] = {}

        def _on_proc(proc: subprocess.Popen) -> None:
            holder["proc"] = proc

        def _watch() -> None:
            seen = set(initial)
            last_current: str | None = None
            last_done = _done_package_count(base, runtime, expected)
            last_emit = time.monotonic()
            while not self._shutdown.is_set():
                proc = holder.get("proc")
                if proc is not None and proc.poll() is not None:
                    break
                names = _installed_package_names(base, runtime)
                new_names = sorted(names - seen)
                if new_names:
                    last_current = self._newest_package_name(base, runtime, new_names)
                    seen |= names
                done = _done_package_count(base, runtime, expected)
                now = time.monotonic()
                if done != last_done or now - last_emit >= 3:
                    current = None if (total is not None and done >= total) else last_current
                    self._emit_deps_progress(
                        deps_progress_payload(
                            runtime, done, total, current, now - started, "installing"
                        )
                    )
                    last_done = done
                    last_emit = now
                if self._shutdown.wait(1.5):
                    break

        watcher = threading.Thread(target=_watch, daemon=True)
        watcher.start()
        code: int | None = None
        failure: BaseException | None = None
        try:
            code = self._run_stream(cmd, base, timeout=timeout, on_proc=_on_proc, env=env)
        except BaseException as exc:  # timeout/interrupted dll: tetap laporkan akhir yang jujur
            failure = exc
        watcher.join(timeout=6)
        elapsed = time.monotonic() - started
        final_done = _done_package_count(base, runtime, expected)
        if failure is None and code == 0 and validator is not None:
            # Fase validating terpisah: sukses TIDAK dinyatakan sebelum
            # dependency terbukti dapat dimuat (bukan sekadar folder ada).
            self._emit_deps_progress(
                deps_progress_payload(runtime, final_done, total, None, elapsed, "validating")
            )
            try:
                validation_error = validator()
            except Exception as exc:  # validator tidak boleh meledak tanpa status
                validation_error = f"Validasi dependency gagal: {exc}"
            if validation_error:
                failure = RuntimeError(validation_error)
        if isinstance(failure, InterruptedError):
            status = "interrupted"
        elif failure is None and code == 0:
            status = "success"
        else:
            status = "failed"
        # Status terminal tidak pernah membawa "paket saat ini": nama paket
        # terakhir yang basi tidak boleh tampil seolah instalasi berjalan.
        final_current = None
        # defer_final_success: pemanggil menjalankan fase lanjutan
        # (rebuild script/validasi) dan menulis status akhir sendiri;
        # payload sukses di sini akan berbohong bila fase lanjutan belum
        # berjalan. Kegagalan tetap dilaporkan di sini.
        if not (defer_final_success and status == "success"):
            self._emit_deps_progress(
                deps_progress_payload(
                    runtime,
                    final_done,
                    total,
                    final_current,
                    elapsed,
                    status,
                    exit_code=int(code) if code is not None else None,
                    error=(
                        str(failure)
                        if failure is not None
                        else (summarize_install_failure(self._output_tail) if code not in (0, None) else None)
                    ),
                )
            )
        if failure is not None:
            raise failure
        assert code is not None
        return int(code)

    def ensure_deps(self, runtime: str, base_dir: Path | None = None) -> None:
        """Instal dependency hanya bila belum tersedia / manifest berubah.

        Satu instalasi pada satu waktu per proses Runner: command worker
        dan jalur auto-start tidak boleh menulis node_modules bersamaan.
        """
        if not self._install_lock.acquire(blocking=False):
            raise RuntimeError("Instalasi dependency sudah berjalan untuk project ini; tunggu selesai lalu coba lagi.")
        try:
            self._ensure_deps_inner(runtime, base_dir)
        finally:
            self._install_lock.release()

    def _ensure_deps_inner(self, runtime: str, base_dir: Path | None = None) -> None:
        base = base_dir or self.project_dir
        self.emit("Memeriksa dependency...")
        if runtime == "node":
            if not (base / "package.json").is_file():
                self.emit("package.json tidak ditemukan; melewati instalasi dependency Node.js.")
                return
            pm, lockfile = detect_package_manager(base)
            self.emit(f"package.json ditemukan. Package manager: {pm} ({lockfile or 'tanpa lockfile'}).")
            if (base / "node_modules").is_dir() and self._deps_state_matches("node", base):
                self.emit("Dependency sudah tersedia. Melewati instalasi module.")
                return
            self.emit("Dependency belum lengkap atau berubah. Memeriksa instalasi...")
            node_exe = self._select_node_executable(base)
            node_version = self._node_version_of(node_exe)
            min_major = engines_min_node_major(base)
            if node_exe:
                self.emit(
                    f"Node {node_version or '(versi tak terbaca)'} digunakan"
                    + (f" (package.json mensyaratkan >= {min_major})" if min_major else "")
                    + "."
                )
            pm_exe = self._pm_for_node(node_exe, pm)
            if pm == "pnpm" and not pm_exe:
                pm, pm_exe = "npm", self._pm_for_node(node_exe, "npm")
            if pm == "yarn" and not pm_exe:
                pm, pm_exe = "npm", self._pm_for_node(node_exe, "npm")
            if not pm_exe:
                raise RuntimeError(f"Package manager {pm} tidak ditemukan di PATH runner.")
            npm_flags: list[str] = []
            if pm == "npm":
                # Cache persisten sesi + reuse offline: tarball yang sudah
                # ada di cache tidak diunduh ulang; audit/fund dimatikan
                # agar tidak membuang waktu jaringan yang tidak relevan
                # dengan keberhasilan instalasi.
                npm_flags = [
                    "--prefer-offline",
                    "--no-audit",
                    "--no-fund",
                    "--cache",
                    str(self._npm_cache_dir()),
                    "--fetch-retries=3",
                    "--fetch-retry-mintimeout=5000",
                    "--fetch-retry-maxtimeout=60000",
                ]
            if pm == "npm" and lockfile and lockfile_in_sync(base) is False:
                # Pemulihan TERKONTROL untuk lockfile tidak selaras:
                # hanya package-lock.json yang diselaraskan dari
                # package.json (npm mempertahankan versi terkunci sebisa
                # mungkin), lalu npm ci berjalan seperti biasa. Lockfile
                # tidak pernah dihapus dan tidak ada fallback instalasi
                # buta.
                self.emit(
                    "package-lock.json tidak selaras dengan package.json. Menyelaraskan lockfile terlebih dahulu "
                    "(npm install --package-lock-only) sebelum npm ci..."
                )
                total_pre, _kind_pre = _lockfile_total_packages(base, "node")
                self._emit_deps_progress(
                    deps_progress_payload(
                        "node",
                        _done_package_count(base, "node", None),
                        total_pre,
                        "menyelaraskan package-lock.json",
                        0,
                        "preparing",
                    )
                )
                regen_cmd = [pm_exe, "install", "--package-lock-only", "--ignore-scripts"] + npm_flags
                try:
                    regen_code = self._run_stream(regen_cmd, base, timeout=900)
                except InterruptedError as exc:
                    self._emit_deps_final("node", base, "interrupted", started=time.monotonic(), error=str(exc))
                    raise
                except TimeoutError as exc:
                    msg = f"Penyelarasan package-lock.json timeout: {exc}"
                    self._emit_deps_final("node", base, "failed", started=time.monotonic(), error=msg)
                    raise RuntimeError(msg) from exc
                if regen_code != 0:
                    raise RuntimeError(
                        "Penyelarasan package-lock.json gagal dengan exit code "
                        f"{regen_code}: {summarize_install_failure(self._output_tail)}"
                    )
                self.emit("package-lock.json selaras kembali dengan package.json.")
            if pm == "npm" and lockfile:
                base_cmd = [pm_exe, "ci"]
                label = "npm ci"
            elif pm == "pnpm":
                base_cmd = [pm_exe, "install", "--prefer-offline"] + (["--frozen-lockfile"] if lockfile else [])
                label = "pnpm install"
            elif pm == "yarn":
                base_cmd = [pm_exe, "install"] + (["--frozen-lockfile"] if lockfile else [])
                label = "yarn install"
            else:
                base_cmd = [pm_exe, "install"]
                label = "npm install"
            # Instalasi dua fase:
            #  1) unduh & ekstrak semua paket TANPA menjalankan lifecycle
            #     script (--ignore-scripts). Satu script yang gagal total
            #     (mis. node-pre-gyp tfjs-node: prebuilt Windows tidak
            #     diterbitkan + butuh Visual Studio) tidak lagi membunuh
            #     seluruh npm ci.
            #  2) jalankan script instalasi per paket yang benar-benar
            #     membutuhkannya (lockfile hasInstallScript) melalui
            #     `rebuild <nama>`; kegagalan satu paket dicatat sebagai
            #     degradasi terbuka, bukan kegagalan total.
            # Toolcache registry menolak dua proses npm pada direktori
            # yang sama (lock _install_lock di ensure_deps).
            child_env = self._child_env()
            install_started = time.monotonic()
            self.emit(f"Menginstal dependency menggunakan {label} (fase 1/2: unduh paket)...")
            cmd = base_cmd + ["--ignore-scripts"] + (npm_flags if pm == "npm" else [])
            try:
                code = self._run_install_with_progress(
                    cmd, base, "node", defer_final_success=True, env=child_env
                )
            except InterruptedError as exc:
                self._emit_deps_final("node", base, "interrupted", started=install_started, error=str(exc))
                raise
            if code != 0:
                raise RuntimeError(
                    f"{label} gagal dengan exit code {code}: {summarize_install_failure(self._output_tail)}"
                )
            degraded: dict[str, str] = {}
            if pm in {"npm", "pnpm"}:
                script_packages = self._packages_with_install_scripts(base)
                self.emit(
                    f"Fase 2/2: menjalankan script instalasi untuk {len(script_packages)} paket..."
                    if script_packages
                    else "Fase 2/2: tidak ada paket yang membutuhkan script instalasi."
                )
                for name in script_packages:
                    self._emit_deps_progress(
                        deps_progress_payload(
                            "node",
                            _done_package_count(base, "node", None),
                            _lockfile_total_packages(base, "node")[0],
                            name,
                            time.monotonic() - install_started,
                            "installing",
                        )
                    )
                    rebuild_cmd = [pm_exe, "rebuild", name] + (npm_flags if pm == "npm" else [])
                    try:
                        rcode = self._run_stream(rebuild_cmd, base, timeout=900, env=child_env)
                    except InterruptedError as exc:
                        self._emit_deps_final(
                            "node", base, "interrupted", started=install_started, error=str(exc), current=name
                        )
                        raise
                    except TimeoutError as exc:
                        degraded[name] = f"{name}: timeout script instalasi ({exc})"
                        self.emit(f"Script instalasi {name} timeout; paket ditandai terdegradasi.", "stderr")
                        continue
                    except Exception as exc:  # proses gagal spawn dsb: degradasi, bukan status menggantung
                        degraded[name] = f"{name}: {type(exc).__name__}: {exc}"
                        self.emit(f"Script instalasi {name} gagal dijalankan; paket ditandai terdegradasi.", "stderr")
                        continue
                    if rcode != 0:
                        summary = summarize_install_failure(self._output_tail)
                        hint = ""
                        joined_tail = "\n".join(self._output_tail)
                        if "Visual Studio" in joined_tail or "Pre-built binaries not installable" in joined_tail:
                            hint = " (butuh Visual Studio Build Tools yang tidak tersedia di runner, atau prebuilt Windows tidak diterbitkan)"
                        degraded[name] = f"{name}: {summary}{hint}"
                        self.emit(f"Script instalasi {name} gagal (exit {rcode}); paket ditandai terdegradasi.", "stderr")
                # Script lifecycle project itu sendiri (install/prepare).
                try:
                    root_scripts = json.loads((base / "package.json").read_text(encoding="utf-8", errors="ignore")).get("scripts") or {}
                except (ValueError, OSError):
                    root_scripts = {}
                for script_name in ("preinstall", "install", "prepare"):
                    if script_name not in root_scripts:
                        continue
                    try:
                        rcode = self._run_stream([pm_exe, "run", script_name], base, timeout=900, env=child_env)
                    except InterruptedError as exc:
                        self._emit_deps_final(
                            "node", base, "interrupted", started=install_started, error=str(exc)
                        )
                        raise
                    except TimeoutError as exc:
                        degraded[f"<root> {script_name}"] = str(exc)
                        continue
                    except Exception as exc:
                        degraded[f"<root> {script_name}"] = f"{type(exc).__name__}: {exc}"
                        continue
                    if rcode != 0:
                        degraded[f"<root> {script_name}"] = summarize_install_failure(self._output_tail)
            elif pm == "yarn":
                self.emit("Package manager yarn: fase script per-paket dilewati (dukungan rebuild per-paket tidak tersedia).", "stderr")
            # Fase validasi: dependency harus benar-benar dapat dimuat.
            total_now, _kind_now = _lockfile_total_packages(base, "node")
            self._emit_deps_progress(
                deps_progress_payload(
                    "node",
                    _done_package_count(base, "node", None),
                    total_now,
                    None,
                    time.monotonic() - install_started,
                    "validating",
                )
            )
            validation_error, load_warnings = self._validate_node_deps(base, node_exe, set(degraded))
            warnings = list(degraded.values()) + load_warnings
            if validation_error:
                self._emit_deps_final(
                    "node", base, "failed", started=install_started, exit_code=0, error=validation_error
                )
                raise RuntimeError(validation_error)
            self._write_deps_state("node", base)
            warning_text = None
            if warnings:
                warning_text = "Dependency terdegradasi: " + "; ".join(warnings)[:420]
                self.emit(f"Instalasi selesai dengan {len(warnings)} peringatan degradasi: {warning_text}", "stderr")
            self._emit_deps_final(
                "node", base, "success", started=install_started, exit_code=0, error=warning_text
            )
            self.emit("Dependency berhasil diinstal dan tervalidasi.")
            return

        # Python
        selected_py = self._select_python_executable(base)
        self.emit(
            f"Memeriksa project Python... Python {self._python_version_of(selected_py) or sys.version.split()[0]} "
            f"({selected_py}) tersedia."
        )
        # Urutan deklarasi yang jelas: requirements.txt → requirements-dev.txt
        # (hanya bila requirements utama tidak ada) → pyproject.toml.
        requirements = base / "requirements.txt"
        if not requirements.is_file() and (base / "requirements-dev.txt").is_file():
            requirements = base / "requirements-dev.txt"
        pyproject = base / "pyproject.toml"
        if requirements.is_file():
            self.emit(f"{requirements.name} ditemukan.")
        elif pyproject.is_file():
            self.emit("pyproject.toml ditemukan.")
        self.emit("Memeriksa virtual environment...")
        venv_python = self._venv_python(base)
        created = False
        if venv_python.is_file() and self._preferred_python_version:
            # venv dari versi Python lain tidak dipakai ulang diam-diam:
            # wheel/native bisa tidak cocok. Buat ulang venv (regenerable,
            # di luar snapshot persisten) sebelum instalasi.
            existing_ver = self._python_version_of(venv_python) or ""
            existing_mm = ".".join(existing_ver.split(".")[:2])
            if existing_mm and existing_mm != self._preferred_python_version:
                self.emit(
                    f"Virtual environment memakai Python {existing_ver}; pilihan bot Python "
                    f"{self._preferred_python_version} — membuat ulang venv."
                )
                shutil.rmtree(base / ".venv", ignore_errors=True)
        if not venv_python.is_file():
            self.emit("Membuat virtual environment Python project...")
            code = self._run_stream(
                [self._select_python_executable(base), "-m", "venv", str(base / ".venv")], base
            )
            if code != 0:
                raise RuntimeError(f"Pembuatan venv gagal dengan exit code {code}.")
            created = True
        else:
            self.emit("Virtual environment sudah tersedia.")
        if not requirements.is_file() and not pyproject.is_file():
            if (base / "Pipfile").is_file():
                raise RuntimeError(
                    "Project menggunakan Pipfile tetapi tidak ada requirements.txt/pyproject.toml. "
                    "Tambahkan requirements.txt atau atur dependency di pyproject.toml."
                )
            self.emit("Tidak ada requirements.txt/pyproject.toml; melewati instalasi dependency.")
            return
        if not created and self._deps_state_matches("python", base):
            # State cocok bukan alasan melewatkan validasi import: jalankan
            # pemeriksaan venv yang sama agar modul hilang terdeteksi di
            # sini (dengan penyebab jelas), bukan sebagai crash bot nanti.
            if requirements.is_file():
                skip_names = [name for name, _raw in parse_requirements_file(requirements)]
            else:
                skip_names = pyproject_dependency_names(base)
            if skip_names:
                skip_error, _skip_warnings = self._validate_python_deps(venv_python, skip_names, {})
                if skip_error:
                    self._emit_deps_final("python", base, "failed", started=time.monotonic(),
                                          error=skip_error)
                    raise RuntimeError(skip_error)
            self.emit("Dependency sudah sesuai. Melewati instalasi ulang.")
            return
        self.emit("Dependency belum tersedia atau berubah. Menginstal dependency yang belum tersedia...")
        pip_cache = str(self._pip_cache_dir())
        base_pip = [str(venv_python), "-m", "pip", "--cache-dir", pip_cache]
        install_started = time.monotonic()
        if requirements.is_file():
            # Fase 1: wheel-only. Package dengan wheel kompatibel Python/OS/
            # arsitektur ini terpasang tanpa kompilasi apa pun (tidak ada
            # cl.exe yang disentuh bila tidak perlu).
            self.emit("Fase 1/2: menginstal wheel yang tersedia (--only-binary)...")
            total_now, _kind_now = _lockfile_total_packages(base, "python")
            self._emit_deps_progress(
                deps_progress_payload("python", _done_package_count(base, "python", None), total_now,
                                      "mengunduh wheel", 0, "installing")
            )
            binary_cmd = base_pip + ["install", "--only-binary=:all:", "-r", str(requirements)]
            try:
                binary_code = self._run_stream(binary_cmd, base, timeout=1200)
            except InterruptedError as exc:
                self._emit_deps_final("python", base, "interrupted", started=install_started, error=str(exc))
                raise
            except TimeoutError as exc:
                self._emit_deps_final("python", base, "failed", started=install_started,
                                      error=f"Instalasi wheel timeout: {exc}")
                raise RuntimeError(f"Instalasi wheel timeout: {exc}") from exc
            if binary_code == 0:
                # Exit code pip bukan bukti import berhasil: validasi dulu.
                req_names = [name for name, _raw in parse_requirements_file(requirements)]
                if not req_names:
                    self.emit(
                        "requirements tidak mendeklarasikan package apa pun; tidak ada validasi import yang dilakukan.",
                        "stderr",
                    )
                validation_error, load_warnings = self._validate_python_deps(venv_python, req_names, {})
                if validation_error:
                    self._emit_deps_final("python", base, "failed", started=install_started, exit_code=0,
                                          error=validation_error)
                    raise RuntimeError(validation_error)
                self._write_deps_state("python", base)
                warning_text = ("; ".join(load_warnings)[:420] if load_warnings else None)
                self._emit_deps_final("python", base, "success", started=install_started, exit_code=0,
                                      error=warning_text)
                self.emit("Dependency berhasil diinstal dan tervalidasi.")
                return
            # Fase 2: sebagian package tidak punya wheel. Instal satu per
            # satu dengan --prefer-binary: yang punya wheel tetap cepat;
            # yang hanya ada sdist diberi degradasi terbuka per package,
            # bukan menggagalkan seluruh instalasi dalam satu resolusi pip.
            self.emit(
                "Fase 2/2: sebagian package tidak memiliki wheel; menginstal per package (--prefer-binary)...",
                "stderr",
            )
            req_specs = parse_requirements_file(requirements)
            degraded: dict[str, str] = {}
            for dist_name, raw_spec in req_specs:
                label_pkg = dist_name or raw_spec[:60]
                self._emit_deps_progress(
                    deps_progress_payload("python", _done_package_count(base, "python", None), total_now,
                                          label_pkg, time.monotonic() - install_started, "installing")
                )
                # Wheel dulu per package (tanpa kompilasi); hanya bila tidak
                # ada wheel yang cocok, izinkan sdist dengan --prefer-binary.
                pkg_cmd = base_pip + ["install", "--only-binary=:all:", raw_spec]
                try:
                    pkg_code = self._run_stream(pkg_cmd, base, timeout=900)
                    if pkg_code != 0:
                        pkg_cmd = base_pip + ["install", "--prefer-binary", raw_spec]
                        pkg_code = self._run_stream(pkg_cmd, base, timeout=1200)
                except InterruptedError as exc:
                    self._emit_deps_final("python", base, "interrupted", started=install_started,
                                          error=str(exc), current=label_pkg)
                    raise
                except TimeoutError as exc:
                    degraded[dist_name or raw_spec] = f"{label_pkg}: timeout instalasi ({exc})"
                    continue
                if pkg_code != 0:
                    summary = summarize_install_failure(self._output_tail)
                    building = _building_wheel_target(self._output_tail)
                    if building and building.lower() not in label_pkg.lower():
                        pyver = self._python_version_of(venv_python) or "?"
                        degraded[dist_name or raw_spec] = (
                            f"{label_pkg}: gagal membangun {building} dari source: {summary} "
                            f"(wheel untuk Python {pyver}/Windows x64 tidak tersedia pada constraint saat ini; "
                            f"contoh: aiohttp 3.8.x dari aiogram 2.x tidak punya wheel cp312, "
                            f"sedangkan aiogram 3.x memakai aiohttp>=3.9 yang punya wheel)"
                        )
                    else:
                        degraded[dist_name or raw_spec] = f"{label_pkg}: {summary}"
                    self.emit(f"Package {label_pkg} gagal dipasang (exit {pkg_code}); ditandai terdegradasi.", "stderr")
            validation_error, load_warnings = self._validate_python_deps(
                venv_python, [name for name, _raw in req_specs], degraded
            )
            if validation_error:
                # Package wajib yang gagal TIDAK menjadi peringatan sukses:
                # instalasi gagal dan bot tidak dijalankan (handle_start
                # berhenti di sini).
                if degraded:
                    validation_error += " | Kegagalan instalasi: " + "; ".join(
                        degraded[k] for k in degraded if k.lower() in validation_error.lower()
                    )[:300]
                self._emit_deps_final("python", base, "failed", started=install_started, exit_code=0,
                                      error=validation_error)
                raise RuntimeError(validation_error)
            warnings = load_warnings
            self._write_deps_state("python", base)
            warning_text = None
            if warnings:
                warning_text = "Peringatan validasi: " + "; ".join(warnings)[:420]
                self.emit(f"Instalasi selesai dengan peringatan: {warning_text}", "stderr")
            self._emit_deps_final("python", base, "success", started=install_started, exit_code=0, error=warning_text)
            self.emit("Dependency berhasil diinstal dan tervalidasi.")
            return
        # pyproject.toml: satu instalasi project dengan preferensi binary.
        label = "pip install . (pyproject.toml)"
        cmd = base_pip + ["install", "--prefer-binary", "."]
        self.emit(f"Menginstal dependency menggunakan {label}...")
        code = self._run_install_with_progress(cmd, base, "python")
        if code != 0:
            pyver = self._python_version_of(venv_python) or "?"
            raise RuntimeError(
                f"{label} gagal dengan exit code {code} (Python {pyver}): "
                f"{summarize_install_failure(self._output_tail)}"
            )
        declared = pyproject_dependency_names(base)
        if not declared:
            self.emit(
                "pyproject.toml tidak mendeklarasikan dependencies; tidak ada daftar package yang dikarang runner.",
                "stderr",
            )
        validation_error, load_warnings = self._validate_python_deps(venv_python, declared, {})
        if validation_error:
            raise RuntimeError(validation_error)
        if load_warnings:
            self.emit("Peringatan validasi: " + "; ".join(load_warnings)[:300], "stderr")
        self._write_deps_state("python", base)
        self.emit("Dependency berhasil diinstal.")

    # -- bot lifecycle ---------------------------------------------------------
    def _reader(self, stream, name: str) -> None:
        # readline() eksplisit: iterasi `for line in stream` pada pipe
        # dapat menahan data di buffer internal reader saat proses mati
        # cepat, sehingga baris error terakhir hilang. Setiap baris yang
        # terbaca juga disimpan ke tail bot untuk ringkasan exit-code.
        try:
            while True:
                line = stream.readline()
                if not line:
                    break
                text = line.rstrip("\r\n")
                self._bot_output_tail.append(text)
                if len(self._bot_output_tail) > 120:
                    del self._bot_output_tail[: len(self._bot_output_tail) - 120]
                self.emit(text, name)
        except Exception:
            pass

    def _join_bot_readers(self, timeout: float = 5.0) -> None:
        """Tunggu thread reader menguras pipe sampai EOF (output terakhir
        tidak hilang hanya karena proses mati lebih dulu dari reader)."""
        deadline = time.monotonic() + timeout
        for thread in list(self._bot_reader_threads):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            thread.join(timeout=remaining)

    def _bot_tail_summary(self, max_lines: int = 6) -> str:
        """Baris output bot terakhir yang bermakna, untuk pesan exit code."""
        picked: list[str] = []
        for line in reversed(self._bot_output_tail):
            text = line.strip()
            if not text:
                continue
            picked.append(text)
            if len(picked) >= max_lines:
                break
        picked.reverse()
        return " | ".join(picked)[:450]

    def bot_running(self) -> bool:
        return self._bot_proc is not None and self._bot_proc.poll() is None

    def build_start_command(self, runtime_cfg: str, entry_cfg: str | None) -> tuple[str, list[str]]:
        """Tentukan perintah start. Node memakai scripts.start bila ada
        (dan entry point eksplisit dari konfigurasi selalu didahulukan);
        tanpa keduanya dan tanpa file entry standar, error yang jelas."""
        runtime, entry = detect_entry(self.project_dir, runtime_cfg, entry_cfg)
        if runtime is None:
            raise RuntimeError(
                "Project tidak dikenali sebagai Node.js/Python. Tambahkan package.json (Node.js) "
                "atau requirements.txt/main.py (Python) di File Manager, atau atur runtime di Konfigurasi."
            )
        if runtime == "node":
            base = effective_project_dir(self.project_dir, runtime_cfg, entry_cfg)
            node = self._select_node_executable(base)
            if not node:
                raise RuntimeError("Node.js tidak ditemukan di PATH runner.")
            self._start_env_overrides = {}
            self._prestart_pending = False
            start_script = package_start_script(base) if not entry_cfg else None
            if start_script:
                # Windows CMD tidak mengenal prefiks env POSIX
                # ("NODE_ENV=development node index.js" → 'NODE_ENV' is not
                # recognized ...). Bila script start berbentuk itu (atau
                # cross-env ... node ...) dan perintah intinya `node ...`,
                # jalankan node langsung dengan env yang sama sebagai
                # environment proses — perilaku NODE_ENV tidak berubah,
                # dan prestart tetap dijalankan handle_start sebelumnya.
                parsed = parse_env_prefixed_command(start_script)
                if parsed is not None and sys.platform.startswith("win"):
                    env_overrides, rest = parsed
                    self._start_env_overrides = env_overrides
                    if package_named_script(base, "prestart"):
                        self._prestart_pending = True
                    self.emit(
                        "Script start memakai prefiks environment POSIX yang tidak dikenali Windows CMD; "
                        f"menjalankan node langsung dengan environment {env_overrides} "
                        + ("setelah menjalankan prestart." if self._prestart_pending else ".")
                    )
                    return runtime, [node, *rest[1:]], base
                pm, _lock = detect_package_manager(base)
                pm_exe = self._pm_for_node(node, pm)
                if not pm_exe and pm != "npm":
                    pm, pm_exe = "npm", self._pm_for_node(node, "npm")
                if pm_exe:
                    self.emit(f"Script start ditemukan pada package.json; menggunakan '{pm} start'.")
                    return runtime, [pm_exe, "start"], base
                self.emit("Package manager untuk script start tidak ditemukan; menjalankan entry point langsung.")
            if entry is None:
                raise RuntimeError(
                    "Entry point Node.js tidak ditemukan (tidak ada scripts.start dan tidak ada index.js/server.js/app.js/main.js). "
                    "Tambahkan script start di package.json atau atur Entry point di halaman Konfigurasi."
                )
            return runtime, [node, str(entry)], base
        base = effective_project_dir(self.project_dir, runtime_cfg, entry_cfg)
        if entry is None:
            raise RuntimeError(
                "Entry point Python tidak ditemukan (tidak ada main.py/app.py/bot.py/run.py). "
                "Atur Entry point di halaman Konfigurasi Bot Manager."
            )
        python_exe = str(self._venv_python(base)) if self._venv_python(base).is_file() else self._select_python_executable(base)
        return runtime, [python_exe, str(entry)], base

    def start_bot(self, cmd: list[str], runtime: str, label: str, cwd: Path | None = None) -> None:
        with self._bot_lock:
            if self.bot_running():
                self.emit("Bot sudah berjalan; instance kedua tidak dibuat.")
                self._bot_status = "running"
                return
            work_dir = cwd or self.project_dir
            self.emit(f"Menjalankan bot: {label} (cwd={work_dir}) perintah: {' '.join(str(c) for c in cmd)}")
            child_env = self._child_env()
            child_env.update(self._start_env_overrides or {})
            try:
                proc = subprocess.Popen(
                    cmd,
                    cwd=str(work_dir),
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    bufsize=1,
                    env=child_env,
                )
            except OSError as exc:
                raise RuntimeError(
                    f"Gagal menjalankan bot (cwd={work_dir}, perintah={' '.join(str(c) for c in cmd)}): "
                    f"{type(exc).__name__}: {exc}"
                ) from exc
            self._bot_proc = proc
            self._bot_runtime = runtime
            self._bot_status = "running"
            self._bot_error = None
            self._bot_exit_code = None
            self._bot_output_tail = []
            self._bot_reader_threads = []
            self._bot_started_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
            if proc.stdout:
                reader = threading.Thread(target=self._reader, args=(proc.stdout, "stdout"), daemon=True)
                reader.start()
                self._bot_reader_threads.append(reader)
            if proc.stderr:
                reader = threading.Thread(target=self._reader, args=(proc.stderr, "stderr"), daemon=True)
                reader.start()
                self._bot_reader_threads.append(reader)
            threading.Thread(target=self._watcher, args=(proc,), daemon=True).start()
            self.emit(f"Bot berhasil berjalan (pid {proc.pid}).")

    def write_stdin(self, text: str) -> bool:
        """Tulis teks pengguna langsung ke stdin proses bot yang berjalan.

        Tanpa shell apa pun (tidak ada command injection): teks ditulis
        apa adanya ke pipe stdin child, diakhiri newline bila belum ada.
        Menampilkan input di Console lewat stream "user" agar pengguna
        melihat apa yang dikirimnya. False bila bot tidak berjalan.
        """
        text = str(text or "")
        if len(text) > 1000:
            text = text[:1000]
        with self._stdin_lock:
            with self._bot_lock:
                proc = self._bot_proc
            if proc is None or proc.poll() is not None or proc.stdin is None:
                self.emit("Input console tidak dikirim: bot tidak sedang berjalan.", "stderr")
                return False
            payload = text if text.endswith("\n") else text + "\n"
            try:
                proc.stdin.write(payload)
                proc.stdin.flush()
            except (BrokenPipeError, OSError, ValueError) as exc:
                self.emit(f"Input console gagal ditulis ke bot: {exc}", "stderr")
                return False
        for line in text.rstrip("\r\n").splitlines() or [text]:
            self.emit(f"> {line}", "user")
        return True

    def _watcher(self, proc: subprocess.Popen) -> None:
        code = proc.wait()
        # Kuras stdout/stderr dulu: baris error terakhir (stack trace)
        # harus masuk antrean log sebelum status exit dilaporkan.
        self._join_bot_readers(timeout=5.0)
        with self._bot_lock:
            if self._bot_proc is proc:
                self._bot_exit_code = code
                if self._bot_status == "running":
                    self._bot_status = "crashed" if code != 0 else "offline"
                    if code != 0:
                        tail = self._bot_tail_summary()
                        self._bot_error = (
                            f"Bot berhenti dengan exit code {code}: {tail}"
                            if tail
                            else f"Bot berhenti dengan exit code {code} tanpa output."
                        )
                self._bot_proc = None
        signal_note = f" (signal {-code})" if code < 0 else ""
        self.emit(f"Bot process exited with code {code}{signal_note}.")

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
        self.emit("Memulai proses Start...")
        self.emit("Memeriksa koneksi Kocheng Runner... Kocheng Runner online.")
        # Deploy selalu menjadi bagian Start: project terbaru dari
        # storage panel, lalu dependency diperiksa/diinstal seperlunya.
        # Kegagalan di sini dilempar sebagai exception agar run_command
        # mencatat penyebab aslinya (termasuk status HTTP panel).
        ok, error = self.handle_deploy()
        if not ok:
            return ok, error
        self.emit("Mendeteksi runtime...")
        runtime, cmd, base = self.build_start_command(runtime_cfg, entry_cfg)
        self.emit(f"Project {'Node.js' if runtime == 'node' else 'Python'} terdeteksi.")
        self.ensure_deps(runtime, base)
        if getattr(self, "_prestart_pending", False):
            # Start script di-transform dari bentuk POSIX-env (Windows):
            # jalankan prestart yang sama seperti yang npm lakukan,
            # sebelum bot dimulai. Kegagalannya dilaporkan dengan tail
            # output asli, bukan disembunyikan.
            self._prestart_pending = False
            pm_name, _lock = detect_package_manager(base)
            node_exe = self._select_node_executable(base)
            pm_exe = self._pm_for_node(node_exe, pm_name)
            if not pm_exe and pm_name != "npm":
                pm_exe = self._pm_for_node(node_exe, "npm")
            if not pm_exe:
                raise RuntimeError("Package manager tidak ditemukan untuk menjalankan script prestart.")
            self.emit("Menjalankan script prestart project...")
            pre_code = self._run_stream(
                [pm_exe, "run", "prestart"], base, timeout=900, env=self._child_env()
            )
            if pre_code != 0:
                raise RuntimeError(
                    f"Script prestart gagal dengan exit code {pre_code}: "
                    f"{summarize_install_failure(self._output_tail)}"
                )
        # Bangun ULANG perintah start setelah dependency dipastikan siap.
        # Khusus Python: build pertama mungkin menunjuk interpreter global
        # karena .venv belum ada; ensure_deps baru saja membuatnya dan
        # memasang package ke sana. Tanpa rebuild ini bot dijalankan
        # interpreter yang salah dan gagal "No module named ..." padahal
        # instalasi ke venv sebenarnya berhasil.
        runtime, cmd, base = self.build_start_command(runtime_cfg, entry_cfg)
        self._prestart_pending = False
        self.emit("Menjalankan bot...")
        self.start_bot(cmd, runtime, " ".join(cmd[:2]), cwd=base)
        # Verifikasi nyata: beri proses sesaat untuk crash awal (import
        # error, entry salah) sebelum menyatakan sukses ke panel. Tanpa
        # jeda ini result 'completed' dikirim lalu watcher menandai
        # crashed beberapa saat kemudian — UI sempat berbohong "berhasil".
        self._shutdown.wait(2)
        if not self.bot_running():
            # Proses mati cepat: pastikan reader sudah menguras pipe dan
            # output terakhir terkirim, lalu sertakan penyebab aslinya
            # pada pesan error (bukan sekadar "lihat Console").
            self._join_bot_readers(timeout=5.0)
            try:
                self._flush_events()
            except Exception:
                pass
            tail = self._bot_tail_summary()
            raise RuntimeError(
                f"Bot berhenti segera setelah dijalankan (exit code {self._bot_exit_code}"
                + (f"): {tail}" if tail else ") tanpa output dari bot (cwd dan perintah ada di baris Console sebelumnya).")
            )
        self.emit("Bot berhasil berjalan.")
        return True, None

    def run_command(self, command: dict, config: dict) -> None:
        self._preferred_node_major = coerce_node_major(config.get("node_version"))
        _py = str(config.get("python_version") or "")
        self._preferred_python_version = _py if _py in {"3.11", "3.12", "3.13", "3.14"} else None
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
                        self.ensure_deps(
                            runtime,
                            effective_project_dir(
                                self.project_dir, config.get("runtime", "auto"), config.get("entry_point")
                            ),
                        )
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

    def _command_worker(self, commands: list[dict], config: dict) -> None:
        """Eksekusi command yang sudah di-deliver panel secara sekuensial.

        Berjalan di thread tersendiri agar loop utama berhenti mem-poll
        command baru selama deploy/install berjalan: panel tidak menandai
        command berikutnya 'delivered' selagi Runner sibuk, dan heartbeat
        (flusher thread) tetap mengalir selama transfer panjang.
        """
        for command in commands:
            if self._shutdown.is_set():
                break
            self.run_command(command, config)

    def _command_busy(self) -> bool:
        thread = self._command_thread
        return thread is not None and thread.is_alive()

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
        short_instance = self.instance_id[:8] if self.instance_id else "-"
        self.emit(f"Kocheng Runner starting... (instance {short_instance}, pid {os.getpid()})")
        registered = None
        for attempt in range(12):
            try:
                registered = self.panel.call(
                    "POST",
                    "/api/agent3/register",
                    {
                        "hostname": socket.gethostname(),
                        "run_id": self.run_id,
                        "agent_version": AGENT_VERSION,
                        "instance_id": self.instance_id,
                    },
                )
                break
            except PanelHttpError as exc:
                if exc.status == 401:
                    # Token ditolak (sesi berakhir/dicabut): retry tidak
                    # akan pernah berhasil — keluar cepat dengan kode
                    # khusus agar supervisor me-backoff, bukan loop
                    # registrasi percobaan demi percobaan tanpa henti.
                    self.emit(
                        "Registrasi agent ditolak panel (401): token sesi tidak valid/berakhir; agent berhenti.",
                        "stderr",
                    )
                    self._auth_fatal = True
                    return 3
                self.emit(f"Registrasi agent gagal (percobaan {attempt + 1}): {exc}", "stderr")
                if self._shutdown.wait(5):
                    return 0
            except Exception as exc:
                self.emit(f"Registrasi agent gagal (percobaan {attempt + 1}): {exc}", "stderr")
                if self._shutdown.wait(5):
                    return 0
        if registered is None:
            self.emit("Registrasi agent gagal; agent berhenti.", "stderr")
            return 1
        config = (registered or {}).get("config") or {}
        self._session_id = (registered or {}).get("session_id")
        self.emit(f"Kocheng Runner connected. (instance {short_instance}, pid {os.getpid()})")
        flusher = threading.Thread(target=self.flusher_loop, daemon=True)
        flusher.start()
        backoff = 3
        while not self._shutdown.is_set():
            if self.stop_file.is_file():
                self._exit_reason = "stop file dari setup sesi"
                self.emit("Stop file detected; shutting down.")
                self._shutdown.set()
                break
            if self._command_busy():
                # Jangan ambil command baru (panel menandainya delivered
                # saat diambil) selagi worker mengeksekusi yang lama.
                # Heartbeat tetap hidup lewat flusher thread.
                self._shutdown.wait(3)
                continue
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
                self._exit_reason = "token agent ditolak panel (401)"
                self._auth_fatal = True
                self.emit("Token agent ditolak panel (401); agent berhenti.")
                self._shutdown.set()
                break
            config = result.get("config") or config
            self._preferred_node_major = coerce_node_major(config.get("node_version"))
            py_ver = str(config.get("python_version") or "")
            self._preferred_python_version = py_ver if py_ver in {"3.11", "3.12", "3.13", "3.14"} else None
            inputs_now = result.get("inputs") or []
            for console_input in inputs_now:
                self.write_stdin(str(console_input.get("text") or ""))
            if inputs_now:
                # Echo input harus sampai ke Console segera, tidak
                # menunggu siklus flush berikutnya.
                try:
                    self._flush_events()
                except Exception:
                    pass
            commands = result.get("commands") or []
            if commands and not self._command_busy():
                # Worker thread mengeksekusi berurutan; loop utama tidak
                # mem-poll command baru selagi sibuk (panel menandai
                # delivered hanya saat benar-benar diambil di sini).
                self._command_thread = threading.Thread(
                    target=self._command_worker, args=(list(commands), dict(config)), daemon=True
                )
                self._command_thread.start()
            elif commands:
                self.emit("Runner masih sibuk dengan perintah sebelumnya; command baru ditunda sampai worker selesai.", "stderr")
            if not self._auto_start_done and config.get("auto_start") and not self.bot_running() and not self._command_busy():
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
            # Saat bot berjalan, poll lebih rapat agar input console
            # sampai ke stdin bot dalam ~1 detik, bukan tertunda siklus
            # panjang. Saat idle tetap 3 detik hemat resource.
            self._shutdown.wait(1 if self.bot_running() else 3)
        self.emit(f"Kocheng Runner berhenti: {self._exit_reason}.")
        self.stop_bot()
        # Beri worker perintah berjalan kesempatan menutup diri secara
        # teratur: _run_stream yang melihat _shutdown akan mematikan
        # proses anak dan _run_install_with_progress mengirim payload
        # 'interrupted' terakhir sebelum proses ini keluar. Tanpa join
        # ini, thread daemon terpotong di tengah tulis node_modules dan
        # panel tidak pernah menerima status akhir.
        thread = self._command_thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=25)
        self._flush_events()
        # Kode 3 = auth fatal (token ditolak): supervisor menahan restart
        # jauh lebih lama daripada crash biasa agar tidak berputar cepat.
        return 3 if self._auth_fatal else 0


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        out = subprocess.run(
            ["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"],
            capture_output=True,
            text=True,
            timeout=10,
        ).stdout
        return str(pid) in out
    except Exception:
        return False


def main(argv: list[str]) -> int:
    config_path = Path(argv[1]) if len(argv) > 1 else Path(r"C:\ProgramData\Kochengsdex\bot-agent\config.json")
    config = json.loads(config_path.read_text(encoding="utf-8-sig"))
    config.setdefault("config_dir", str(config_path.parent))
    # Satu instance per sesi: instance lain yang masih hidup menolak start ini.
    pid_file = Path(config["config_dir"]) / "koch-runner.pid"
    try:
        existing = int(pid_file.read_text(encoding="utf-8").strip() or 0)
    except (OSError, ValueError):
        existing = 0
    if existing and existing != os.getpid() and _pid_alive(existing):
        print(f"Kocheng Runner lain sudah berjalan (pid {existing}); instance ini berhenti.")
        return 2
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
