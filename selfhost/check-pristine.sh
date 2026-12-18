#!/bin/sh
# check-pristine.sh DIR INVENTORY PRISTINE
#
# Refuse (exit 1) unless the files named in INVENTORY (one per line) are
# exactly the files listed in PRISTINE (sha256sum format), and each file in
# DIR matches its hash there. Used by run-ha-smoke.sh to make sure the
# built-in integration is the one 2026.12.2 ships.
set -e
dir=$1 inventory=$2 pristine=$3
expected=$(sort "$inventory" | tr '\n' ' ')
listed=$(awk '{sub(/^\*/, "", $2); print $2}' "$pristine" | sort | tr '\n' ' ')
if [ "$expected" != "$listed" ]; then
  echo "pristine inventory mismatch: expected [$expected] listed [$listed]" >&2
  exit 1
fi
# "|| [ -n ... ]" also reads a last line with no newline after it.
while read -r hash name || [ -n "$hash" ]; do
  name=${name#\*}
  actual=$(sha256sum "$dir/$name" | cut -d' ' -f1)
  if [ "$actual" != "$hash" ]; then
    echo "built-in $name was changed; refusing to run" >&2
    exit 1
  fi
done < "$pristine"
echo "built-in integration pristine: $(wc -l < "$pristine" | tr -d ' ') files"
