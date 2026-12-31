#!/usr/bin/env python3
"""What happens when Bundler, RSpec, Composer, PHPUnit, Mix, Deno or Zig run twice at the same time?

    python3 scripts-together.py [--rounds 10] [--keep] CASE [CASE ...]
    python3 scripts-together.py --list

Makes a new temporary folder with small projects, a home and caches of its own, runs each case there and
prints one JSON line per case. Deletes only that folder. Needs the tool of the case on PATH (bundle, composer
and php, mix, deno, zig). Packages come from rubygems.org, packagist.org, hex.pm, npm and jsr. macOS and Linux.
"""
import argparse, collections, json, os, re, shutil, statistics, subprocess, sys, tempfile, threading, time

BASE = os.path.realpath(tempfile.mkdtemp(prefix="scripts-together-"))
MARK = os.path.join(BASE, ".made-by-scripts-together")
open(MARK, "w").close()
HOME = BASE + "/home"
PORT = 8820
ROUNDS = 10
ENV = {k: v for k, v in os.environ.items() if k in ("PATH", "LANG", "USER", "LOGNAME", "SSL_CERT_FILE", "SDKROOT", "RUBYLIB")}
ENV.update(HOME=HOME, TMPDIR=BASE + "/t", LANG="en_US.UTF-8", LC_ALL="en_US.UTF-8", NO_COLOR="1",
           GEM_HOME=HOME + "/gems", GEM_PATH=HOME + "/gems", BUNDLE_USER_HOME=HOME + "/.bundle", XDG_CACHE_HOME=HOME + "/.cache",
           COMPOSER_HOME=HOME + "/.composer", COMPOSER_CACHE_DIR=HOME + "/.composer/cache", COMPOSER_NO_AUDIT="1",
           MIX_HOME=HOME + "/.mix", HEX_HOME=HOME + "/.hex", DENO_DIR=HOME + "/deno", DENO_NO_UPDATE_CHECK="1",
           ZIG_GLOBAL_CACHE_DIR=HOME + "/zig")
for d in (HOME, ENV["TMPDIR"]):
    os.makedirs(d)
A, B = BASE + "/a", BASE + "/b"
# Some Rubies (conda-forge's) set a gem folder in their own gemrc, and the gem command prefers that to GEM_HOME.
ENV["GEMRC"] = BASE + "/gemrc"
with open(ENV["GEMRC"], "w") as f:
    f.write("gemhome: %s\ngempath:\n- %s\n" % (ENV["GEM_HOME"], ENV["GEM_HOME"]))


