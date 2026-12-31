#!/usr/bin/env python3
"""What happens when SQLite, PostgreSQL, Redis, Django or Prisma are used by two programs at the same time?

    python3 data-together.py [--rounds 10] [--port 8830] [--keep] CASE [CASE ...]
    python3 data-together.py --list

Makes a new temporary folder with projects, databases and a home of its own, runs each case there and prints one
JSON line per case. Ends only servers it started and deletes only that folder. Uses the ports PORT to PORT+9.
Needs what the case uses on PATH: sqlite3; initdb, pg_ctl and psql; redis-server; node and npm (installs Prisma
from npm). Run it with a Python that has django, psycopg, pytest-django and redis. macOS and Linux.
"""
import argparse, collections, json, os, re, shutil, signal, statistics, subprocess, sys, tempfile, threading, time

BASE = os.path.realpath(tempfile.mkdtemp(prefix="data-together-"))
MARK = os.path.join(BASE, ".made-by-data-together")
open(MARK, "w").close()
# The path of a socket may have about 100 characters, so sockets get a short folder of their own.
SOCK = os.path.realpath(tempfile.mkdtemp(prefix="dt-", dir="/tmp"))
HOME, A, B, PG = BASE + "/home", BASE + "/a", BASE + "/b", BASE + "/pg"
PORT, ROUNDS, PY = 8830, 10, sys.executable
ENV = {k: v for k, v in os.environ.items() if k in ("PATH", "LANG", "LOGNAME", "USER")}
ENV.update(HOME=HOME, TMPDIR=BASE + "/t", LC_ALL="C", PYTHONDONTWRITEBYTECODE="1", NO_COLOR="1", DO_NOT_TRACK="1",
           CHECKPOINT_DISABLE="1", PGUSER="u", PGHOST="127.0.0.1", PGCONNECT_TIMEOUT="10", XDG_CONFIG_HOME=HOME + "/.config")
for d in (HOME, ENV["TMPDIR"]):
    os.makedirs(d)
SERVERS = []


def wipe(*paths):
    """Delete files or folders, but only below the temporary folder this script made."""
    for p in paths:
        p = os.path.join(os.path.realpath(os.path.dirname(p)), os.path.basename(p))
        if not (os.path.exists(MARK) and p.startswith(BASE + os.sep)):
            raise SystemExit("refusing to delete " + p)
        if os.path.isdir(p) and not os.path.islink(p):
            shutil.rmtree(p, ignore_errors=True)
        elif os.path.lexists(p):
            os.unlink(p)


def write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        f.write(text)


def read(path):
    try:
        with open(path, errors="replace") as f:
            return f.read()
    except OSError:
        return ""


class Run:
    def __init__(self, cmd, cwd=BASE, delay=0.0, stdin=None, **env):
        self.cmd, self.cwd, self.delay, self.stdin = cmd.split() if isinstance(cmd, str) else cmd, cwd, delay, stdin
        self.env, self.out, self.code, self.secs = dict(ENV, **env), "", None, None

    def work(self):
        time.sleep(self.delay)
        t0 = time.monotonic()
        # Output goes to a file: a server that stays in the background would keep a pipe open.
        with tempfile.TemporaryFile("w+", dir=BASE, errors="replace") as f:
            p = subprocess.Popen(self.cmd, cwd=self.cwd, env=self.env, stdout=f, stderr=subprocess.STDOUT, text=True,
                                 stdin=subprocess.DEVNULL if self.stdin is None else subprocess.PIPE)
            try:
                p.communicate(self.stdin, timeout=180)
            except subprocess.TimeoutExpired:
                p.kill(); p.wait(); self.out = "KILLED after 180 s by data-together.py\n"
            self.code, self.secs = p.returncode, time.monotonic() - t0
            f.seek(0)
            self.out += f.read()

    def start(self):
        self.thread = threading.Thread(target=self.work)
        self.thread.start()
        return self


def together(*runs):
    t0 = time.monotonic()
    for r in runs:
        r.start()
    for r in runs:
        r.thread.join()
    return time.monotonic() - t0


def alone(cmd, cwd=BASE, check=True, **env):
    r = Run(cmd, cwd, **env)
    together(r)
    if check and r.code != 0:
        raise SystemExit("alone it fails already: %s\n%s" % (cmd, r.out[-3000:]))
    return r


SAYS = re.compile(r"lock|error|fatal|exception|FAILED|in use|could not|cannot|already|no such|does not|not exist|timed? ?out|busy|P\d{4}", re.I)


class Tally:
    def __init__(self, name):
        self.name, self.n, self.counts, self.msgs = name, 0, collections.OrderedDict(), collections.Counter()
        self.nums, self.samples = collections.OrderedDict(), []

    def saw(self, what, yes=True):
        self.counts[what] = self.counts.get(what, 0) + bool(yes)

    def num(self, what, x):
        self.nums.setdefault(what, []).append(x)

    def look(self, *runs):
        """Count exits and the lines that sound like trouble or waiting."""
        self.saw("rounds_with_a_failed_exit", any(r.code for r in runs))
        self.saw("rounds_where_both_failed", all(r.code for r in runs))
        for r in runs:
            for l in {re.sub(r"\b\d{4,}\b", "N", l.strip().replace(BASE, "<tmp>").replace(SOCK, "<sock>")) for l in r.out.splitlines() if SAYS.search(l)}:
                self.msgs[l[:260]] += 1
            if r.code and len(self.samples) < 3:
                self.samples.append("exit %s: %s" % (r.code, r.out.replace(BASE, "<tmp>")[-1300:]))

    def done(self):
        d = collections.OrderedDict(case=self.name, rounds=self.n, **self.counts)
        for k, v in self.nums.items():
            d[k] = {"median": round(statistics.median(v), 2), "max": round(max(v), 2)}
        d["messages"], d["samples"] = self.msgs.most_common(12), self.samples
        print(json.dumps(d, ensure_ascii=False), flush=True)


CASES = collections.OrderedDict()


def case(f):
    CASES[f.__name__.replace("_", "-")] = f
    return f


def rounds(t):
    for i in range(ROUNDS):
        t.n += 1
        yield i


