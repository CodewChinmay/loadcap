#!/usr/bin/env python3
"""What happens when Terraform, OpenTofu, Helm, Ansible or act run twice at the same time?

    python3 infra-together.py                         every experiment whose tool is on the PATH
    python3 infra-together.py terraform helm -n 20    only these tools, 20 rounds
    python3 infra-together.py terraform:init          one group of experiments
    python3 infra-together.py --list

Tools on the PATH: terraform, tofu, helm (with kube-apiserver and etcd for install and upgrade, for
example from the "envtest" archives of kubernetes-sigs/controller-tools), ansible-playbook and
ansible-galaxy, act, git, openssl. No container and no virtual machine is started: act runs its jobs
directly on this computer (-P ...=-self-hosted), Helm talks to an API server without any node.
HOME and everything else lie in a new temporary folder, removed at the end (--keep keeps it).
Terraform and OpenTofu download three small providers again and again from their registries, act
clones one small action from GitHub. Ports: --port and the nine after it.
One JSON line for each experiment.
"""
import argparse, base64, collections, functools, hashlib, http.server, json, os, re, shutil, signal
import socket, statistics, subprocess, sys, tempfile, threading, time

MARK = ".made-by-infra-together"
top = None
base = {}
port = 8850
rounds_wanted = 10
EXP = []


class Run:
    def __init__(self, cmd, cwd, env=None, group=False):
        self.out = tempfile.TemporaryFile(dir=top)
        self.t0 = time.time()
        self.p = subprocess.Popen(cmd, cwd=cwd, env={**base, **(env or {})}, stdin=subprocess.DEVNULL,
                                  stdout=self.out, stderr=subprocess.STDOUT, start_new_session=group)
        self.th = threading.Thread(target=self._wait)
        self.th.start()

    def _wait(self):
        _, st, ru = os.wait4(self.p.pid, 0)
        self.secs = time.time() - self.t0
        self.code = self.p.returncode = os.waitstatus_to_exitcode(st)
        self.rss = ru.ru_maxrss / (1 << 20 if sys.platform == "darwin" else 1 << 10)

    def finish(self):
        self.th.join()
        self.out.seek(0)
        t = self.out.read().decode(errors="replace").replace(top, "$TOP")
        self.text = re.sub(r"\x1b\[[0-9;]*m", "", t)
        self.out.close()
        return self


def one(cmd, cwd, env=None):
    return Run(cmd, cwd, env).finish()


def ok(cmd, cwd, env=None):
    r = one(cmd, cwd, env)
    if r.code:
        raise RuntimeError("setup failed: %s\n%s" % (cmd, r.text[-3000:]))
    return r


def both(a, b, gap=0.0):
    """a and b: (cmd, cwd, env). Started together (or b a little later); both finished runs."""
    x = Run(*a)
    if gap:
        time.sleep(gap)
    y = Run(*b)
    return x.finish(), y.finish()


def write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        f.write(text)


def fresh(name):
    d = os.path.join(top, name)
    if os.path.lexists(d):
        assert os.path.realpath(d).startswith(top + os.sep) and os.path.exists(os.path.join(top, MARK))
        shutil.rmtree(d)
    os.makedirs(d)
    return d


def exp(tool, group, name):
    def deco(f):
        EXP.append((tool, group, name, f))
        return f
    return deco


def errline(r):
    """The lines that say what went wrong."""
    t = [l.strip(" │╷╵") for l in r.text.splitlines()]
    hit = [l for l in t if re.search(r"error|fail|fatal|denied|in progress|killed|no such|already", l, re.I)]
    return " / ".join((hit or [l for l in t if l][-2:])[:4])[:600]


def measure(tool, group, name, f, n):
    rec = {"tool": tool, "group": group, "name": name, "rounds": 0, "bad": 0}
    notes, secs, msgs = collections.Counter(), collections.defaultdict(list), collections.Counter()
    try:
        for i in range(n):
            r = f(i)      # {"bad": bool, "note": str, "msg": str, "secs": {name: s}}
            if r is None:
                break
            rec["rounds"] += 1
            rec["bad"] += bool(r.get("bad"))
            notes[r.get("note", "")] += 1
            for m in r.get("msgs", []):
                msgs[m] += 1
            for k, v in r.get("secs", {}).items():
                secs[k].append(v)
    except Exception as e:
        rec["stopped"] = repr(e)[:3000]
    rec["notes"] = dict(notes)
    rec["messages"] = dict(msgs.most_common(5))
    rec["seconds_median"] = {k: round(statistics.median(v), 2) for k, v in secs.items()}
    print(json.dumps(rec, ensure_ascii=False), flush=True)


# ---------------------------------------------------------------- Terraform and OpenTofu
TF = """terraform {
  required_providers {
    random = { source = "hashicorp/random" }
    null   = { source = "hashicorp/null" }
    local  = { source = "hashicorp/local" }
  }
}
variable "pause" { default = 0 }
variable "who" { default = "x" }
resource "random_pet" "p" { count = 20 }
resource "null_resource" "wait" {
  triggers = { who = var.who }
  provisioner "local-exec" { command = "sleep ${var.pause}" }
}
resource "local_file" "f" {
  count    = 20
  filename = "${path.module}/out-${terraform.workspace}/${count.index}.txt"
  content  = "${terraform.workspace} ${random_pet.p[count.index].id}"
}
output "who" { value = null_resource.wait.triggers.who }
"""


