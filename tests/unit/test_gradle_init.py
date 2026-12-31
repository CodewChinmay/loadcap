"""packaging/integrations/ide/loadcap.init.gradle in a real Gradle, with a made-up loadcap. Without a `gradle` in PATH it is skipped."""
import json
import os
import shutil
import subprocess
import sys

import pytest

HERE = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
IDE = os.path.join(HERE, "packaging", "integrations", "ide")
# says "started" after a second, and writes down when it began, let the build go and saw the end of its stdin
LOADCAP = """#!/bin/sh
echo "asked $*" >>"$LOG"
sleep 1
echo go >>"$LOG"
echo started
cat >/dev/null
echo given back >>"$LOG"
"""


@pytest.mark.skipif(sys.platform == "win32" or not shutil.which("gradle"), reason="needs gradle, and a shell")
def test_a_build_waits_for_its_place_and_gives_it_back(tmp_path):
    for name, text in {
            "bin/loadcap": LOADCAP, "shop/settings.gradle": "rootProject.name = 'shop'\n",
            "shop/build.gradle": "tasks.register('compileIt') { doLast { new File(System.getenv('LOG')) << 'compiled\\n' } }\n"}.items():
        (tmp_path / name).parent.mkdir(exist_ok=True)
        (tmp_path / name).write_text(text)
    (tmp_path / "bin/loadcap").chmod(0o755)
    log = tmp_path / "log"

    def gradle(*args, **more):
        log.write_text("")
        env = dict({k: v for k, v in os.environ.items() if not k.startswith("LOADCAP")}, LOG=str(log), LOADCAP_PORT="1",
                   GRADLE_USER_HOME=str(tmp_path / "home"), PATH="%s%s%s" % (tmp_path / "bin", os.pathsep, os.environ["PATH"]), **more)
        done = subprocess.run(["gradle", "--no-daemon", "--offline", "--configuration-cache", "-I", os.path.join(IDE, "loadcap.init.gradle"), *args],
                              cwd=str(tmp_path / "shop"), env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True, timeout=300)
        assert done.returncode == 0, done.stdout
        return log.read_text().splitlines(), done.stdout

    first, _ = gradle("compileIt")
    assert first[0].startswith("asked run --label gradle compileIt --cpu ") and first[0].endswith(" --ram 6 -- sh -c echo started; cat >/dev/null")
    assert first[1:3] == ["go", "compiled"]
    again, said = gradle("compileIt")           # (then Gradle doesn't read the script)
    assert "Reusing configuration cache" in said and again[:3] == first[:3]
    assert gradle("tasks")[0] == []
    # inside `loadcap run -- gradle compileIt` the place is there already
    assert gradle("compileIt", LOADCAP_JOB_ID="j_1", LOADCAP_RUN="%d:s_1" % os.getpid())[0] == ["compiled"]


def test_the_tasks_for_vs_code_go_through_the_queue():
    with open(os.path.join(IDE, "tasks.json"), encoding="utf-8") as f:
        tasks = json.load(f)["tasks"]
    assert tasks and all(t["command"] == "loadcap" and t["args"][:2] == ["run", "--"] for t in tasks)