# ---------------------------------------------------------------- SQLite
SQLITE_COUNT = '''
import sqlite3, sys, time
path, begin, timeout, n = sys.argv[1], sys.argv[2], float(sys.argv[3]), 200
c = sqlite3.connect(path, timeout=timeout, isolation_level=None)
done = locked = 0
for _ in range(n):
    try:
        if begin != "none": c.execute("BEGIN " + begin)
        v = c.execute("SELECT v FROM t").fetchone()[0]
        time.sleep(0.002)                      # the program computes something
        c.execute("UPDATE t SET v=?", (v + 1,))
        if begin != "none": c.execute("COMMIT")
        done += 1
    except sqlite3.OperationalError as e:
        locked += 1; last = e
        if c.in_transaction: c.execute("ROLLBACK")
    time.sleep(0.001)
print("done", done, "failed", locked)
if locked: sys.exit("sqlite3.OperationalError: %s" % last)
'''


def sqlite_count(t, journal, begin, timeout):
    write(BASE + "/count.py", SQLITE_COUNT)
    db = A + "/app.db"
    for _ in rounds(t):
        wipe(A); os.makedirs(A)
        alone(["sqlite3", db, "PRAGMA journal_mode=%s; CREATE TABLE t(v); INSERT INTO t VALUES(0)" % journal])
        cmd = [PY, BASE + "/count.py", db, begin, str(timeout)]
        r = [Run(cmd), Run(cmd)]
        t.num("together", together(*r)); t.look(*r)
        done = sum(int(re.search(r"done (\d+)", x.out).group(1)) for x in r)
        t.num("of_400_steps_failed", 400 - done)
        v = int(alone(["sqlite3", db, "SELECT v FROM t"]).out)
        t.num("steps_lost_without_an_error", done - v)
        t.saw("rounds_with_lost_steps", done != v)
        t.saw("file_corrupt_afterwards", alone(["sqlite3", db, "PRAGMA integrity_check"]).out.strip() != "ok")


for _n, _j, _b, _t, _d in (
        ("sqlite_default_no_timeout", "delete", "deferred", 0, "read and write in one transaction, journal mode DELETE, no busy timeout (what the C library does)"),
        ("sqlite_default_timeout_5", "delete", "deferred", 5, "the same with a busy timeout of 5 s (what Python does)"),
        ("sqlite_wal_timeout_5", "wal", "deferred", 5, "the same in WAL mode with a busy timeout of 5 s"),
        ("sqlite_wal_immediate_no_timeout", "wal", "immediate", 0, "WAL and BEGIN IMMEDIATE without a busy timeout"),
        ("sqlite_wal_immediate_timeout_5", "wal", "immediate", 5, "WAL, BEGIN IMMEDIATE and a busy timeout of 5 s"),
        ("sqlite_delete_immediate_timeout_5", "delete", "immediate", 5, "journal mode DELETE, BEGIN IMMEDIATE and a busy timeout of 5 s"),
        ("sqlite_no_transaction", "wal", "none", 5, "read, then write, without a transaction, busy timeout of 5 s")):
    def _f(t, a=(_j, _b, _t)):
        sqlite_count(t, *a)
    _f.__name__, _f.__doc__ = _n, _d
    case(_f)


def sqlite_shell(t, *options):
    for _ in rounds(t):
        wipe(A); os.makedirs(A)
        alone(["sqlite3", A + "/app.db", "CREATE TABLE t(who, n)"])
        r = [Run(["sqlite3", *options, A + "/app.db"], stdin="".join("INSERT INTO t VALUES('%s',%d);\n" % (w, i) for i in range(2000))) for w in "ab"]
        t.num("together", together(*r)); t.look(*r)
        t.num("rows_missing_of_4000", 4000 - int(alone(["sqlite3", A + "/app.db", "SELECT count(*) FROM t"]).out))


@case
def sqlite_shell_twice(t):
    """sqlite3 app.db < inserts.sql twice at once"""
    sqlite_shell(t)


@case
def sqlite_shell_twice_timeout(t):
    """the same with sqlite3 -cmd '.timeout 10000'"""
    sqlite_shell(t, "-cmd", ".timeout 10000")


SQLITE_SUITE = '''
import os, sqlite3, sys, time
path, me = sys.argv[1], sys.argv[2]
for end in ("", "-journal", "-wal", "-shm"):
    if os.path.exists(path + end): os.unlink(path + end)      # "start with a fresh database"
c = sqlite3.connect(path)
c.execute("PRAGMA journal_mode=" + sys.argv[3]); c.execute("CREATE TABLE t(who, n)")
for i in range(100):
    c.execute("INSERT INTO t VALUES(?,?)", (me, i)); c.commit(); time.sleep(0.005)
rows = c.execute("SELECT who, count(*) FROM t GROUP BY who").fetchall()
c.close()
d = sqlite3.connect(path)      # a second look at the file, as a later step would take
try: later = d.execute("SELECT who, count(*) FROM t GROUP BY who").fetchall()
except sqlite3.Error as e: later = repr(e)
print("saw", rows, "file", later)
if rows != [(me, 100)] or later != rows: sys.exit("AssertionError: expected 100 rows of my own")
'''


def sqlite_suite(t, journal):
    write(BASE + "/suite.py", SQLITE_SUITE)
    for i in rounds(t):
        wipe(A); os.makedirs(A)
        r = [Run([PY, BASE + "/suite.py", A + "/test.db", w, journal], delay=d) for w, d in (("a", 0), ("b", 0.05 * (i % 10)))]
        t.num("together", together(*r)); t.look(*r)
        t.saw("quiet_in_the_first_whose_file_was_replaced", r[0].code == 0 and r[1].code == 0)


@case
def sqlite_recreate_same_file(t):
    """two test runs that delete and make the same test.db at their start (journal mode DELETE)"""
    sqlite_suite(t, "delete")


@case
def sqlite_recreate_same_file_wal(t):
    """the same in WAL mode"""
    sqlite_suite(t, "wal")


# ---------------------------------------------------------------- PostgreSQL
def psql(sql, db="postgres", check=True, port=None):
    r = alone(["psql", "-XAtq", "-v", "ON_ERROR_STOP=1", "-p", str(port or PORT), "-d", db, "-c", sql], check=check)
    return r.out.strip()


def initdb(folder):
    wipe(folder)
    alone(["initdb", "-D", folder, "-U", "u", "-A", "trust", "-E", "UTF8", "--locale=C"])


def pg_start(folder, port, options=""):
    # (-l: without it the server keeps the output of pg_ctl open)
    return Run(["pg_ctl", "-D", folder, "-w", "-t", "30", "-l", folder + ".log", "-o",
                "-p %d -c listen_addresses=127.0.0.1 -c unix_socket_directories=%s %s" % (port, SOCK, options), "start"])


def pg_stop(folder):
    if os.path.exists(folder + "/postmaster.pid"):
        alone(["pg_ctl", "-D", folder, "-m", "immediate", "-w", "stop"], check=False)


