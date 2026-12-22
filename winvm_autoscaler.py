#!/usr/bin/env python3
"""
24/7 hot autoscaler for winvm:
- Idle floor (after 120s inactive): 1 vCPU / 2 GB RAM
- Active default (on SSH / RDP / winvm-desktop / winvm-ctl): 2 vCPU / 4 GB RAM
- Scales up fast under load up to 8 vCPU / 8 GB RAM
- Scales down slowly & conservatively with generous spare headroom
"""
import fcntl
import os
import subprocess
import sys
import time
from pathlib import Path

import winvm_engine as w

CPU_TIERS = [1, 2, 4, 6, 8]
RAM_TIERS = [2048, 4096, 6144, 8192]
IDLE_CPU = 1
IDLE_RAM = 2048
ACTIVE_MIN_CPU = 2
ACTIVE_MIN_RAM = 4096

WATCH_PORTS = {2222, 3389, 18901}
POLL_SEC = 2.0
IDLE_TIMEOUT_SEC = 120.0
CPU_SCALE_DOWN_HOLD_SEC = 60.0
RAM_SCALE_DOWN_HOLD_SEC = 90.0
CLK_TCK = os.sysconf(os.sysconf_names["SC_CLK_TCK"])


def has_active_connections() -> bool:
    try:
        out = subprocess.check_output(["ss", "-Htn", "state", "established"], text=True, stderr=subprocess.DEVNULL)
        for line in out.splitlines():
            parts = line.split()
            if len(parts) < 4:
                continue
            local = parts[2]
            if ":" in local:
                try:
                    port = int(local.rsplit(":", 1)[1])
                    if port in WATCH_PORTS and (w.WINVM_DIR / "forward-ports").exists():
                        return True
                except ValueError:
                    pass
    except Exception:
        pass
    return False


def get_last_poke() -> float:
    try:
        if w.POKE_FILE.exists():
            return float(w.POKE_FILE.read_text().strip())
    except Exception:
        pass
    return 0.0


def read_proc_cpu_ticks(pid: int) -> int | None:
    try:
        data = Path(f"/proc/{pid}/stat").read_text()
        rest = data.rsplit(")", 1)[1].split()
        # utime is field 14 -> index 11 after ')'; stime is field 15 -> index 12
        return int(rest[11]) + int(rest[12])
    except Exception:
        return None


