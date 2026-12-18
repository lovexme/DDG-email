#!/usr/bin/env bash
# Read-only verification of the isolated administrative service; never installs or starts it.
set -euo pipefail

if [[ $# -ne 0 ]]; then
  printf 'Usage: %s (checks the local admin service only)\n' "$0" >&2
  exit 2
fi

unit=duck-mail-pool-webui.service
if ! systemctl is-active --quiet "$unit"; then
  printf 'Administrative service is not active. No deployment changes were made.\n' >&2
  exit 1
fi

if ! curl --noproxy '*' --fail --silent --show-error --output /dev/null \
  --connect-timeout 1 --max-time 2 --retry 2 --retry-delay 1 --retry-max-time 7 \
  http://127.0.0.1:5910/api/health; then
  printf 'Administrative service is not ready. Check the local service journal.\n' >&2
  exit 1
fi
printf 'Local administrative service is ready. No deployment changes were made.\n'
