#!/usr/bin/env bash
set -euo pipefail

umask 077
WINVM_DIR="$HOME/.local/share/winvm/data"
ACTIVE_DIR="$WINVM_DIR/active"
STORAGE_DIR="$WINVM_DIR/storage"
RUN_DIR="$XDG_RUNTIME_DIR/winvm"
mkdir -p "$RUN_DIR"
[[ "$HOME" != *','* && "$RUN_DIR" != *','* ]] || exit 1
for file in "$ACTIVE_DIR/data.img" "$ACTIVE_DIR/windows.vars" "$STORAGE_DIR/windows.rom"; do
  [[ -s "$file" ]] || { echo "Missing $file" >&2; exit 1; }
done

RAM_FILE="$ACTIVE_DIR/active.ram"
if [ ! -e "$RAM_FILE" ]; then
  [[ ${WINVM_INCOMING:-0} == 0 ]] || exit 1
  truncate -s 8G "$RAM_FILE"
fi

EXTRA_ARGS=()
network=user,id=hostnet0
if [[ -f "$WINVM_DIR/forward-ports" ]]; then
  network+=",hostfwd=tcp:127.0.0.1:2222-:22,hostfwd=tcp:127.0.0.1:3389-:3389"
fi
if [ "${WINVM_INCOMING:-0}" = "1" ]; then
  EXTRA_ARGS+=(-incoming defer)
fi

rm -f "$RUN_DIR/vnc.sock" "$RUN_DIR/qmp.sock" "$RUN_DIR/monitor.sock"

exec qemu-system-x86_64 \
  -nodefaults \
  -machine type=q35,smm=off,graphics=off,vmport=off,dump-guest-core=off,hpet=off,accel=kvm,memory-backend=mem0 \
  -enable-kvm \
  -global kvm-pit.lost_tick_policy=discard \
  -cpu host,migratable=on,hv-relaxed,hv-vapic,hv-spinlocks=0x1fff,hv-time,hv-vpindex,hv-runtime,hv-synic,hv-stimer,hv-reset,hv-frequencies \
  -smp 8,sockets=1,dies=1,cores=8,threads=1 \
  -m 8G \
  -object "memory-backend-file,id=mem0,size=8G,mem-path=$RAM_FILE,share=on,discard-data=off" \
  -name Windows,process=winvm-qemu \
  -smbios type=1,serial=Defaultstring \
  -pidfile "$RUN_DIR/qemu.pid" \
  -display none \
  -vnc "unix:$RUN_DIR/vnc.sock" \
  -device virtio-vga \
  -qmp "unix:$RUN_DIR/qmp.sock,server=on,wait=off" \
  -monitor "unix:$RUN_DIR/monitor.sock,server=on,wait=off" \
  -device qemu-xhci,id=xhci,p2=7,p3=7 \
  -device usb-tablet \
  -netdev "$network" \
  -device virtio-net-pci,id=net0,netdev=hostnet0,romfile= \
  -object iothread,id=io2 \
  -drive "file=$ACTIVE_DIR/data.img,id=data3,format=raw,cache=none,aio=native,discard=unmap,detect-zeroes=on,if=none" \
  -device virtio-scsi-pci,id=scsi0,bus=pcie.0,addr=0xa,iothread=io2,hotplug=off \
  -device scsi-hd,drive=data3,bus=scsi0.0,channel=0,scsi-id=0,lun=0,rotation_rate=1,bootindex=3 \
  -rtc base=localtime \
  -global ICH9-LPC.disable_s3=1 \
  -global ICH9-LPC.disable_s4=1 \
  -drive "file=$STORAGE_DIR/windows.rom,if=pflash,unit=0,format=raw,readonly=on" \
  -drive "file=$ACTIVE_DIR/windows.vars,if=pflash,unit=1,format=raw" \
  -object rng-random,id=objrng0,filename=/dev/urandom \
  -device virtio-rng-pci,rng=objrng0,id=rng0,bus=pcie.0 \
  -device virtio-balloon-pci,id=balloon0,free-page-reporting=on \
  -fw_cfg name=opt/org.tianocore/UninstallMemAttrProtocol,string=y \
  "${EXTRA_ARGS[@]}"