def tf_all(bin):
    def project(name, seed=None):
        d = fresh(name)
        write(d + "/main.tf", TF)
        if seed:
            shutil.copytree(seed + "/.terraform", d + "/.terraform", symlinks=True)
            shutil.copy(seed + "/.terraform.lock.hcl", d)
        return d

    def seed():
        s = os.path.join(top, bin + "-seed")
        if not os.path.exists(s + "/.terraform.lock.hcl"):
            project(bin + "-seed")
            ok([bin, "init", "-input=false"], s)
        return s

    init = [bin, "init", "-input=false"]
    apply = [bin, "apply", "-auto-approve", "-input=false"]

    def verdict(rs, dirs, env=None):
        """After two inits: do the folders work, alone?"""
        msgs = [errline(r) for r in rs if r.code]
        later = []
        for d in dirs:
            v = one([bin, "validate"], d, env)
            if v.code:
                later.append(d)
                msgs.append("later alone: " + errline(v))
                again = one(init, d, env)
                msgs.append("a new init there, alone: " + (errline(again) if again.code else "repairs it" if not one(
                    [bin, "validate"], d, env).code else "says success, validate still fails"))
        n = "%d of 2 failed" % len([r for r in rs if r.code])
        if later:
            n += ", %d folder(s) unusable" % len(later)
        return {"bad": bool(msgs), "note": n, "msgs": msgs}

    @exp(bin, "init", "init alone (no cache)")
    def _(i):
        r = one(init, project(bin + "-a"))
        return {"bad": r.code != 0, "note": str(r.code), "secs": {"alone": r.secs}}

    @exp(bin, "init", "two folders, init, no shared cache")
    def _(i):
        a, b = project(bin + "-a"), project(bin + "-b")
        x, y = both((init, a), (init, b))
        return {**verdict((x, y), (a, b)), "secs": {"both": max(x.secs, y.secs)}}

    def cached(i, warm):
        cache = os.path.join(top, bin + "-cache")
        if not warm or not i:
            fresh(bin + "-cache")
        env = {"TF_PLUGIN_CACHE_DIR": cache}
        if warm and not i:
            ok(init, project(bin + "-w"), env)
        a, b = project(bin + "-a"), project(bin + "-b")
        x, y = both((init, a, env), (init, b, env))
        res = verdict((x, y), (a, b), env)
        c = one(init, project(bin + "-c"), env)     # and a third one alone afterwards
        if c.code:
            res["bad"] = True
            res["msgs"].append("third init, alone: " + errline(c))
        res["secs"] = {"both": max(x.secs, y.secs)}
        return res

    exp(bin, "cache", "two folders, init, one empty TF_PLUGIN_CACHE_DIR")(lambda i: cached(i, False))
    exp(bin, "cache", "two folders, init, one filled TF_PLUGIN_CACHE_DIR, no lock file")(lambda i: cached(i, True))

    @exp(bin, "cache", "init of a new folder beside apply of another, one filled TF_PLUGIN_CACHE_DIR")
    def _(i):
        cache = os.path.join(top, bin + "-cache2")
        env = {"TF_PLUGIN_CACHE_DIR": cache}
        if not i:
            fresh(bin + "-cache2")
        a, b = project(bin + "-a"), project(bin + "-b")
        ok(init, a, env)
        x = Run(apply + ["-var=pause=3"], a, env)
        time.sleep(0.3 * (i % 5))
        y = one(init, b, env)
        x.finish()
        return {"bad": bool(x.code or y.code), "note": "apply %s, init %s" % (x.code, y.code),
                "msgs": [errline(r) for r in (x, y) if r.code]}

    @exp(bin, "cache", "fix: lock file committed, cache filled once, then two inits")
    def _(i):
        cache = os.path.join(top, bin + "-cache3")
        env = {"TF_PLUGIN_CACHE_DIR": cache}
        if not i:
            fresh(bin + "-cache3")
            ok(init, project(bin + "-w3"), env)
        ds = [project(bin + "-a"), project(bin + "-b")]
        before = hash_tree(cache)
        for d in ds:
            shutil.copy(os.path.join(top, bin + "-w3", ".terraform.lock.hcl"), d)
        x, y = both((init, ds[0], env), (init, ds[1], env))
        res = verdict((x, y), ds, env)
        if hash_tree(cache) != before:
            res["note"] += ", cache written"
        res["secs"] = {"both": max(x.secs, y.secs)}
        return res

    @exp(bin, "init", "same folder, init twice")
    def _(i):
        a = project(bin + "-a")
        x, y = both((init, a), (init, a))
        return {**verdict((x, y), (a,)), "secs": {"both": max(x.secs, y.secs)}}

    @exp(bin, "init", "same folder, validate beside init (already initialised)")
    def _(i):
        a = project(bin + "-a", seed())
        x, y = both((init + ["-upgrade"], a), ([bin, "validate"], a), gap=0.15 * (i % 8))
        return {"bad": bool(x.code or y.code), "note": "init %s, validate %s" % (x.code, y.code),
                "msgs": [errline(r) for r in (x, y) if r.code]}

    @exp(bin, "apply", "two folders, apply")
    def _(i):
        a, b = project(bin + "-a", seed()), project(bin + "-b", seed())
        alone = one(apply, project(bin + "-c", seed()))
        x, y = both((apply, a), (apply, b))
        return {"bad": bool(x.code or y.code), "note": "%s %s" % (x.code, y.code),
                "msgs": [errline(r) for r in (x, y) if r.code],
                "secs": {"alone": alone.secs, "both": max(x.secs, y.secs)}}

    def same(i, extra=(), gap=0.0):
        a = project(bin + "-a", seed())
        ok(apply, a)
        x, y = both((apply + ["-var=pause=2", "-var=who=one%d" % i, *extra], a),
                    (apply + ["-var=pause=2", "-var=who=two%d" % i, *extra], a), gap)
        after = one([bin, "plan", "-input=false", "-detailed-exitcode", "-var=pause=2",
                     "-var=who=" + ("two" if not y.code else "one") + str(i)], a)
        n = "%s %s, plan afterwards %s" % (x.code, y.code, after.code)
        return {"bad": bool(x.code or y.code), "note": n, "msgs": [errline(r) for r in (x, y) if r.code],
                "secs": {"first": x.secs, "second": y.secs}}

    exp(bin, "apply", "same folder, apply twice")(lambda i: same(i, gap=0.3))
    exp(bin, "apply", "fix: same folder, apply twice with -lock-timeout=60s")(
        lambda i: same(i, ["-lock-timeout=60s"], 0.3))

    @exp(bin, "apply", "same folder, apply twice with -lock=false")
    def _(i):
        a = project(bin + "-a", seed())
        ok([bin, "apply", "-auto-approve", "-target=random_pet.p"], a)
        x, y = both((apply + ["-lock=false", "-var=who=one"], a), (apply + ["-lock=false", "-var=who=two"], a))
        ids = set(re.findall(r"null_resource\.wait: Creation complete.*\[id=(\d+)\]", x.text + y.text))
        s = one([bin, "state", "pull"], a)
        kept = [k for k in ids if k in s.text]
        n = "%s %s, created %d, in the state %d" % (x.code, y.code, len(ids), len(kept))
        return {"bad": bool(x.code or y.code) or len(kept) < len(ids), "note": n,
                "msgs": [errline(r) for r in (x, y) if r.code]}

    def beside(what):
        def f(i):
            a = project(bin + "-a", seed())
            ok(apply, a)
            x = Run(apply + ["-var=pause=3", "-var=who=n%d" % i], a)
            time.sleep(1.8)
            y = one([bin, *what], a)
            x.finish()
            return {"bad": bool(x.code or y.code), "note": "apply %s, %s %s" % (x.code, what[0], y.code),
                    "msgs": [errline(r) for r in (x, y) if r.code]}
        return f

    exp(bin, "beside", "same folder, plan beside apply")(beside(["plan", "-input=false"]))
    exp(bin, "beside", "same folder, plan -lock=false beside apply")(beside(["plan", "-input=false", "-lock=false"]))
    exp(bin, "beside", "same folder, output beside apply")(beside(["output", "who"]))
    exp(bin, "beside", "same folder, validate beside apply")(beside(["validate"]))

    def workspace(i, fix):
        """Two terminals in one folder, each: choose a workspace, then apply."""
        a = project(bin + "-a", seed())
        for w in ("dev", "prod"):
            ok([bin, "workspace", "new", w], a)
        def go(w, wait):
            sel = "" if fix else "%s workspace select %s >/dev/null && " % (bin, w)
            return ["sh", "-c", "sleep %s; %ssleep 1; exec %s" % (wait, sel, " ".join(apply + ["-var=who=" + w]))]
        x, y = both((go("dev", 0), a, {"TF_WORKSPACE": "dev"} if fix else {}),
                    (go("prod", 0.5), a, {"TF_WORKSPACE": "prod"} if fix else {}))
        got = {w: one([bin, "output", "-raw", "who"], a, {"TF_WORKSPACE": w}) for w in ("dev", "prod")}
        got = {w: r.text if not r.code and len(r.text) < 9 else "nothing" for w, r in got.items()}
        return {"bad": got != {"dev": "dev", "prod": "prod"} or x.code or y.code, "msgs": [errline(r) for r in (x, y) if r.code],
                "note": "exit %s %s; dev has %s, prod has %s" % (x.code, y.code, got["dev"], got["prod"])}

    exp(bin, "workspace", "same folder, 'workspace select dev' + apply beside 'workspace select prod' + apply")(
        lambda i: workspace(i, False))
    exp(bin, "workspace", "fix: the same with TF_WORKSPACE")(lambda i: workspace(i, True))

    @exp(bin, "kill", "apply killed (SIGKILL), next apply")
    def _(i):
        a = project(bin + "-a", seed())
        x = Run(apply + ["-var=pause=4"], a, group=True)
        time.sleep(2)
        x.p.send_signal(signal.SIGKILL)
        x.finish()
        left = os.path.exists(a + "/.terraform.tfstate.lock.info")
        y = one(apply, a)
        time.sleep(3)           # longer than the pause of the killed run
        try:                    # its provider plugin goes on running: end the group started above
            os.killpg(x.p.pid, signal.SIGTERM)
            orphan = "yes"
        except ProcessLookupError:
            orphan = "no"
        return {"bad": y.code != 0, "note": "lock file left: %s, plugin process left: %s, next apply %s" % (left, orphan, y.code),
                "msgs": [errline(y)] if y.code else []}


