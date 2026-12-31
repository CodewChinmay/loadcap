#!/bin/sh
# Two "nx run a:build" in one checkout, the second is stopped; what does the cache restore afterwards?
# Makes a folder "demo" in the current folder.
set -e
export NX_NO_CLOUD=true NX_TUI=false NX_DAEMON=false
mkdir -p demo/packages/a && cd demo
git init -q .
echo '{ "name": "demo", "private": true, "workspaces": ["packages/*"], "devDependencies": { "nx": "24.2.1" } }' > package.json
echo '{ "analytics": false, "neverConnectToCloud": true, "targetDefaults": { "build": { "cache": true, "outputs": ["{projectRoot}/dist"] } } }' > nx.json
printf 'node_modules\ndist\n.nx\n*.log\n' > .gitignore
echo '{ "name": "a", "version": "1.0.0", "scripts": { "build": "sh build.sh" } }' > packages/a/package.json
echo 'rm -rf dist; mkdir dist; for i in 1 2 3 4 5 6 7 8 9 10; do sleep 0.4; echo $i > dist/$i.txt; done' > packages/a/build.sh
npm install --silent --no-audit --no-fund
git add -A; git -c user.name=t -c user.email=t@example.com commit -qm start

count() { ls packages/a/dist 2>/dev/null | wc -l | tr -d ' '; }
nx=node_modules/.bin/nx; dist=packages/a/dist
$nx run a:build > first.log 2>&1 & first=$!
until [ -f $dist/6.txt ]; do sleep 0.05; done
$nx run a:build > second.log 2>&1 & second=$!           # its "rm -rf dist" removes what the first has written
while [ -f $dist/6.txt ]; do sleep 0.05; done; sleep 0.2
kill $second                                            # the second one is stopped, the first one goes on
r1=0; wait $first || r1=$?
wait $second || true
sleep 1
echo "first run: exit $r1, files in dist: $(count) of 10"
rm -rf packages/a/dist
$nx run a:build | grep -iE 'cache|success'
echo "files restored from the cache: $(count) of 10"
$nx run a:build --skip-nx-cache > /dev/null 2>&1; rm -rf packages/a/dist; $nx run a:build > /dev/null 2>&1
echo "after one run with --skip-nx-cache: $(count) of 10"
$nx reset > /dev/null 2>&1; $nx run a:build > /dev/null 2>&1; rm -rf packages/a/dist; $nx run a:build > /dev/null 2>&1
echo "after nx reset and one run: $(count) of 10"
