#!/usr/bin/env bash
# Builds the daemon's virtualenv and stages it into the profile's airootfs.
#
# litellm and textual are not in the Arch repositories, so the daemon ships as a
# venv rather than a pacman package. The container is the same architecture and
# the same package snapshot as the ISO, so a venv built here runs there.
set -euo pipefail

SRC=/src
STAGE="${1:?usage: bake-daemon.sh <staged-profile-dir>}"
# Built at its final path, not in the staging tree: venv scripts hardcode an
# absolute shebang, so a venv created under the staging directory would point
# every entry point at a path that does not exist on the booted system.
VENV=/opt/newton-os/venv

[ -d "$SRC" ] || { echo "no repo mounted at $SRC" >&2; exit 1; }

# pip writes build artefacts next to the sources, and $SRC is mounted read-only.
rm -rf /tmp/src
cp -a "$SRC" /tmp/src
rm -rf /tmp/src/.git /tmp/src/.venv /tmp/src/dist /tmp/src/iso

container_python="$(python -c 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}")')"
iso_python="$(pacman -Si python | awk '/^Version/{print $3}' | cut -d. -f1,2)"
if [ "$container_python" != "$iso_python" ]; then
    echo "python mismatch: container has $container_python, the ISO would install $iso_python." >&2
    echo "The venv's shebangs and stdlib path would not resolve at boot." >&2
    exit 1
fi

echo "==> building the daemon venv on python $container_python"
rm -rf "$VENV"
python -m venv "$VENV"

# --only-binary is what keeps this survivable. The emulated container's DNS
# drops often enough that pip loses a wheel's metadata, and its resolver
# answers that by backtracking into ever-older source tarballs and trying to
# compile them — aiohttp alone will walk back through dozens of releases. Wheels
# only means a network blip fails fast and retries instead of grinding for
# hours. Our own package is the one thing that must still build from source.
# pip's own --timeout only bounds a single socket read, and does not fire
# reliably during a DNS or TLS hang — this happened for 25 minutes with zero
# output. `timeout` is the backstop: it bounds the whole attempt, so a hang
# gets killed and retried instead of blocking the build indefinitely.
pip_install() {
    timeout 300 "$VENV/bin/pip" install --quiet \
        --only-binary :all: --no-binary newton-os \
        --retries 10 --timeout 60 "$@"
}

for attempt in 1 2 3; do
    if pip_install /tmp/src; then
        break
    fi
    [ "$attempt" = 3 ] && { echo "pip install failed three times" >&2; exit 1; }
    echo "    pip attempt $attempt failed, retrying"
    sleep 10
done

[ -x "$VENV/bin/newton" ] || { echo "pip install produced no newton entry point" >&2; exit 1; }

# The daemon must never need the network to start — at boot it may have to run
# the wifi wizard before anything is reachable.
echo "==> checking newton starts with no network"
if command -v unshare >/dev/null && unshare -rn true 2>/dev/null; then
    unshare -rn "$VENV/bin/newton" --version
else
    echo "    (no network namespace available; running the check online)"
    "$VENV/bin/newton" --version
fi

mkdir -p "$STAGE/airootfs/opt/newton-os"
cp -a "$VENV" "$STAGE/airootfs/opt/newton-os/venv"
echo "==> staged $(du -sh "$STAGE/airootfs/opt/newton-os/venv" | cut -f1) of daemon into the airootfs"