def hash_tree(d):
    h = hashlib.sha256()
    for r, ds, fs in sorted(os.walk(d)):
        for f in sorted(fs):
            s = os.stat(os.path.join(r, f))
            h.update(("%s %s %s %s\n" % (r, f, s.st_mtime_ns, s.st_ino)).encode())
    return h.hexdigest()


tf_all("terraform")
tf_all("tofu")


# ---------------------------------------------------------------- Helm
servers = []


def wait_port(p, secs=60):
    end = time.time() + secs
    while time.time() < end:
        try:
            socket.create_connection(("127.0.0.1", p), 1).close()
            return
        except OSError:
            time.sleep(0.2)
    raise RuntimeError("nothing listens on %d" % p)


@functools.lru_cache(None)
def cluster():
    """An API server and its store, without nodes or controllers."""
    d = fresh("cluster")
    ok(["openssl", "genrsa", "-out", d + "/sa.key", "2048"], d)
    write(d + "/tokens", "trial,admin,admin,system:masters\n")
    u = "http://127.0.0.1:%d" % port
    peer = "http://127.0.0.1:%d" % (port + 1)
    servers.append(Run(["etcd", "--data-dir", d + "/etcd", "--listen-client-urls", u, "--advertise-client-urls", u,
                        "--listen-peer-urls", peer, "--initial-advertise-peer-urls", peer,
                        "--initial-cluster", "default=" + peer], d))
    wait_port(port)
    servers.append(Run(["kube-apiserver", "--etcd-servers", u, "--secure-port", str(port + 2), "--bind-address", "127.0.0.1",
                        "--cert-dir", d + "/certs", "--service-account-key-file", d + "/sa.key",
                        "--service-account-signing-key-file", d + "/sa.key", "--service-account-issuer", "https://trial.invalid",
                        "--token-auth-file", d + "/tokens", "--authorization-mode", "RBAC",
                        "--disable-admission-plugins", "ServiceAccount", "--service-cluster-ip-range", "10.0.0.0/24"], d))
    wait_port(port + 2)
    write(d + "/kubeconfig", json.dumps({
        "apiVersion": "v1", "kind": "Config", "current-context": "t",
        "clusters": [{"name": "t", "cluster": {"server": "https://127.0.0.1:%d" % (port + 2), "insecure-skip-tls-verify": True}}],
        "users": [{"name": "t", "user": {"token": "trial"}}],
        "contexts": [{"name": "t", "context": {"cluster": "t", "user": "t"}}]}))
    os.chmod(d + "/kubeconfig", 0o600)
    env = {"KUBECONFIG": d + "/kubeconfig"}
    ns = ["curl", "-skf", "-H", "Authorization: Bearer trial", "https://127.0.0.1:%d/api/v1/namespaces/default" % (port + 2)]
    for _ in range(100):        # the server makes the namespace "default" itself, a moment after it answers
        if not one(["helm", "list"], d, env).code and not one(ns, d).code:
            break
        time.sleep(0.5)
    else:
        raise RuntimeError("API server not ready: " + one(["helm", "list"], d, env).text)
    return env


