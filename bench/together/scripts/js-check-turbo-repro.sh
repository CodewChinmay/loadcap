#!/bin/sh
# Two "turbo run build" in one checkout; prints how many of the 10 files a later cache hit restores.
set -e
npm_v=$(npm -v)
mkdir -p demo/packages/a && cd demo
git init -q .
cat > package.json <<J
{ "name": "demo", "private": true, "packageManager": "npm@$npm_v", "workspaces": ["packages/*"], "devDependencies": { "turbo": "2.11.18" } }
J
echo '{ "tasks": { "build": { "outputs": ["dist/**"] } } }' > turbo.json
printf 'node_modules\ndist\n.turbo\n' > .gitignore
echo '{ "name": "a", "version": "1.0.0", "scripts": { "build": "sh build.sh" } }' > packages/a/package.json
echo 'rm -rf dist; mkdir dist; for i in 1 2 3 4 5 6 7 8 9 10; do sleep 0.4; echo $i > dist/$i.txt; done' > packages/a/build.sh
npm install --silent --no-audit --no-fund

count() { ls packages/a/dist | wc -l | tr -d ' '; }
turbo=node_modules/.bin/turbo; dist=packages/a/dist
$turbo run build > first.log 2>&1 & first=$!
until [ -f $dist/6.txt ]; do sleep 0.05; done
$turbo run build > second.log 2>&1 & second=$!          # its "rm -rf dist" removes 1..6 while the first still writes
if [ "$1" = stop ]; then
  while [ -f $dist/6.txt ]; do sleep 0.05; done; sleep 0.2
  kill $second                                          # the second one is stopped, the first one goes on
fi
r1=0; wait $first || r1=$?
r2=0; wait $second || r2=$?
echo "first run: exit $r1, second run: exit $r2, files in dist: $(count) of 10"
rm -rf packages/a/dist
$turbo run build | grep -E 'Cached|FULL'
echo "files restored from the cache: $(count) of 10"
$turbo run build --force > /dev/null 2>&1; rm -rf packages/a/dist; $turbo run build > /dev/null 2>&1
echo "after one run with --force: $(count) of 10"
