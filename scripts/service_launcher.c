// Launcher for the LaunchAgents of an installed package: runs `wechat-reply run` (the bot) or `wechat-reply panel`.
//
// Same idea as launcher.c: macOS charges its privacy checks to the "responsible" process, and spawning the command
// as a child keeps this small binary responsible, so a grant goes to "WeChat Monitor" or "WeChat Panel" alone.
// Changing this file rebuilds both apps on the next update, which drops the grants the user gave them.
//
// build: scripts/install.sh [panel], from the package
#include <errno.h>
#include <signal.h>
#include <spawn.h>
#include <stdio.h>
#include <sys/wait.h>
#include <unistd.h>

#if !defined(PROJECT_DIR) || !defined(EXE_PATH) || !defined(COMMAND)
#error "define PROJECT_DIR, EXE_PATH and COMMAND"
#endif

extern char **environ;
static pid_t child = 0;

static void forward(int sig) {
    if (child > 0) kill(child, sig);
}

int main(void) {
    if (chdir(PROJECT_DIR) != 0) {
        perror("chdir " PROJECT_DIR);
        return 1;
    }
    char *argv[] = {EXE_PATH, COMMAND, NULL};
    if (posix_spawn(&child, EXE_PATH, NULL, NULL, argv, environ) != 0) {
        perror("spawn " EXE_PATH);
        return 1;
    }
    signal(SIGTERM, forward);
    signal(SIGINT, forward);
    signal(SIGHUP, forward);
    int status = 0;
    pid_t w;
    while ((w = waitpid(child, &status, 0)) < 0 && errno == EINTR) {
    }
    return (w > 0 && WIFEXITED(status)) ? WEXITSTATUS(status) : 1;
}