def chart(name, maps=40):
    d = fresh(name)
    write(d + "/Chart.yaml", "apiVersion: v2\nname: demo\nversion: 0.1.0\n")
    write(d + "/values.yaml", "who: x\n")
    write(d + "/templates/maps.yaml", "{{- range $i := until %d }}\n---\napiVersion: v1\nkind: ConfigMap\nmetadata:\n"
          "  name: {{ $.Release.Name }}-{{ $i }}\ndata:\n  who: {{ $.Values.who | quote }}\n{{- end }}\n" % maps)
    return d


def helm_state(rel, env):
    h = json.loads(ok(["helm", "history", rel, "-o", "json"], top, env).text)
    return "%d revisions, last %s" % (len(h), h[-1]["status"])


def helm_who(rel, env):
    """What the objects in the cluster really say, and what Helm says it deployed."""
    want = json.loads(ok(["helm", "get", "values", rel, "-o", "json"], top, env).text)["who"]
    kc = json.load(open(env["KUBECONFIG"]))["clusters"][0]["cluster"]["server"]
    r = ok(["curl", "-sk", "-H", "Authorization: Bearer trial", kc + "/api/v1/namespaces/default/configmaps"], top)
    have = collections.Counter(m["data"]["who"] for m in json.loads(r.text)["items"] if m["metadata"]["name"].startswith(rel + "-"))
    return want, have


