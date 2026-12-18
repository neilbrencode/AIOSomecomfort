#!/bin/sh
# Contaminated fixtures for check-pristine.sh, runnable in any POSIX shell
# with sha256sum: for each file in overlay.txt, altering only that file must
# fail the hash check, and dropping its line from the pristine list must fail
# the inventory check. Takes the folder of pristine 2026.12.2 files as $1.
set -e
src=$1
here=$(dirname "$0")
failures=0
run() { sh "$here/check-pristine.sh" "$1" "$here/overlay.txt" "$2" >/dev/null 2>&1; }
work=$(mktemp -d)
cp -r "$src" "$work/clean"
if ! run "$work/clean" "$here/pristine.sha256"; then
  echo "FAIL: clean files rejected"; failures=$((failures + 1))
fi
while read -r name; do
  rm -rf "$work/dirty"; cp -r "$src" "$work/dirty"
  echo "# contaminated" >> "$work/dirty/$name"
  if run "$work/dirty" "$here/pristine.sha256"; then
    echo "FAIL: altered $name accepted"; failures=$((failures + 1))
  else
    echo "ok: altered $name refused"
  fi
  grep -v "  $name\$" "$here/pristine.sha256" > "$work/short.sha256"
  if run "$work/clean" "$work/short.sha256"; then
    echo "FAIL: list without $name accepted"; failures=$((failures + 1))
  else
    echo "ok: list without $name refused"
  fi
done < "$here/overlay.txt"
# A pristine list with no newline after its last line still checks that file,
# and still accepts clean files.
printf '%s' "$(cat "$here/pristine.sha256")" > "$work/no-newline.sha256"
if ! run "$work/clean" "$work/no-newline.sha256"; then
  echo "FAIL: clean files rejected when the list has no final newline"; failures=$((failures + 1))
else
  echo "ok: clean files accepted when the list has no final newline"
fi
last=$(tail -n 1 "$here/overlay.txt")
rm -rf "$work/dirty"; cp -r "$src" "$work/dirty"
echo "# contaminated" >> "$work/dirty/$last"
if run "$work/dirty" "$work/no-newline.sha256"; then
  echo "FAIL: altered $last accepted when the list has no final newline"; failures=$((failures + 1))
else
  echo "ok: altered $last refused when the list has no final newline"
fi
rm -rf "$work"
[ "$failures" -eq 0 ] && echo "check-pristine fixtures: all passed" || { echo "check-pristine fixtures: $failures failed"; exit 1; }
