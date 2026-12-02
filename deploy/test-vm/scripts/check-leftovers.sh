#!/usr/bin/env bash
# Read-only leftover check after terraform destroy. Never changes anything.
#
# Usage: scripts/check-leftovers.sh [--subscription <id>] NAME_PREFIX [OS_DISK_NAME]
# Subscription via --subscription or ARM_SUBSCRIPTION_ID. Optional LEFTOVER_TAG. Exits 0/1/2.
set -euo pipefail

guid='^[0-9a-fA-F]{8}-([0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12}$'
sub=${ARM_SUBSCRIPTION_ID:-}
[[ ${1:-} == --subscription ]] && { [[ $# -ge 2 ]] || { echo "subscription must be set via --subscription or ARM_SUBSCRIPTION_ID" >&2; exit 2; }; sub=$2; shift 2; }
[[ $sub =~ $guid ]] || { echo "subscription must be set via --subscription or ARM_SUBSCRIPTION_ID" >&2; exit 2; }
az() { command az "$@" --subscription "$sub"; }

[[ $# -ge 1 && $# -le 2 ]] || { echo "usage: $0 [--subscription <id>] NAME_PREFIX [OS_DISK_NAME]" >&2; exit 2; }
prefix=$1
disk=${2:-}
[[ $prefix =~ ^[a-z0-9-]{3,20}$ ]] || { echo "NAME_PREFIX must match ^[a-z0-9-]{3,20}$" >&2; exit 2; }
[[ -z $disk || $disk =~ ^[A-Za-z0-9_.-]{1,80}$ ]] || { echo "OS_DISK_NAME has unexpected characters" >&2; exit 2; }
left=0

found() {
  local what=$1 n=$2
  if [[ $n != 0 ]]; then
    echo "LEFTOVER $what: $n"
    left=1
  else
    echo "ok $what: 0"
  fi
}

for rg in "$prefix-rg" "$prefix-bot-rg"; do
  if [[ $(az group exists -n "$rg") == false ]]; then
    echo "ok resource group $rg: absent"
  else
    echo "LEFTOVER resource group $rg"
    left=1
  fi
done
found "resources named $prefix*" "$(az resource list --query "length([?starts_with(name, '$prefix')])" -o tsv)"
disk_q="starts_with(name, '$prefix-vm_')"
[[ -n $disk ]] && disk_q="$disk_q || name == '$disk'"
found "OS disks" "$(az resource list --resource-type Microsoft.Compute/disks --query "length([?$disk_q])" -o tsv)"
if [[ -n ${LEFTOVER_TAG:-} ]]; then
  found "resources tagged $LEFTOVER_TAG" "$(az resource list --tag "$LEFTOVER_TAG" --query 'length(@)' -o tsv)"
  found "resource groups tagged $LEFTOVER_TAG" "$(az group list --tag "$LEFTOVER_TAG" --query 'length(@)' -o tsv)"
fi
echo "NetworkWatcherRG is created by Azure per subscription and is not a leftover of this module."
exit "$left"
