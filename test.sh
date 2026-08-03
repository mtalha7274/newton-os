#!/usr/bin/env bash
# Boot the newest ISO in dist/ under QEMU.
#
# This is an Apple Silicon host running an x86_64 guest, so there is no
# hardware acceleration — QEMU emulates the CPU with TCG and the guest runs
# several times slower than native. Boot takes minutes, not seconds.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DIST="$ROOT/dist"
DISK="$DIST/test-disk.qcow2"
DISK_SIZE=20G
RAM=4G
CORES=2

iso=""
fresh=0
uefi=0
serial=0
installed=0

while [ $# -gt 0 ]; do
  case "$1" in
    --fresh)     fresh=1 ;;
    --uefi)      uefi=1 ;;
    --serial)    serial=1 ;;
    --installed) installed=1 ;;
    --iso)       iso="${2:?--iso needs a path}"; shift ;;
    -h|--help)
      cat <<'USAGE'
usage: ./test.sh [options]

  (no options)   boot the newest dist/*.iso from cdrom, 4G RAM, 2 cores
  --fresh        recreate the scratch disk first (clean first-boot test)
  --iso PATH     boot a specific ISO instead of the newest
  --installed    boot the scratch disk first, to test an installed system
  --uefi         boot via UEFI firmware instead of BIOS
  --serial       console in this terminal, so paste and scrollback work.
                 Best for entering an API key. No tty2 switching.
USAGE
      exit 0 ;;
    *) echo "unknown option: $1" >&2; exit 2 ;;
  esac
  shift
done

command -v qemu-system-x86_64 >/dev/null || {
  echo "qemu-system-x86_64 not found — run 'brew install qemu'." >&2
  exit 1
}

mkdir -p "$DIST"

if [ -z "$iso" ] && [ "$installed" = 0 ]; then
  iso="$(ls -t "$DIST"/*.iso 2>/dev/null | head -1 || true)"
  [ -n "$iso" ] || {
    echo "no ISO in dist/ — run ./build.sh first, or pass --iso PATH." >&2
    exit 1
  }
fi
[ -z "$iso" ] || [ -f "$iso" ] || { echo "no such ISO: $iso" >&2; exit 1; }

if [ "$fresh" = 1 ] && [ -f "$DISK" ]; then
  echo "==> recreating scratch disk"
  rm -f "$DISK"
fi
if [ ! -f "$DISK" ]; then
  qemu-img create -f qcow2 "$DISK" "$DISK_SIZE" >/dev/null
  echo "==> created $DISK ($DISK_SIZE)"
fi

args=(
  -machine q35
  -accel tcg,thread=multi
  -cpu max
  -m "$RAM"
  -smp "$CORES"
  -drive "file=$DISK,if=virtio,format=qcow2"
  -netdev user,id=net0
  -device virtio-net-pci,netdev=net0
  # A text console never needs the mouse, but QEMU still grabs and hides it by
  # default because a PS/2 mouse reports relative motion, which needs exclusive
  # input to track. A tablet reports absolute coordinates instead, so QEMU never
  # captures the pointer in the first place — nothing to release.
  -usb
  -device usb-tablet
  -name "newton-os test"
)

if [ -n "$iso" ]; then
  args+=(-cdrom "$iso")
fi
if [ "$installed" = 1 ]; then
  args+=(-boot order=cd)
else
  args+=(-boot order=dc)
fi

if [ "$uefi" = 1 ]; then
  firmware="$(brew --prefix qemu 2>/dev/null)/share/qemu/edk2-x86_64-code.fd"
  [ -f "$firmware" ] || { echo "UEFI firmware not found at $firmware" >&2; exit 1; }
  vars="$DIST/uefi-vars.fd"
  [ -f "$vars" ] || cp "$(brew --prefix qemu)/share/qemu/edk2-i386-vars.fd" "$vars"
  args+=(
    -drive "if=pflash,format=raw,readonly=on,file=$firmware"
    -drive "if=pflash,format=raw,file=$vars"
  )
fi

if [ "$serial" = 1 ]; then
  # The guest console lands in this terminal, so the host's own copy/paste and
  # scrollback work — which is the only comfortable way to enter an API key.
  args+=(-nographic)
else
  args+=(-display cocoa,zoom-to-fit=on)
fi

echo "==> booting ${iso:-$DISK}"
echo "    ${RAM} RAM · ${CORES} cores · TCG emulation (slow: allow several minutes)"
if [ "$serial" = 1 ]; then
  echo "    paste works here; quit with Ctrl-A then X"
else
  echo "    tty switching: Ctrl-Alt-2 in the QEMU window (mouse is never grabbed)"
  echo "    no paste into this window — use --serial to enter an API key"
fi
echo

exec qemu-system-x86_64 "${args[@]}"
