"""Synthetic runtime trees only; never execute chroot, apt or a real WARP binary."""

import fcntl
import hashlib
import io
import json
import os
from pathlib import Path
import sys
import tarfile
import tempfile
import time
import unittest
from unittest.mock import patch

LIB = Path(__file__).resolve().parents[1] / "root/usr/lib/routepilot"
sys.path.insert(0, str(LIB))
import runtime_maintenance as m
import runtime_guard as guard
from public_errors import ControlError

REAL_RUN = m.run


class Maintenance(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.folder = Path(self.tmp.name)
        self.base = self.folder / "owned"
        self.private = self.folder / "private"
        self.run = self.folder / "run"
        for p in (self.base, self.private, self.run):
            p.mkdir(mode=0o700)
        self.config = {"main": {"enabled": "0", "preparing": "0", "apply_nonce": "synthetic"}}
        for name, value in [("BASE", self.base), ("PRIVATE", self.private), ("RUN", self.run)]:
            p = patch.object(m, name, value)
            p.start()
            self.addCleanup(p.stop)
        for name, value in [("read_config", lambda: self.config), ("supported", lambda: True)]:
            p = patch.object(m, name, value)
            p.start()
            self.addCleanup(p.stop)
        p = patch.object(
            m, "run", side_effect=AssertionError("A real process must not run in tests")
        )
        p.start()
        self.addCleanup(p.stop)

    def runtime(self, root=None, version="2026.8.2115.0", identity=True):
        root = root or self.base / "runtime"
        for rel in ["usr/bin", "usr/lib", "var/lib/dpkg", "var/lib/cloudflare-warp", "etc"]:
            (root / rel).mkdir(parents=True, exist_ok=True)
        for rel in ["usr/bin/warp-cli", "usr/bin/warp-svc", "usr/bin/apt-get"]:
            (root / rel).write_text("SYNTHETIC executable placeholder")
        (root / "var/lib/dpkg/status").write_text(
            "Package: cloudflare-warp\nStatus: install ok installed\nArchitecture: arm64\nVersion: "
            + version
            + "\n"
        )
        (root / "usr/lib/os-release").write_text("VERSION_CODENAME=bookworm\n")
        if identity:
            (root / "var/lib/cloudflare-warp/reg.json").write_text(
                "SYNTHETIC identity, never a key"
            )
        return root

    def catalog(self, version="2026.9.1.0", **kw):
        d = {
            "Package": "cloudflare-warp",
            "Architecture": "arm64",
            "Version": version,
            "SHA256": "a" * 64,
            "Size": "4096",
            "Filename": "pool/bookworm/main/c/cloudflare-warp/cloudflare-warp_"
            + version
            + "_arm64.deb",
            **kw,
        }
        return "\n".join(k + ": " + v for k, v in d.items()) + "\n"

    def fresh(self):
        m.save(
            self.private / "check.json",
            {
                "state": "checked",
                "checked_at": time.time(),
                "last_attempt_at": time.time(),
                "candidate": m.candidate(self.catalog()),
            },
        )

    def plan(self, operation="upgrade", **kw):
        with (
            patch.object(m, "inactive"),
            patch.object(m.shutil, "disk_usage", return_value=type("Disk", (), {"free": 10**11})()),
        ):
            return m.make_plan({"operation": operation, **kw})

    def archive(self, members):
        p = self.folder / ("upload-" + os.urandom(3).hex() + ".tgz")
        with tarfile.open(p, "w:gz") as tf:
            for name, kind, body in members:
                info = tarfile.TarInfo(name)
                if kind == "link":
                    info.type = tarfile.SYMTYPE
                    info.linkname = body
                    tf.addfile(info)
                elif kind == "hard":
                    info.type = tarfile.LNKTYPE
                    info.linkname = body
                    tf.addfile(info)
                elif kind == "device":
                    info.type = tarfile.CHRTYPE
                    tf.addfile(info)
                else:
                    info.size = len(body)
                    tf.addfile(info, io.BytesIO(body))
        return p

    def test_metadata_requires_exact_owned_package_and_numeric_version(self):
        root = self.runtime()
        self.assertEqual(m.package_info(root)["version"], "2026.8.2115.0")
        (root / "usr/bin/warp-cli").unlink()
        self.assertIsNone(m.package_info(root))
        with self.assertRaises(ControlError):
            m.version_key("1; reboot")

    def runtime_for_self_test(self):
        root = self.runtime(identity=False)
        for name in m.OMIT:
            (root / name).mkdir(exist_ok=True)
        daemon = root / "usr/bin/warp-svc"
        daemon.write_bytes(b"\x7fELF\x02\x01" + bytes(12) + (183).to_bytes(2, "little"))
        daemon.chmod(0o755)
        return root

    def test_runtime_self_test_loads_daemon_dependencies_without_running_daemon(self):
        root = self.runtime_for_self_test()
        m.run.side_effect = [
            "warp-cli 2026.8.2115.0",
            "",
            "libc.so.6 => /lib/aarch64-linux-gnu/libc.so.6 (0x1)",
        ]
        self.assertEqual(m.test_runtime(root)["version"], "2026.8.2115.0")
        cli, verify, loader = m.run.call_args_list
        self.assertEqual(cli.args[0], ["chroot", str(root), "/usr/bin/warp-cli", "--version"])
        self.assertEqual(
            verify.args[0],
            ["chroot", str(root), "/lib/ld-linux-aarch64.so.1", "--verify", "/usr/bin/warp-svc"],
        )
        self.assertEqual(
            loader.args[0],
            ["chroot", str(root), "/lib/ld-linux-aarch64.so.1", "--list", "/usr/bin/warp-svc"],
        )
        self.assertTrue(all(call.kwargs["isolated"] for call in (cli, verify, loader)))

    def test_runtime_self_test_still_rejects_missing_daemon_dependencies(self):
        root = self.runtime_for_self_test()
        m.run.side_effect = ["warp-cli 2026.8.2115.0", "", "libc.so.6 => not found"]
        with self.assertRaisesRegex(ControlError, "缺少运行依赖"):
            m.test_runtime(root)

    def test_official_catalog_rejects_wrong_path_hash_size_and_arch(self):
        self.assertEqual(m.candidate(self.catalog())["version"], "2026.9.1.0")
        for kw in [
            {"Filename": "https://evil.invalid/pkg.deb"},
            {"Filename": "../../private"},
            {"SHA256": "not-a-hash"},
            {"Size": "999999999999"},
            {"Version": "bad"},
            {"Architecture": "amd64"},
        ]:
            with self.assertRaises(ControlError):
                m.candidate(self.catalog(**kw))

    def test_failed_check_does_not_report_historical_update_as_current(self):
        self.runtime()
        self.fresh()
        with patch.object(m, "download", side_effect=ControlError("模拟网络不可用")):
            m.check()
        s = m.status()
        self.assertEqual(s["check"]["state"], "failed")
        self.assertIn("未能读取 Cloudflare 官方版本目录", s["check"]["message"])
        self.assertTrue(s["installed"])
        self.assertIsNone(s["latest_version"])
        self.assertFalse(s["update_available"])
        self.assertTrue(s["check"]["checked_at"])

    def test_apt_progress_uses_complete_bounded_status_lines_only(self):
        name = "warp-apt-abcd1234"
        path = self.run / name
        target = self.run / "elsewhere"
        target.write_bytes(b"pmstatus:warp:42.0000:Unpacking cloudflare-warp (arm64)\n")
        target.chmod(0o600)
        path.symlink_to(target)
        self.assertEqual(m.apt_progress(name), {})
        path.unlink()
        path.write_bytes(
            b"padding " * 2048
            + b"\npmstatus:warp:81.2330:Configuring cloudflare-warp (arm64)\n"
            + b"pmstatus:warp:80.3000:Running post-installation trigger for ca-certificates\n"
            + b"pmerror:warp:100.0000:synthetic private content\n"
            + b"pmstatus:warp:900.0000:unusable\n"
            + b"pmstatus:warp:98.0000:incomplete"
        )
        path.chmod(0o600)
        self.assertEqual(m.apt_progress(name), {"install_percent": 81, "install_step": "configure"})

    def test_successful_check_never_calls_install_or_changes_identity(self):
        root = self.runtime()
        before = m.fingerprint(root)
        with (
            patch.object(m, "download", return_value=self.catalog().encode()),
            patch.object(m, "execute", side_effect=AssertionError("No install")),
        ):
            m.check()
        self.assertTrue(m.status()["update_available"])
        self.assertEqual(before, m.fingerprint(root))

    def test_schedule_off_interval_clock_backwards_and_state_survive(self):
        m.save(self.private / "settings.json", {"hours": 0})
        self.assertFalse(m.due())
        m.save(self.private / "settings.json", {"hours": 24})
        m.save(self.private / "check.json", {"last_attempt_at": 100000})
        self.assertFalse(m.due(100001))
        self.assertTrue(m.due(200000))
        self.assertTrue(m.due(90000))

    def test_corrupt_settings_and_symlink_record_fail_closed(self):
        (self.private / "settings.json").write_text("null")
        (self.private / "settings.json").chmod(0o600)
        with self.assertRaises(ControlError):
            m.settings()
        (self.private / "settings.json").unlink()
        (self.private / "settings.json").symlink_to(self.folder / "elsewhere")
        with self.assertRaises(ControlError):
            m.settings()

    def test_read_status_creates_no_directories_or_processes(self):
        m.status()
        self.assertEqual(list(self.base.iterdir()), [])
        self.assertEqual(list(self.private.iterdir()), [])

    def test_inactive_guard_rejects_master_on_and_preparing(self):
        for k in ["enabled", "preparing"]:
            self.config["main"][k] = "1"
            with self.assertRaises(ControlError):
                m.inactive()
            self.config["main"][k] = "0"
        (self.run / "masque-owner.json").write_text("{}")
        with self.assertRaises(ControlError):
            m.inactive()

    def test_shared_runtime_lease_prevents_replacement_and_reverse(self):
        shared = guard.open_lock(self.run, fcntl.LOCK_SH)
        try:
            with self.assertRaises(RuntimeError):
                with guard.maintenance(self.run, self.base):
                    pass
        finally:
            os.close(shared)
        with guard.maintenance(self.run, self.base):
            with self.assertRaises(RuntimeError):
                guard.open_lock(self.run, fcntl.LOCK_SH)

    def test_interrupted_check_requires_expired_attempt_and_free_worker_lock(self):
        path = self.private / "check.json"
        m.save(path, {"state": "checking", "last_attempt_at": time.time()})
        m.recover_interrupted_check()
        self.assertEqual(m.document(path)["state"], "checking")
        m.save(path, {"state": "checking", "last_attempt_at": time.time() - 121})
        with m.job_lock(), self.assertRaises(ControlError):
            m.recover_interrupted_check()
        self.assertEqual(m.document(path)["state"], "checking")
        m.recover_interrupted_check()
        self.assertEqual(m.document(path)["state"], "failed")

    def test_context_changes_after_identity_or_config_edit(self):
        root = self.runtime()
        a = m.context()
        (root / "var/lib/cloudflare-warp/reg.json").write_text("SYNTHETIC identity changed")
        self.assertNotEqual(a, m.context())
        a = m.context()
        self.config["main"]["apply_nonce"] = "different"
        self.assertNotEqual(a, m.context())

    def test_context_ignores_uci_bookkeeping_but_reports_real_changes_privately(self):
        root = self.runtime()
        self.config["main"][".index"] = 1
        expected = m.context()
        self.config["main"][".index"] = 2
        m.verify_context(expected)
        self.config["main"]["organization"] = "synthetic-private-org"
        (root / "var/lib/cloudflare-warp/reg.json").write_text("synthetic-private-key")
        with self.assertRaisesRegex(ControlError, "imOK 主配置、WARP 账户文件") as err:
            m.verify_context(expected)
        self.assertNotIn("private", str(err.exception))
        with self.assertRaisesRegex(ControlError, "重新确认"):
            m.verify_context("old-aggregate-hash")

    def test_legacy_context_is_stable_if_cli_probe_times_out(self):
        root = self.runtime()
        (root / "var/lib/dpkg/status").write_text("")
        header = bytearray(20)
        header[:6] = b"\x7fELF\x02\x01"
        header[18:20] = (183).to_bytes(2, "little")
        cli = root / "usr/bin/warp-cli"
        cli.write_bytes(header)
        with patch.object(m, "run", side_effect=ControlError("timeout")) as probe:
            expected = m.context()
            m.verify_context(expected)
            cli.write_bytes(header + b"changed")
            with self.assertRaisesRegex(ControlError, "现用 WARP 软件包"):
                m.verify_context(expected)
            probe.assert_not_called()

    def test_confirm_plan_is_required_expires_and_binds_context(self):
        self.runtime()
        self.fresh()
        p = self.plan()
        with self.assertRaises(ControlError):
            m.execute(p["id"], "NO")
        plan = m.document(self.private / "plan.json")
        plan["created_at"] -= 301
        m.save(self.private / "plan.json", plan)
        with self.assertRaises(ControlError):
            m.execute(p["id"], "CONFIRM")
        p = self.plan()
        self.config["main"]["apply_nonce"] = "changed"
        with self.assertRaises(ControlError):
            m.execute(p["id"], "CONFIRM")

    def test_low_space_and_no_new_version_do_not_make_plan(self):
        self.runtime()
        with self.assertRaises(ControlError):
            self.plan()
        self.fresh()
        with (
            patch.object(m, "inactive"),
            patch.object(m.shutil, "disk_usage", return_value=type("Disk", (), {"free": 0})()),
        ):
            with self.assertRaises(ControlError):
                m.make_plan({"operation": "upgrade"})
        self.assertFalse((self.private / "plan.json").exists())

    def test_first_install_refuses_existing_runtime_and_wrong_upload_checksum(self):
        self.runtime()
        with self.assertRaises(ControlError):
            self.plan("install", sha256="0" * 64)
        import shutil

        shutil.rmtree(self.base / "runtime")
        (self.base / "runtime-uploads").mkdir()
        (self.base / "runtime-uploads/runtime.tgz").write_bytes(b"SYNTHETIC")
        with self.assertRaises(ControlError):
            self.plan("install", sha256="0" * 64)

    def test_archive_rejects_escapes_devices_identity_and_duplicate_paths(self):
        cases = [
            [("proc", "link", "/proc")],
            [("../escape", "file", b"x")],
            [("/escape", "file", b"x")],
            [("x", "device", b"")],
            [("var/lib/cloudflare-warp/reg.json", "file", b"private")],
            [("etc/machine-id", "file", b"machine")],
            [("root/.ssh/id_rsa", "file", b"private")],
            [("x", "file", b"a"), ("./x", "file", b"b")],
            [("outside", "link", "/"), ("outside/escape", "file", b"x")],
            [("hard", "hard", "../../escape")],
        ]
        for members in cases:
            with self.subTest(members=members):
                target = self.folder / ("extract-" + os.urandom(4).hex())
                target.mkdir()
                with self.assertRaises(ControlError):
                    m.unpack(self.archive(members), target)
        self.assertFalse((self.folder / "escape").exists())

    def test_archive_accepts_chroot_layout_without_following_links(self):
        target = self.folder / "extract"
        target.mkdir()
        p = self.archive(
            [
                ("usr/lib/example", "file", b"ok"),
                ("lib", "link", "usr/lib"),
                ("etc/machine-id", "file", b""),
            ]
        )
        m.unpack(p, target)
        self.assertEqual((target / "usr/lib/example").read_bytes(), b"ok")
        self.assertTrue((target / "lib").is_symlink())

    def test_upload_snapshot_is_bound_to_exact_bytes(self):
        (self.base / "runtime-uploads").mkdir()
        p = self.base / "runtime-uploads/runtime.tgz"
        p.write_bytes(b"SYNTHETIC")
        target = self.private / "claimed.tgz"
        m.claim_upload(hashlib.sha256(b"SYNTHETIC").hexdigest(), target)
        p.write_bytes(b"CHANGED")
        self.assertEqual(target.read_bytes(), b"SYNTHETIC")
        with self.assertRaises(ControlError):
            m.claim_upload("0" * 64, self.private / "bad.tgz")

    def test_internal_write_does_not_follow_host_symlink(self):
        root = self.folder / "stage"
        (root / "etc").mkdir(parents=True)
        outside = self.folder / "outside"
        outside.write_text("untouched")
        (root / "etc/resolv.conf").symlink_to(outside)
        m.internal(root, "etc/resolv.conf", "nameserver example\n")
        self.assertEqual(outside.read_text(), "untouched")
        self.assertFalse((root / "etc/resolv.conf").is_symlink())
        (root / "linked").symlink_to(self.folder, target_is_directory=True)
        with self.assertRaises(ControlError):
            m.internal(root, "linked/pwn", "x")

    def test_pin_keeps_known_good_copy_beyond_two_recent_swaps(self):
        self.runtime(version="2026.1.1.0")
        with patch.object(m, "test_runtime"):
            for n in range(2, 6):
                stage = self.runtime(self.base / "stage", version=f"2026.{n}.1.0")
                m.swap(stage, f"2026.{n}.1.0")
                if n == 2:
                    pin = m.backups()[0]["id"]
                    m.set_backup_pin(pin, "")
        rows = m.backups()
        self.assertEqual([r["version"] for r in rows], ["2026.4.1.0", "2026.3.1.0", "2026.1.1.0"])
        self.assertEqual([r["version"] for r in m.expiring_backups(rows, 1)], ["2026.3.1.0"])
        with self.assertRaises(ControlError):
            m.set_backup_pin("", "stale")
        with self.assertRaises(ControlError):
            m.set_backup_pin("missing", pin)
        plan = self.plan("rollback", backup_id=rows[0]["id"])
        self.assertEqual(plan["expiring_backups"], [rows[1]])
        self.assertIn(pin, [r["id"] for r in plan["retained_backups"]])
        self.assertGreater(plan["free_bytes"], plan["required_bytes"])
        m.set_backup_pin("", pin)
        with patch.object(m, "inactive"), self.assertRaisesRegex(ControlError, "重新预览"):
            m.execute(plan["id"], "CONFIRM")
        self.assertEqual(len(m.backups()), 3, "unpinning alone cannot delete the copy")
        m.prune_backups()
        self.assertEqual(len(m.backups()), 2)

    def test_upgrade_preserves_identity_and_retains_original_for_rollback(self):
        root = self.runtime()
        self.fresh()
        old = m.fingerprint(root)
        p = self.plan()

        def upgrade(stage, plan):
            q = stage / "var/lib/dpkg/status"
            q.write_text(q.read_text().replace("2026.8.2115.0", plan["version"]))

        with (
            patch.object(m, "inactive"),
            patch.object(m, "upgrade_copy", side_effect=upgrade),
            patch.object(m, "test_runtime", side_effect=lambda r, v=None: m.package_info(r)),
        ):
            m.execute(p["id"], "CONFIRM")
        self.assertEqual(m.package_info(root)["version"], "2026.9.1.0")
        self.assertEqual(
            (root / "var/lib/cloudflare-warp/reg.json").read_text(),
            "SYNTHETIC identity, never a key",
        )
        backup = m.backups()[0]
        self.assertEqual(
            m.fingerprint(self.base / "runtime-backups" / backup["id"] / "runtime"), old
        )
        self.assertFalse((self.base / ".runtime-transaction.json").exists())
        with self.assertRaises(ControlError):
            m.execute(p["id"], "CONFIRM")

    def replace_with_identical_directory(self, root, label):
        copy = self.base / ("copy-" + label)
        original = self.base / ("original-" + label)
        m.shutil.copytree(root, copy, symlinks=True)
        root.rename(original)
        copy.rename(root)
        self.assertNotEqual(original.stat().st_ino, root.stat().st_ino)

    def test_upgrade_and_rollback_after_identical_live_directory_inode_changes(self):
        root = self.runtime()
        self.fresh()
        old = m.fingerprint(root)
        plan = self.plan()
        self.replace_with_identical_directory(root, "before-job")

        def install(stage, offer):
            self.replace_with_identical_directory(root, "before-commit")
            db = stage / "var/lib/dpkg/status"
            db.write_text(db.read_text().replace("2026.8.2115.0", offer["version"]))

        with (
            patch.object(m, "inactive"),
            patch.object(m, "upgrade_copy", side_effect=install),
            patch.object(
                m, "test_runtime", side_effect=lambda path, version=None: m.package_info(path)
            ),
        ):
            m.execute(plan["id"], "CONFIRM")
            self.assertEqual(m.package_info(root)["version"], "2026.9.1.0")
            (backup,) = m.backups()
            self.assertEqual(
                m.fingerprint(self.base / "runtime-backups" / backup["id"] / "runtime"), old
            )
            rollback = self.plan("rollback", backup_id=backup["id"])
            m.execute(rollback["id"], "CONFIRM")
        self.assertEqual(m.package_info(root)["version"], "2026.8.2115.0")
        self.assertEqual(
            (root / "var/lib/cloudflare-warp/reg.json").read_text(),
            "SYNTHETIC identity, never a key",
        )
        self.assertFalse(m.recovery_required())

    def test_real_live_file_edit_blocks_upgrade_even_with_stable_inode_and_version(self):
        root = self.runtime()
        self.fresh()
        asset = root / "usr/lib/other-component"
        asset.write_bytes(b"old")
        plan = self.plan()

        def install(stage, offer):
            asset.write_bytes(b"new")  # Same length, outside the account and package records.
            db = stage / "var/lib/dpkg/status"
            db.write_text(db.read_text().replace("2026.8.2115.0", offer["version"]))

        with (
            patch.object(m, "inactive"),
            patch.object(m, "upgrade_copy", side_effect=install),
            patch.object(
                m, "test_runtime", side_effect=lambda path, version=None: m.package_info(path)
            ),
        ):
            with self.assertRaisesRegex(ControlError, "文件内容、权限或属主"):
                m.execute(plan["id"], "CONFIRM")
        self.assertEqual(asset.read_bytes(), b"new")
        self.assertEqual(m.package_info(root)["version"], "2026.8.2115.0")
        self.assertEqual(m.backups(), [])
        self.assertFalse(m.recovery_required())

    def test_upgrade_rejects_changed_permissions_and_root_symlinks(self):
        root = self.runtime()
        original = m.upgrade_source(root)
        (root / "usr/bin/warp-cli").chmod(0o700)
        self.assertNotEqual(original, m.upgrade_source(root))
        saved = self.base / "original"
        root.rename(saved)
        root.symlink_to(saved, target_is_directory=True)
        with self.assertRaises(ControlError):
            m.context(upgrading=True)
        with self.assertRaises(ControlError):
            m.upgrade_source(root)

    def test_upgrade_identity_change_aborts_before_swap(self):
        root = self.runtime()
        before = m.fingerprint(root)
        self.fresh()
        p = self.plan()

        def bad(stage, plan):
            (stage / "var/lib/cloudflare-warp/reg.json").write_text("CHANGED")

        with (
            patch.object(m, "inactive"),
            patch.object(m, "upgrade_copy", side_effect=bad),
            patch.object(m, "test_runtime", return_value={"version": "2026.9.1.0"}),
        ):
            with self.assertRaises(ControlError):
                m.execute(p["id"], "CONFIRM")
        self.assertEqual(before, m.fingerprint(root))
        self.assertEqual(m.backups(), [])

    def test_swap_failure_restores_original_and_no_automatic_retry(self):
        root = self.runtime()
        before = m.fingerprint(root)
        stage = self.runtime(self.base / "stage", "2026.9.1.0")
        with patch.object(m, "test_runtime", side_effect=ControlError("模拟自检失败")):
            with self.assertRaises(ControlError):
                m.swap(stage, "2026.9.1.0")
        self.assertEqual(before, m.fingerprint(root))
        self.assertFalse((self.base / ".runtime-transaction.json").exists())

    def test_prepared_interruption_can_be_verified_without_replacing_files(self):
        root = self.runtime()
        before = m.fingerprint(root)
        ident = "b" * 32
        b = self.base / "runtime-backups" / ident
        b.mkdir(parents=True)
        m.save(
            b / "meta.json",
            {
                "id": ident,
                "fingerprint": before,
                "version": "2026.8.2115.0",
                "created_at": time.time(),
            },
        )
        m.save(self.base / ".runtime-transaction.json", {"id": ident, "phase": "prepared"})
        p = self.plan("recover")
        with patch.object(m, "inactive"):
            m.execute(p["id"], "CONFIRM")
        self.assertEqual(before, m.fingerprint(root))
        self.assertFalse((self.base / ".runtime-transaction.json").exists())

    def test_rollback_preserves_current_identity_and_verifies_backup(self):
        root = self.runtime()
        self.fresh()
        p = self.plan()

        def upgrade(stage, plan):
            f = stage / "var/lib/dpkg/status"
            f.write_text(f.read_text().replace("2026.8.2115.0", plan["version"]))

        with (
            patch.object(m, "inactive"),
            patch.object(m, "upgrade_copy", side_effect=upgrade),
            patch.object(m, "test_runtime", side_effect=lambda r, v=None: m.package_info(r)),
        ):
            m.execute(p["id"], "CONFIRM")
        backup = m.backups()[0]
        (root / "var/lib/cloudflare-warp/reg.json").write_text("CURRENT SYNTHETIC identity")
        p = self.plan("rollback", backup_id=backup["id"])
        with (
            patch.object(m, "inactive"),
            patch.object(m, "test_runtime", side_effect=lambda r, v=None: m.package_info(r)),
        ):
            m.execute(p["id"], "CONFIRM")
        self.assertEqual(m.package_info(root)["version"], "2026.8.2115.0")
        self.assertEqual(
            (root / "var/lib/cloudflare-warp/reg.json").read_text(), "CURRENT SYNTHETIC identity"
        )

    def test_download_only_uses_constant_https_official_source(self):
        with self.assertRaises(ControlError):
            m.download("https://evil.invalid", self.folder / "out", 1)

    def test_legacy_unmanaged_runtime_is_detected_without_guessing_version(self):
        root = self.runtime()
        (root / "var/lib/dpkg/status").write_text(
            "Package: base-files\nStatus: install ok installed\nVersion: 12\n"
        )
        header = bytearray(20)
        header[:6] = b"\x7fELF\x02\x01"
        header[18:20] = (183).to_bytes(2, "little")
        (root / "usr/bin/warp-cli").write_bytes(header)
        with patch.object(m, "run", return_value="warp-cli 2026.8.2115.0\n") as cmd:
            self.assertEqual(
                m.package_info(root),
                {"version": "2026.8.2115.0", "architecture": "arm64", "package_managed": False},
            )
            self.assertTrue(cmd.call_args.kwargs["isolated"])
        with patch.object(m, "run", side_effect=AssertionError("Never execute during a job")):
            self.assertEqual(m.package_info(root, probe=False)["version"], None)
            m.save(
                self.private / "job.json",
                {"state": "running", "updated_at": time.time(), "local_version": "2026.8.2115.0"},
            )
            self.assertEqual(m.status()["local_version"], "2026.8.2115.0")

    def test_changed_signing_key_aborts_before_apt(self):
        root = self.runtime(self.base / "stage")
        (root / "dev").mkdir()
        with patch.object(m, "download", return_value=b"not the pinned signing key"):
            with self.assertRaises(ControlError):
                m.upgrade_copy(root, {"version": "2026.9.1.0"})
        m.run.assert_not_called()

    def signed_listing(self, *packages):
        return "\n".join(
            f"'{m.SOURCE}{name}' {name} {size} SHA256:{sha}" for name, size, sha in packages
        )

    def test_package_hash_mismatch_never_reaches_install(self):
        root = self.runtime(self.base / "stage")
        (root / "dev").mkdir()
        cache = root / "var/cache/apt/archives"
        cache.mkdir(parents=True)
        commands = []

        def execute(args, *a, **kw):
            commands.append((args, kw))
            if "--print-uris" in args:
                return self.signed_listing(("cloudflare-warp_2026.9.1.0_arm64.deb", 3, "0" * 64))
            if "--download-only" in args:
                (cache / "cloudflare-warp_2026.9.1.0_arm64.deb").write_bytes(b"BAD")
            return ""

        key = b"SYNTHETIC public signing key"
        with (
            patch.object(m, "download", return_value=key),
            patch.object(m, "KEY_SHA256", hashlib.sha256(key).hexdigest()),
            patch.object(m.os, "mknod"),
            patch.object(m, "run", side_effect=execute),
        ):
            with self.assertRaises(ControlError):
                m.upgrade_copy(
                    root, {"version": "2026.9.1.0", "candidate": {"size": 3, "sha256": "0" * 64}}
                )
        self.assertFalse(any("--no-download" in args for args, _ in commands))
        source = (root / "etc/apt/sources.list.d/imok-warp.list").read_text()
        self.assertIn("signed-by=", source)
        self.assertIn("https://deb.debian.org/", source)
        self.assertNotIn("trusted=yes", source)

    def test_verified_package_installs_only_in_child_offline_namespace(self):
        root = self.runtime(self.base / "stage")
        (root / "dev").mkdir()
        cache = root / "var/cache/apt/archives"
        cache.mkdir(parents=True)
        commands = []

        def execute(args, *a, **kw):
            commands.append((args, kw))
            if "--print-uris" in args:
                return self.signed_listing(
                    ("cloudflare-warp_2026.9.1.0_arm64.deb", 2, hashlib.sha256(b"OK").hexdigest())
                )
            if "--download-only" in args:
                (cache / "cloudflare-warp_2026.9.1.0_arm64.deb").write_bytes(b"OK")
            return ""

        key = b"SYNTHETIC public signing key"
        with (
            patch.object(m, "download", return_value=key),
            patch.object(m, "KEY_SHA256", hashlib.sha256(key).hexdigest()),
            patch.object(m.os, "mknod"),
            patch.object(m, "run", side_effect=execute),
        ):
            m.upgrade_copy(
                root,
                {
                    "version": "2026.9.1.0",
                    "candidate": {"size": 2, "sha256": hashlib.sha256(b"OK").hexdigest()},
                },
            )
        ((install_args, options),) = [
            (args, kw) for args, kw in commands if "--no-download" in args
        ]
        self.assertTrue(options["isolated"])
        self.assertIn(f"APT::Status-Fd={options['pass_fds'][0]}", install_args)

    def write_signed_indexes(self, lists, valid_until=None):
        lists.mkdir(parents=True, exist_ok=True)
        for suite in ("warp", "debian", "security"):
            lines = "Suite: " + suite + "\n"
            if valid_until and suite == "security":
                lines += "Valid-Until: " + valid_until + "\n"
            (lists / (suite + "_InRelease")).write_text(lines)
        (lists / "warp_Packages").write_bytes(b"synthetic-authenticated-index")

    def test_verified_index_reuse_requires_matching_receipt_bytes_and_expiry(self):
        from email.utils import formatdate

        stage = self.runtime(self.base / "stage")
        ring = stage / "usr/share/keyrings/debian-archive-keyring.gpg"
        ring.parent.mkdir(parents=True)
        ring.write_bytes(b"mock-debian")
        key = b"mock-cloudflare"
        (ring.parent / "imok-cloudflare.asc").write_bytes(key)
        now = int(time.time())
        plan = {"version": "2026.9.1.0", "candidate": m.candidate(self.catalog())}
        saved = self.base / "runtime-upgrade-downloads"
        m.directory(saved)
        # A pre-3.9.0-5 cache has packages but no signed index receipt.
        self.assertIsNone(m.restore_upgrade_index(stage, plan))
        lists = stage / "var/lib/apt/lists-imok"
        self.write_signed_indexes(lists, formatdate(now + 600, usegmt=True))
        with patch.object(m, "KEY_SHA256", hashlib.sha256(key).hexdigest()):
            self.assertTrue(m.save_upgrade_index(stage, plan, m.UPGRADE_ORIGINS[0], now))
            self.assertTrue(m.restore_upgrade_index(stage, plan))
            with patch.object(m.time, "time", return_value=now + 601):
                self.assertIsNone(m.restore_upgrade_index(stage, plan))
            with patch.object(m.time, "time", return_value=now - 1):
                self.assertIsNone(m.restore_upgrade_index(stage, plan))
            self.assertIsNone(
                m.restore_upgrade_index(
                    stage, {**plan, "candidate": {**plan["candidate"], "sha256": "b" * 64}}
                )
            )
            ring.write_bytes(b"changed-keyring")
            self.assertIsNone(m.restore_upgrade_index(stage, plan))
            ring.write_bytes(b"mock-debian")
            status = stage / "var/lib/dpkg/status"
            original = status.read_bytes()
            status.write_bytes(b"changed-installed-package-database")
            self.assertIsNone(m.restore_upgrade_index(stage, plan))
            status.write_bytes(original)
            (saved / "verified-lists/warp_Packages").write_bytes(b"changed-index")
            self.assertIsNone(m.restore_upgrade_index(stage, plan))

    def test_index_expiry_respects_local_cap_and_requires_valid_release_metadata(self):
        lists = self.folder / "lists"
        self.write_signed_indexes(lists)
        self.assertEqual(m.index_expiry(lists, 100), 100 + 24 * 3600)
        self.write_signed_indexes(lists, "invalid date")
        self.assertEqual(m.index_expiry(lists, 100), 0)
        (lists / "security_InRelease").unlink()
        self.assertEqual(m.index_expiry(lists, 100), 0)

    def test_prefetch_with_active_line_then_retry_uses_only_valid_signed_packages(self):
        import contextlib

        root = self.runtime()
        ring = root / "usr/share/keyrings/debian-archive-keyring.gpg"
        ring.parent.mkdir(parents=True)
        ring.write_bytes(b"synthetic-debian-ring")
        self.config["main"]["enabled"] = "1"
        self.fresh()
        version = "2026.9.1.0"
        warp = f"cloudflare-warp_{version}_arm64.deb"
        dep = "example_1_arm64.deb"
        contents = {warp: b"x" * 4096, dep: b"dependency"}
        hashes = {n: hashlib.sha256(v).hexdigest() for n, v in contents.items()}
        checked = m.document(self.private / "check.json")
        checked["candidate"]["sha256"] = hashes[warp]
        m.save(self.private / "check.json", checked)
        before = m.fingerprint(root)
        transfers = []
        plans = []
        network_updates = []
        installs = []
        meter = []

        def apt(args, *a, **kw):
            stage = Path(args[1])
            archive = stage / "var/cache/apt/archives"
            if args[-1] == "update":
                network_updates.append(stage)
                self.write_signed_indexes(stage / "var/lib/apt/lists-imok")
            if "--print-uris" in args:
                plans.append(stage)
                self.assertTrue((stage / "var/lib/apt/lists-imok/warp_Packages").is_file())
                return self.signed_listing(*[(n, len(v), hashes[n]) for n, v in contents.items()])
            if "--download-only" in args:
                missing = [n for n in contents if not (archive / n).is_file()]
                transfers.append(missing)
                for n in missing:
                    (archive / n).write_bytes(contents[n])
                job = m.status()["job"]
                meter.append((job["bytes_done"], job["bytes_total"]))
            if "--no-download" in args:
                self.assertTrue(kw["isolated"])
                installs.append(stage)
            return ""

        key = b"mock-public-key"
        with contextlib.ExitStack() as mocks:
            mocks.enter_context(patch.object(m, "run", side_effect=apt))
            fetch_key = mocks.enter_context(patch.object(m, "download", return_value=key))
            mocks.enter_context(patch.object(m, "KEY_SHA256", hashlib.sha256(key).hexdigest()))
            mocks.enter_context(patch.object(m.os, "mknod"))

            def check_preparation(stage, plan, **kwargs):
                self.assertFalse((stage / "var/lib/cloudflare-warp").exists())
                self.assertFalse((stage / "etc/machine-id").exists())
                return original(stage, plan, **kwargs)

            original = m.upgrade_copy
            with patch.object(m, "upgrade_copy", side_effect=check_preparation):
                m.prefetch_upgrade()
            self.assertEqual(m.fingerprint(root), before)
            self.assertEqual(installs, [])
            self.assertEqual(transfers, [[warp, dep]])
            self.assertEqual(meter, [(4106, 4106)])
            valid_stage = self.base / (".runtime-stage-" + "b" * 32)
            m.copy_runtime(root, valid_stage)
            plan = {"version": version, "candidate": checked["candidate"]}
            m.upgrade_copy(valid_stage, plan)
            self.assertEqual(transfers, [[warp, dep]], "fresh prefetch must install fully offline")
            self.assertEqual(len(network_updates), 1)
            self.assertEqual(fetch_key.call_count, 1)
            saved = self.base / "runtime-upgrade-downloads"
            (saved / dep).write_bytes(b"tampered!!")
            stage = self.base / (".runtime-stage-" + "a" * 32)
            m.copy_runtime(root, stage)
            m.upgrade_copy(stage, {"version": version, "candidate": checked["candidate"]})
            self.assertEqual(transfers, [[warp, dep], [dep]])
            self.assertEqual(installs, [valid_stage, stage])
            self.assertEqual(len(plans), 3)
            self.assertEqual(
                len(network_updates), 1, "a corrupt package needs only a package download"
            )
            self.assertEqual(fetch_key.call_count, 1)
            # Corrupt indexes cannot authorize even a complete set of cached .deb files.
            (saved / "verified-lists/warp_Packages").write_bytes(b"corrupt")
            offline_stage = self.base / (".runtime-stage-" + "c" * 32)
            m.copy_runtime(root, offline_stage)
            with patch.object(m, "run", side_effect=ControlError("offline")) as blocked:
                with self.assertRaisesRegex(ControlError, "offline"):
                    m.upgrade_copy(offline_stage, plan)
                self.assertTrue(
                    all(call.args[0][-1] == "update" for call in blocked.call_args_list)
                )
                self.assertGreater(blocked.call_count, 0)
            self.assertEqual(fetch_key.call_count, 2)
            self.assertEqual(m.fingerprint(root), before)
            self.assertFalse(list(self.base.glob(".runtime-prepare-*")))

    def test_first_install_stages_and_never_starts_a_service(self):
        source = self.runtime(self.folder / "source", identity=False)
        p = self.folder / "fresh.tgz"
        with tarfile.open(p, "w:gz") as tf:
            for f in sorted(source.rglob("*")):
                tf.add(f, arcname=str(f.relative_to(source)), recursive=False)
        (self.base / "runtime-uploads").mkdir()
        (self.base / "runtime-uploads/runtime.tgz").write_bytes(p.read_bytes())
        plan = self.plan("install", sha256=m.file_hash(p))
        with (
            patch.object(m, "inactive"),
            patch.object(m, "test_runtime", side_effect=lambda r, v=None: m.package_info(r)),
        ):
            m.execute(plan["id"], "CONFIRM")
        self.assertTrue(m.status()["installed"])
        self.assertEqual(m.backups(), [])
        m.run.assert_not_called()

    def test_corrupted_backup_is_not_used_for_rollback(self):
        root = self.runtime()
        stage = self.runtime(self.base / "stage", "2026.9.1.0")
        with patch.object(m, "test_runtime", side_effect=lambda r, v=None: m.package_info(r)):
            m.swap(stage, "2026.9.1.0")
        b = m.backups()[0]
        (self.base / "runtime-backups" / b["id"] / "runtime/usr/bin/warp-cli").write_text(
            "CORRUPTED"
        )
        before = m.fingerprint(root)
        p = self.plan("rollback", backup_id=b["id"])
        with patch.object(m, "inactive"):
            with self.assertRaises(ControlError):
                m.execute(p["id"], "CONFIRM")
        self.assertEqual(before, m.fingerprint(root))

    def test_crash_between_renames_is_recoverable_from_original(self):
        root = self.runtime()
        before = m.fingerprint(root)
        stage = self.runtime(self.base / "stage", "2026.9.1.0")
        rename = os.rename

        def crash(a, b):
            rename(a, b)
            if a == root:
                raise KeyboardInterrupt("simulated power loss")

        with patch.object(m.os, "rename", side_effect=crash):
            with self.assertRaises(KeyboardInterrupt):
                m.swap(stage, "2026.9.1.0")
        self.assertFalse(root.exists())
        self.assertTrue((self.base / ".runtime-transaction.json").exists())
        backup = m.backups()[0]
        p = self.plan("rollback", backup_id=backup["id"])
        with (
            patch.object(m, "inactive"),
            patch.object(m, "test_runtime", side_effect=lambda r, v=None: m.package_info(r)),
        ):
            m.execute(p["id"], "CONFIRM")
        self.assertEqual(before, m.fingerprint(root))
        self.assertFalse((self.base / ".runtime-transaction.json").exists())

    def test_first_install_interrupted_before_promotion_can_return_to_empty_state(self):
        stage = self.runtime(self.base / "stage", identity=False)
        root = self.base / "runtime"
        journal = self.base / ".runtime-transaction.json"
        with patch.object(m.os, "rename", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                m.swap(stage, "2026.8.2115.0")
        self.assertFalse(root.exists())
        self.assertTrue(journal.exists())
        self.assertEqual(m.backups(), [])

        plan = self.plan("recover")
        with patch.object(m, "inactive"), patch.object(m, "test_runtime") as self_test:
            m.execute(plan["id"], "CONFIRM")
        self_test.assert_not_called()
        self.assertFalse(journal.exists())
        self.assertFalse(root.exists())

    def test_first_install_interrupted_after_promotion_requires_matching_self_test(self):
        stage = self.runtime(self.base / "stage", identity=False)
        root = self.base / "runtime"
        journal = self.base / ".runtime-transaction.json"
        with patch.object(m, "test_runtime", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                m.swap(stage, "2026.8.2115.0")
        self.assertTrue(root.is_dir())
        self.assertEqual(m.backups(), [])

        warp_cli = root / "usr/bin/warp-cli"
        original = warp_cli.read_bytes()
        warp_cli.write_bytes(b"synthetic tampered file")
        plan = self.plan("recover")
        with patch.object(m, "inactive"), patch.object(m, "test_runtime") as self_test:
            with self.assertRaises(ControlError):
                m.execute(plan["id"], "CONFIRM")
        self_test.assert_not_called()
        self.assertTrue(journal.exists())

        warp_cli.write_bytes(original)
        plan = self.plan("recover")
        with patch.object(m, "inactive"), patch.object(m, "test_runtime") as self_test:
            m.execute(plan["id"], "CONFIRM")
        self_test.assert_called_once_with(root, "2026.8.2115.0")
        self.assertFalse(journal.exists())

    def test_first_install_recovery_accepts_older_empty_old_moved_record(self):
        ident = "b" * 32
        backup = self.base / "runtime-backups" / ident
        m.save(backup / "meta.json", {"id": ident, "fingerprint": None, "version": None})
        journal = self.base / ".runtime-transaction.json"
        m.save(journal, {"id": ident, "phase": "old_moved", "had_runtime": False})
        plan = self.plan("recover")
        with patch.object(m, "inactive"), patch.object(m, "test_runtime") as self_test:
            m.execute(plan["id"], "CONFIRM")
        self_test.assert_not_called()
        self.assertFalse(journal.exists())

    def test_queued_request_launches_after_lock_release_and_cannot_replay(self):
        from request_input import prepare_requests

        prepare_requests(self.run)
        ident = "a" * 32
        raw = json.dumps({"request_id": ident, "payload": {}})
        token = ident + ":" + hashlib.sha256(raw.encode()).hexdigest()
        slot = self.run / "requests" / ("runtime-input-" + ident + ".json")
        slot.write_text(raw)
        slot.chmod(0o600)
        called = []

        def launch(action, jobtoken):
            with m.job_lock():
                called.append((action, jobtoken))

        with patch.object(m, "launch", side_effect=launch):
            r = m.dispatch("check", token)
        self.assertEqual(r["request_id"], ident)
        self.assertEqual(called[0][0], "check")
        with patch.object(m, "check", return_value={"state": "checked", "message": "模拟检查完成"}):
            m.job(*called[0])
        with self.assertRaises(ControlError):
            m.job(*called[0])

    def test_expired_matching_job_leaves_queue_retryable(self):
        with patch.object(m, "launch") as launch:
            m.queue("check", {})
            action, token = launch.call_args.args
            with self.assertRaises(ControlError):
                m.job(action, "other-token")
            self.assertEqual(m.status()["job"]["state"], "running")
            pending = m.document(self.private / "pending.json")
            pending["created_at"] = time.time() - 70
            m.save(self.private / "pending.json", pending)
            with self.assertRaisesRegex(ControlError, "维护队列已过期"):
                m.job(action, token)
            self.assertEqual(m.status()["job"]["state"], "failed")
            self.assertFalse((self.private / "pending.json").exists())
            m.queue("check", {})
        self.assertEqual(launch.call_count, 2)

    def test_scheduled_check_waits_until_runtime_exists(self):
        with patch.object(m, "download") as download:
            self.assertIsNone(m.check(scheduled=True))
        download.assert_not_called()
        self.assertFalse((self.private / "check.json").exists())

    def test_online_install_refuses_recovery_marker_appearing_after_confirmation(self):
        with patch.object(m.bootstrap, "plan", return_value={"required_bytes": 1}):
            plan = self.plan("online-install")
        marker = self.base / ".runtime-transaction.json"
        marker.symlink_to("absent-journal")
        with patch.object(m, "inactive"):
            with self.assertRaisesRegex(ControlError, "未完成的环境替换"):
                m.execute(plan["id"], "CONFIRM")
        self.assertTrue(m.status()["recovery_required"])
        self.assertTrue(marker.is_symlink())
        self.assertFalse((self.base / "runtime").exists())

    def test_public_status_has_no_identity_material(self):
        self.runtime()
        self.assertNotIn("SYNTHETIC identity", json.dumps(m.status()))

    def test_status_distinguishes_absent_registration_files_without_reading_them(self):
        path = self.runtime(identity=False) / "var/lib/cloudflare-warp/reg.json"
        self.assertIs(m.status()["registration_files_present"], False)
        path.write_text("SYNTHETIC private registration")
        public = m.status()
        self.assertIs(public["registration_files_present"], True)
        self.assertNotIn("SYNTHETIC private registration", json.dumps(public))
        path.unlink()
        path.symlink_to("private.json")
        self.assertIsNone(m.status()["registration_files_present"])

    def test_timeout_kills_only_own_command_group_and_never_returns_stderr(self):
        from unittest.mock import Mock

        child = Mock(pid=12345, returncode=-9)
        child.communicate.side_effect = [
            m.subprocess.TimeoutExpired("owned-maintenance", 1),
            (b"", b"SYNTHETIC private stderr"),
        ]
        with (
            patch.object(m.subprocess, "Popen", return_value=child) as popen,
            patch.object(m.os, "killpg") as kill,
        ):
            with self.assertRaises(ControlError):
                REAL_RUN(["chroot", "synthetic", "/usr/bin/apt-get"], 1, isolated=True)
        kill.assert_called_once_with(12345, m.signal.SIGKILL)
        self.assertTrue(popen.call_args.kwargs["start_new_session"])
        self.assertIs(popen.call_args.kwargs["preexec_fn"], m.offline_network)

    def test_namespace_lease_covers_plane_lifetime_and_pending_journal_blocks_start(self):
        ns = {"RUN": self.run, "ROOT": self.base / "runtime"}
        exec("def start(self):\n self.owned = True\n", ns)
        start = guard.guarded_start(ns["start"])
        plane = type("Plane", (), {})()
        start(plane)
        with self.assertRaises(RuntimeError):
            with guard.maintenance(self.run, self.base):
                pass
        guard.release_plane(plane)
        with guard.maintenance(self.run, self.base):
            pass
        (self.base / ".runtime-transaction.json").write_text("{}")
        with self.assertRaises(RuntimeError):
            start(plane)
        self.assertIsNone(plane._runtime_lease)

    def test_configuration_change_during_staging_aborts_without_losing_user_edit(self):
        root = self.runtime()
        before = m.fingerprint(root)
        self.fresh()
        p = self.plan()

        def changed(stage, plan):
            f = stage / "var/lib/dpkg/status"
            f.write_text(f.read_text().replace("2026.8.2115.0", plan["version"]))
            self.config["main"]["apply_nonce"] = "USER EDIT DURING MAINTENANCE"

        with (
            patch.object(m, "inactive"),
            patch.object(m, "upgrade_copy", side_effect=changed),
            patch.object(m, "test_runtime", side_effect=lambda r, v=None: m.package_info(r)),
        ):
            with self.assertRaises(ControlError):
                m.execute(p["id"], "CONFIRM")
        self.assertEqual(before, m.fingerprint(root))
        self.assertEqual(self.config["main"]["apply_nonce"], "USER EDIT DURING MAINTENANCE")
        self.assertEqual(m.backups(), [])


if __name__ == "__main__":
    unittest.main()
