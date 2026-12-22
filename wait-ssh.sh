#!/usr/bin/env bash
set -euo pipefail
# Bound the number of attempts, even during first boot.
for ((i=0;i<30;i++)); do
  if timeout 10 ssh -o BatchMode=yes -o HostKeyAlias=winvm -p 2222 -l "${WINVM_USER:?set WINVM_USER}" 127.0.0.1 'echo ready'; then exit 0; fi
  sleep 2
done
exit 1