def pg():
    """One server for all cases that need one."""
    if PG not in SERVERS:
        initdb(PG)
        r = pg_start(PG, PORT); together(r)
        SERVERS.append(PG)
        if r.code:
            raise SystemExit("PostgreSQL does not start: " + r.out + read(PG + ".log"))


def pg_two(t, folders, ports, options=("", "")):
    for f in set(folders):
        initdb(f)
    SERVERS.extend(folders)
    for _ in rounds(t):
        r = [pg_start(f, p, o) for f, p, o in zip(folders, ports, options)]
        for f in folders:
            wipe(f + ".log")
        t.num("together", together(*r)); t.look(*r)
        for f in set(folders):
            for l in set(re.findall(r"(?:FATAL|HINT|LOG|DETAIL):.*(?:lock|address|another|running|exist|bind).*", read(f + ".log"))):
                t.msgs["log: " + re.sub(r"\b\d{4,}\b", "N", l.replace(BASE, "<tmp>").replace(SOCK, "<sock>"))[:260]] += 1
        ok = [x.code == 0 for x in r]
        t.saw("one_started_one_did_not", ok.count(True) == 1)
        t.saw("both_say_started", ok.count(True) == 2)
        for i, f in enumerate(folders):
            t.saw("says_started_but_the_port_is_anothers", ok[i] and psql("SHOW data_directory", check=False, port=ports[i]) != f)
        for f in set(folders):
            pg_stop(f)


@case
def postgres_two_servers_same_port(t):
    """pg_ctl start for two data folders at once, both with the same port (as with the default 5432)"""
    pg_two(t, (A, B), (PORT + 1, PORT + 1))


@case
def postgres_two_servers_own_port(t):
    """the same, each with its own port"""
    pg_two(t, (A, B), (PORT + 1, PORT + 2))


@case
def postgres_same_data_folder(t):
    """pg_ctl start twice at once for one data folder, with different ports"""
    pg_two(t, (A, A), (PORT + 1, PORT + 2))


@case
def postgres_socket_only(t):
    """two servers with the same port number, no TCP and a socket folder each (SOCK/a and SOCK/b)"""
    for f in (A, B):
        initdb(f); SERVERS.append(f)
    for s in "ab":
        os.makedirs(SOCK + "/" + s, exist_ok=True)
    for _ in rounds(t):
        r = [pg_start(f, PORT + 1, "-c listen_addresses= -c unix_socket_directories=%s/%s" % (SOCK, s)) for f, s in ((A, "a"), (B, "b"))]
        t.num("together", together(*r)); t.look(*r)
        for f, s in ((A, "a"), (B, "b")):
            t.saw("reached_the_right_server", alone(["psql", "-XAtq", "-h", SOCK + "/" + s, "-p", str(PORT + 1), "-d", "postgres", "-c", "SHOW data_directory"], check=False).out.strip() == f)
            pg_stop(f)


@case
def postgres_long_socket_path(t):
    """a socket folder deep inside a worktree"""
    initdb(A); SERVERS.append(A)
    deep = BASE + "/" + "worktree-with-a-long-name/" * 3 + "sockets"
    os.makedirs(deep)
    for _ in rounds(t):
        wipe(A + ".log")
        r = pg_start(A, PORT + 1, "-c listen_addresses= -c unix_socket_directories=" + deep); together(r)
        t.look(r)
        for l in set(re.findall(r"(?:FATAL|HINT|LOG|DETAIL|WARNING):.*(?:socket|path).*", read(A + ".log"))):
            t.msgs["log: " + l.replace(BASE, "<tmp>")[:260]] += 1
        pg_stop(A)


PG_SUITE = '''
import psycopg, sys, time, os
port, db, me, how = sys.argv[1:5]
admin = psycopg.connect(host="127.0.0.1", port=port, user="u", dbname="postgres", autocommit=True)
if how == "create":
    admin.execute('DROP DATABASE IF EXISTS "%s"' % db); admin.execute('CREATE DATABASE "%s"' % db)
if how == "force":
    admin.execute('DROP DATABASE IF EXISTS "%s" WITH (FORCE)' % db); admin.execute('CREATE DATABASE "%s"' % db)
c = psycopg.connect(host="127.0.0.1", port=port, user="u", dbname=db)
if how != "truncate":
    c.execute("CREATE TABLE users(id int primary key, who text)"); c.execute("CREATE TABLE posts(id int primary key, u int references users)"); c.commit()
bad = 0
for test in range(60):
    c.execute("TRUNCATE users, posts"); c.commit()
    for i in range(3): c.execute("INSERT INTO users VALUES(%s,%s)", (i, me)); c.execute("INSERT INTO posts VALUES(%s,%s)", (i, i)); c.commit()
    time.sleep(0.01)
    n = c.execute("SELECT count(*), count(*) FILTER (WHERE who=%s) FROM users", (me,)).fetchone(); c.commit()
    if n != (3, 3): bad += 1; print("test", test, "AssertionError: expected 3 users, got", n[0], "of which mine", n[1])
c.close()
if how in ("create", "force"): admin.execute('DROP DATABASE "%s"' % db)
print("60 tests,", bad, "failed"); sys.exit(bad > 0)
'''


def pg_suite(t, dbs, how):
    pg(); write(BASE + "/pgsuite.py", PG_SUITE)
    cmd = lambda db, me: [PY, BASE + "/pgsuite.py", str(PORT), db, me, how]
    for i in rounds(t):
        for db in set(dbs):
            psql('DROP DATABASE IF EXISTS "%s" WITH (FORCE)' % db)
            if how == "truncate":
                psql('CREATE DATABASE "%s"' % db)
                psql("CREATE TABLE users(id int primary key, who text); CREATE TABLE posts(id int primary key, u int references users)", db)
        r = [Run(cmd(dbs[0], "a")), Run(cmd(dbs[1], "b"), delay=0.1 * (i % 5))]
        t.num("together", together(*r)); t.look(*r)
        t.num("alone", alone(cmd(dbs[0], "a"), check=False).secs)


@case
def postgres_suites_same_database_create(t):
    """two test runs that each drop, create and use the database app_test"""
    pg_suite(t, ("app_test", "app_test"), "create")


@case
def postgres_suites_same_database_force(t):
    """the same with DROP DATABASE ... WITH (FORCE)"""
    pg_suite(t, ("app_test", "app_test"), "force")


@case
def postgres_suites_same_database_truncate(t):
    """two test runs in one existing database that empty the tables before each test"""
    pg_suite(t, ("app_test", "app_test"), "truncate")


