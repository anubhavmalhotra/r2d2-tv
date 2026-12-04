import base64
import hashlib
import json
from pathlib import Path
import shutil
import tempfile
import unittest

import tv_bootstrap_guard as G


def _make_valid_bundle(dir_path: Path, ra_body: bytes = b"// resident_activate v1\n") -> str:
    dir_path.mkdir(parents=True, exist_ok=True)
    ra_sha = hashlib.sha256(ra_body).hexdigest()
    bundle = {
        "schema": 1,
        "files": [
            {
                "path": "/var/lib/local.owner.r2d2mic/local-capture/resident-stage/resident_activate.js",
                "mode": 0o700,
                "bytes": len(ra_body),
                "sha256": ra_sha,
                "base64": base64.b64encode(ra_body).decode("ascii"),
            }
        ],
    }
    (dir_path / "open.html").write_text(
        '<!doctype html><script>dl("bootstrap-package.json");dl("bootstrap.js");</script>',
        encoding="utf-8",
    )
    (dir_path / "bootstrap.js").write_text(
        f"if (runningPids.length > 0 && diskSha === '{ra_sha}') {{ return; }}\n",
        encoding="utf-8",
    )
    (dir_path / "bundle.json").write_text(json.dumps(bundle), encoding="utf-8")
    return ra_sha


class TvBootstrapGuardTests(unittest.TestCase):
    def test_backup_initialize_restore_and_sync_forward(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            stage = root / "tv-stage" / "bootstrap"
            backup = root / "state" / "tv-bootstrap-backup"

            sha1 = _make_valid_bundle(stage, b"// v1\n")

            # 1. First run initializes backup from stage
            r1 = G.sync_or_restore_bootstrap(stage, backup)
            self.assertTrue(r1["ok"])
            self.assertEqual(r1["status"], "backup_initialized")
            self.assertEqual(r1["raSha"], sha1)
            self.assertTrue((backup / "manifest.json").is_file())

            # 2. Second run is a no-op ok
            r2 = G.sync_or_restore_bootstrap(stage, backup)
            self.assertTrue(r2["ok"])
            self.assertEqual(r2["status"], "ok")
            self.assertFalse(r2["restored"])

            # 3. Simulate accidental deletion of tv-stage/ -> auto-restores byte-for-byte!
            shutil.rmtree(root / "tv-stage")
            self.assertFalse(stage.exists())
            r3 = G.sync_or_restore_bootstrap(stage, backup)
            self.assertTrue(r3["ok"])
            self.assertEqual(r3["status"], "restored_from_backup")
            self.assertTrue(r3["restored"])
            self.assertEqual(r3["raSha"], sha1)
            self.assertTrue(G.validate_bootstrap_dir(stage)["ok"])

            # 4. Simulate corruption of bundle.json in stage -> auto-restores from backup!
            (stage / "bundle.json").write_text("{broken json", encoding="utf-8")
            r4 = G.sync_or_restore_bootstrap(stage, backup)
            self.assertTrue(r4["ok"])
            self.assertEqual(r4["status"], "restored_from_backup")
            self.assertTrue(r4["restored"])
            self.assertEqual(r4["raSha"], sha1)

            # 5. Intentional valid upgrade in stage syncs forward to backup
            sha2 = _make_valid_bundle(stage, b"// v2 upgraded\n")
            self.assertNotEqual(sha1, sha2)
            r5 = G.sync_or_restore_bootstrap(stage, backup)
            self.assertTrue(r5["ok"])
            self.assertEqual(r5["status"], "backup_updated")
            self.assertEqual(G.validate_bootstrap_dir(backup)["raSha"], sha2)

    def test_missing_both_fails_loudly_and_heal_restarts_degraded_agent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            stage = root / "tv-stage" / "bootstrap"
            backup = root / "state" / "tv-bootstrap-backup"

            # Missing both -> ok=False
            r_miss = G.ensure_and_heal(stage_dir=stage, backup_dir=backup, heal_service=True)
            self.assertFalse(r_miss["ok"])
            self.assertEqual(r_miss["status"], "missing_both")

            # Seed backup only, simulate degraded agent with bootstrapReady=False -> restores AND restarts
            _make_valid_bundle(backup, b"// backed up\n")
            restarted = []
            r_heal = G.ensure_and_heal(
                stage_dir=stage,
                backup_dir=backup,
                heal_service=True,
                status_fn=lambda: {
                    "resident": {
                        "bootstrapReady": False,
                        "degraded": ["tv_bootstrap_missing"],
                        "residentPolls": 0,
                        "bootstrapSkips": {"cooldown": 0, "foreground": 0, "unreachable": 0},
                    }
                },
                restart_fn=lambda: (restarted.append(True) or True),
            )
            self.assertTrue(r_heal["ok"])
            self.assertTrue(r_heal["restored"])
            self.assertTrue(r_heal["serviceRestarted"])
            self.assertEqual(restarted, [True])

            # Healthy agent is NOT restarted
            restarted.clear()
            r_ok = G.ensure_and_heal(
                stage_dir=stage,
                backup_dir=backup,
                heal_service=True,
                status_fn=lambda: {
                    "resident": {
                        "bootstrapReady": True,
                        "degraded": [],
                        "residentPolls": 42,
                    }
                },
                restart_fn=lambda: (restarted.append(True) or True),
            )
            self.assertTrue(r_ok["ok"])
            self.assertFalse(r_ok["serviceRestarted"])
            self.assertEqual(restarted, [])


if __name__ == "__main__":
    unittest.main()