def helm_pair(i, verb, differ=False, gap=0.0, lock=False):
    env = cluster()
    pre = locked("helm.lock") if lock else []
    a, b = chart("chart-a"), chart("chart-b")
    r1 = "r%s%d" % (verb[0][0], i) + os.urandom(3).hex()
    r2 = r1 + "z" if differ else r1
    if verb == ["upgrade"]:
        for r in {r1, r2}:
            ok(["helm", "install", r, a, "--set", "who=old"], top, env)
    x, y = both(([*pre, "helm", *verb, r1, a, "--set", "who=one"], a, env),
                ([*pre, "helm", *verb, r2, b, "--set", "who=two"], b, env), gap)
    n = "%s %s, %s" % (x.code, y.code, helm_state(r1, env))
    want, have = helm_who(r1, env)
    mixed = set(have) != {want}
    if mixed:
        n += "; Helm says %s, the cluster has a mixture" % want if len(have) > 1 else "; Helm says %s, the cluster has %s" % (want, list(have))
    later = one(["helm", "upgrade", r1, a, "--set", "who=later"], a, env)
    if later.code:
        n += "; next upgrade alone fails"
    return {"bad": bool(x.code or y.code or mixed or later.code), "note": n, "msgs": [errline(r) for r in (x, y, later) if r.code],
            "secs": {"alone": later.secs, "both": max(x.secs, y.secs)}}


exp("helm", "cluster", "two releases, install")(lambda i: helm_pair(i, ["install"], True))
exp("helm", "cluster", "two releases, upgrade")(lambda i: helm_pair(i, ["upgrade"], True))
exp("helm", "cluster", "one release, install twice")(lambda i: helm_pair(i, ["install"]))
exp("helm", "cluster", "one release, upgrade twice")(lambda i: helm_pair(i, ["upgrade"]))
exp("helm", "cluster", "one release, upgrade twice, the second 0.2 s later")(lambda i: helm_pair(i, ["upgrade"], gap=0.2))
exp("helm", "cluster", "one release, upgrade --install twice, not there yet")(lambda i: helm_pair(i, ["upgrade", "--install"]))

exp("helm", "cluster", "fix: one release, upgrade --install twice through one lock (flock/lockf)")(
    lambda i: helm_pair(i, ["upgrade", "--install"], lock=True))


@exp("helm", "cluster", "upgrade killed (SIGKILL), next upgrade, then rollback")
def _(i):
    env = cluster()
    a = chart("chart-a", 150)
    rel = "k%d" % i + os.urandom(3).hex()
    ok(["helm", "install", rel, a], a, env)
    x = Run(["helm", "upgrade", rel, a, "--set", "who=one"], a, env)
    for _ in range(200):
        if "pending" in helm_state(rel, env) or not x.th.is_alive():
            break
    x.p.send_signal(signal.SIGKILL) if x.th.is_alive() else None
    x.finish()
    st = helm_state(rel, env)
    y = one(["helm", "upgrade", rel, a, "--set", "who=two"], a, env)
    z = one(["helm", "rollback", rel], a, env)
    w = one(["helm", "upgrade", rel, a, "--set", "who=three"], a, env)
    return {"bad": y.code != 0, "note": "killed: %s (%s), next upgrade %s, rollback %s, upgrade after it %s" % (
        x.code, st.split(", ")[1], y.code, z.code, w.code), "msgs": [errline(r) for r in (y, z, w) if r.code]}


@functools.lru_cache(None)
def helm_repo():
    """A chart repository on this computer: ten small charts, a big index."""
    d = fresh("repo")
    for i in range(10):
        c = fresh("rc")
        write(c + "/Chart.yaml", "apiVersion: v2\nname: part%d\nversion: 1.0.0\n" % i)
        write(c + "/templates/a.yaml", "# %s\n" % base64.b64encode(os.urandom(150000)).decode())
        ok(["helm", "package", c, "-d", d], d)
    ok(["helm", "repo", "index", d], d)
    text = open(d + "/index.yaml").read()
    head, entries = text.split("entries:\n", 1)
    entries, tail = entries.split("generated:", 1)
    more = "".join("  extra%d:\n  - apiVersion: v2\n    created: \"2026-01-01T00:00:00Z\"\n    name: extra%d\n    version: 1.0.0\n"
                   "    urls:\n    - extra%d-1.0.0.tgz\n" % (k, k, k) for k in range(20000))
    write(d + "/index.yaml", head + "entries:\n" + entries + more + "generated:" + tail)

    class H(http.server.SimpleHTTPRequestHandler):
        def log_message(self, *a):
            pass
    s = http.server.ThreadingHTTPServer(("127.0.0.1", port + 3), functools.partial(H, directory=d))
    threading.Thread(target=s.serve_forever, daemon=True).start()
    return "http://127.0.0.1:%d" % (port + 3)


def helm_home(i):
    h = fresh("helmhome")
    return {"HELM_CONFIG_HOME": h + "/c", "HELM_CACHE_HOME": h + "/k", "HELM_DATA_HOME": h + "/d"}