@case
def postgres_suites_own_database(t):
    """two test runs, one server, a database each (app_test_a, app_test_b)"""
    pg_suite(t, ("app_test_a", "app_test_b"), "create")


@case
def postgres_create_table_if_not_exists(t):
    """CREATE TABLE IF NOT EXISTS for 20 tables, twice at once in one empty database"""
    pg()
    sql = "".join("CREATE TABLE IF NOT EXISTS t%d(id serial primary key, v text);\n" % i for i in range(20))
    for _ in rounds(t):
        psql("DROP DATABASE IF EXISTS ine WITH (FORCE)"); psql("CREATE DATABASE ine")
        cmd = ["psql", "-Xq", "-v", "ON_ERROR_STOP=1", "-p", str(PORT), "-d", "ine"]
        r = [Run(cmd, stdin=sql), Run(cmd, stdin=sql)]
        together(*r); t.look(*r)


@case
def postgres_create_table_if_not_exists_locked(t):
    """the same in one transaction behind pg_advisory_xact_lock(42)"""
    pg()
    sql = "BEGIN; SELECT pg_advisory_xact_lock(42);\n" + "".join("CREATE TABLE IF NOT EXISTS t%d(id serial primary key, v text);\n" % i for i in range(20)) + "COMMIT;\n"
    for _ in rounds(t):
        psql("DROP DATABASE IF EXISTS ine WITH (FORCE)"); psql("CREATE DATABASE ine")
        cmd = ["psql", "-Xq", "-v", "ON_ERROR_STOP=1", "-p", str(PORT), "-d", "ine"]
        r = [Run(cmd, stdin=sql), Run(cmd, stdin=sql)]
        together(*r); t.look(*r)


@case
def postgres_template_copies(t):
    """CREATE DATABASE x TEMPLATE app_template twice at once; then once more while somebody is connected to the template"""
    pg(); psql("DROP DATABASE IF EXISTS app_template WITH (FORCE)"); psql("CREATE DATABASE app_template")
    psql("CREATE TABLE t AS SELECT g, repeat('x', 200) v FROM generate_series(1, 200000) g", "app_template")
    make = lambda n: ["psql", "-Xq", "-v", "ON_ERROR_STOP=1", "-p", str(PORT), "-d", "postgres", "-c", "CREATE DATABASE %s TEMPLATE app_template" % n]
    for _ in rounds(t):
        for n in ("ca", "cb", "cc"):
            psql("DROP DATABASE IF EXISTS %s WITH (FORCE)" % n)
        r = [Run(make("ca")), Run(make("cb"))]
        t.num("together", together(*r)); t.look(*r)
        reader = Run(["psql", "-Xq", "-p", str(PORT), "-d", "app_template", "-c", "SELECT pg_sleep(8)"]); r = Run(make("cc"), delay=0.7)
        together(reader, r)
        t.saw("fails_while_the_template_is_in_use", r.code); t.num("then_gives_up_after", r.secs)
        if r.code:
            t.msgs[r.out.strip()[:260]] += 1


# ---------------------------------------------------------------- Redis
class Redis:
    def __init__(self, folder, port, *options):
        os.makedirs(folder, exist_ok=True)
        self.log = open(folder + "/server-%d.log" % port, "w+")
        self.p = subprocess.Popen(["redis-server", "--port", str(port), "--bind", "127.0.0.1", *options], cwd=folder, env=ENV,
                                  stdin=subprocess.DEVNULL, stdout=self.log, stderr=subprocess.STDOUT)
        SERVERS.append(self)

    def ready(self):
        for _ in range(200):
            self.log.seek(0); s = self.log.read()
            if self.p.poll() is not None or "eady to accept connections" in s:
                return self.p.poll() is None
            time.sleep(0.03)
        return False

    def text(self):
        self.log.seek(0); return self.log.read()

    def stop(self, sig=signal.SIGTERM):
        if self.p.poll() is None:
            self.p.send_signal(sig)
            try: self.p.wait(20)
            except subprocess.TimeoutExpired: self.p.kill(); self.p.wait()


def redis_client(port, db=0):
    import redis
    return redis.Redis(host="127.0.0.1", port=port, db=db, decode_responses=True)


@case
def redis_two_servers_same_port(t):
    """redis-server twice at once with the same port (as with the default 6379)"""
    for _ in rounds(t):
        s = [Redis(A, PORT + 3), Redis(B, PORT + 3)]
        up = [x.ready() for x in s]
        t.saw("one_started_one_did_not", up.count(True) == 1); t.saw("both_started", all(up))
        for x in s:
            if x.p.poll() is not None:
                t.saw("exit_1", x.p.returncode == 1)
                for l in x.text().splitlines():
                    if SAYS.search(l) or "Warning" in l:
                        t.msgs[re.sub(r"^.*?[#*] ", "", l)[:200]] += 1
            x.stop()


def redis_same_folder(t, *options, second=A):
    for _ in rounds(t):
        wipe(A, B)
        s = [Redis(A, PORT + 3, *options), Redis(second, PORT + 4, *options)]
        alive = [x.ready() for x in s]
        t.saw("both_started", all(alive))
        for x, w in zip(s, "ab"):
            if not alive["ab".index(w)]:
                t.samples.append(x.text()[-500:])
                continue
            c = redis_client(PORT + 3 + "ab".index(w))
            for i in range(100):
                c.set("%s%d" % (w, i), w)
        for x in s:
            x.stop()
        for x in s:
            for l in x.text().splitlines():
                if SAYS.search(l) and not re.search("overcommit|monotonic|backlog|authentication", l):
                    t.msgs[re.sub(r"\b\d{4,}\b", "N", re.sub(r"^.*?[#*] ", "", l))[:200]] += 1
        again = [Redis(A, PORT + 3, *options), Redis(second, PORT + 4, *options)]
        up = [x.ready() for x in again]
        t.saw("both_start_again", all(up))
        for i, w in enumerate("ab"):
            if up[i]:
                k = redis_client(PORT + 3 + i).keys()
                mine = sum(x.startswith(w) for x in k)
                t.saw("server_%s_has_its_100_keys_after_a_restart" % w, mine == 100)
                t.saw("server_%s_has_the_other_servers_keys" % w, len(k) > mine)
            again[i].stop()


@case
def redis_same_folder_snapshot(t):
    """two servers with their own ports started in one folder with the default settings: what does each know after a restart?"""
    redis_same_folder(t)


