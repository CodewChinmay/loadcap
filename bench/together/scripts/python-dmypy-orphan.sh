#!/bin/bash
# Two first `dmypy run` at the same time leave a daemon that `dmypy stop` cannot reach.
# Needs dmypy in PATH and lsof. Works in a new temporary folder and ends by itself: every daemon has --timeout.
work=$(mktemp -d /tmp/dmypy-orphan.XXXXXX) && cd "$work" || exit 1
work=$(pwd -P)
printf 'x: int = 1\n' > a.py
daemons() { lsof -a -d cwd -c /ython/ -Fpn 2>/dev/null | awk -v w="$work" '/^p/{p=substr($0,2)} $0=="n" w{print p}' | sort | tr '\n' ' '; }
dmypy run --timeout 8 -- a.py > one.txt 2>&1 &
dmypy run --timeout 8 -- a.py > two.txt 2>&1 &
wait
echo "first:  $(tr '\n' ' ' < one.txt)"; echo "second: $(tr '\n' ' ' < two.txt)"
echo "daemons: $(daemons)"; echo "status file: $(cat .dmypy.json)"
if [ "$1" = keep ]; then
    # keep the known daemon busy until the other one times out
    for i in 1 2 3 4 5 6; do sleep 2; echo "run $i: $(dmypy run --timeout 8 -- a.py 2>&1 | tr '\n' ' ') daemons: $(daemons)"; done
fi
dmypy stop
sleep 1
echo "after dmypy stop: $(daemons)"; dmypy status
echo "folder: $work"