@exp("helm", "local", "repo add twice, other names, one configuration")
def _(i):
    u, env = helm_repo(), helm_home(i)
    x, y = both((["helm", "repo", "add", "one", u], top, env), (["helm", "repo", "add", "two", u], top, env))
    l = one(["helm", "repo", "list"], top, env)
    n = len(re.findall(r"^(one|two)\s", l.text, re.M))
    return {"bad": bool(x.code or y.code or n < 2), "note": "%s %s, %d of 2 in the list" % (x.code, y.code, n),
            "msgs": [errline(r) for r in (x, y) if r.code], "secs": {"both": max(x.secs, y.secs)}}


@exp("helm", "local", "repo update twice, search beside it")
def _(i):
    u, env = helm_repo(), helm_home(i)
    ok(["helm", "repo", "add", "one", u], top, env)
    x, y = Run(["helm", "repo", "update"], top, env), Run(["helm", "repo", "update"], top, env)
    s = []
    while x.th.is_alive() or y.th.is_alive():
        s.append(one(["helm", "show", "chart", "one/part3"], top, env))
    x.finish(), y.finish()
    after = one(["helm", "show", "chart", "one/part3"], top, env)
    bad = [r for r in (x, y, after, *s) if r.code]
    return {"bad": bool(bad), "note": "update %s %s, %s of the searches beside it failed, afterwards %s" % (
        x.code, y.code, "some" if [r for r in s if r.code] else "none", after.code), "msgs": sorted({errline(r) for r in bad})}


def deps(name, u):
    d = chart(name, 3)
    write(d + "/Chart.yaml", "apiVersion: v2\nname: demo\nversion: 0.1.0\ndependencies:\n" +
          "".join("- name: part%d\n  version: 1.0.0\n  repository: %s\n" % (k, u) for k in range(10)))
    return d


def helm_deps(i, same, verb="update"):
    u, env = helm_repo(), helm_home(i)
    a = deps("chart-a", u)
    b = a if same else deps("chart-b", u)
    if verb == "build":
        ok(["helm", "repo", "add", "one", u], top, env)
        ok(["helm", "dependency", "update", a], top, env)
        shutil.rmtree(a + "/charts")
    cmd = ["helm", "dependency", verb]
    x, y = both((cmd + [a], top, env), (cmd + [b], top, env))
    left = [len([f for f in os.listdir(d + "/charts")] if os.path.isdir(d + "/charts") else []) for d in {a, b}]
    junk = [f for d in {a, b} for f in os.listdir(d) if f.startswith("tmpcharts")]
    t = one(["helm", "template", a], top, env)
    return {"bad": bool(x.code or y.code or t.code or min(left) < 10), "msgs": [errline(r) for r in (x, y, t) if r.code],
            "note": "%s %s, charts %s of 10%s, template %s" % (x.code, y.code, min(left), ", tmpcharts left" if junk else "", t.code),
            "secs": {"both": max(x.secs, y.secs)}}


exp("helm", "local", "two folders, dependency update")(lambda i: helm_deps(i, False))
exp("helm", "local", "same folder, dependency update twice")(lambda i: helm_deps(i, True))
exp("helm", "local", "same folder, dependency build twice")(lambda i: helm_deps(i, True, "build"))


@exp("helm", "local", "same folder, template beside dependency build (charts already there)")
def _(i):
    u, env = helm_repo(), helm_home(i)
    a = deps("chart-a", u)
    ok(["helm", "repo", "add", "one", u], top, env)
    ok(["helm", "dependency", "update", a], top, env)
    x = Run(["helm", "dependency", "build", a], top, env)
    s = []
    while x.th.is_alive():
        s.append(one(["helm", "template", a], top, env))
    x.finish()
    bad = [r for r in s if r.code]
    return {"bad": bool(bad or x.code), "note": "build %s, template failed in %s" % (x.code, "some runs" if bad else "no run"),
            "msgs": sorted({errline(r) for r in bad})[:2]}


# ---------------------------------------------------------------- Ansible
def lines_book(d, who):
    task = ("    - lineinfile: {path: %s/shared.conf, line: \"%s {{ item }}\", create: true}\n"
            "      loop: \"{{ range(10) | list }}\"\n" % (d, who))
    write("%s/%s.yml" % (d, who), "- hosts: localhost\n  connection: local\n  gather_facts: false\n  tasks:\n" + task)
    return ["ansible-playbook", "-i", "localhost,", "%s/%s.yml" % (d, who)]


def locked(name):
    """The words that make a command wait for the other one: lockf (macOS, BSD) or flock (Linux)."""
    return ["lockf", "-k", os.path.join(top, name)] if shutil.which("lockf") else ["flock", os.path.join(top, name)]


def ans_lines(i, shared):
    a = fresh("ans-a")
    b = a if shared else fresh("ans-b")
    x, y = both((lines_book(a, "one"), a), (lines_book(b, "two"), b))
    got = sum(len(open(d + "/shared.conf").read().splitlines()) for d in {a, b})
    alone = one(lines_book(fresh("ans-c"), "one"), top)
    return {"bad": bool(x.code or y.code or got < 20), "note": "%s %s, %s" % (x.code, y.code, "all 20 lines" if got == 20 else "lines lost"),
            "msgs": ["%d of 20 lines" % got] + [errline(r) for r in (x, y) if r.code], "secs": {"alone": alone.secs, "both": max(x.secs, y.secs)}}


