import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import winvm_engine as w


class Engine(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        paths = dict(WINVM_DIR=root, SNAP_DIR=root/"snaps", ACTIVE_VOL=root/"active",
                     RUN_DIR=root/"run", LEASE_FILE=root/"lease", LAUNCH_ENV=root/"launch",
                     POKE_FILE=root/"poke", STATE_FILE=root/"state")
        settings = patch.multiple(w, **paths)
        settings.start()
        self.addCleanup(settings.stop)
        w.SNAP_DIR.mkdir()
        w.ACTIVE_VOL.mkdir()

    def snap(self, name="clean-base", pin=True):
        d = w.SNAP_DIR/name
        (d/"vol").mkdir(parents=True)
        for f in ("active.ram", "data.img", "windows.vars"):
            (d/"vol"/f).write_text("test")
        (d/"device.state").write_text("device")
        (d/"meta.json").write_text(json.dumps({"name": name, "pinned": pin}))
        return d

    def test_names(self):
        for bad in ("", ".", "..", "../x", "/tmp", "a/b", ".internal", "x"*81):
            with self.assertRaises(ValueError):
                w.safe_name(bad)
        (w.SNAP_DIR/"link").symlink_to(w.ACTIVE_VOL)
        with self.assertRaises(ValueError):
            w.safe_name("link")

    def test_aliases(self):
        for alias in ("snap", "snaps", "snapshot", "snapshots"):
            self.assertEqual(w.cli([alias, "list"]).action, "list")

    def test_pins(self):
        self.snap()
        with self.assertRaises(ValueError):
            w.run(w.cli(["snap", "delete", "clean-base"]))
        with patch.object(w, "is_running", return_value=True), self.assertRaises(ValueError):
            w.snapshot_save("clean-base")

    def test_new_owner_needs_base(self):
        with self.assertRaises(FileNotFoundError):
            w.run(w.cli(["acquire", "new"]))
        self.assertFalse(w.LEASE_FILE.exists())

    def test_owner(self):
        w.LEASE_FILE.write_text('{"agent":"a"}')
        with self.assertRaises(ValueError):
            w.run(w.cli(["release", "b", "--no-save"]))
        self.assertTrue(w.LEASE_FILE.exists())

    def test_switch(self):
        w.LEASE_FILE.write_text('{"agent":"a"}')
        with patch.object(w, "snapshot_load") as load:
            w.run(w.cli(["acquire", "b"]))
            load.assert_called_once_with("clean-base", "agent-a")
        self.assertEqual(json.loads(w.LEASE_FILE.read_text())["agent"], "b")

    def test_pruning(self):
        self.snap()
        self.snap("agent-a", False)
        old = self.snap("old", False)
        self.snap("recent", False)
        with patch.object(w, "btrfs_snap_usage", return_value=(10, {})), \
             patch.object(w, "delete_snapshot_dir") as delete:
            self.assertEqual(w.prune_snapshots(1, {"recent"}), ["old"])
            delete.assert_called_once_with(old)

    def test_bad_restore_keeps_disk(self):
        self.snap()
        marker = w.ACTIVE_VOL/"marker"
        marker.touch()
        with patch.object(w, "stop_qemu_fast"), \
             patch.object(w, "subvol_snapshot", side_effect=lambda src,dst: dst.mkdir()), \
             patch.object(w, "subvol_delete", side_effect=lambda d: d.rmdir()), \
             patch.object(w.subprocess, "run", side_effect=RuntimeError), \
             self.assertRaises(RuntimeError):
            w.snapshot_load("clean-base")
        self.assertTrue(marker.exists())
        self.assertEqual(w.LAUNCH_ENV.read_text(), "WINVM_INCOMING=0\n")

    def test_incomplete_restore_never_stops_vm(self):
        (self.snap()/"vol"/"active.ram").unlink()
        with patch.object(w, "stop_qemu_fast") as stop, self.assertRaises(FileNotFoundError):
            w.snapshot_load("clean-base")
        stop.assert_not_called()