def main():
    w.ensure_dirs()
    cur_cpu = ACTIVE_MIN_CPU
    cur_ram = ACTIVE_MIN_RAM
    last_active_ts = time.time()
    prev_pid = None
    prev_ticks = None
    prev_ts = None

    cpu_high_streak = 0
    ram_high_streak = 0
    cpu_low_since = None
    ram_low_since = None
    applied_once = False

    print("winvm-autoscaler started", flush=True)

    while True:
        time.sleep(POLL_SEC)
        now = time.time()

        # Skip if snapshot op holds lock
        try:
            lf = open(w.LOCK_FILE, "w")
            fcntl.flock(lf, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            continue

        try:
            if not w.is_running():
                prev_pid = None
                prev_ticks = None
                applied_once = False
                continue

            pid = w.get_pid()
            if not pid:
                continue

            # Measure CPU cores used over last interval
            if pid != prev_pid:
                applied_once = False
            ticks = read_proc_cpu_ticks(pid)
            cores_used = 0.0
            if pid == prev_pid and ticks is not None and prev_ticks is not None and prev_ts is not None:
                dt = max(now - prev_ts, 0.1)
                cores_used = max(0.0, (ticks - prev_ticks) / (CLK_TCK * dt))
            prev_pid, prev_ticks, prev_ts = pid, ticks, now

            rss_mb = w.get_rss_mb()

            # Detect activity
            conn_active = has_active_connections()
            poke_age = now - get_last_poke()
            if conn_active or poke_age < 5.0:
                last_active_ts = now
            idle_for = now - last_active_ts

            if not applied_once:
                # Sync state with running VM on startup / after restore
                cur_cpu = ACTIVE_MIN_CPU if idle_for < IDLE_TIMEOUT_SEC else IDLE_CPU
                cur_ram = ACTIVE_MIN_RAM if idle_for < IDLE_TIMEOUT_SEC else IDLE_RAM
                w.set_cpus(cur_cpu)
                w.set_balloon(cur_ram)
                applied_once = True
                print(f"init: cpus={cur_cpu} ram={cur_ram}MB (idle_for={idle_for:.0f}s)", flush=True)
                continue

            # Idle check (>= 2 minutes inactive AND low background CPU)
            if idle_for >= IDLE_TIMEOUT_SEC and cores_used < 0.5:
                if cur_cpu != IDLE_CPU or cur_ram != IDLE_RAM:
                    cur_cpu = IDLE_CPU
                    cur_ram = IDLE_RAM
                    w.set_cpus(cur_cpu)
                    w.set_balloon(cur_ram)
                    cpu_high_streak = ram_high_streak = 0
                    cpu_low_since = ram_low_since = None
                    print(f"idle({idle_for:.0f}s): scaled down to {cur_cpu} vCPU / {cur_ram} MB", flush=True)
                continue

            # Active! Immediately jump out of idle floor to default 2 vCPU / 4 GB
            desired_cpu = max(cur_cpu, ACTIVE_MIN_CPU)
            desired_ram = max(cur_ram, ACTIVE_MIN_RAM)

            # Fast scale UP on load
            if cores_used > 0.70 * desired_cpu:
                cpu_high_streak += 1
                cpu_low_since = None
                if cpu_high_streak >= 2:
                    idx = CPU_TIERS.index(desired_cpu)
                    if idx + 1 < len(CPU_TIERS):
                        desired_cpu = CPU_TIERS[idx + 1]
                        cpu_high_streak = 0
            else:
                cpu_high_streak = 0
                # Conservative slow scale DOWN (must be well below the LOWER tier)
                idx = CPU_TIERS.index(desired_cpu)
                if idx > CPU_TIERS.index(ACTIVE_MIN_CPU):
                    lower_cpu = CPU_TIERS[idx - 1]
                    if cores_used < 0.35 * lower_cpu:
                        if cpu_low_since is None:
                            cpu_low_since = now
                        elif now - cpu_low_since >= CPU_SCALE_DOWN_HOLD_SEC:
                            desired_cpu = lower_cpu
                            cpu_low_since = None
                    else:
                        cpu_low_since = None

            if rss_mb > 0.80 * desired_ram:
                ram_high_streak += 1
                ram_low_since = None
                if ram_high_streak >= 2:
                    idx = RAM_TIERS.index(desired_ram)
                    if idx + 1 < len(RAM_TIERS):
                        desired_ram = RAM_TIERS[idx + 1]
                        ram_high_streak = 0
            else:
                ram_high_streak = 0
                idx = RAM_TIERS.index(desired_ram)
                if idx > RAM_TIERS.index(ACTIVE_MIN_RAM):
                    lower_ram = RAM_TIERS[idx - 1]
                    # Keep at least 35% spare headroom above RSS before stepping down
                    if rss_mb < 0.65 * lower_ram:
                        if ram_low_since is None:
                            ram_low_since = now
                        elif now - ram_low_since >= RAM_SCALE_DOWN_HOLD_SEC:
                            desired_ram = lower_ram
                            ram_low_since = None
                    else:
                        ram_low_since = None

            if desired_cpu != cur_cpu:
                w.set_cpus(desired_cpu)
                print(f"cpu {cur_cpu} -> {desired_cpu} vCPU (load={cores_used:.2f} cores)", flush=True)
                cur_cpu = desired_cpu
            if desired_ram != cur_ram:
                w.set_balloon(desired_ram)
                print(f"ram {cur_ram} -> {desired_ram} MB (rss={rss_mb} MB)", flush=True)
                cur_ram = desired_ram
        except Exception as e:
            print(f"autoscaler tick warning: {e}", file=sys.stderr, flush=True)
        finally:
            try:
                fcntl.flock(lf, fcntl.LOCK_UN)
                lf.close()
            except Exception:
                pass


if __name__ == "__main__":
    main()