@case
def redis_own_folder_own_port(t):
    """the same, each server started in a folder of its own"""
    redis_same_folder(t, second=B)


@case
def redis_same_folder_append_only(t):
    """the same with --appendonly yes"""
    redis_same_folder(t, "--appendonly", "yes")


REDIS_SUITE = '''
import redis, sys, time
port, db, me, flush = sys.argv[1:5]
c = redis.Redis(host="127.0.0.1", port=int(port), db=int(db)); bad = 0
for test in range(60):
    getattr(c, flush)()                    # "every test starts empty"
    for i in range(5): c.rpush("queue", me)
    time.sleep(0.01)
    n = c.lrange("queue", 0, -1)
    if n != [me.encode()] * 5: bad += 1; print("test", test, "AssertionError: expected 5 entries of mine, got", n)
print("60 tests,", bad, "failed"); sys.exit(bad > 0)
'''


def redis_suite(t, dbs, flush):
    write(BASE + "/redissuite.py", REDIS_SUITE)
    s = Redis(A, PORT + 3, "--save", ""); s.ready()
    for i in rounds(t):
        r = [Run([PY, BASE + "/redissuite.py", str(PORT + 3), str(d), w, flush], delay=0.02 * i) for d, w in zip(dbs, "ab")]
        t.num("together", together(*r)); t.look(*r); t.msgs.clear()
        t.num("failed_tests_of_120", sum(int(re.search(r"(\d+) failed", x.out).group(1)) for x in r))
    s.stop()


@case
def redis_suites_same_database(t):
    """two test runs on one server and database 0, FLUSHDB before each test"""
    redis_suite(t, (0, 0), "flushdb")


@case
def redis_suites_own_number_flushall(t):
    """databases 0 and 1, FLUSHALL before each test"""
    redis_suite(t, (0, 1), "flushall")


@case
def redis_suites_own_number_flushdb(t):
    """databases 0 and 1, FLUSHDB before each test"""
    redis_suite(t, (0, 1), "flushdb")


@case
def redis_pubsub_across_numbers(t):
    """does a message published in database 1 arrive in database 0?"""
    s = Redis(A, PORT + 3, "--save", ""); s.ready()
    for _ in rounds(t):
        p = redis_client(PORT + 3, 0).pubsub(ignore_subscribe_messages=True); p.subscribe("jobs"); p.get_message(timeout=1)
        redis_client(PORT + 3, 1).publish("jobs", "from 1")
        m = None
        for _ in range(20):
            m = m or p.get_message(timeout=0.05)
        t.saw("arrives", bool(m)); p.close()
    s.stop()


# ---------------------------------------------------------------- Django
def django_project(folder):
    wipe(folder)
    write(folder + "/manage.py", 'import os, sys\nos.environ["DJANGO_SETTINGS_MODULE"] = "site_settings"\nif __name__ == "__main__":\n    from django.core.management import execute_from_command_line\n    execute_from_command_line(sys.argv)\n')
    write(folder + "/site_settings.py", '''
import os
from pathlib import Path
SECRET_KEY, DEBUG, USE_TZ, ALLOWED_HOSTS, ROOT_URLCONF = "x", True, True, ["*"], "urls"
INSTALLED_APPS = ["django.contrib.auth", "django.contrib.contenttypes", "shop"]
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"
if os.environ.get("DB") == "pg":
    DATABASES = {"default": {"ENGINE": "django.db.backends.postgresql", "NAME": os.environ.get("DB_NAME", "shop"), "USER": "u", "HOST": "127.0.0.1", "PORT": os.environ["DB_PORT"]}}
    if os.environ.get("TEST_NAME"): DATABASES["default"]["TEST"] = {"NAME": os.environ["TEST_NAME"]}
else:
    DATABASES = {"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": Path(__file__).parent / "db.sqlite3"}}
    if os.environ.get("TEST_NAME"): DATABASES["default"]["TEST"] = {"NAME": os.environ["TEST_NAME"]}
''')
    write(folder + "/urls.py", "urlpatterns = []\n")
    write(folder + "/pytest.ini", "[pytest]\nDJANGO_SETTINGS_MODULE = site_settings\npython_files = tests*.py\n")
    write(folder + "/shop/__init__.py", ""); write(folder + "/shop/migrations/__init__.py", "")
    write(folder + "/shop/models.py", "from django.db import models\n" + "".join(
        "class Item%d(models.Model):\n    name = models.CharField(max_length=50)\n" % i for i in range(12)))
    for k in range(4):
        write(folder + "/shop/tests_%d.py" % k, "import time\nfrom django.test import TestCase\nfrom shop.models import Item%d as Item\nclass T%d(TestCase):\n" % (k, k) + "".join(
            "    def test_%d(self):\n        for i in range(5): Item.objects.create(name=str(i))\n        time.sleep(0.03)\n        self.assertEqual(Item.objects.count(), 5)\n" % i for i in range(20)))
    alone([PY, "manage.py", "makemigrations", "shop"], folder)


DJ = [PY, "manage.py"]
TEST = DJ + ["test", "--pattern", "tests*.py"]


def dj(cmd, folder, delay=0.0, stdin=None, **env):
    return Run(cmd, folder, delay, stdin, DB_PORT=str(PORT), **env)


def django_tests(t, folders, cmd, delays=0.15, envs=({}, {}), prepare=None):
    for f in set(folders):
        django_project(f)
    for i in rounds(t):
        if prepare:
            prepare()
        r = [dj(cmd, folders[0], **envs[0]), dj(cmd, folders[1], delay=delays * (i % 10), **envs[1])]
        t.num("together", together(*r)); t.look(*r)
        t.saw("first_failed", r[0].code); t.saw("second_failed", r[1].code)
        t.saw("all_80_tests_passed_but_exit_not_0", any(x.code and re.search(r"Ran 80 tests.*\n\nOK", x.out) for x in r))
        t.saw("exit_0_with_fewer_than_80_tests", any(x.code == 0 and not re.search(r"Ran 80 tests|80 passed", x.out) for x in r))
        if prepare:
            prepare()
        after = dj(cmd, folders[0], **envs[0]); together(after)
        t.saw("afterwards_alone_broken", after.code); t.num("alone", after.secs)
        for f in set(folders):
            left = [x for x in os.listdir(f) if re.match(r"default_\d+\.sqlite3", x)]
            t.saw("clone_files_left", left)
            for x in left:
                wipe(f + "/" + x)


def no_test_db():
    psql("DROP DATABASE IF EXISTS test_shop WITH (FORCE)")


