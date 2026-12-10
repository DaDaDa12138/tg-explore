#!/usr/bin/env bash
# Gate for tgcopy-media.service: exit 0 only when the rclone mount serves bytes.
#
# `mountpoint -q` alone is not enough: a FUSE daemon that died or lost its
# network keeps the mountpoint listed while every read returns EIO/ENOTCONN.
# Reading one byte of a real file is the cheapest check that still exercises
# the whole path (kernel FUSE -> rclone -> WebDAV -> tg-copy).
set -euo pipefail

MOUNT=${TGCOPY_MOUNT:-/mnt/tg-media}

if [ ! -d "$MOUNT" ]; then
  echo "mount probe: $MOUNT does not exist" >&2
  exit 1
fi
if ! mountpoint -q "$MOUNT"; then
  echo "mount probe: $MOUNT is not a mountpoint" >&2
  exit 1
fi
if ! timeout 10 stat -c '%i' "$MOUNT" >/dev/null; then
  echo "mount probe: cannot stat $MOUNT" >&2
  exit 1
fi

# An empty library is legal on first boot; only probe a file when one exists.
first=$(timeout 20 find "$MOUNT" -maxdepth 4 -type f -print -quit 2>/dev/null || true)
if [ -n "$first" ]; then
  if ! timeout 20 head -c 1 "$first" >/dev/null; then
    echo "mount probe: cannot read $first" >&2
    exit 1
  fi
  echo "mount probe: ready ($first)"
else
  echo "mount probe: ready (empty library)"
fi
