#!/usr/bin/env bash
# Only for a throwaway, booted guest with no leases or snapshots!
set -euo pipefail
D="$HOME/.local/share/winvm/data"
[[ ${WINVM_DISPOSABLE:-} == yes && ! -e $D/active/marker && ! -e $XDG_RUNTIME_DIR/winvm/lease.json ]] || exit 1
[[ -z $(ls -A "$D/snapshots") ]] || exit 1
winvm-ctl snap save clean-base --pin
winvm-ctl acquire alpha
echo blue > "$D/active/marker"
winvm-ctl acquire beta
[[ ! -e $D/active/marker ]]
echo orange > "$D/active/marker"
winvm-ctl release beta
winvm-ctl acquire alpha
grep -x blue "$D/active/marker"
winvm-ctl release alpha
winvm-ctl acquire beta
grep -x orange "$D/active/marker"
winvm-ctl release beta
winvm-ctl snap list
