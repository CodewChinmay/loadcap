#!/bin/bash
# SDK 11: a build whose TMPDIR is deleted afterwards makes the next dotnet build elsewhere fail with exit code 1 and no output.
#   bash dotnet-server-lost-tmpdir.sh        (dotnet 11 on PATH; works in a new temporary folder and leaves it there)
# It stops the build servers of that SDK first and last: don't run it beside a build of yours.
work=$(mktemp -d) || exit 1
cd "$work" && mkdir a b session || exit 1
for d in a b; do
  echo '<Project Sdk="Microsoft.NET.Sdk"><PropertyGroup><TargetFramework>net11.0</TargetFramework></PropertyGroup></Project>' > $d/T.csproj
  echo 'public class C { }' > $d/C.cs
done
dotnet build-server shutdown > /dev/null
(cd a && TMPDIR="$work/session/" dotnet build > /dev/null; echo "first build, TMPDIR=session: exit $?")
rm -r "${work:?}/session"                    # what the end of a session or CI job does (moving it away is not enough)
cd b
dotnet build > out.txt 2>&1; echo "second build, usual TMPDIR: exit $?, $(wc -c < out.txt) bytes of output"
dotnet build > out.txt 2>&1; echo "third build: exit $?, $(wc -c < out.txt) bytes of output"
dotnet build-server shutdown > /dev/null
echo "folder: $work"