exp("ansible", "playbook", "two folders, playbooks that change files of their own")(lambda i: ans_lines(i, False))
exp("ansible", "playbook", "two playbooks, lineinfile on the same file")(lambda i: ans_lines(i, True))


@exp("ansible", "playbook", "fix: the two playbooks one after the other through one lock (flock/lockf)")
def _(i):
    a = fresh("ans-a")
    lock = locked("ans.lock")
    x, y = both((lock + lines_book(a, "one"), a), (lock + lines_book(a, "two"), a))
    got = len(open(a + "/shared.conf").read().splitlines())
    return {"bad": bool(x.code or y.code or got < 20), "note": "%s %s, %d of 20 lines" % (x.code, y.code, got), "secs": {"both": max(x.secs, y.secs)}}


@functools.lru_cache(None)
def collection(v="1.0.0"):
    d = fresh("coll" + v)
    write(d + "/galaxy.yml", "namespace: trial\nname: demo\nversion: %s\nreadme: README.md\nauthors: [a]\n" % v)
    write(d + "/README.md", "x\n")
    for k in range(300):
        write(d + "/roles/r%d/tasks/main.yml" % k, "- debug: {msg: \"%d\"}\n" % k)
    ok(["ansible-galaxy", "collection", "build", "--output-path", d], d)
    return d + "/trial-demo-%s.tar.gz" % v


def galaxy(i, where, extra=(), pre=()):
    t = collection()
    a = fresh("gal")
    p = [a + "/c", a + "/c"] if where == "same" else [a + "/c", a + "/d"]
    cmd = lambda q: ([*pre, "ansible-galaxy", "collection", "install", t, "-p", q, *extra], a)
    if extra:
        ok(cmd(p[0])[0], a)
    x, y = both(cmd(p[0]), cmd(p[1]))
    said = sum("was installed successfully" in r.text for r in (x, y) if not r.code)
    have = min(len([f for r, ds, fs in os.walk(q) for f in fs if f == "main.yml"]) for q in p)
    v = one(["ansible-galaxy", "collection", "verify", "--offline", "trial.demo", "-p", p[0]], a, {"ANSIBLE_COLLECTIONS_PATH": p[0]})
    return {"bad": bool(x.code or y.code or have < 300 or v.code), "note": "%s %s, %d of them says 'was installed successfully', %s, verify %s" % (
        *sorted((x.code, y.code)), said, "complete" if have == 300 else "files missing", v.code), "msgs": [errline(r) for r in (x, y, v) if r.code],
        "secs": {"both": max(x.secs, y.secs)}}


exp("ansible", "galaxy", "collection install into two folders")(lambda i: galaxy(i, "two"))
exp("ansible", "galaxy", "collection install twice into one folder (as ~/.ansible/collections)")(lambda i: galaxy(i, "same"))
exp("ansible", "galaxy", "fix: the same through one lock (flock/lockf)")(lambda i: galaxy(i, "same", pre=locked("galaxy.lock")))
exp("ansible", "galaxy", "collection install --force twice into one folder")(lambda i: galaxy(i, "same", ["--force"]))


@exp("ansible", "galaxy", "playbook beside collection install --force into the same folder")
def _(i):
    t = collection()
    a = fresh("gal")
    ok(["ansible-galaxy", "collection", "install", t, "-p", a + "/c"], a)
    write(a + "/p.yml", "- hosts: localhost\n  connection: local\n  gather_facts: false\n  tasks:\n" +
          "".join("    - include_role: {name: trial.demo.r%d}\n" % k for k in range(0, 300, 6)))
    env = {"ANSIBLE_COLLECTIONS_PATH": a + "/c"}
    x = Run(["ansible-playbook", "-i", "localhost,", a + "/p.yml"], a, env)
    time.sleep(0.3 * (i % 5))
    y = one(["ansible-galaxy", "collection", "install", t, "-p", a + "/c", "--force"], a)
    x.finish()
    return {"bad": bool(x.code or y.code), "note": "playbook %s, install %s" % (x.code, y.code), "msgs": [errline(r) for r in (x, y) if r.code]}


# ---------------------------------------------------------------- act
def act_project(name, uses=False, secs=2, out="out"):
    d = fresh(name)
    write(d + "/.github/workflows/ci.yml", "name: ci\non: push\njobs:\n  build:\n    runs-on: ubuntu-latest\n    steps:\n" +
          ("      - uses: actions/hello-world-javascript-action@main\n" if uses else "") +
          "      - run: echo \"in $PWD\"; for n in 1 2 3 4 5 6 7 8 9 10; do echo $n >> %s; sleep %s; done; test $(wc -l < %s) -eq 10\n" % (out, secs / 10, out))
    ok(["git", "init", "-q", "-b", "main"], d)
    ok(["git", "add", "."], d)
    ok(["git", "-c", "user.name=a", "-c", "user.email=a@example.invalid", "commit", "-qm", "x"], d)
    return d


