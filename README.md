# winvm

Give several trusted agents their own resumable Windows desktops on **one Linux KVM host**. Only one desktop runs at a time. Switch workspaces with a CLI and pick up with the same open apps, RAM and disk.

```bash
# Once, from a clean guest with the desktop ready
winvm-ctl snap save clean-base --pin
winvm-ctl acquire editor
# Open Notepad and type something without saving it.
winvm-ctl acquire reviewer  # saves editor, restores clean-base
winvm-ctl acquire editor    # saves reviewer, brings back the unsaved text
winvm-ctl release editor
```

**Experimental.** Intended for a dedicated Linux user and trusted workloads. A lease is a coordination mechanism. Anyone with access to the host account can read all guest state. Keep separate backups and use a disposable guest for your first run.

[Setup](#setup) · [CLI](#cli) · [Desktop control](windows/README.md) · [Verification](#verification)

## How it works

QEMU maps guest RAM into a shared file. That file, the raw disk and writable UEFI variables live in one Btrfs subvolume. At save time the controller pauses the VM, asks QEMU to serialize device state with `x-ignore-shared`, flushes the files and creates a read-only Btrfs snapshot. Then it resumes the guest.

```text
 active/                       snapshots/agent-editor/
   active.ram  ─┐                 vol/  (read-only)
   data.img    ─┼─ Btrfs CoW ──►    active.ram, data.img, windows.vars
   windows.vars─┘                 device.state  ◄── QEMU migration
                                  meta.json     ◄── controller
```

For a restore, winvm clones the saved subvolume, stops QEMU, swaps the active directory and starts QEMU with incoming migration deferred. QEMU loads the device state and resumes against the cloned files. RAM pages are read on demand. The controller checks that QEMU reports a running guest before removing the prior volume.

In an early Windows desktop test the original implementation restored in **330–386 ms**. In a separate smoke run of this extraction on QEMU 8.2.2 with KVM, OVMF and a blank 128 MiB disk, four restores took **307–373 ms**. These are small samples. The CLI's `restore_ms` measures from stopping QEMU through the running-state check. `total_ms` includes cloning and the optional outgoing save. Neither measures time until an application responds. Cold storage, dirty pages, guest workload and host memory pressure matter.

## Setup

Use an x86-64 Linux host with accessible `/dev/kvm`, systemd user services, a delegated CPU controller, Python 3.10+, Bash, QEMU system x86 with user networking, Btrfs tools, iproute2 and a matching OVMF firmware pair. The launcher assigns eight virtual CPUs and 8 GiB of file-backed RAM. Leave additional memory for Linux. [winvm.nix](winvm.nix) provides host packages and KVM group membership for NixOS.

Bring your own **powered-off**, licensed, UEFI-bootable raw Windows disk with VirtIO SCSI, display and network drivers already installed. Install the VirtIO balloon driver for dynamic RAM targets. The example hardware profile has no TPM or Secure Boot. Do not use a disk bound to another machine's TPM. No Microsoft files, agent binaries, keys or guest state are distributed here.

1. Clone this repository as the unprivileged VM owner. Use a fresh account with no existing winvm services. Ensure the user service manager can find Python, Bash and QEMU on its PATH.
2. Put the data directory on Btrfs. Give the owner permission to create and delete subvolumes on this dedicated volume. The launcher expects a home path without commas. If your home is on another filesystem, symlink the **data directory** to a private directory on Btrfs before proceeding.
3. Set the three source paths below to your own files. Use a matching private copy of your guest's variable store if it already has one.

```bash
git clone https://github.com/hackthe-world/winvm.git
cd winvm
export PATH="$HOME/.local/bin:$PATH"
./install.sh
```

```bash
# Run in Bash after setting DISK, OVMF_CODE and OVMF_VARS to absolute paths.
(
  set -eu
  umask 077
  D="$HOME/.local/share/winvm/data"
  mkdir -p "$D/storage"
  test "$(stat -f -c %T "$D")" = btrfs
  test ! -e "$D/storage/windows.rom"
  btrfs subvolume create "$D/active"
  cp --reflink=auto --sparse=always "$DISK" "$D/active/data.img"
  cp "$OVMF_CODE" "$D/storage/windows.rom"
  cp "$OVMF_VARS" "$D/active/windows.vars"
  chmod 600 "$D/active/"{data.img,windows.vars}
)
winvm-ctl start
winvm-ctl status
```

Connect a Unix-socket-capable VNC viewer to `$XDG_RUNTIME_DIR/winvm/vnc.sock`. No TCP listener is required. The default guest has outbound user-mode networking. For optional loopback SSH, RDP and desktop control see [Windows setup](windows/README.md). Take the pinned base snapshot only after setup. For startup at login, enable the VM user service with `systemctl --user enable winvm.service`.

## CLI

| Command after `winvm-ctl` | Effect |
| --- | --- |
| `status`, `start`, `stop`, `poke` | Inspect resources, boot, request shutdown or signal activity. Stop falls back to terminating QEMU after 90 seconds. |
| `snap save NAME [--pin]` | Pause briefly and save live state. Reusing an unpinned name replaces it. |
| `snap load NAME [--save-current OTHER]` | Replace the current VM. Omit the flag only when the current state can be discarded. |
| `snap list`, `snap prune` | Inspect approximate exclusive space or prune oldest eligible snapshots above 20 GiB. |
| `snap delete NAME [--force]` | Delete one snapshot. Pinned snapshots require the flag. |
| `acquire AGENT [BASE]` | Save the previous holder and load BASE, the agent's own snapshot or clean-base. |
| `release AGENT [--no-save]` | Save by default and clear the lease. The desktop keeps running. |
| `cpus N`, `balloon MB` | Set CPU quota in core equivalents or guest RAM target in MiB. |

`snap`, `snaps`, `snapshot` and `snapshots` are aliases. Reserve `agent-*` names for leases. A manual load or the first acquire can discard unsaved work. Save it first. Lease records live in the user runtime directory and disappear on reboot. Automatic pruning after a normal save excludes pinned snapshots, agent snapshots and the new save. Shared extents, active files and retained failed operations can still fill the disk. Monitor free space independently.

### Optional autoscaler

Run `systemctl --user enable --now winvm-autoscaler.service`. Every two seconds it samples QEMU CPU usage and host RSS. Activity starts at two cores of quota and a 4 GiB balloon target. After two quiet minutes the idle target is one core and 2 GiB. Under load the limits scale up to eight cores and 8 GiB. The guest still sees eight vCPUs. Ballooning depends on the guest driver and RSS only estimates guest demand. Use `poke` for local VNC or automation that the connection monitor cannot see. A persistent SSH tunnel can keep the guest active. Disable the autoscaler for manual control.

### Recovery and limits

- Keep the QEMU version, CPU model, firmware, machine topology and forwarded ports stable across restores. Save a cold backup before upgrades.
- A snap includes credentials in memory. Protect the entire data directory. Restoring can replay old sessions, clocks and network state. Remote services and files outside the volume do not roll back.
- On a failed incoming migration the controller attempts to put the previous active directory back. Inspect `journalctl --user -u winvm.service` and any hidden previous volumes before restarting. A cold start loses unsaved RAM. Use a known-good snap to resume.
- The lock serializes CLI mutations. Do not run unrelated QEMU processes on these files or manually restart the unit during a switch.

## Verification

Run `python3 -m unittest discover -s tests -v` for host-independent tests. [tests/smoke.sh](tests/smoke.sh) exercises actual KVM switches with two different marker files. Run it **only on a fresh disposable installation** with no snapshots, no lease and a booted blank guest using `WINVM_DISPOSABLE=yes tests/smoke.sh`. It changes live state and leaves test snapshots. For Windows, repeat the Notepad example and verify the unsaved text after switching back.

MIT · [License](LICENSE)