def pg_django():
    pg()
    if not psql("SELECT 1 FROM pg_database WHERE datname='shop'"):
        psql("CREATE DATABASE shop")


@case
def django_test_sqlite_same_folder(t):
    """manage.py test twice in one folder, SQLite (default settings: the test database is in memory)"""
    django_tests(t, (A, A), TEST)


@case
def django_test_sqlite_parallel_same_folder(t):
    """the same with --parallel 4"""
    django_tests(t, (A, A), TEST + ["--parallel", "4"])


@case
def django_test_sqlite_parallel_two_folders(t):
    """manage.py test --parallel 4 in two folders"""
    django_tests(t, (A, B), TEST + ["--parallel", "4"])


@case
def django_test_sqlite_parallel_own_name(t):
    """the same in one folder with DATABASES['default']['TEST']['NAME'] of its own for each run (a file in the temporary folder)"""
    django_tests(t, (A, A), TEST + ["--parallel", "4", "--noinput"], envs=({"TEST_NAME": BASE + "/t/one.sqlite3"}, {"TEST_NAME": BASE + "/t/two.sqlite3"}))


PGENV = {"DB": "pg"}


@case
def django_test_postgres_two_folders(t):
    """manage.py test in two folders with the same settings and one PostgreSQL server; nobody at the keyboard"""
    pg_django(); django_tests(t, (A, B), TEST, envs=(PGENV, PGENV), prepare=no_test_db)


@case
def django_test_postgres_noinput(t):
    """the same with --noinput"""
    pg_django(); django_tests(t, (A, B), TEST + ["--noinput"], envs=(PGENV, PGENV), prepare=no_test_db)


@case
def django_test_postgres_keepdb(t):
    """the same with --keepdb --noinput"""
    pg_django(); django_tests(t, (A, B), TEST + ["--noinput", "--keepdb"], envs=(PGENV, PGENV), prepare=no_test_db)


@case
def django_test_postgres_own_name(t):
    """the same with DATABASES['default']['TEST']['NAME'] of its own for each folder"""
    pg_django()
    django_tests(t, (A, B), TEST + ["--noinput"], envs=(dict(PGENV, TEST_NAME="test_shop_a"), dict(PGENV, TEST_NAME="test_shop_b")))


@case
def pytest_django_postgres_two_folders(t):
    """pytest (pytest-django) in two folders with the same settings and one PostgreSQL server"""
    pg_django(); django_tests(t, (A, B), [PY, "-m", "pytest", "-q", "-p", "no:cacheprovider"], envs=(PGENV, PGENV), prepare=no_test_db)


def django_migrate(t, env, reset):
    django_project(A)
    for i in rounds(t):
        reset()
        r = [dj(DJ + ["migrate"], A, **env), dj(DJ + ["migrate"], A, delay=0.03 * (i % 5), **env)]
        t.num("together", together(*r)); t.look(*r)
        again = dj(DJ + ["migrate"], A, **env); together(again)
        t.saw("afterwards_migrate_fails", again.code)
        check = dj(DJ + ["shell", "-c", "from shop.models import *; from django.contrib.auth.models import Permission; from django.db.migrations.recorder import MigrationRecorder as R; "
                         "n=[Item0.objects.count(), Item11.objects.count()]; m=list(R.Migration.objects.values_list('app','name')); print('DUP' if len(m)!=len(set(m)) else 'FINE')"], A, **env)
        together(check)
        t.saw("a_migration_recorded_twice", "DUP" in check.out); t.saw("tables_missing_afterwards", check.code)


@case
def django_migrate_twice_postgres(t):
    """manage.py migrate twice at once on one empty PostgreSQL database"""
    pg(); django_migrate(t, dict(PGENV, DB_NAME="mig"), lambda: (psql("DROP DATABASE IF EXISTS mig WITH (FORCE)"), psql("CREATE DATABASE mig")))


@case
def django_migrate_twice_sqlite(t):
    """the same with SQLite"""
    django_migrate(t, {}, lambda: wipe(A + "/db.sqlite3"))


DATA_MIGRATION = """import time
from django.db import migrations
def fill(apps, schema_editor):
    time.sleep(0.2)
    apps.get_model("shop", "Item0").objects.create(name="the one default row")
class Migration(migrations.Migration):
    dependencies = [("shop", "0001_initial")]
    operations = [migrations.RunPython(fill)]
"""
LOCKED_MIGRATE = """import os, django
os.environ["DJANGO_SETTINGS_MODULE"] = "site_settings"; django.setup()
from django.core.management import call_command
from django.db import connection
with connection.cursor() as c:
    c.execute("SELECT pg_advisory_lock(4242)")
    call_command("migrate")
    c.execute("SELECT pg_advisory_unlock(4242)")
"""


def django_data_migration(t, cmd):
    """An existing database, one new migration that adds one row."""
    pg(); django_project(A); env = dict(PGENV, DB_NAME="mig")
    write(A + "/shop/migrations/0002_fill.py", DATA_MIGRATION); write(A + "/locked_migrate.py", LOCKED_MIGRATE)
    for i in rounds(t):
        fresh("mig"); ok(dj(DJ + ["migrate", "auth"], A, **env)); ok(dj(DJ + ["migrate", "shop", "0001"], A, **env))
        r = [dj(cmd, A, **env), dj(cmd, A, delay=0.03 * (i % 5), **env)]
        t.num("together", together(*r)); t.look(*r)
        n = int(psql("SELECT count(*) FROM shop_item0", "mig"))
        t.saw("row_there_twice", n == 2); t.saw("row_there_twice_and_both_exit_0", n == 2 and not any(x.code for x in r))


@case
def django_data_migration_twice(t):
    """manage.py migrate twice at once when one data migration (RunPython, adds one row) is new; PostgreSQL"""
    django_data_migration(t, DJ + ["migrate"])


@case
def django_data_migration_twice_locked(t):
    """the same, migrate called while holding pg_advisory_lock"""
    django_data_migration(t, [PY, "locked_migrate.py"])


