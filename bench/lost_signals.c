/* How often does one signal to a process group miss a member? And how often is a SIGSTOP lost while a process
 * replaces itself with exec?
 *
 *   cc -O1 -o lost_signals lost_signals.c
 *   ./lost_signals group TERM 300 fork             a leader starts a child about every millisecond with fork and exec
 *   ./lost_signals group TERM 300 spawn            the same with posix_spawn
 *   ./lost_signals group TERM 100 make -j400 ...   any command; it gets a group of its own
 *   ./lost_signals empty KILL 300 fork             signal again and again until the group is empty
 *   ./lost_signals exec 1000 fork                  fork, exec, and a SIGSTOP to the child within the first 1.5 ms
 *   ./lost_signals exec 1000 spawn                 the same with posix_spawn
 *
 * It signals only processes that it started, or their children in the same group, and ends each group after its round.
 */
#include <dirent.h>
#include <errno.h>
#include <signal.h>
#include <spawn.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>
#ifdef __APPLE__
#include <libproc.h>
#include <sys/proc.h>
#endif

#define MOST 8192
extern char **environ;

static void nap(double ms) {
    struct timespec t = {(time_t)(ms / 1000), (long)((ms - 1000 * (long)(ms / 1000)) * 1e6)};
    while (nanosleep(&t, &t) && errno == EINTR) {}
}

/* 'T' stopped, 'Z' ended but not collected, 'R' anything else that lives, 0 gone */
static char state(pid_t pid) {
#ifdef __APPLE__
    struct proc_bsdinfo b;
    if (proc_pidinfo(pid, PROC_PIDTBSDINFO, 0, &b, sizeof b) != (int)sizeof b) return kill(pid, 0) && errno == ESRCH ? 0 : 'Z';
    return b.pbi_status == SSTOP ? 'T' : b.pbi_status == SZOMB ? 'Z' : 'R';
#else
    char path[64], line[512], *p, s = 0;
    snprintf(path, sizeof path, "/proc/%d/stat", (int)pid);
    FILE *f = fopen(path, "r");
    if (!f) return 0;
    if (fgets(line, sizeof line, f) && (p = strrchr(line, ')'))) s = p[2];
    fclose(f);
    return s == 'T' || s == 't' ? 'T' : s == 'Z' || s == 'X' ? 'Z' : 'R';
#endif
}

/* How many members of the group still run (not stopped, not ended). */
static int running(pid_t group) {
    int here = 0;
#ifdef __APPLE__
    static pid_t pid[MOST];
    int n = proc_listpids(PROC_PGRP_ONLY, (uint32_t)group, pid, sizeof pid) / (int)sizeof pid[0];
    for (int i = 0; i < n; i++) here += pid[i] > 0 && state(pid[i]) == 'R';
#else
    DIR *d = opendir("/proc");
    for (struct dirent *e; d && (e = readdir(d));) {
        pid_t pid = atoi(e->d_name);
        here += pid > 0 && getpgid(pid) == group && state(pid) == 'R';
    }
    if (d) closedir(d);
#endif
    return here;
}

static pid_t start(int spawn, char **argv) {
    pid_t pid;
    if (spawn) return posix_spawn(&pid, argv[0], NULL, NULL, argv, environ) ? -1 : pid;
    if ((pid = fork()) == 0) { execv(argv[0], argv); _exit(127); }
    return pid;
}

static void leader(char **argv) {
    char *args[] = {"/bin/sleep", "20", NULL};
    setpgid(0, 0);
    if (strcmp(argv[0], "fork") && strcmp(argv[0], "spawn")) { execvp(argv[0], argv); perror(argv[0]); _exit(127); }
    signal(SIGCHLD, SIG_IGN);
    for (int i = 0; i < 400; i++) { start(!strcmp(argv[0], "spawn"), args); nap(1); }
    nap(20000);
    _exit(0);
}

static int number(const char *name) {
    return !strcmp(name, "KILL") ? SIGKILL : !strcmp(name, "STOP") ? SIGSTOP : !strcmp(name, "INT") ? SIGINT : SIGTERM;
}

int main(int argc, char **argv) {
    srandom((unsigned)getpid());
    if (argc >= 5 && (!strcmp(argv[1], "group") || !strcmp(argv[1], "empty"))) {
        int sig = number(argv[2]), rounds = atoi(argv[3]), missed = 0, left = 0, second = 0, most = 0;
        for (int r = 0; r < rounds; r++) {
            pid_t group = fork();
            if (group < 0) { perror("fork"); return 1; }
            if (!group) leader(argv + 4);
            setpgid(group, group);
            nap(20 + random() % 30 + (random() % 1000) / 1000.0);
            if (argv[1][0] == 'e') {
                /* kill() on a group whose members have all ended: EPERM on macOS while the leader isn't collected, ESRCH once it is */
                int times = 0;
                while (kill(-group, sig) == 0 && times < 1000) { times++; nap(1); }
                if (times > most) most = times;
                nap(100);
            } else {
                kill(-group, sig);
                nap(100);
            }
            /* counted after 1.1 s without another signal, so that a process that is only slow to end isn't taken for one that was missed */
            int here = running(group);
            if (here) { nap(1000); here = running(group); }
            missed += here > 0; left += here;
            if (here) { kill(-group, sig); nap(1000); second += running(group) > 0; }
            for (int i = 0; i < 100 && kill(-group, SIGKILL) == 0; i++) nap(1);
            waitpid(group, NULL, 0);
        }
        printf("%s %s, %s: something ran on after 1 s in %d of %d rounds (%d processes); 1 s after a second signal in %d",
               argv[1], argv[2], argv[4], missed, rounds, left, second);
        if (most) printf("; signals needed at most: %d", most);
        puts("");
        return 0;
    }
    if (argc == 4 && !strcmp(argv[1], "exec")) {
        int rounds = atoi(argv[2]), lost = 0, second = 0, gone = 0;
        char *args[] = {"/bin/sleep", "20", NULL};
        for (int r = 0; r < rounds; r++) {
            pid_t pid = start(!strcmp(argv[3], "spawn"), args);
            if (pid < 1) { perror("start"); return 1; }
            nap((random() % 1500) / 1000.0);
            kill(pid, SIGSTOP);
            nap(30);
            char s = state(pid);
            if (s == 'R') { lost++; kill(pid, SIGSTOP); nap(30); second += state(pid) == 'R'; }
            else if (s != 'T') gone++;
            kill(pid, SIGKILL);
            waitpid(pid, NULL, 0);
        }
        printf("exec, %s: SIGSTOP lost in %d of %d (ended by itself: %d); after a second one in %d\n", argv[3], lost, rounds, gone, second);
        return 0;
    }
    fprintf(stderr, "lost_signals group|empty TERM|INT|KILL|STOP ROUNDS fork|spawn|COMMAND...\nlost_signals exec ROUNDS fork|spawn\n");
    return 2;
}
