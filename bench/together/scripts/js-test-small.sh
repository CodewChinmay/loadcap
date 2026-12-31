#!/bin/bash
# Three small trials beside js-test-twice.py:   bash js-test-small.sh [folder with node_modules of jest and vitest]
#  1. vitest run -u beside a plain vitest run: does the update survive?   2. whose file is coverage/ after two Jest runs?
#  3. one `jest --clearCache` in another folder during a Jest run
# Works in a new temporary folder and removes it at the end.
set -u
inst=${1:-}; top=$(mktemp -d "${TMPDIR:-/tmp}/small-XXXXXX") || exit 1
top=$(cd "$top" && pwd -P); case "$top" in */small-??????) ;; *) echo "no folder of my own"; exit 1;; esac
trap 'case "$top" in */small-??????) rm -rf "$top";; esac' EXIT
unset CI; export TMPDIR=$top/t/ NO_COLOR=1; mkdir -p "$top/t" "$top/v/s" "$top/j/u" "$top/other"
if [ -z "$inst" ]; then inst=$top/inst; mkdir "$inst"; (cd "$inst" && echo '{"name":"small"}' > package.json && npm install --no-audit --no-fund jest vitest >/dev/null) || exit 1
else inst=$(cd "$inst" && pwd -P); [ -d "$inst/node_modules" ] || { echo "no node_modules in $inst"; exit 1; }; fi
for d in v j other; do ln -s "$inst/node_modules" "$top/$d/node_modules"; echo "{\"name\":\"$d\"}" > "$top/$d/package.json"; done

cd "$top/v" || exit 1
for i in 0 1 2 3; do { echo 'import { test, expect } from "vitest";'
  for k in $(seq 20); do echo "test('snap $k', () => { expect({ n: $k, t: 'new' }).toMatchSnapshot() })"; done; } > s/s$i.test.js; done
V="node_modules/.bin/vitest run --maxWorkers=1"; $V >/dev/null 2>&1; mkdir good old; cp s/__snapshots__/* good/
for f in good/*; do sed '1,/"new"/s/"new"/"old"/' "$f" > "old/$(basename "$f")"; done
for mode in "" "--update=none"; do lost=0; failed=0
  for i in $(seq 12); do cp old/* s/__snapshots__/; $V -u >/dev/null 2>&1 & a=$!; $V $mode >/dev/null 2>&1; wait $a || failed=$((failed+1))
    diff -rq good s/__snapshots__ >/dev/null || lost=$((lost+1)); done
  echo "vitest -u beside 'vitest run $mode': update lost in $lost of 12 rounds, exit code of -u not 0 in $failed"; done

cd "$top/j" || exit 1
printf "exports.a = () => {\n  return 'a'\n}\nexports.b = () => {\n  return 'b'\n}\n" > lib.js
echo 'module.exports = { collectCoverageFrom: ["lib.js"] }' > jest.config.js
echo "const l=require('../lib');test('a',()=>{expect(l.a()).toBe('a')})" > u/a.test.js
echo "const l=require('../lib');test('b',async()=>{expect(l.b()+l.a()).toBe('ba');await new Promise(r=>setTimeout(r,300))})" > u/b.test.js
J="node_modules/.bin/jest --maxWorkers=1"; C="--coverage --coverageReporters=json-summary --coverageReporters=text-summary"
for i in $(seq 10); do $J u/a $C >"$top/a.log" 2>&1 & a=$!; $J u/b $C >"$top/b.log" 2>&1; wait $a
  echo "first $(grep -o 'Lines.*%' "$top/a.log"), second $(grep -o 'Lines.*%' "$top/b.log"), in the file $(node -p 'JSON.parse(require("fs").readFileSync("coverage/coverage-summary.json")).total.lines.pct')%"; done | sort | uniq -c
bad=0; for i in $(seq 0 19); do $J >/dev/null 2>&1 & a=$!; sleep 0.$(printf %02d $((i%10*3))); (cd ../other && node_modules/.bin/jest --clearCache >/dev/null 2>&1); wait $a || bad=$((bad+1)); done
echo "one jest --clearCache in another folder: $bad of 20 runs failed"
