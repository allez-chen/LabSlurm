#define _GNU_SOURCE
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>
#include <grp.h>
#include <sys/stat.h>

int main(int argc, char *argv[]) {
    uid_t caller_uid = getuid();
    if (caller_uid < 1000 || caller_uid >= 60000) {
        fprintf(stderr, "lab-submit-broker: human UID required\n");
        return 1;
    }

    char uid_buf[32];
    int n = snprintf(uid_buf, sizeof(uid_buf), "%u", (unsigned)caller_uid);
    if (n <= 0 || (size_t)n >= sizeof(uid_buf)) {
        return 1;
    }

    if (clearenv() != 0) {
        perror("clearenv");
        return 1;
    }
    if (setenv("PATH", "/opt/lab-slurm/25.11.9/bin:/usr/sbin:/usr/bin:/sbin:/bin", 1) != 0 ||
        setenv("HOME", "/root", 1) != 0 ||
        setenv("LANG", "C.UTF-8", 1) != 0 ||
        setenv("LAB_BROKER_CALLER_UID", uid_buf, 1) != 0) {
        perror("setenv");
        return 1;
    }

    umask(0077);
    if (setgroups(0, NULL) != 0 || setresgid(0, 0, 0) != 0 || setresuid(0, 0, 0) != 0) {
        perror("setresuid");
        return 1;
    }

    char **new_argv = calloc((size_t)argc + 4, sizeof(char *));
    if (!new_argv) {
        return 1;
    }
    new_argv[0] = "/usr/bin/python3";
    new_argv[1] = "-I";
    new_argv[2] = "/usr/libexec/lab-broker-submit.py";
    for (int i = 1; i < argc; i++) {
        new_argv[i + 2] = argv[i];
    }
    new_argv[argc + 2] = NULL;

    execv("/usr/bin/python3", new_argv);
    perror("execv");
    return 127;
}
