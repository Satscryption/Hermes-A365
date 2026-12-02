#!/usr/bin/env bash
# Usage: scripts/check-rg-tags.sh [--subscription <id>] RESOURCE_GROUP KEY [KEY...]
# Exit 0 all keys present, 1 missing, 2 bad input. Needs az, jq.
set -euo pipefail
guid='^[0-9a-fA-F]{8}-([0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12}$'
sub=${ARM_SUBSCRIPTION_ID:-}
[[ ${1:-} == --subscription ]] && { [[ $# -ge 2 ]] || { echo "subscription must be set via --subscription or ARM_SUBSCRIPTION_ID" >&2; exit 2; }; sub=$2; shift 2; }
[[ $sub =~ $guid ]] || { echo "subscription must be set via --subscription or ARM_SUBSCRIPTION_ID" >&2; exit 2; }
az() { command az "$@" --subscription "$sub"; }
[[ $# -ge 2 ]] || { echo "usage: $0 [--subscription <id>] RESOURCE_GROUP KEY [KEY...]" >&2; exit 2; }
rg=$1; shift
[[ $rg =~ ^[A-Za-z0-9_.-]{1,90}$ ]] || { echo "RESOURCE_GROUP has unexpected characters" >&2; exit 2; }
for k; do [[ $k =~ ^[a-zA-Z0-9_.-]+$ && ${#k} -le 512 ]] || { echo "tag key has unexpected characters" >&2; exit 2; }; done
tags_json=$(az group show -n "$rg" --query tags -o json)
missing=0
for k; do jq -e --arg k "$k" '(. // {}) | has($k)' <<<"$tags_json" >/dev/null || { echo "missing tag key: $k"; missing=1; }; done
exit "$missing"
