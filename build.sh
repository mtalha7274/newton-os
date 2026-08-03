#!/usr/bin/env bash
# Build the Newton OS ISO. archiso only runs on Arch, so the build happens inside
# an x86_64 Arch container; the profile in ./iso is mounted in, the ISO lands
# in ./dist.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
IMAGE=newton-os/archiso
PROFILE="$ROOT/iso"
OUT="$ROOT/dist"
# Reuses caches from before the Newton OS rename — they're just download
# caches keyed by URL, not part of the product, and starting cold here turned
# a routine rebuild into repeated multi-minute network hangs.
CACHE_VOLUME=ai-os-pacman-cache
PIP_CACHE_VOLUME=ai-os-pip-cache

# Docker Desktop keeps its credential helper outside the login PATH.
DOCKER_BIN=/Applications/Docker.app/Contents/Resources/bin
[ -d "$DOCKER_BIN" ] && PATH="$PATH:$DOCKER_BIN"

action=build
rebuild_image=0
for arg in "$@"; do
  case "$arg" in
    --init-releng) action=init-releng ;;
    --shell)       action=shell ;;
    --rebuild-image) rebuild_image=1 ;;
    -h|--help)
      cat <<'USAGE'
usage: ./build.sh [options]

  (no options)      build the ISO from ./iso into ./dist
  --init-releng     seed ./iso with the stock archiso releng profile
  --shell           drop into a root shell in the build container
  --rebuild-image   force a rebuild of the builder image
USAGE
      exit 0 ;;
    *) echo "unknown option: $arg" >&2; exit 2 ;;
  esac
done

docker info >/dev/null 2>&1 || {
  echo "docker daemon is not running — start Docker Desktop (or 'colima start')." >&2
  exit 1
}

if [ "$rebuild_image" = 1 ] || ! docker image inspect "$IMAGE" >/dev/null 2>&1; then
  echo "==> building $IMAGE (x86_64 Arch + archiso)"
  docker build --platform linux/amd64 -t "$IMAGE" -f "$ROOT/docker/Dockerfile.archiso" "$ROOT/docker"
fi

mkdir -p "$OUT"

echo "==> $action"
# Docker's built-in resolver drops Arch mirror lookups often enough to fail a
# 900MB pacstrap halfway through; go straight to public DNS.
docker run --rm --platform linux/amd64 \
  --privileged \
  --dns 1.1.1.1 --dns 8.8.8.8 \
  -v "$PROFILE:/profile" \
  -v "$OUT:/out" \
  -v "$ROOT:/src:ro" \
  -v "$ROOT/docker/entrypoint.sh:/usr/local/bin/entrypoint.sh:ro" \
  -v "$ROOT/docker/bake-daemon.sh:/usr/local/bin/bake-daemon.sh:ro" \
  -v "$CACHE_VOLUME:/var/cache/pacman/pkg" \
  -v "$PIP_CACHE_VOLUME:/root/.cache/pip" \
  -e HOST_UID="$(id -u)" \
  -e HOST_GID="$(id -g)" \
  "$IMAGE" "$action"

if [ "$action" = build ]; then
  echo
  echo "==> ISOs in dist/"
  ls -lh "$OUT"/*.iso 2>/dev/null || echo "  (none produced)"
fi