def wipe(*paths):
    """Delete files or folders, but only below the temporary folder this script made."""
    for p in paths:
        p = os.path.join(os.path.realpath(os.path.dirname(p)), os.path.basename(p))
        if not (os.path.exists(MARK) and p.startswith(BASE + os.sep)):
            raise SystemExit("refusing to delete " + p)
        if os.path.isdir(p) and not os.path.islink(p):
            for _ in range(3):
                shutil.rmtree(p, ignore_errors=True)
                if not os.path.exists(p):
                    break
                time.sleep(0.3)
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
    def __init__(self, cmd, cwd, delay=0.0, **env):
        self.cmd, self.cwd, self.delay, self.env = cmd.split() if isinstance(cmd, str) else cmd, cwd, delay, dict(ENV, **env)
        self.lines, self.code, self.secs = [], None, None

    def work(self):
        time.sleep(self.delay)
        t0 = time.monotonic()
        p = subprocess.Popen(self.cmd, cwd=self.cwd, env=self.env, stdin=subprocess.DEVNULL,
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace")
        watchdog = threading.Timer(300, p.kill)
        watchdog.start()
        for line in p.stdout:
            self.lines.append((time.monotonic() - t0, line.rstrip()))
        self.code, self.secs = p.wait(), time.monotonic() - t0
        watchdog.cancel()

    def start(self):
        self.thread = threading.Thread(target=self.work)
        self.thread.start()
        return self

    @property
    def out(self):
        return "\n".join(l for _, l in self.lines)


def together(*runs):
    t0 = time.monotonic()
    for r in runs:
        r.start()
    for r in runs:
        r.thread.join()
    return time.monotonic() - t0


def alone(cmd, cwd, check=True, **env):
    r = Run(cmd, cwd, **env)
    together(r)
    if check and r.code != 0:
        raise SystemExit("alone it fails already: %s\n%s" % (cmd, r.out[-3000:]))
    return r


SAYS = re.compile(r"lock|error|fatal|exception|fail(?!ures?: 0|ed: 0)|in use|could not|cannot|no such|not found|not exist|missing|warn|timed? ?out|busy", re.I)


class Tally:
    def __init__(self, name):
        self.name, self.n = name, 0
        self.counts, self.msgs, self.nums, self.samples = collections.Counter(), collections.Counter(), collections.defaultdict(list), []

    def saw(self, what, yes=True):
        self.counts[what] += bool(yes)

    def num(self, what, x):
        self.nums[what].append(x)

    def look(self, *runs):
        """Count exits and the lines that sound like trouble or waiting."""
        bad = sum(r.code != 0 for r in runs)
        self.saw("rounds_with_a_failed_exit", bad)
        self.counts["failed_exits"] += bad
        for r in runs:
            for l in {re.sub(r"\b\d{3,}\b", "N", l.strip().replace(BASE, "<tmp>")) for _, l in r.lines if SAYS.search(l) and not re.match(r"Download |ok \||- Locking|Lock file op|Writing lock|Installing dependencies from lock|Composer could not detect", l)}:
                self.msgs[l[:260]] += 1
            if r.code != 0 and len(self.samples) < 3:
                self.samples.append("exit %s: %s" % (r.code, r.out.replace(BASE, "<tmp>")[-1200:]))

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


# ---------------------------------------------------------------- Bundler, RSpec
GEMS = ["rspec", "rake", "sinatra", "faker", "thor", "tty-table", "mime-types", "i18n", "pastel", "gli", "awesome_print", "terminal-table", "tzinfo", "addressable", "mustache", "kramdown", "slop"]


def ruby_project(folder):
    wipe(folder)
    write(folder + "/Gemfile", 'source "https://rubygems.org"\n' + "".join('gem "%s"\n' % g for g in GEMS))
    write(folder + "/.rspec", "--require spec_helper\n")
    write(folder + "/spec/spec_helper.rb", 'require "sinatra/base"\nrequire "kramdown"\nRSpec.configure { |c| c.example_status_persistence_file_path = "spec/status.txt" }\n')
    for n in "ab":
        write(folder + "/spec/%s_spec.rb" % n, 'RSpec.describe "%s" do\n' % n + "".join(
            '  it("%s%d") { sleep 0.03; expect(ENV["FAIL_%d"]).to be_nil }\n' % (n, i, i) for i in range(40)) + "end\n")


GEMSEED = BASE + "/gemseed"


def ruby_ready():
    """The newest Bundler in a gem folder of its own (a copy of it is the 'empty' state)."""
    if not os.path.isdir(GEMSEED):
        alone("gem install bundler --no-document", BASE)
        os.rename(ENV["GEM_HOME"], GEMSEED)
        ENV["PATH"] = ENV["GEM_HOME"] + "/bin:" + ENV["PATH"]
    gems_cold()
    ruby_project(A)
    alone("bundle lock", A)
    ruby_project(B)
    shutil.copy(A + "/Gemfile.lock", B)


def gems_cold(cache=True):
    wipe(ENV["GEM_HOME"])
    shutil.copytree(GEMSEED, ENV["GEM_HOME"], symlinks=True)
    if cache:
        wipe(HOME + "/.bundle")


def ruby_ok(t, *folders):
    for f in folders:
        t.saw("afterwards_broken", alone("bundle check", f, check=False).code or alone("bundle exec rspec", f, check=False).code)


@case
def bundle_two_folders(t):
    """bundle install in two folders at once, no gems installed yet (they share the gem folder)"""
    ruby_ready()
    for _ in rounds(t):
        gems_cold(); t.num("alone", alone("bundle install", A).secs)
        t.num("second_afterwards", alone("bundle install", B).secs)
        gems_cold(); r = [Run("bundle install", A), Run("bundle install", B)]
        t.num("together", together(*r)); t.look(*r)
        t.num("later_one_silent", max(max((b[0] - a[0] for a, b in zip(x.lines, x.lines[1:])), default=0) for x in r))
        ruby_ok(t, A, B)


@case
def bundle_two_folders_own_path(t):
    """the same with BUNDLE_PATH=vendor/bundle, so each folder has its own gems"""
    ruby_ready()
    for _ in rounds(t):
        gems_cold(); wipe(A + "/vendor", B + "/vendor")
        r = [Run("bundle install", f, BUNDLE_PATH="vendor/bundle") for f in (A, B)]
        t.num("together", together(*r)); t.look(*r)
        for f in (A, B):
            t.saw("afterwards_broken", alone("bundle exec rspec", f, check=False, BUNDLE_PATH="vendor/bundle").code)


@case
def bundle_same_folder(t):
    """bundle install twice in one folder, no lockfile and no gems yet"""
    ruby_ready()
    for _ in rounds(t):
        gems_cold(); wipe(A + "/Gemfile.lock")
        r = [Run("bundle install", A), Run("bundle install", A)]
        t.num("together", together(*r)); t.look(*r); ruby_ok(t, A)


@case
def bundle_add_same_folder(t):
    """bundle add rainbow beside bundle add colorize: are both in the Gemfile afterwards?"""
    ruby_ready(); alone("bundle install", A)
    keep = read(A + "/Gemfile"), read(A + "/Gemfile.lock")
    for i in rounds(t):
        write(A + "/Gemfile", keep[0]); write(A + "/Gemfile.lock", keep[1])
        r = [Run("bundle add rainbow", A), Run("bundle add colorize", A, delay=0.1 * (i % 5))]
        together(*r); t.look(*r)
        g, l = read(A + "/Gemfile"), read(A + "/Gemfile.lock")
        t.saw("one_missing_in_Gemfile", ("rainbow" in g) + ("colorize" in g) < 2)
        t.saw("one_missing_in_Gemfile_though_both_exit_0", ("rainbow" in g) + ("colorize" in g) < 2 and not any(x.code for x in r))
        t.saw("lock_does_not_fit_Gemfile", any((n in g) != (n + " (" in l) for n in ("rainbow", "colorize")))
        t.saw("afterwards_broken", alone("bundle install", A, check=False).code)


def install_n(t, n, same):
    """n installs that start 0, 0 and, while the second still waits or works, a little later"""
    ruby_ready()
    t.msgs[alone("gem env version", BASE).out + " RubyGems, " + alone("bundle --version", BASE).out + " Bundler"] += 1
    fs = [A, B, BASE + "/c"][:n]
    ruby_project(fs[-1])
    for f in fs[1:]:
        shutil.copy(A + "/Gemfile.lock", f)
    for i in rounds(t):
        gems_cold()
        r = [Run("bundle install", A if same else f, delay=d) for f, d in zip(fs, (0, 0, 0.4 * (i % 10)))]
        t.num("together", together(*r)); t.look(*r)
        t.num("runs_that_installed_gems", sum("Installing " in x.out for x in r))
        ruby_ok(t, *(fs[:1] if same else fs))


@case
def bundle_three_folders(t):
    """bundle install in three folders at once, no gems installed yet"""
    install_n(t, 3, False)


@case
def bundle_three_same_folder(t):
    """bundle install three times in one folder, no gems installed yet"""
    install_n(t, 3, True)


def install_overlap(t):
    """bundle install in three folders: a quick one, a big one that waits for it, and the same big one started a little later"""
    ruby_ready(); v = alone("gem env version", BASE).out.split()[-1]
    t.msgs["RubyGems " + v] += 1
    c = BASE + "/c"
    ruby_project(c); shutil.copy(A + "/Gemfile.lock", c)
    wipe(A + "/Gemfile.lock"); write(A + "/Gemfile", 'source "https://rubygems.org"\ngem "rake"\n'); alone("bundle lock", A)
    for i in rounds(t):
        gems_cold()
        r = [Run("bundle install", A), Run("bundle install", B, delay=0.1), Run("bundle install", c, delay=0.7 + 0.1 * (i % 10))]
        t.num("together", together(*r)); t.look(*r)
        n = [set(re.findall(r"Installing (\S+ \S+)", x.out)) for x in r]
        t.saw("both_big_ones_installed_the_same_gems", len(n[1] & n[2])); t.num("gems_installed_twice", len(n[1] & n[2]))
        ruby_ok(t, B, c)


@case
def bundle_three_folders_overlap(t):
    install_overlap(t)


bundle_three_folders_overlap.__doc__ = install_overlap.__doc__


@case
def gem_install_twice(t):
    """gem install sinatra twice, nothing installed yet"""
    ruby_ready()
    for _ in rounds(t):
        gems_cold()
        r = [Run("gem install sinatra --no-document", BASE) for _ in "ab"]
        t.num("together", together(*r)); t.look(*r)
        t.saw("afterwards_broken", alone(["ruby", "-e", 'require "sinatra/base"; puts Sinatra::VERSION'], BASE, check=False).code)


@case
def rspec_beside_bundle_install(t):
    """bundle exec rspec, started again and again, while bundle install --redownload replaces the gems"""
    ruby_ready(); alone("bundle install", A)
    help_ = alone("bundle install --help", A, check=False).out
    flag = "--force" if "--force" in help_ or "--redownload" not in help_ else "--redownload"
    for i in rounds(t):
        r = [Run("bundle install " + flag, A), Run("bundle exec rspec", A, delay=0.3 + 0.3 * (i % 5))]
        together(*r); t.look(*r)
        t.saw("rspec_failed", r[1].code); t.saw("install_failed", r[0].code); ruby_ok(t, A)


@case
def rspec_same_folder(t):
    """rspec spec/a beside spec/b in one folder with example_status_persistence_file_path; what does --only-failures know?"""
    ruby_ready(); alone("bundle install", A)
    for _ in rounds(t):
        wipe(A + "/spec/status.txt")
        r = [Run("bundle exec rspec spec/%s_spec.rb" % n, A, FAIL_1="1") for n in "ab"]
        together(*r)
        t.saw("unexpected_result", any("40 examples, 1 failure" not in x.out for x in r))
        s = read(A + "/spec/status.txt")
        t.saw("a_failure_lost_from_the_status_file", len(re.findall(r"\| failed", s)) != 2)
        t.saw("examples_lost_from_the_status_file", len(re.findall(r"_spec\.rb\[", s)) != 80)


# ---------------------------------------------------------------- Composer, PHPUnit
def php_project(folder):
    wipe(folder)
    write(folder + "/composer.json", json.dumps({"name": "twice/app", "require": {
        "monolog/monolog": "*", "symfony/console": "*", "guzzlehttp/guzzle": "*", "nikic/php-parser": "*"},
        "require-dev": {"phpunit/phpunit": "*"}, "autoload": {"psr-4": {"App\\": "src/"}}, "minimum-stability": "stable"}, indent=4))
    write(folder + "/src/Hello.php", "<?php\nnamespace App;\nclass Hello { public function hi(): string { return (new \\Monolog\\Logger('x'))->getName(); } }\n")
    write(folder + "/phpunit.xml", '<?xml version="1.0"?>\n<phpunit bootstrap="vendor/autoload.php" cacheDirectory=".phpunit.cache" cacheResult="true"><testsuites><testsuite name="t"><directory>tests</directory></testsuite></testsuites></phpunit>\n')
    for n in "AB":
        write(folder + "/tests/%sTest.php" % n, "<?php\nclass %sTest extends PHPUnit\\Framework\\TestCase {\n" % n + "".join(
            "  public function test%s%d(): void { usleep(30000); $this->assertSame('x', (new App\\Hello)->hi()); %s}\n" % (
                n, i, "if (getenv('FAIL')) $this->fail(); " if i == 7 else "") for i in range(30)) + "}\n")


def php_ready():
    for f in (A, B):
        php_project(f)
    alone("composer update --no-interaction --no-install", A)
    shutil.copy(A + "/composer.lock", B)


PHPUNIT = "php vendor/bin/phpunit"


def php_ok(t, *folders):
    for f in folders:
        t.saw("afterwards_broken", alone(PHPUNIT, f, check=False).code)
        t.saw("another_composer_install_does_not_repair_it", alone("composer install -n", f, check=False).code or alone(PHPUNIT, f, check=False).code)


@case
def composer_two_folders(t):
    """composer install in two folders at once, empty shared cache"""
    php_ready()
    for _ in rounds(t):
        wipe(HOME + "/.composer", A + "/vendor", B + "/vendor"); t.num("alone_empty_cache", alone("composer install -n", A).secs)
        t.num("second_afterwards", alone("composer install -n", B).secs)
        wipe(HOME + "/.composer", A + "/vendor", B + "/vendor")
        r = [Run("composer install -n", f) for f in (A, B)]
        t.num("together", together(*r)); t.look(*r); php_ok(t, A, B)


@case
def composer_same_folder(t):
    """composer install twice in one folder without vendor/, cache filled"""
    php_ready(); alone("composer install -n", A)
    for _ in rounds(t):
        wipe(A + "/vendor")
        r = [Run("composer install -n", A), Run("composer install -n", A)]
        t.num("together", together(*r)); t.look(*r)
        t.saw("both_exit_0_but_tests_do_not_start", not any(x.code for x in r) and alone(PHPUNIT, A, check=False).code)
        php_ok(t, A)


@case
def composer_same_folder_flock(t):
    """the same with a lock around it (flock from PHP, as macOS has no flock command)"""
    php_ready(); alone("composer install -n", A)
    c = ["php", "-r", "$f=fopen('.composer-turn','c'); flock($f,LOCK_EX); passthru('composer install -n',$c); exit($c);"]
    for _ in rounds(t):
        wipe(A + "/vendor")
        r = [Run(c, A), Run(c, A)]
        t.num("together", together(*r)); t.look(*r); php_ok(t, A)


@case
def composer_require_same_folder(t):
    """composer require psr/clock beside composer require psr/simple-cache: are both in composer.json afterwards?"""
    php_ready(); alone("composer install -n", A)
    keep = read(A + "/composer.json"), read(A + "/composer.lock")
    for i in rounds(t):
        write(A + "/composer.json", keep[0]); write(A + "/composer.lock", keep[1]); alone("composer install -n", A)
        r = [Run("composer require -n psr/link", A), Run("composer require -n psr/simple-cache", A, delay=0.1 * (i % 5))]
        together(*r); t.look(*r)
        j, l = read(A + "/composer.json"), read(A + "/composer.lock")
        miss = ("psr/link" in j) + ("psr/simple-cache" in j) < 2
        t.saw("one_missing_in_composer_json", miss)
        t.saw("one_missing_though_both_exit_0", miss and not any(x.code for x in r))
        t.saw("lock_does_not_fit_json", any((n in j) != ('"name": "%s"' % n in l) for n in ("psr/link", "psr/simple-cache")))
        t.saw("afterwards_broken", alone("composer install -n", A, check=False).code)


@case
def phpunit_beside_composer(t):
    """phpunit while composer dump-autoload switches between -o and plain (what install and update do at their end)"""
    php_ready(); alone("composer install -n", A)
    for i in rounds(t):
        r = [Run(["sh", "-c", "composer dump-autoload -o && composer dump-autoload"], A)] + [Run(PHPUNIT, A, delay=0.15 * k) for k in range(8)]
        together(*r); t.look(*r); t.saw("phpunit_failed", any(x.code for x in r[1:]))


@case
def phpunit_beside_composer_reinstall(t):
    """phpunit while composer reinstall replaces a package"""
    php_ready(); alone("composer install -n", A)
    for i in rounds(t):
        r = [Run("composer reinstall monolog/monolog symfony/console phpunit/phpunit", A), Run(PHPUNIT, A, delay=0.2 + 0.1 * (i % 6))]
        together(*r); t.look(*r); t.saw("phpunit_failed", r[1].code)
        t.saw("afterwards_broken", alone(PHPUNIT, A, check=False).code)


@case
def phpunit_same_folder(t):
    """phpunit tests/ATest beside tests/BTest in one folder with the result cache: does it remember both failures?"""
    php_ready(); alone("composer install -n", A)
    for _ in rounds(t):
        wipe(A + "/.phpunit.cache")
        r = [Run(PHPUNIT + " tests/%sTest.php" % n, A, FAIL="1") for n in "AB"]
        together(*r)
        t.saw("unexpected_result", any("Tests: 30" not in x.out or "Failures: 1" not in x.out for x in r))
        try:
            d = json.loads(read(A + "/.phpunit.cache/test-run-history"))["defects"]
        except (ValueError, KeyError):
            t.saw("cache_unreadable"); d = {}
        t.saw("a_failure_lost_from_the_cache", len(d) != 2)


# ---------------------------------------------------------------- Mix
def mix_project(folder, modules=60):
    wipe(folder)
    write(folder + "/mix.exs", """defmodule Twice.MixProject do
  use Mix.Project
  def project, do: [app: :twice, version: "0.1.0", elixir: "~> 1.15", deps: [{:jason, "~> 1.4"}, {:plug, "~> 1.16"}, {:nimble_options, "~> 1.1"}]]
  def application, do: [extra_applications: [:logger]]
end
""")
    write(folder + "/lib/twice.ex", 'defmodule Twice do\n  def hi, do: Jason.encode!(%{n: 1})\nend\n')
    for i in range(modules):
        write(folder + "/lib/m%d.ex" % i, "defmodule Twice.M%d do\n" % i + "".join("  def f%d(%%{a: a, b: b}) when a > %d, do: {a, b, %d}\n" % (k, k, i) for k in range(60)) + "end\n")
    write(folder + "/test/test_helper.exs", "ExUnit.start()\n")
    for n in "ab":
        write(folder + "/test/%s_test.exs" % n, 'defmodule %sTest do\n  use ExUnit.Case\n' % n.upper() + "".join(
            '  test "%s%d" do\n    Process.sleep(40)\n    assert {5, 1, %d} = Twice.M%d.f1(%%{a: 5, b: 1})\n    if %d == 7, do: assert System.get_env("FAIL") == nil\n  end\n' % (n, i, i, i, i) for i in range(30)) + "end\n")


def mix_ready():
    if not os.path.isdir(HOME + "/.mix"):
        alone("mix local.hex --force", BASE)
    for f in (A, B):
        mix_project(f)
    alone("mix deps.get", A)
    shutil.copy(A + "/mix.lock", B); shutil.copytree(A + "/deps", B + "/deps", dirs_exist_ok=True)


def mix_ok(t, *folders):
    for f in folders:
        t.saw("afterwards_broken", alone("mix test", f, check=False).code)


@case
def mix_deps_get_two_folders(t):
    """mix deps.get in two folders at once, empty ~/.hex package cache"""
    mix_ready()
    for _ in rounds(t):
        wipe(HOME + "/.hex", A + "/deps", B + "/deps")
        r = [Run("mix deps.get", f) for f in (A, B)]
        t.num("together", together(*r)); t.look(*r); mix_ok(t, A, B)


@case
def mix_compile_two_folders(t):
    """mix compile from nothing in two folders at once"""
    mix_ready()
    for _ in rounds(t):
        wipe(A + "/_build", B + "/_build"); t.num("alone", alone("mix compile", A).secs)
        wipe(A + "/_build")
        r = [Run("mix compile", f) for f in (A, B)]
        t.num("together", together(*r)); t.look(*r); mix_ok(t, A, B)


def mix_same(t, one, two, env1=None, env2=None, fresh=("_build",)):
    for _ in rounds(t):
        wipe(*[A + "/" + f for f in fresh])
        r = [Run(one, A, **(env1 or {})), Run(two, A, delay=0.2, **(env2 or {}))]
        t.num("together", together(*r)); t.look(*r)
        t.saw("rounds_with_the_message", any("Waiting for lock" in x.out for x in r))
        compiled = sum(("Compiling 61 files" in x.out) for x in r)
        t.saw("both_compiled_everything", compiled == 2)
        mix_ok(t, A)


@case
def mix_compile_same_folder(t):
    """mix compile twice in one folder, nothing built yet"""
    mix_ready(); mix_same(t, "mix compile", "mix compile")


@case
def mix_compile_same_folder_other_tmpdir(t):
    """the same, but the second shell has another TMPDIR (nix shell, sandbox, some agents): Mix keeps its lock there"""
    mix_ready(); os.makedirs(BASE + "/t2", exist_ok=True)
    mix_same(t, "mix compile", "mix compile", env2={"TMPDIR": BASE + "/t2"})


@case
def mix_compile_same_folder_own_build(t):
    """other TMPDIR again, but the second shell also has a MIX_BUILD_PATH of its own"""
    mix_ready(); os.makedirs(BASE + "/t2", exist_ok=True)
    mix_same(t, "mix compile", "mix compile", env2={"TMPDIR": BASE + "/t2", "MIX_BUILD_PATH": A + "/_build/second"})


@case
def mix_compile_beside_test(t):
    """mix compile beside mix test in one folder, nothing built yet"""
    mix_ready(); mix_same(t, "mix compile", "mix test")


@case
def mix_deps_get_same_folder(t):
    """mix deps.get twice in one folder without deps/"""
    mix_ready(); mix_same(t, "mix deps.get", "mix deps.get", fresh=("_build", "deps"))


@case
def mix_test_same_folder(t, one_after_the_other=False):
    """mix test a_test beside b_test, everything built: results, and does mix test --failed know both failures?"""
    mix_ready(); alone("mix test", A)
    for _ in rounds(t):
        alone("mix test", A)
        r = [Run("mix test test/%s_test.exs" % n, A, FAIL="1") for n in "ab"]
        if one_after_the_other:
            together(r[0]); together(r[1]); r = []
        together(*r)
        t.saw("unexpected_result", any(not re.search(r"29/30 passed", x.out) for x in r))
        f = alone("mix test --failed", A, check=False, FAIL="1")
        t.saw("a_failure_unknown_to_mix_test_failed", not re.search(r"Result: 0/2", f.out))


@case
def mix_test_one_after_the_other(t):
    """for comparison: the same two runs one after the other"""
    mix_test_same_folder(t, True)


@case
def mix_test_while_the_code_changes(t):
    """mix test runs; meanwhile somebody changes three modules and starts a second mix test in the same folder"""
    mix_ready(); alone("mix test", A)
    files = [A + "/lib/m%d.ex" % k for k in (3, 14, 25)]
    good = [read(p) for p in files]
    for i in rounds(t):
        for p, g in zip(files, good):
            write(p, g)
        alone("mix test", A)
        first = Run("mix test", A).start()
        time.sleep(1.0 + 0.1 * (i % 5))
        for p, g in zip(files, good):
            write(p, g.replace("{a, b, ", "{a, b, 1000 + "))
        second = Run("mix test test/a_test.exs:3", A)
        together(second); first.thread.join()
        t.look(first); t.num("first_run_seconds", first.secs)
        t.saw("first_run_failed_on_code_it_was_not_started_with", first.code and re.search(r"10(03|14|25)", first.out))


# ---------------------------------------------------------------- Deno
def deno_project(folder, node_modules=False):
    wipe(folder)
    write(folder + "/deno.json", json.dumps({"nodeModulesDir": "auto" if node_modules else "none", "imports": {
        "@std/assert": "jsr:@std/assert@1", "zod": "npm:zod@3", "typescript": "npm:typescript@5", "lodash": "npm:lodash-es@4", "express": "npm:express@5", "date-fns": "npm:date-fns@4"}}, indent=2))
    write(folder + "/main.ts", 'import { z } from "zod";\nimport express from "express";\nimport { format } from "date-fns";\nexport const hi = () => z.string().parse(format(new Date(0), "yyyy")) + typeof express;\n')
    write(folder + "/serve.ts", 'export default { fetch: () => new Response("%s") };\n' % os.path.basename(folder))
    for n in "ab":
        write(folder + "/%s_test.ts" % n, 'import { assert } from "@std/assert";\nimport { hi } from "./main.ts";\n' + "".join(
            'Deno.test("%s%d", async () => { await new Promise((r) => setTimeout(r, 30)); assert(hi().length > 4); });\n' % (n, i) for i in range(20)))


TEST = "deno test -A"


def deno_ready(node_modules=False):
    for f in (A, B):
        deno_project(f, node_modules)
    alone("deno install", A); alone(TEST, A)
    shutil.copy(A + "/deno.lock", B)


def deno_ok(t, *folders):
    for f in folders:
        x = alone(TEST, f, check=False)
        t.saw("afterwards_broken", x.code or "40 passed" not in x.out)


@case
def deno_two_folders(t):
    """deno test in two folders at once, empty DENO_DIR"""
    deno_ready()
    for _ in rounds(t):
        wipe(HOME + "/deno"); t.num("alone", alone(TEST, A).secs); t.num("second_afterwards", alone(TEST, B).secs)
        wipe(HOME + "/deno"); r = [Run(TEST, f) for f in (A, B)]
        t.num("together", together(*r)); t.look(*r)
        t.saw("wrong_count", any("40 passed" not in x.out for x in r)); deno_ok(t, A, B)


def deno_install(t, fs):
    for _ in rounds(t):
        wipe(HOME + "/deno", *[f + "/node_modules" for f in fs])
        r = [Run("deno install", f) for f in (fs * 2)[:2]]
        t.num("together", together(*r)); t.look(*r); deno_ok(t, *fs)


@case
def deno_install_two_folders(t):
    """deno install with node_modules in two folders at once, empty DENO_DIR"""
    deno_ready(True); deno_install(t, [A, B])


@case
def deno_install_same_folder(t):
    """deno install with node_modules twice in one folder, empty DENO_DIR"""
    deno_ready(True); deno_install(t, [A])


@case
def deno_add_same_folder(t):
    """deno add npm:ms beside deno add npm:semver: are both in deno.json afterwards?"""
    deno_ready()
    keep = read(A + "/deno.json"), read(A + "/deno.lock")
    for i in rounds(t):
        write(A + "/deno.json", keep[0]); write(A + "/deno.lock", keep[1])
        r = [Run("deno add npm:ms", A), Run("deno add npm:semver", A, delay=0.02 * (i % 5))]
        together(*r); t.look(*r)
        j, l = read(A + "/deno.json"), read(A + "/deno.lock")
        miss = ('"ms"' in j) + ('"semver"' in j) < 2
        t.saw("one_missing_in_deno_json", miss); t.saw("one_missing_though_both_exit_0", miss and not any(x.code for x in r))
        t.saw("lock_does_not_fit_json", any(('"%s"' % n in j) != ('"npm:%s@' % n in l) for n in ("ms", "semver")))
        t.saw("frozen_install_afterwards_fails", alone("deno install --frozen", A, check=False).code)


@case
def deno_coverage_same_folder(t, own=False):
    """deno test --coverage a beside b in one folder: whose coverage is it afterwards?"""
    deno_ready()
    for n in "ab":
        write(A + "/only_%s.ts" % n, "export const f = (x: number) => x > 1 ? 1 : 2;\n")
        write(A + "/%s_test.ts" % n, 'import { f } from "./only_%s.ts";\n' % n + "".join('Deno.test("%s%d", async () => { await new Promise((r) => setTimeout(r, 30)); f(1); });\n' % (n, i) for i in range(20)))
    for i in rounds(t):
        wipe(A + "/coverage")
        r = [Run("deno test -A --coverage%s %s_test.ts" % ("=cov_" + n if own else "", n), A, delay=0.1 * (i % 3) * (n == "b")) for n in "ab"]
        together(*r); t.look(*r)
        c = alone("deno coverage coverage", A, check=False).out
        t.saw("report_has_both", "only_a" in c and "only_b" in c); t.saw("report_has_only_one", ("only_a" in c) != ("only_b" in c))
        reports = ["only_a" in r[0].out, "only_b" in r[0].out, "only_a" in r[1].out, "only_b" in r[1].out]
        t.saw("a_run_printed_the_others_file", reports[1] or reports[2]); t.saw("a_run_missed_its_own_file", not reports[0] or not reports[3])


@case
def deno_coverage_own_folders(t):
    """the same with --coverage=cov_a and --coverage=cov_b"""
    deno_coverage_same_folder(t, True)


@case
def deno_serve_port(t):
    """deno serve twice on the same port, and twice without one (default 8000 is not tried here)"""
    deno_ready()
    for i in rounds(t):
        c = ["deno", "serve", "--port", str(PORT), "serve.ts"]
        p = subprocess.Popen(c, cwd=A, env=ENV, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            for _ in range(100):
                time.sleep(0.1)
                if subprocess.run(["curl", "-s", "http://127.0.0.1:%d/" % PORT], capture_output=True, text=True).stdout == "a":
                    break
            q = subprocess.Popen(c, cwd=B, env=ENV, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
            try:
                out, _ = q.communicate(timeout=5)
                t.saw("second_ends", q.returncode)
            except subprocess.TimeoutExpired:
                got = {subprocess.run(["curl", "-s", "http://127.0.0.1:%d/" % PORT], capture_output=True, text=True).stdout for _ in range(10)}
                t.saw("second_runs_too"); t.saw("answers_come_from_" + "_and_".join(sorted(got)))
                q.terminate(); out, _ = q.communicate()
            for l in out.splitlines():
                t.msgs[l.replace(BASE, "<tmp>")] += 1
        finally:
            p.terminate(); p.wait()


# ---------------------------------------------------------------- Zig
def zig_project(folder):
    wipe(folder)
    os.makedirs(folder)
    alone("zig init", folder)
    write(folder + "/src/main.zig", """const std = @import("std");
const builtin = @import("builtin");
pub fn main() void {
    std.debug.print("%s {s}\\n", .{@tagName(builtin.mode)});
}
test "one" { try std.testing.expect(1 + 1 == 2); }
""" % os.path.basename(folder))


def zig_says(folder):
    exe = [f for f in os.listdir(folder + "/zig-out/bin")] if os.path.isdir(folder + "/zig-out/bin") else []
    return subprocess.run([folder + "/zig-out/bin/" + exe[0]], capture_output=True, text=True).stderr.strip() if exe else None


def zig_case(t, runs, want, cold_global=False):
    for f in (A, B):
        zig_project(f)
    for _ in rounds(t):
        for f in (A, B):
            wipe(f + "/.zig-cache", f + "/zig-out")
        if cold_global:
            wipe(HOME + "/zig")
        r = [Run(c, f) for c, f in runs]
        t.num("together", together(*r)); t.look(*r)
        for f, w in want.items():
            got = zig_says(f); t.saw("program_is_%s" % str(got).replace(" ", "_")); t.saw("wrong_program", w and got != w)
            x = alone("zig build", f, check=False)
            t.saw("afterwards_broken", x.code or zig_says(f) != os.path.basename(f) + " debug")


@case
def zig_two_folders(t):
    """zig build in two folders at once, empty global cache"""
    for f in (A, B):
        zig_project(f)
    for _ in range(3):
        wipe(HOME + "/zig", A + "/.zig-cache", B + "/.zig-cache"); t.num("alone_3_rounds", alone("zig build", A).secs); t.num("second_afterwards_3_rounds", alone("zig build", B).secs)
    zig_case(t, [("zig build", A), ("zig build", B)], {A: "a debug", B: "b debug"}, True)


@case
def zig_same_folder(t):
    """zig build twice in one folder, empty .zig-cache, warm global cache"""
    zig_case(t, [("zig build", A), ("zig build", A)], {A: "a debug"})


@case
def zig_same_folder_two_modes(t):
    """zig build beside zig build -Doptimize=ReleaseFast in one folder: which program lies in zig-out?"""
    zig_case(t, [("zig build", A), ("zig build -Doptimize=ReleaseFast", A)], {A: None})


@case
def zig_two_modes_own_prefix(t):
    """the same with --prefix zig-out-fast for the second"""
    zig_case(t, [("zig build", A), ("zig build -Doptimize=ReleaseFast --prefix zig-out-fast", A)], {A: "a debug"})


@case
def zig_build_beside_test(t):
    """zig build beside zig build test in one folder, empty .zig-cache, warm global cache"""
    zig_case(t, [("zig build", A), ("zig build test", A)], {A: "a debug"})


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("cases", nargs="*"); ap.add_argument("--rounds", type=int, default=10)
    ap.add_argument("--keep", action="store_true"); ap.add_argument("--list", action="store_true")
    o = ap.parse_args()
    ROUNDS = o.rounds
    try:
        if o.list or not o.cases:
            for n, f in CASES.items():
                print("%-40s %s" % (n, f.__doc__))
        for n in o.cases:
            t = Tally(n)
            CASES[n](t)
            t.done()
    finally:
        if o.keep:
            print("kept: " + BASE, file=sys.stderr)
        else:
            wipe(BASE + "/a", BASE + "/b", BASE + "/home")
            if os.path.exists(MARK):
                shutil.rmtree(BASE, ignore_errors=True)
