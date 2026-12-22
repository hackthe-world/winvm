#!/usr/bin/env python3
import argparse
import re
import tempfile
import fcntl
import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

WINVM_DIR = Path.home() / ".local/share/winvm/data"
ACTIVE_VOL = WINVM_DIR / "active"
STORAGE_DIR = WINVM_DIR / "storage"
SNAP_DIR = WINVM_DIR / "snapshots"
RUN_DIR = Path(os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")) / "winvm"
QMP_SOCK = RUN_DIR / "qmp.sock"
LAUNCH_ENV = RUN_DIR / "launch.env"
LOCK_FILE = RUN_DIR / "op.lock"
LEASE_FILE = RUN_DIR / "lease.json"
POKE_FILE = RUN_DIR / "last_activity"
STATE_FILE = RUN_DIR / "state.json"

MAX_CPUS = 8
MAX_RAM_MB = 8192
MIN_RAM_MB = 1024
SNAP_BUDGET_BYTES = 20 * 1024 * 1024 * 1024  # 20 GiB


def ensure_dirs():
    os.umask(0o077)
    RUN_DIR.mkdir(parents=True, exist_ok=True)
    SNAP_DIR.mkdir(parents=True, exist_ok=True)


def poke():
    ensure_dirs()
    POKE_FILE.write_text(str(time.time()))


class QMPClient:
    def __init__(self, path=QMP_SOCK, timeout=10.0):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(timeout)
        self.sock.connect(str(path))
        self.buf = b""
        self._recv_msg()  # greeting
        self.cmd("qmp_capabilities")

    def _recv_msg(self):
        while True:
            if b"\n" in self.buf:
                line, self.buf = self.buf.split(b"\n", 1)
                if line.strip():
                    return json.loads(line.decode("utf-8"))
            chunk = self.sock.recv(65536)
            if not chunk:
                raise EOFError("QMP socket closed")
            self.buf += chunk

    def cmd(self, execute, arguments=None):
        req = {"execute": execute}
        if arguments is not None:
            req["arguments"] = arguments
        self.sock.sendall((json.dumps(req) + "\n").encode("utf-8"))
        while True:
            msg = self._recv_msg()
            if "event" in msg:
                continue
            if "error" in msg:
                raise RuntimeError(f"QMP {execute} failed: {msg['error']}")
            return msg.get("return")

    def close(self):
        try:
            self.sock.close()
        except Exception:
            pass


def is_running():
    p = subprocess.run(["systemctl", "--user", "is-active", "winvm.service"], capture_output=True, text=True)
    return p.stdout.strip() == "active"


def get_pid():
    pidfile = RUN_DIR / "qemu.pid"
    if pidfile.exists():
        try:
            pid = int(pidfile.read_text().strip())
            if pid > 0 and Path(f"/proc/{pid}").exists():
                return pid
        except Exception:
            pass
    p = subprocess.run(["systemctl", "--user", "show", "-p", "MainPID", "--value", "winvm.service"], capture_output=True, text=True)
    try:
        pid = int(p.stdout.strip())
        return pid if pid > 0 and Path(f"/proc/{pid}").exists() else None
    except ValueError:
        return None


def wait_qmp(timeout=10.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if QMP_SOCK.exists():
            try:
                return QMPClient(timeout=2.0)
            except Exception:
                pass
        time.sleep(0.005)
    raise TimeoutError("Timed out waiting for QMP socket")


def set_cpus(n: float):
    if n <= 0 or n > MAX_CPUS:
        raise ValueError(f"cpus must be in (0, {MAX_CPUS}]")
    pct = int(round(n * 100))
    subprocess.run(["systemctl", "--user", "set-property", "--runtime", "winvm.service", f"CPUQuota={pct}%"], check=True)


def set_balloon(mb: int):
    if mb < MIN_RAM_MB or mb > MAX_RAM_MB:
        raise ValueError(f"balloon MB must be in [{MIN_RAM_MB}, {MAX_RAM_MB}]")
    q = QMPClient()
    try:
        q.cmd("balloon", {"value": int(mb) * 1024 * 1024})
    finally:
        q.close()


def get_balloon_mb():
    q = QMPClient()
    try:
        ret = q.cmd("query-balloon")
        return int(ret["actual"]) // (1024 * 1024)
    finally:
        q.close()


def get_rss_mb():
    pid = get_pid()
    if not pid:
        return 0
    try:
        for line in Path(f"/proc/{pid}/status").read_text().splitlines():
            if line.startswith("VmRSS:"):
                return int(line.split()[1]) // 1024
    except Exception:
        pass
    return 0


def get_cpu_quota_cores():
    p = subprocess.run(["systemctl", "--user", "show", "-p", "CPUQuotaPerSecUSec", "--value", "winvm.service"], capture_output=True, text=True)
    val = p.stdout.strip()
    if val == "infinity" or not val:
        return float(MAX_CPUS)
    if val.endswith("ms"):
        try:
            return float(val[:-2]) / 1000.0
        except ValueError:
            pass
    elif val.endswith("s"):
        try:
            return float(val[:-1])
        except ValueError:
            pass
    return float(MAX_CPUS)


def subvol_snapshot(src: Path, dst: Path, readonly: bool = False):
    cmd = ["btrfs", "subvolume", "snapshot"]
    if readonly:
        cmd.append("-r")
    cmd += [str(src), str(dst)]
    subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL)


def subvol_delete(path: Path):
    if path.is_symlink():
        raise ValueError("Refusing symlink")
    if path.exists():
        subprocess.run(["btrfs", "subvolume", "delete", str(path)], check=True,
                       stdout=subprocess.DEVNULL)


def delete_snapshot_dir(d: Path):
    if d.is_symlink() or d.parent != SNAP_DIR:
        raise ValueError("Invalid snapshot path")
    subvol_delete(d / "vol")
    for file in ("device.state", "meta.json"):
        (d / file).unlink(missing_ok=True)
    d.rmdir()


def safe_name(name):
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,79}", name):
        raise ValueError("Use 1-80 letters, digits, dots, dashes or underscores, starting with a letter or digit")
    if (SNAP_DIR / name).is_symlink():
        raise ValueError("Refusing symlink")
    return name