# act's two small servers listen on the network address by default; here only on this computer
ACT = ["act", "push", "-P", "ubuntu-latest=-self-hosted", "--cache-server-addr", "127.0.0.1", "--artifact-server-addr", "127.0.0.1"]


def act_pair(i, same=False, uses=False, extra=((), ()), bind=False, cold=False):
    env = {"XDG_CACHE_HOME": os.path.join(top, "actcache")}
    if cold:
        fresh("actcache")
    a = act_project("act-a", uses)
    b = a if same else act_project("act-b", uses)
    x, y = both((ACT + (["--bind"] if bind else []) + list(extra[0]), a, env), (ACT + (["--bind"] if bind else []) + list(extra[1]), b, env))
    later = one(ACT, act_project("act-c", uses), env)
    return {"bad": bool(x.code or y.code or later.code), "note": "%s %s, afterwards alone %s" % (x.code, y.code, later.code),
            "msgs": [errline(r) for r in (x, y, later) if r.code], "secs": {"alone": later.secs, "both": max(x.secs, y.secs)}}


exp("act", "run", "two folders")(lambda i: act_pair(i))
exp("act", "run", "same folder")(lambda i: act_pair(i, same=True))
exp("act", "run", "same folder, --bind")(lambda i: act_pair(i, same=True, bind=True))
exp("act", "action", "two folders, the same action not downloaded yet")(lambda i: act_pair(i, uses=True, cold=True))
exp("act", "action", "two folders, the same action already there")(lambda i: act_pair(i, uses=True))
exp("act", "action", "fix?: the same with --action-offline-mode")(lambda i: act_pair(i, uses=True, extra=[["--action-offline-mode"]] * 2))
exp("act", "action", "fix?: the same with --use-new-action-cache")(lambda i: act_pair(i, uses=True, extra=[["--use-new-action-cache"]] * 2))
exp("act", "action", "fix: an --action-cache-path of its own for each")(lambda i: act_pair(
    i, uses=True, extra=[["--action-cache-path", top + "/actc%d" % k] for k in (1, 2)]))
exp("act", "ports", "two folders, --artifact-server-path, one port")(lambda i: act_pair(
    i, extra=[["--artifact-server-path", top + "/art%d" % k, "--artifact-server-port", str(port + 5)] for k in (1, 2)]))
exp("act", "ports", "fix: a port of its own for each")(lambda i: act_pair(
    i, extra=[["--artifact-server-path", top + "/art%d" % k, "--artifact-server-port", str(port + 5 + k)] for k in (1, 2)]))


# ---------------------------------------------------------------- main
def main():
    global top, base, port
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("what", nargs="*", help="tool, or tool:group")
    ap.add_argument("-n", type=int, default=10)
    ap.add_argument("--match", default="", help="only experiments whose name contains this")
    ap.add_argument("--port", type=int, default=8850)
    ap.add_argument("--keep", action="store_true")
    ap.add_argument("--list", action="store_true")
    o = ap.parse_args()
    port = o.port
    prog = {"ansible": "ansible-playbook"}
    todo = [e for e in EXP if (not o.what or e[0] in o.what or e[0] + ":" + e[1] in o.what) and o.match in e[2]]
    if o.list:
        return print("\n".join("%s:%s  %s" % e[:3] for e in todo))
    top = os.path.realpath(tempfile.mkdtemp(prefix="it-"))
    write(os.path.join(top, MARK), "")
    home = os.path.join(top, "home")
    os.makedirs(home + "/tmp")
    keep = ("PATH", "LANG", "TERM", "USER")
    base = {k: os.environ[k] for k in keep if k in os.environ}
    # the temporary folder stays short: provider plugins open sockets in it
    base.update(HOME=home, TMPDIR=os.path.dirname(top), XDG_CACHE_HOME=home + "/.cache", XDG_CONFIG_HOME=home + "/.config",
                XDG_DATA_HOME=home + "/.data", GIT_CONFIG_GLOBAL="/dev/null", CHECKPOINT_DISABLE="1", NO_COLOR="1",
                # without this Ansible asks for the real home of the user, not for HOME
                ANSIBLE_REMOTE_TMP=home + "/.ansible/tmp", ANSIBLE_HOME=home + "/.ansible",
                ANSIBLE_LOCALHOST_WARNING="false", ANSIBLE_INVENTORY_UNPARSED_WARNING="false", PYTHONWARNINGS="ignore", GOMAXPROCS="2",
                PYTHON_CPU_COUNT="2")
    try:
        for tool, group, name, f in todo:
            if not shutil.which(prog.get(tool, tool)):
                print(json.dumps({"tool": tool, "name": name, "skipped": "not on the PATH"}))
                continue
            measure(tool, group, name, f, o.n)
    finally:
        for s in reversed(servers):
            s.p.terminate()
            s.finish()
        if o.keep:
            print("kept: " + top, file=sys.stderr)
        elif os.path.basename(top).startswith("it-") and os.path.exists(os.path.join(top, MARK)):
            subprocess.run(["chmod", "-R", "u+w", top], stderr=subprocess.DEVNULL)
            shutil.rmtree(top, ignore_errors=True)


if __name__ == "__main__":
    main()
