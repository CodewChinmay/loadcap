#!/bin/bash
# Two packages are added to one project at the same time: are both in package.json afterwards?
#   bash js-install-lost-add.sh 20 npm install        bash js-install-lost-add.sh 20 pnpm add
# With LOCKED=1 each command waits behind a lock file (lockf on macOS, flock on Linux).
# Works in a new temporary folder and deletes only that one.
rounds=$1; shift
d=$(mktemp -d "${TMPDIR:-/tmp}/lost-add.XXXXXX") || exit 1
case "$d" in */lost-add.??????) ;; *) echo "unexpected folder $d"; exit 1;; esac
trap 'rm -rf -- "$d"' EXIT
manifest='{"name":"lost-add","version":"1.0.0","private":true}'
[ -n "$PACKAGE_JSON" ] && manifest=$PACKAGE_JSON      # another package.json to begin with
wait_for=()
if [ -n "$LOCKED" ]; then
  if command -v flock >/dev/null; then wait_for=(flock "$d/lock"); else wait_for=(lockf -k "$d/lock"); fi
fi
lost=0 failed=0 broken=0
for i in $(seq "$rounds"); do
  mkdir "$d/$i"; cd "$d/$i" || exit 1
  echo "$manifest" > package.json
  [[ "$*" == *yarn* ]] && : > yarn.lock
  "${wait_for[@]}" "$@" is-odd@3.0.1 > a.log 2>&1 & a=$!
  "${wait_for[@]}" "$@" ms@2.1.3 > b.log 2>&1 & b=$!
  wait $a; x=$?; wait $b; y=$?
  if ! n=$(node -p 'Object.keys(JSON.parse(require("fs").readFileSync("package.json")).dependencies || {}).join(" ")' 2>/dev/null); then
    broken=$((broken+1)); [ $broken = 1 ] && { echo "package.json is not valid JSON any more (exit codes $x and $y):"; cat package.json; }; continue
  fi
  [ $x = 0 ] && [ $y = 0 ] || { failed=$((failed+1)); tail -3 a.log b.log; }
  case "$n" in *is-odd*ms*|*ms*is-odd*) ;; *) lost=$((lost+1)); last="exit codes $x and $y, package.json has only: $n";; esac
done
echo "$rounds rounds: $lost lost a package, $broken broke package.json, $failed with a failed command${last:+ (e.g. $last)}"
