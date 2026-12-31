"""`loadcap run` in a step of a CI runner on your own machine (docs/ci-runners.md).

A runner ends a cancelled step hard, and each in its own way (sources read in December 2026):

  GitHub     SIGINT to the step's shell alone, SIGTERM after 7.5 s, SIGKILL after 2.5 s more. The shell's children get none of
             them. At the end of the job SIGKILL to every new process with the job's RUNNER_TRACKING_ID in its environment.
  Forgejo    SIGKILL to the step's process group, at once.
  Buildkite  SIGTERM to the group, SIGKILL after 10 s.  GitLab: the same, after 10 minutes.
  Jenkins, Azure Pipelines   Only the end of a job was looked at: like GitHub they end what has the job's mark in its environment
             (JENKINS_NODE_COOKIE, VSTS_PROCESS_LOOKUP_ID).
  Windows    GitHub: Ctrl-C to the step's console, Ctrl-Break after 7.5 s, and 2.5 s later the end of the step's process and all
             below it. At the end of the job the same clean-up as elsewhere.

Our command has a group of its own, so none of this reaches it when `loadcap run` can't pass it on. When `loadcap run` is gone,
run_guard.Guard ends that group, as everywhere, in a CI step after nohup too. With GitHub's runner `loadcap run` gets the signals
only as the step's own process (`exec loadcap run`), else it goes on until the clean-up at the end of the job.
On Windows the console's signals reach our command too, and it ends with `loadcap run` (windows.py, _new_job).
"""
import os

NAMES = (("FORGEJO_ACTIONS", "Forgejo Actions"), ("GITEA_ACTIONS", "Gitea Actions"), ("GITHUB_ACTIONS", "GitHub Actions"),
         ("GITLAB_CI", "GitLab CI"), ("BUILDKITE", "Buildkite"), ("TF_BUILD", "Azure Pipelines"),
         ("JENKINS_SERVER_COOKIE", "Jenkins"))      # (JENKINS_URL is there only when its address is set, JENKINS_HOME also outside jobs)
# What a coordinator needs of a step's environment. The rest stays behind: the marker by which the runner finds what to kill at
# the end of the job, and the job's secrets, which would live on in a process that outlives it.
KEEP = {"HOME", "PATH", "USER", "LOGNAME", "SHELL", "LANG", "LANGUAGE", "TZ", "TMPDIR", "VIRTUAL_ENV", "DBUS_SESSION_BUS_ADDRESS",
        # Windows
        "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "COMSPEC", "PATHEXT", "TEMP", "TMP", "USERPROFILE", "USERNAME", "USERDOMAIN",
        "HOMEDRIVE", "HOMEPATH", "APPDATA", "LOCALAPPDATA", "PROGRAMDATA", "PROGRAMFILES", "PROGRAMFILES(X86)", "PROCESSOR_ARCHITECTURE",
        "NUMBER_OF_PROCESSORS"}
KEEP_BEGIN = ("LOADCAP_", "LC_", "XDG_", "PYTHON")


def name(env=None):
    """The CI system whose step this is, or None."""
    env = os.environ if env is None else env
    return next((n for k, n in NAMES if env.get(k, "").lower() not in ("", "0", "false")), None)


def not_started():
    """Why no coordinator is started here (service.problem)."""
    ci = name() or "CI"
    return ("none is started from a%s %s job: set loadcap up once on this machine with `loadcap init`, as the runner's user"
            % ("n" if ci.startswith("A") else "", ci))


def clean_env(env):
    """env for a coordinator that somebody starts in a step with `loadcap start`."""
    return {k: v for k, v in env.items() if k.upper() in KEEP or k.upper().startswith(KEEP_BEGIN)}
