#!/usr/bin/env python3
"""Self-healing guard for Spark's TV resident bootstrap bundle.

Protects ~/.local/share/r2d2-agent/tv-stage/bootstrap/{open.html,bootstrap.js,bundle.json}
against accidental deletion or corruption by maintaining an integrity-verified
mirror inside ~/.local/share/r2d2-agent/state/tv-bootstrap-backup/ and
automatically restoring or healing r2d2-agent.service when needed.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
from typing import Any, Callable

DEFAULT_BASE_DIR = Path.home() / ".local" / "share" / "r2d2-agent"
DEFAULT_STAGE_BOOTSTRAP_DIR = DEFAULT_BASE_DIR / "tv-stage" / "bootstrap"
DEFAULT_BACKUP_DIR = DEFAULT_BASE_DIR / "state" / "tv-bootstrap-backup"
DEFAULT_CTL_SOCKET = DEFAULT_BASE_DIR / "pair" / "pair.sock"
REQUIRED_FILES = ("open.html", "bootstrap.js", "bundle.json")


def _sha256_bytes(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _write_atomic(path: Path, data: bytes, mode: int = 0o600) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(path.parent, 0o700)
    tmp = path.with_name(f".{path.name}.tmp.{os.getpid()}")
    tmp.write_bytes(data)
    os.chmod(tmp, mode)
    tmp.replace(path)


def validate_bootstrap_dir(dir_path: Path) -> dict[str, Any]:
    """Validate that open.html, bootstrap.js, and bundle.json are present and mutually consistent."""
    d = Path(dir_path)
    if not d.is_dir():
        return {"ok": False, "error": "dir_missing"}
    raw_map: dict[str, bytes] = {}
    hashes: dict[str, str] = {}
    for name in REQUIRED_FILES:
        p = d / name
        if not p.is_file():
            return {"ok": False, "error": f"missing_{name}"}
        raw = p.read_bytes()
        if not raw:
            return {"ok": False, "error": f"empty_{name}"}
        raw_map[name] = raw
        hashes[name] = _sha256_bytes(raw)

    html_text = raw_map["open.html"].decode("utf-8", errors="replace")
    if "bootstrap-package.json" not in html_text or "bootstrap.js" not in html_text:
        return {"ok": False, "error": "invalid_open_html"}

    try:
        bundle = json.loads(raw_map["bundle.json"].decode("utf-8"))
    except Exception:
        return {"ok": False, "error": "invalid_bundle_json"}

    files = bundle.get("files") if isinstance(bundle, dict) else None
    if not isinstance(files, list) or not files:
        return {"ok": False, "error": "empty_bundle_files"}

    ra_sha = None
    for item in files:
        if not isinstance(item, dict):
            return {"ok": False, "error": "invalid_bundle_entry"}
        item_path = item.get("path")
        b64 = item.get("base64")
        if not isinstance(item_path, str) or not item_path or not isinstance(b64, str):
            return {"ok": False, "error": "invalid_bundle_entry_fields"}
        try:
            decoded = base64.b64decode(b64, validate=True)
        except Exception:
            return {"ok": False, "error": f"invalid_base64:{os.path.basename(item_path)}"}
        computed = _sha256_bytes(decoded)
        declared = item.get("sha256")
        if isinstance(declared, str) and declared and declared != computed:
            return {"ok": False, "error": f"sha_mismatch:{os.path.basename(item_path)}"}
        if item_path.endswith("/resident_activate.js"):
            ra_sha = computed

    if not ra_sha:
        return {"ok": False, "error": "missing_resident_activate_in_bundle"}

    bjs_text = raw_map["bootstrap.js"].decode("utf-8", errors="replace")
    m = re.search(r"diskSha\s*===\s*'([0-9a-f]{64})'", bjs_text)
    if not m:
        return {"ok": False, "error": "missing_disk_sha_in_bootstrap_js"}
    if m.group(1) != ra_sha:
        return {"ok": False, "error": "disk_sha_mismatch"}

    return {
        "ok": True,
        "raSha": ra_sha,
        "fileCount": len(files),
        "hashes": hashes,
    }


def _copy_bootstrap_dir(src: Path, dst: Path, validation: dict[str, Any]) -> None:
    dst.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(dst, 0o700)
    for name in REQUIRED_FILES:
        _write_atomic(dst / name, (src / name).read_bytes(), mode=0o600)
    manifest = {
        "schema": 1,
        "raSha": validation["raSha"],
        "fileCount": validation["fileCount"],
        "hashes": validation["hashes"],
    }
    _write_atomic(
        dst / "manifest.json",
        (json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode("utf-8"),
        mode=0o600,
    )


def sync_or_restore_bootstrap(
    stage_dir: Path = DEFAULT_STAGE_BOOTSTRAP_DIR,
    backup_dir: Path = DEFAULT_BACKUP_DIR,
) -> dict[str, Any]:
    """Ensure stage_dir and backup_dir both hold a valid TV bootstrap bundle."""
    sdir = Path(stage_dir)
    bdir = Path(backup_dir)
    stage_v = validate_bootstrap_dir(sdir)
    backup_v = validate_bootstrap_dir(bdir)

    if stage_v["ok"] and backup_v["ok"]:
        if stage_v["hashes"] == backup_v["hashes"]:
            return {
                "ok": True,
                "status": "ok",
                "restored": False,
                "raSha": stage_v["raSha"],
                "fileCount": stage_v["fileCount"],
            }
        _copy_bootstrap_dir(sdir, bdir, stage_v)
        return {
            "ok": True,
            "status": "backup_updated",
            "restored": False,
            "raSha": stage_v["raSha"],
            "fileCount": stage_v["fileCount"],
        }

    if not stage_v["ok"] and backup_v["ok"]:
        _copy_bootstrap_dir(bdir, sdir, backup_v)
        recheck = validate_bootstrap_dir(sdir)
        if not recheck["ok"]:
            return {
                "ok": False,
                "status": "restore_verification_failed",
                "restored": False,
                "stageError": stage_v.get("error"),
                "recheckError": recheck.get("error"),
            }
        return {
            "ok": True,
            "status": "restored_from_backup",
            "restored": True,
            "previousStageError": stage_v.get("error"),
            "raSha": recheck["raSha"],
            "fileCount": recheck["fileCount"],
        }

    if stage_v["ok"] and not backup_v["ok"]:
        _copy_bootstrap_dir(sdir, bdir, stage_v)
        return {
            "ok": True,
            "status": "backup_initialized",
            "restored": False,
            "raSha": stage_v["raSha"],
            "fileCount": stage_v["fileCount"],
        }

    return {
        "ok": False,
        "status": "missing_both",
        "restored": False,
        "stageError": stage_v.get("error"),
        "backupError": backup_v.get("error"),
    }


def read_agent_status(socket_path: Path = DEFAULT_CTL_SOCKET, timeout: float = 3.0) -> dict[str, Any] | None:
    p = Path(socket_path)
    if not p.exists():
        return None
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(timeout)
            s.connect(str(p))
            s.sendall(b'{"cmd":"status"}\n')
            chunks: list[bytes] = []
            total = 0
            while total < 4 * 1024 * 1024:
                chunk = s.recv(65536)
                if not chunk:
                    break
                chunks.append(chunk)
                total += len(chunk)
                if b"\n" in chunk:
                    break
        parsed = json.loads(b"".join(chunks).decode("utf-8", errors="replace").strip() or "{}")
        if isinstance(parsed, dict) and parsed.get("ok") and isinstance(parsed.get("result"), dict):
            return parsed["result"]
    except Exception:
        pass
    return None


def agent_needs_bootstrap_heal(agent_status: dict[str, Any] | None, restored: bool) -> bool:
    if not isinstance(agent_status, dict):
        return False
    res = agent_status.get("resident")
    if not isinstance(res, dict):
        return False
    if res.get("bootstrapReady") is False:
        return True
    degraded = res.get("degraded")
    if isinstance(degraded, list) and "tv_bootstrap_missing" in degraded:
        return True
    if restored:
        polls = res.get("residentPolls", 0)
        skips = res.get("bootstrapSkips") if isinstance(res.get("bootstrapSkips"), dict) else {}
        if (not isinstance(polls, int) or polls == 0) and sum(
            int(v) for v in skips.values() if isinstance(v, int)
        ) == 0:
            return True
    return False


def ensure_and_heal(
    *,
    stage_dir: Path = DEFAULT_STAGE_BOOTSTRAP_DIR,
    backup_dir: Path = DEFAULT_BACKUP_DIR,
    ctl_socket: Path = DEFAULT_CTL_SOCKET,
    heal_service: bool = False,
    status_fn: Callable[[], dict[str, Any] | None] | None = None,
    restart_fn: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    res = sync_or_restore_bootstrap(stage_dir=stage_dir, backup_dir=backup_dir)
    res["serviceRestarted"] = False
    if not res["ok"] or not heal_service:
        return res

    st = status_fn() if status_fn is not None else read_agent_status(ctl_socket)
    if agent_needs_bootstrap_heal(st, bool(res.get("restored"))):
        if restart_fn is not None:
            res["serviceRestarted"] = bool(restart_fn())
        else:
            try:
                proc = subprocess.run(
                    ["/usr/bin/systemctl", "--user", "restart", "r2d2-agent.service"],
                    capture_output=True,
                    text=True,
                    timeout=20.0,
                    check=False,
                )
                res["serviceRestarted"] = proc.returncode == 0
            except Exception:
                res["serviceRestarted"] = False
    return res


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--stage-dir", default=str(DEFAULT_STAGE_BOOTSTRAP_DIR))
    ap.add_argument("--backup-dir", default=str(DEFAULT_BACKUP_DIR))
    ap.add_argument("--ctl-socket", default=str(DEFAULT_CTL_SOCKET))
    ap.add_argument("--ensure", action="store_true", help="Sync or restore tv-stage/bootstrap")
    ap.add_argument(
        "--heal-service",
        action="store_true",
        help="Restart r2d2-agent.service if its running state lacks TV bootstrap",
    )
    args = ap.parse_args(argv)
    out = ensure_and_heal(
        stage_dir=Path(args.stage_dir),
        backup_dir=Path(args.backup_dir),
        ctl_socket=Path(args.ctl_socket),
        heal_service=bool(args.heal_service),
    )
    print(json.dumps(out, sort_keys=True))
    return 0 if out.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
