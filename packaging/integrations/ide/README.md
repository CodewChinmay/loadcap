# The builds of your IDE in the same queue

Your coding agents' builds wait for each other, and then you press Build in the IDE. These small files let that build wait too.
They need [loadcap](https://github.com/Ibrahem-al/loadcap#install).

| You build with | Put this in the queue |
|---|---|
| IntelliJ IDEA, Android Studio or VS Code, and **Gradle** | [one file for Gradle](#gradle), for all projects |
| VS Code or Cursor, and anything else | [a task](#vs-code-and-cursor), or the extension's path to `cargo`, `go` or `cmake` |
| IntelliJ IDEA, and anything else | [a Shell Script configuration](#intellij-idea-without-gradle) |
| Xcode | [nothing yet](#xcode) |

## Gradle

An IDE starts Gradle by itself, so there is no command to write `loadcap run` in front of. Gradle reads
[init scripts](https://docs.gradle.org/current/userguide/init_scripts.html) in every build, whoever starts it:

```bash
mkdir -p ~/.gradle/init.d && cd ~/.gradle/init.d
curl -fLO https://raw.githubusercontent.com/Ibrahem-al/loadcap/main/packaging/integrations/ide/loadcap.init.gradle
```

If the computer is full, the build stops before the first task that compiles, tests or packages, and says in the IDE's build window what it waits for:

```
loadcap run: queued, number 1 in the queue (waiting for CPU cores (2 of your cap of 2 asked for)); ... held by 'npm test' (running 5 s)
```

- **Sync doesn't wait,** nor do `gradle tasks` and `clean`.
- **The place is given back** when the build ends, fails or is cancelled, when Gradle's daemon dies, and when `gradle run` or `bootRun` starts your program.
- **It asks for** 6 GB and as many cores as Gradle has workers, at most half of the computer's (at least 4). To ask for less, set
  [`org.gradle.workers.max`](https://docs.gradle.org/current/userguide/build_environment.html#sec:gradle_configuration_properties).
- **`loadcap run -- ./gradlew build`** and agents with loadcap's hook go on as before: a build inside a job doesn't ask a second time.
- **Without loadcap** the build runs as if the file weren't there. `LOADCAP_GRADLE=off ./gradlew build` skips it once.
- **To undo it,** delete the file.

What it can't do:

- **Pause and limits don't reach the build.** The job in the queue only holds the place; the work is done by Gradle's daemon. Stop the build
  in the IDE. **Cancel or Stop in loadcap frees the place, but the build
  goes on**, and one that was still waiting starts at once.
- A build that has nothing to do waits as well, and takes about 0.3 s longer.
- `buildSrc` and included builds don't ask for a place themselves.
- IntelliJ's own compiler isn't Gradle: under *Settings > Build, Execution, Deployment > Build Tools > Gradle*, *Build and run using* must be *Gradle*. If
  *Gradle user home* there is another folder than `~/.gradle`, put the file into its `init.d`.
- If you changed `LOADCAP_PORT` or `LOADCAP_HOME`, an IDE started from the Dock doesn't know it.
- Not for Windows.

**Tried** on macOS in a terminal and through Gradle's Tooling API, which IDEs use too: a build that waits, Sync, Cancel; Gradle 9.9.4, 8.7 and 7.6.6, the
configuration cache, isolated projects (9.9.4), several projects at once, and an Android app with plugin 9.5.3. **Not tried** in the windows of
IntelliJ IDEA, Android Studio or VS Code, and not on Linux.

## VS Code and Cursor

**Tasks:** copy what you need from [`tasks.json`](tasks.json) into the project's `.vscode/tasks.json`. The build task is then *Run Build Task*. If the
editor doesn't find `loadcap`, write the full path that `command -v loadcap` prints. Leave out watchers and dev servers: they would keep their place.

**The buttons of an extension** (Run Test above a function, Build in the status bar) call a program that you can choose. Make
[a shim](../../../docs/agent-integration.md#shims-for-everything-without-a-hook), which queues heavy calls and passes on the others, and name it in your user
`settings.json`, with the full path:

```bash
loadcap shims add cargo go cmake
```

```jsonc
"rust-analyzer.runnables.command": "/Users/you/.loadcap/shims/cargo",     // Run and Test above functions; not the check on save
"go.alternateTools": { "go": "/Users/you/.loadcap/shims/go" },
"cmake.cmakePath": "/Users/you/.loadcap/shims/cmake"
```

Read in the documentation of [rust-analyzer](https://rust-analyzer.github.io/book/configuration.html),
[Go](https://github.com/golang/vscode-go/blob/master/docs/settings.md) and
[CMake Tools](https://github.com/microsoft/vscode-cmake-tools/blob/main/docs/cmake-settings.md); **not tried in the editor**. In a terminal, `cargo test`
started by the shim's full path waited its turn.

To *see* the queue in the status bar, there is [an extension](../vscode/README.md).

## IntelliJ IDEA without Gradle

*Run > Edit Configurations > + > [Shell Script](https://www.jetbrains.com/help/idea/shell-scripts.html)*, *Script text*: `loadcap run -- mvn test`. The buttons of
the Maven, npm and Cargo windows don't go through it. Not tried in the IDE.

## Xcode

Xcode builds inside itself and has no documented place where a program can hold a build back and learn when it has ended. In a terminal
`loadcap run -- xcodebuild build -scheme App` waits. What Xcode's own builds use still counts: loadcap measures how much memory is free, and
starts fewer jobs beside them.
