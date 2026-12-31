#!/bin/bash
# Two Gradle builds in one project, the second started 0.1 to 0.2 seconds after the first, then one alone:
# is compileJava UP-TO-DATE although class files are missing?
#   jvm-gradle-stuck-repro.sh [rounds]      needs gradle and a JDK on PATH, no network; makes one new temporary folder
top=$(mktemp -d "${TMPDIR:-/tmp}/gradle-stuck.XXXXXX") || exit 1
export GRADLE_USER_HOME="$top/gradle-home"
mkdir -p "$top/p/src/main/java/demo"; cd "$top/p" || exit 1
echo 'rootProject.name = "demo"' > settings.gradle
echo 'plugins { id "java" }' > build.gradle
for i in $(seq 600); do
  { echo "package demo; public class C$i {"
    for j in 1 2 3 4 5 6 7 8; do echo "  java.util.List<Integer> f$j(java.util.List<Integer> a) { return a.stream().map(x -> x + $j).filter(x -> x % 3 != 1).sorted().toList(); }"; done
    echo "}"; } > "src/main/java/demo/C$i.java"
done
count() { ls build/classes/java/main/demo 2>/dev/null | wc -l | tr -d ' '; }
gradle --version | grep -E "^Gradle|Daemon JVM|^OS"
gradle -q classes; echo "first build, alone: exit $?, $(count) of 600 classes"
stuck=0
for round in $(seq "${1:-10}"); do
  delay=$(echo "0.1 0.15 0.2" | cut -d' ' -f$((round % 3 + 1)))
  rm -r build
  gradle -q classes >one.log 2>&1 & a=$!
  sleep "$delay"
  gradle -q classes >two.log 2>&1 & b=$!
  wait $a; ea=$?; wait $b; eb=$?
  gradle --console=plain classes >third.log 2>&1; ec=$?; n=$(count)
  if [ "$n" != 600 ]; then
    stuck=$((stuck+1))
    echo "round $round, $delay s apart: exit $ea and $eb; then alone: exit $ec, $(grep -o 'Task :compileJava.*' third.log), $n of 600 classes"
    gradle -q classes; echo "  once more: exit $?, $(count) classes"
    gradle -q clean classes; echo "  after clean: exit $?, $(count) classes"
  fi
done
echo "$stuck of ${1:-10} rounds left the project incomplete"
gradle --stop >/dev/null
echo "everything is in $top; delete it when you are done"
