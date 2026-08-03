#!/usr/bin/env bash
# Runs inside the amd64 Arch container. /profile is the archiso profile,
# /out is the host's dist/ directory.
set -euo pipefail

PROFILE=/profile
OUT=/out
# mkarchiso chowns, mounts and builds squashfs in here. It must live on the
# container's own filesystem — a macOS bind mount cannot represent the
# ownership and device nodes it needs.
WORK=/tmp/archiso-work
BUILD_PROFILE=/tmp/profile

case "${1:-build}" in
  init-releng)
    if [ -n "$(ls -A "$PROFILE" 2>/dev/null | grep -v '^README.md$' || true)" ]; then
      echo "refusing to overwrite: $PROFILE already has files beyond README.md" >&2
      exit 1
    fi
    cp -r /usr/share/archiso/configs/releng/. "$PROFILE"/
    chown -R "${HOST_UID:-0}:${HOST_GID:-0}" "$PROFILE"
    echo "copied the stock releng profile into iso/"
    ;;

  build)
    [ -f "$PROFILE/profiledef.sh" ] || {
      echo "no profiledef.sh in iso/ — not an archiso profile." >&2
      echo "run ./build.sh --init-releng to start from the stock profile." >&2
      exit 1
    }

    # Build from a copy so the profile's pacman.conf can carry the emulation
    # workarounds without them leaking into the repo. mkarchiso runs pacstrap
    # itself, so these have to be config options — there is no command line to
    # pass flags on. DisableSandbox: see Dockerfile. DisableDownloadTimeout:
    # emulated throughput trips pacman's "less than 1 byte/sec" stall detector.
    rm -rf "$BUILD_PROFILE" "$WORK"
    cp -a "$PROFILE" "$BUILD_PROFILE"
    sed -i '/^\[options\]/a DisableSandbox\nDisableDownloadTimeout' \
      "$BUILD_PROFILE/pacman.conf"

    /usr/local/bin/bake-daemon.sh "$BUILD_PROFILE"

    mkdir -p "$WORK" "$OUT"
    mkarchiso -v -w "$WORK" -o "$OUT" "$BUILD_PROFILE"

    # mkarchiso writes as root; hand the result back to the invoking host user.
    if [ -n "${HOST_UID:-}" ]; then
      chown -R "$HOST_UID:${HOST_GID:-$HOST_UID}" "$OUT"
    fi
    ;;

  shell)
    exec /bin/bash
    ;;

  *)
    exec "$@"
    ;;
esac
