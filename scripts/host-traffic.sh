#!/bin/sh
# Report this machine's NIC counters and disk usage to tg-copy so the traffic
# page can show what the whole host used, not just what the forwarder moved.
#
# The container cannot read either of these itself: /proc/net/dev and
# /sys/class/net inside a container describe the container's own network
# namespace, and Docker (images, build cache) is not reachable without a socket.
# Running this from the host's cron keeps the container unprivileged.
#
# Install:
#   install -m 0755 scripts/host-traffic.sh /usr/local/bin/tgcopy-traffic.sh
#   printf '%s\n' "<METRICS_TOKEN>" > /etc/tgcopy-traffic.token && chmod 600 /etc/tgcopy-traffic.token
#   printf '%s\n' '*/5 * * * * root /usr/local/bin/tgcopy-traffic.sh' > /etc/cron.d/tgcopy-traffic
#
# Environment overrides: TGCOPY_URL, TGCOPY_TOKEN_FILE, TGCOPY_IFACE, TGCOPY_DISK_PATH.
set -eu

URL="${TGCOPY_URL:-http://127.0.0.1:8000}"
TOKEN_FILE="${TGCOPY_TOKEN_FILE:-/etc/tgcopy-traffic.token}"
DISK_PATH="${TGCOPY_DISK_PATH:-/}"

token=""
if [ -r "$TOKEN_FILE" ]; then
  token=$(cat "$TOKEN_FILE")
fi
if [ -z "$token" ]; then
  echo "host-traffic: no token in $TOKEN_FILE" >&2
  exit 1
fi

iface="${TGCOPY_IFACE:-}"
if [ -z "$iface" ]; then
  # Destination 00000000 in /proc/net/route is the default route.
  iface=$(awk '$2 == "00000000" { print $1; exit }' /proc/net/route 2>/dev/null || true)
fi
if [ -z "$iface" ]; then
  echo "host-traffic: no default route, set TGCOPY_IFACE" >&2
  exit 1
fi

rx_file="/sys/class/net/$iface/statistics/rx_bytes"
tx_file="/sys/class/net/$iface/statistics/tx_bytes"
if [ ! -r "$rx_file" ] || [ ! -r "$tx_file" ]; then
  echo "host-traffic: cannot read counters for $iface" >&2
  exit 1
fi

rx=$(cat "$rx_file")
tx=$(cat "$tx_file")
boot=$(cat /proc/sys/kernel/random/boot_id 2>/dev/null || echo unknown)

# One filesystem is enough: the data volume lives on the host's root disk.
disk_total=0
disk_used=0
disk_free=0
if sizes=$(df -Pk "$DISK_PATH" 2>/dev/null | awk 'NR==2 { print $2 * 1024, $3 * 1024, $4 * 1024 }'); then
  if [ -n "$sizes" ]; then
    # shellcheck disable=SC2086
    set -- $sizes
    disk_total=$1
    disk_used=$2
    disk_free=$3
  fi
fi

# Docker sizes come as "8.753GB" or "0B" (decimal units), sometimes followed by
# " (72%)"; turn them into plain bytes.
to_bytes() {
  awk -v value="$1" 'BEGIN {
    number = value
    sub(/[A-Za-z]+$/, "", number)
    if (number == "") { print 0; exit }
    unit = value
    sub(/^[0-9.]+/, "", unit)
    split("B kB MB GB TB PB", names, " ")
    power = 0
    for (i = 1; i <= 6; i++) if (names[i] == unit) power = i - 1
    scale = 1
    for (i = 0; i < power; i++) scale *= 1000
    printf "%.0f\n", number * scale
  }'
}

docker_json=""
if command -v docker >/dev/null 2>&1; then
  images=0
  images_reclaimable=0
  containers=0
  volumes=0
  cache=0
  seen=0
  # A heredoc keeps the loop in this shell, so the variables survive it.
  while IFS='|' read -r kind size reclaimable; do
    [ -n "${kind:-}" ] || continue
    bytes=$(to_bytes "${size%% *}")
    reclaim=$(to_bytes "${reclaimable%% *}")
    case "$kind" in
      Images) images=$bytes; images_reclaimable=$reclaim ;;
      Containers) containers=$bytes ;;
      "Local Volumes") volumes=$bytes ;;
      "Build Cache") cache=$bytes ;;
      *) continue ;;
    esac
    seen=1
  done <<EOF
$(docker system df --format '{{.Type}}|{{.Size}}|{{.Reclaimable}}' 2>/dev/null || true)
EOF
  if [ "$seen" = "1" ]; then
    docker_json=$(printf ',"docker":{"images":%s,"images_reclaimable":%s,"containers":%s,"volumes":%s,"cache":%s}' \
      "$images" "$images_reclaimable" "$containers" "$volumes" "$cache")
  fi
fi

payload=$(printf '{"rx":%s,"tx":%s,"iface":"%s","boot_id":"%s","disk":{"path":"%s","total":%s,"used":%s,"free":%s%s}}' \
  "$rx" "$tx" "$iface" "$boot" "$DISK_PATH" "$disk_total" "$disk_used" "$disk_free" "$docker_json")

curl -fsS -m 10 \
  -H "Authorization: Bearer $token" \
  -H "Content-Type: application/json" \
  -d "$payload" \
  "$URL/api/traffic/host" >/dev/null