@case
def django_runserver_twice(t):
    """manage.py runserver on a port that another runserver has"""
    django_project(A); django_project(B)
    for _ in rounds(t):
        p = subprocess.Popen(DJ + ["runserver", "--noreload", str(PORT + 5)], cwd=A, env=ENV, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        time.sleep(1.5)
        r = Run(DJ + ["runserver", "--noreload", str(PORT + 5)], B); together(r); t.look(r)
        p.terminate(); p.wait()


# ---------------------------------------------------------------- Prisma
MODELS = "".join("model Item%d {\n  id Int @id @default(autoincrement())\n  name String\n}\n" % i for i in range(30))


def prisma7(folder):
    if not os.path.isdir(BASE + "/p7"):
        write(BASE + "/p7/package.json", '{"name":"t","private":true,"type":"module"}')
        alone("npm i --no-audit --no-fund prisma@7 @prisma/client@7 @prisma/adapter-pg@7", BASE + "/p7")
    wipe(folder)
    shutil.copytree(BASE + "/p7", folder, symlinks=True)
    write(folder + "/prisma.config.ts", 'import { defineConfig, env } from "prisma/config";\nexport default defineConfig({ schema: "prisma/schema.prisma", datasource: { url: env("DATABASE_URL") } });\n')
    write(folder + "/prisma/schema.prisma", 'generator client {\n  provider = "prisma-client"\n  output = "../generated"\n}\ndatasource db {\n  provider = "postgresql"\n}\n' + MODELS)


def url(db):
    return "postgresql://u@127.0.0.1:%d/%s" % (PORT, db)


def fresh(db):
    psql("DROP DATABASE IF EXISTS %s WITH (FORCE)" % db); psql("CREATE DATABASE %s" % db)



def npx(folder, *args, delay=0.0, db="app", **env):
    return Run([folder + "/node_modules/.bin/prisma", *args], folder, delay, DATABASE_URL=url(db), **env)


def ok(r):
    together(r)
    if r.code:
        raise SystemExit("alone it fails already: %s\n%s" % (r.cmd, r.out[-3000:]))
    return r


@case
def prisma7_generate_two_folders(t):
    """prisma generate (7) in two folders"""
    prisma7(A); prisma7(B)
    for _ in rounds(t):
        wipe(A + "/generated", B + "/generated")
        r = [npx(A, "generate"), npx(B, "generate")]; t.num("together", together(*r)); t.look(*r)
        t.num("alone", ok(npx(A, "generate")).secs)


def tree(folder):
    d = {}
    for p, _, fs in os.walk(folder):
        for f in fs:
            d[os.path.relpath(os.path.join(p, f), folder)] = read(os.path.join(p, f))
    return d


@case
def prisma7_generate_same_folder(t):
    """prisma generate (7) twice in one folder; is the generated client complete, and does the next run alone work?"""
    prisma7(A); ok(npx(A, "generate")); good = tree(A + "/generated")
    for i in rounds(t):
        r = [npx(A, "generate"), npx(A, "generate", delay=0.05 * (i % 5))]; t.num("together", together(*r)); t.look(*r)
        now = tree(A + "/generated")
        t.saw("files_missing_afterwards", set(good) - set(now))
        t.saw("result_differs_though_both_exit_0", now != good and not any(x.code for x in r))
        t.saw("afterwards_alone_it_refuses", npx_code(A, "generate"))
        t.saw("and_refuses_again", npx_code(A, "generate"))
        wipe(A + "/generated"); ok(npx(A, "generate"))


@case
def prisma7_generate_beside_reader(t):
    """a program that imports the generated client again and again while prisma generate (7) runs"""
    prisma7(A); ok(npx(A, "generate"))
    write(A + "/app.ts", 'import { PrismaClient } from "./generated/client.ts";\nif (typeof PrismaClient !== "function") process.exit(3);\n')
    probe = alone(["node", "app.ts"], A, check=False)
    t.saw("import_works_alone", probe.code == 0)
    if probe.code:
        t.samples.append(probe.out[-600:])
    for i in rounds(t):
        g = npx(A, "generate"); n = [Run(["node", "app.ts"], A, delay=0.1 + 0.07 * k) for k in range(12)]
        together(g, *n); t.look(g)
        t.saw("rounds_where_an_import_failed", any(x.code for x in n)); t.num("failed_imports_of_12", sum(bool(x.code) for x in n))
        for x in n:
            if x.code:
                t.msgs[(re.findall(r".*(?:Cannot find|Error:)[^\n]*", x.out) or ["?"])[0].replace(BASE, "<tmp>")[:200]] += 1


@case
def prisma7_deploy_same_database(t):
    """prisma migrate deploy (7) twice at once on one empty database"""
    pg(); prisma7(A); fresh("app"); ok(npx(A, "migrate", "dev", "--name", "init"))
    for i in rounds(t):
        fresh("app")
        r = [npx(A, "migrate", "deploy"), npx(A, "migrate", "deploy", delay=0.05 * (i % 4))]
        t.num("together", together(*r)); t.look(*r)
        t.saw("migrations_recorded_is_not_1", psql("SELECT count(*) FROM _prisma_migrations", "app") != "1")
        fresh("app"); t.num("alone", ok(npx(A, "migrate", "deploy")).secs)


def slow_migration(seconds):
    d = [x for x in os.listdir(A + "/prisma/migrations") if x.endswith("_init")][0]
    f = A + "/prisma/migrations/" + d + "/migration.sql"
    write(f, "SELECT pg_sleep(%d);\n" % seconds + read(f))


@case
def prisma7_deploy_slow_migration(t):
    """the same when the first migration takes 15 s (the second waits 10 s for the lock and gives up)"""
    pg(); prisma7(A); fresh("app"); ok(npx(A, "migrate", "dev", "--name", "init")); slow_migration(15)
    for i in rounds(t):
        fresh("app")
        r = [npx(A, "migrate", "deploy"), npx(A, "migrate", "deploy", delay=1.5)]
        t.num("together", together(*r)); t.look(*r); t.num("second_ended_after", r[1].secs)


@case
def prisma7_deploy_slow_two_databases(t):
    """the slow migration for two databases on one server"""
    pg(); prisma7(A); fresh("app"); ok(npx(A, "migrate", "dev", "--name", "init")); slow_migration(15)
    for i in rounds(t):
        fresh("app"); fresh("app2")
        r = [npx(A, "migrate", "deploy"), npx(A, "migrate", "deploy", db="app2", delay=1.0)]
        t.num("together", together(*r)); t.look(*r)


def extra(folder, name):
    p = folder + "/prisma/schema.prisma"
    write(p, read(p) + "model %s {\n  id Int @id\n}\n" % name)


@case
def prisma7_db_push_two_branches(t):
    """prisma db push (7) from two folders whose schemas differ (each has a table of its own), one database, one after the other"""
    pg(); prisma7(A); prisma7(B); extra(A, "OnlyA"); extra(B, "OnlyB")
    for i in rounds(t):
        for rows in (0, 1):
            fresh("app"); ok(npx(A, "db", "push"))
            if rows:
                psql('INSERT INTO "OnlyA" VALUES (1)', "app")
            r = npx(B, "db", "push"); together(r)
            gone = psql("""SELECT to_regclass('"OnlyA"')""", "app") == ""
            t.saw("the_others_%s_table_dropped_with_exit_0" % ("filled" if rows else "empty"), gone and not r.code)
            t.saw("refused_with_%s_table" % ("filled" if rows else "empty"), r.code)
            if rows and i == 0:
                t.samples.append(r.out[-900:])


@case
def prisma7_db_push_at_once(t):
    """prisma db push (7) twice at once from one folder on one empty database"""
    pg(); prisma7(A)
    for i in rounds(t):
        fresh("app"); r = [npx(A, "db", "push"), npx(A, "db", "push", delay=0.05 * (i % 5))]
        t.num("together", together(*r)); t.look(*r)
        t.saw("tables_missing_afterwards", psql("SELECT count(*) FROM pg_tables WHERE schemaname='public'", "app") != "30")


@case
def prisma7_migrate_dev_two_branches(t):
    """prisma migrate dev (7) from two folders with one new migration each, one database, one after the other"""
    pg(); prisma7(A); fresh("app"); ok(npx(A, "migrate", "dev", "--name", "init"))
    wipe(B); shutil.copytree(A, B, symlinks=True); extra(A, "OnlyA"); extra(B, "OnlyB")
    keep = set(os.listdir(A + "/prisma/migrations"))
    for i in rounds(t):
        for f in (A, B):
            for x in set(os.listdir(f + "/prisma/migrations")) - keep:
                wipe(f + "/prisma/migrations/" + x)
        fresh("app"); ok(npx(A, "migrate", "dev", "--name", "a"))
        r = npx(B, "migrate", "dev", "--name", "b"); together(r); t.look(r)
        t.saw("the_other_branchs_table_is_still_there", psql("""SELECT to_regclass('"OnlyA"')""", "app") != "")


def prisma8(folder):
    if not os.path.isdir(BASE + "/p8"):
        write(BASE + "/p8/package.json", '{"name":"t","private":true,"type":"module"}')
        alone("npm i --no-audit --no-fund prisma@8", BASE + "/p8")
        ok(npx(BASE + "/p8", "orm", "init", "--target", "postgres", "--authoring", "psl", "--skip-install", "--yes", "--no-interactive"))
        alone("npm i --no-audit --no-fund", BASE + "/p8")
    wipe(folder)
    shutil.copytree(BASE + "/p8", folder, symlinks=True)
    p = folder + "/src/prisma/contract.prisma"
    write(p, read(p) + MODELS)


@case
def prisma8_emit_same_folder(t):
    """prisma contract emit (8) twice in one folder"""
    prisma8(A); ok(npx(A, "contract", "emit")); good = tree(A + "/src")
    for i in rounds(t):
        r = [npx(A, "contract", "emit"), npx(A, "contract", "emit", delay=0.05 * (i % 5))]
        t.num("together", together(*r)); t.look(*r); t.saw("result_differs", tree(A + "/src") != good)
        t.num("alone", ok(npx(A, "contract", "emit")).secs)


@case
def prisma8_migrate_same_database(t):
    """prisma db migrate (8) twice at once on one empty database"""
    pg(); prisma8(A); fresh("app"); ok(npx(A, "contract", "emit")); ok(npx(A, "migration", "plan", "--name", "init"))
    for i in rounds(t):
        fresh("app")
        r = [npx(A, "db", "migrate", "--no-advance-ref"), npx(A, "db", "migrate", "--no-advance-ref", delay=0.05 * (i % 5))]
        t.num("together", together(*r)); t.look(*r)
        t.saw("afterwards_verify_fails", npx_code(A, "db", "verify"))
        fresh("app"); t.num("alone", ok(npx(A, "db", "migrate", "--no-advance-ref")).secs)


@case
def prisma8_update_same_database(t):
    """prisma db update (8) twice at once on one empty database"""
    pg(); prisma8(A); ok(npx(A, "contract", "emit"))
    for i in rounds(t):
        fresh("app")
        r = [npx(A, "db", "update", "--no-advance-ref"), npx(A, "db", "update", "--no-advance-ref", delay=0.05 * (i % 5))]
        t.num("together", together(*r)); t.look(*r)
        t.saw("afterwards_verify_fails", npx_code(A, "db", "verify"))


def npx_code(folder, *args):
    r = npx(folder, *args); together(r)
    return r.code


@case
def prisma8_update_two_branches(t):
    """prisma db update (8) from two folders whose contracts differ, one database, one after the other, nobody at the keyboard"""
    pg(); prisma8(A); prisma8(B)
    for f, n in ((A, "OnlyA"), (B, "OnlyB")):
        p = f + "/src/prisma/contract.prisma"
        write(p, read(p) + "model %s {\n  id Int @id\n}\n" % n); ok(npx(f, "contract", "emit"))
    for i in rounds(t):
        fresh("app"); ok(npx(A, "db", "update", "--no-advance-ref"))
        r = npx(B, "db", "update", "--no-advance-ref"); together(r); t.look(r)
        names = psql("SELECT string_agg(tablename, ',') FROM pg_tables WHERE schemaname='public'", "app").lower()
        t.saw("table_of_the_other_branch_dropped", "onlya" not in names)


def main():
    global PORT, ROUNDS
    a = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    a.add_argument("--rounds", type=int, default=10); a.add_argument("--port", type=int, default=8830)
    a.add_argument("--keep", action="store_true"); a.add_argument("--list", action="store_true"); a.add_argument("cases", nargs="*")
    o = a.parse_args()
    PORT, ROUNDS = o.port, o.rounds
    try:
        if o.list or not o.cases:
            for k, f in CASES.items():
                print("%-46s %s" % (k, f.__doc__))
            return
        for c in (list(CASES) if o.cases == ["all"] else o.cases):
            t = Tally(c)
            try:
                CASES[c](t)
            except (SystemExit, Exception) as e:
                t.saw("STOPPED"); t.samples.append(str(e)[-3000:])
            t.done()
    finally:
        for s in SERVERS:
            s.stop() if isinstance(s, Redis) else pg_stop(s)
        if o.keep:
            print("kept: " + BASE, file=sys.stderr)
        else:
            wipe(*[os.path.join(BASE, x) for x in os.listdir(BASE) if os.path.join(BASE, x) != MARK])
            os.unlink(MARK); os.rmdir(BASE)
            shutil.rmtree(SOCK, ignore_errors=True)


if __name__ == "__main__":
    main()