def snapshots():
    return sorted(d for d in SNAP_DIR.iterdir()
                  if not d.name.startswith(".") and not d.is_symlink()
                  and d.is_dir() and (d / "meta.json").is_file())


def wait_migrate_done(q: QMPClient, timeout=30.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        st = q.cmd("query-migrate")
        status = st.get("status")
        if status == "completed":
            return st
        if status in ("failed", "cancelled"):
            raise RuntimeError(f"QEMU migration {status}: {st}")
        time.sleep(0.004)
    raise TimeoutError("Timed out waiting for QEMU migration")


def btrfs_snap_usage():
    snaps = snapshots()
    if not snaps:
        return 0, {}
    per = {}
    total = 0
    for d in snaps:
        p = subprocess.run(["btrfs", "filesystem", "du", "-s", "--raw", str(d)], capture_output=True, text=True)
        p.check_returncode()
        excl = int(p.stdout.strip().splitlines()[-1].split()[1])
        per[d.name] = excl
        total += excl
    return total, per


def prune_snapshots(budget=SNAP_BUDGET_BYTES, protect=()):
    total, _ = btrfs_snap_usage()
    if total <= budget:
        return []
    candidates = []
    for d in snapshots():
        meta_p = d / "meta.json"
        if not meta_p.exists():
            continue
        meta = json.loads(meta_p.read_text())
        if meta.get("pinned") or d.name in protect or d.name.startswith("agent-"):
            continue
        candidates.append((meta.get("created_at", 0), d.name, d))
    candidates.sort()
    removed = []
    for _, name, d in candidates:
        if total <= budget:
            break
        delete_snapshot_dir(d)
        removed.append(name)
        total, _ = btrfs_snap_usage()
    return removed


def fsync_file(path: Path):
    fd = os.open(str(path), os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def snapshot_save(name: str, pin: bool = False, keep_running: bool = True, note: str = ""):
    ensure_dirs()
    if not is_running():
        raise RuntimeError("winvm is not running; cannot take a live snapshot")
    t0 = time.monotonic()
    target_dir = SNAP_DIR / safe_name(name)
    if target_dir.exists() and json.loads((target_dir / "meta.json").read_text()).get("pinned"):
        raise ValueError("Cannot overwrite a pinned snapshot")
    tmp_dir = Path(tempfile.mkdtemp(prefix=".saving-", dir=SNAP_DIR))
    q = QMPClient(timeout=15.0)
    was_paused = False
    try:
        balloon_mb = int(q.cmd("query-balloon")["actual"]) // (1024 * 1024)
        q.cmd("stop")
        was_paused = True
        q.cmd("migrate-set-capabilities", {
            "capabilities": [{"capability": "x-ignore-shared", "state": True}]
        })
        dev_state = tmp_dir / "device.state"
        q.cmd("migrate", {"uri": f"file:{dev_state}"})
        wait_migrate_done(q, timeout=30.0)

        fsync_file(dev_state)
        # Flush guest files before the read-only snapshot
        fsync_file(ACTIVE_VOL / "active.ram")
        fsync_file(ACTIVE_VOL / "data.img")
        fsync_file(ACTIVE_VOL / "windows.vars")

        subvol_snapshot(ACTIVE_VOL, tmp_dir / "vol", readonly=True)

        elapsed_ms = int((time.monotonic() - t0) * 1000)
        meta = {
            "name": name,
            "created_at": time.time(),
            "pinned": pin,
            "note": note,
            "balloon_mb": balloon_mb,
            "device_state_bytes": dev_state.stat().st_size,
            "save_ms": elapsed_ms,
            "mode": "btrfs-subvol+ram-cow",
        }
        (tmp_dir / "meta.json").write_text(json.dumps(meta, indent=2))

        fsync_file(tmp_dir / "meta.json")
        if target_dir.exists():
            old_dir = SNAP_DIR / f".old-{name}-{time.time_ns()}"
            target_dir.rename(old_dir)
            try:
                tmp_dir.rename(target_dir)
            except Exception:
                old_dir.rename(target_dir)
                raise
            delete_snapshot_dir(old_dir)
        else:
            tmp_dir.rename(target_dir)

        if keep_running:
            q.cmd("cont")
            was_paused = False
    except Exception:
        if was_paused:
            try:
                q.cmd("cont")
            except Exception:
                pass
        if tmp_dir.exists():
            delete_snapshot_dir(tmp_dir)
        raise
    finally:
        q.close()

    pruned = prune_snapshots(protect={name}) if keep_running else []
    return {
        "name": name,
        "save_ms": elapsed_ms,
        "device_state_mb": round(meta["device_state_bytes"] / (1024 * 1024), 2),
        "pinned": pin,
        "pruned": pruned,
    }


def stop_qemu_fast(timeout=10.0):
    subprocess.run(["systemctl", "--user", "stop", "winvm.service"], check=True, timeout=timeout)
    if is_running() or get_pid():
        raise RuntimeError("QEMU is still running")


def snapshot_load(name: str, save_current_as: str | None = None):
    ensure_dirs()
    snap_dir = SNAP_DIR / safe_name(name)
    snap_vol = snap_dir / "vol"
    if name == save_current_as:
        raise ValueError("Choose a different name for the current state")
    for file in [snap_dir / "meta.json", snap_dir / "device.state",
                 *(snap_vol / f for f in ("active.ram", "data.img", "windows.vars"))]:
        if not file.is_file() or not file.stat().st_size or file.is_symlink():
            raise FileNotFoundError(f"Missing or invalid snapshot file: {file}")
    if snap_vol.is_symlink():
        raise ValueError("Refusing symlink")
    t0 = time.monotonic()
    next_vol = WINVM_DIR / f".next-{time.time_ns()}"
    old_vol = WINVM_DIR / f".previous-{time.time_ns()}"
    subvol_snapshot(snap_vol, next_vol)
    saved_prev = None
    try:
        if save_current_as:
            saved_prev = snapshot_save(save_current_as, keep_running=False)
        t_restore = time.monotonic()
        stop_qemu_fast()
        ACTIVE_VOL.rename(old_vol)
        next_vol.rename(ACTIVE_VOL)
        LAUNCH_ENV.write_text("WINVM_INCOMING=1\n")
        subprocess.run(["systemctl", "--user", "start", "winvm.service"], check=True)
        q = wait_qmp(timeout=10.0)
        q.cmd("migrate-set-capabilities", {
            "capabilities": [{"capability": "x-ignore-shared", "state": True}]
        })
        q.cmd("migrate-incoming", {"uri": f"file:{snap_dir / 'device.state'}"})
        wait_migrate_done(q, timeout=15.0)
        q.cmd("cont")
        if not q.cmd("query-status")["running"]:
            raise RuntimeError("Restored VM is not running")
        q.close()
    except Exception:
        if old_vol.exists():
            stop_qemu_fast()
            if ACTIVE_VOL.exists():
                ACTIVE_VOL.rename(next_vol)
            old_vol.rename(ACTIVE_VOL)
        subvol_delete(next_vol)
        raise
    finally:
        LAUNCH_ENV.write_text("WINVM_INCOMING=0\n")

    restore_ms = int((time.monotonic() - t_restore) * 1000)
    total_ms = int((time.monotonic() - t0) * 1000)

    try:
        subvol_delete(old_vol)
    except subprocess.CalledProcessError:
        print(f"Previous volume retained: {old_vol}", file=sys.stderr)

    STATE_FILE.write_text(json.dumps({"active_snapshot": name, "loaded_at": time.time()}))
    poke()
    return {
        "name": name,
        "restore_ms": restore_ms,
        "total_ms": total_ms,
        "saved_previous": saved_prev,
    }


def start_vm():
    ensure_dirs()
    LAUNCH_ENV.write_text("WINVM_INCOMING=0\n")
    subprocess.run(["systemctl", "--user", "start", "winvm.service"], check=True)
    poke()


def stop_vm_graceful(timeout=90.0):
    if not is_running():
        return
    try:
        q = QMPClient(timeout=2.0)
        try:
            q.cmd("system_powerdown")
        finally:
            q.close()
    except Exception:
        pass
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not is_running():
            return
        time.sleep(0.5)
    subprocess.run(["systemctl", "--user", "stop", "winvm.service"], check=False)


def cli(argv):
    parser = argparse.ArgumentParser(prog="winvm-ctl", description="One local KVM guest, many resumable workspaces")
    commands = parser.add_subparsers(dest="cmd")
    for action in ("start", "stop", "poke", "status"):
        commands.add_parser(action)
    commands.add_parser("cpus").add_argument("cores", type=float)
    commands.add_parser("balloon").add_argument("mb", type=int)
    acquire = commands.add_parser("acquire")
    acquire.add_argument("agent", type=safe_name)
    acquire.add_argument("base", nargs="?", type=safe_name)
    release = commands.add_parser("release")
    release.add_argument("agent", type=safe_name)
    release.add_argument("--no-save", action="store_true")
    snap = commands.add_parser("snap", aliases=["snaps", "snapshot", "snapshots"])
    actions = snap.add_subparsers(dest="action")
    actions.add_parser("list")
    actions.add_parser("prune")
    save = actions.add_parser("save")
    save.add_argument("name", type=safe_name)
    save.add_argument("--pin", action="store_true")
    load = actions.add_parser("load")
    load.add_argument("name", type=safe_name)
    load.add_argument("--save-current", type=safe_name)
    delete = actions.add_parser("delete")
    delete.add_argument("name", type=safe_name)
    delete.add_argument("--force", action="store_true", help="allow removal of a pinned snapshot")
    return parser.parse_args(argv)


def run(args):
    cmd = args.cmd or "status"
    lease = json.loads(LEASE_FILE.read_text()) if LEASE_FILE.exists() else None
    if cmd == "poke":
        poke()
        return
    if cmd == "status":
        running = is_running()
        return dict(running=running, pid=get_pid(), cpu_cap_cores=get_cpu_quota_cores(),
                    rss_mb=get_rss_mb() if running else 0,
                    balloon_mb=get_balloon_mb() if running else 0, lease=lease,
                    state=json.loads(STATE_FILE.read_text()) if STATE_FILE.exists() else None)
    if cmd == "cpus":
        set_cpus(args.cores)
        poke()
        return
    if cmd == "balloon":
        set_balloon(args.mb)
        poke()
        return
    if cmd == "acquire":
        own = safe_name("agent-" + args.agent)
        if lease and lease["agent"] == args.agent:
            if args.base or not is_running():
                raise ValueError("Release the current lease first")
            poke()
            return {"acquired": args.agent, "unchanged": True}
        target = args.base or (own if (SNAP_DIR / own).exists() else "clean-base")
        previous = safe_name("agent-" + lease["agent"]) if lease else None
        result = snapshot_load(target, previous)
        tmp = LEASE_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps({"agent": args.agent, "acquired_at": time.time()}))
        tmp.replace(LEASE_FILE)
        return {"acquired": args.agent, "result": result}
    if cmd == "release":
        if not lease or lease["agent"] != args.agent:
            raise ValueError("Not the lease holder")
        result = None if args.no_save else snapshot_save("agent-" + args.agent)
        LEASE_FILE.unlink()
        return {"released": args.agent, "saved": result}
    if cmd == "start":
        return start_vm()
    if cmd == "stop":
        if lease:
            raise ValueError("Release the lease before stopping")
        return stop_vm_graceful()
    if args.action == "save":
        return snapshot_save(args.name, pin=args.pin)
    if args.action == "load":
        if lease:
            raise ValueError("Release the lease before loading a snapshot")
        return snapshot_load(args.name, args.save_current)
    if args.action == "delete":
        d = SNAP_DIR / args.name
        if json.loads((d / "meta.json").read_text()).get("pinned") and not args.force:
            raise ValueError("Pinned snapshot; use --force to delete")
        delete_snapshot_dir(d)
        return {"deleted": args.name}
    if args.action == "prune":
        return {"pruned": prune_snapshots()}
    total, per = btrfs_snap_usage()
    items = [dict(json.loads((d / "meta.json").read_text()),
                  exclusive_mb=round(per[d.name] / 1024**2, 1)) for d in snapshots()]
    return dict(total_exclusive_gb=round(total / 1024**3, 2),
                budget_gb=SNAP_BUDGET_BYTES / 1024**3, snapshots=items)


def main():
    args = cli(sys.argv[1:])
    ensure_dirs()
    with LOCK_FILE.open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        result = run(args)
        if result is not None:
            print(json.dumps(result, indent=2))


if __name__ == "__main__":
    try:
        main()
    except (ValueError, OSError, RuntimeError, EOFError, subprocess.SubprocessError) as error:
        sys.exit(f"winvm-ctl: {error}")
