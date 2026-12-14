# codeos-runtime

[![CI](https://github.com/pllsparrow/codeos-runtime/actions/workflows/ci.yml/badge.svg)](https://github.com/pllsparrow/codeos-runtime/actions/workflows/ci.yml)
[![Go](https://img.shields.io/badge/Go-1.26+-00ADD8?logo=go&logoColor=white)](go.mod)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

[简体中文](README.md) | English

CodeOS Runtime executes untrusted Python 3.12 and Go 1.26 code. The HTTP Runner handles single runs (`POST /internal/judge/runs`) and judges submissions against test cases (`POST /internal/judge/submissions`). A separate Linux Worker compiles and runs code and cleans up afterward. Docker Compose runs the two containers with a shared Unix domain socket.

## Execution model

- **Privilege and resource isolation.** The Runner holds the Bearer token, runs as `10001:10000`, and publishes HTTP on the host loopback interface. The Worker runs without network access and with a read-only root filesystem. Its root supervisor retains only `CHOWN`, `KILL`, `SETGID`, and `SETUID`. Socket directory permissions keep sandbox processes from connecting to or removing the control socket. Temporary workspaces are on a size-limited `tmpfs`. In the measured environment, cgroup v2 enforces Worker-wide limits of 1 CPU, 768 MiB, and 64 tasks. [Compose configuration](compose.yml) · [Socket permissions](executor.go#L473-L495)
- **Process groups and orphan reaping.** Each command starts in a new process group (`Setpgid`) as UID/GID `10002:10002`. On cancellation, timeout, or output overflow, the supervisor sends `SIGKILL` to the group. The Worker enables `PR_SET_CHILD_SUBREAPER` to adopt orphaned descendants and reap their exit statuses. After `Cmd.Wait`, `reapProcessGroup` and `terminateSandboxDescendants` reap adopted children and sweep for remaining processes under the sandbox UID, including descendants that left the group. `SandboxExecutor.executionMu` serializes runs and submissions through process and workspace cleanup. [Executor](executor.go#L167-L241) · [Linux reaper](subreaper_linux.go)
- **One output budget for both streams.** Stdout and stderr share 64 KiB. The first byte beyond the budget signals the supervisor to stop the process group. After descendant cleanup, the executor gives its pipe readers 250 ms to drain and, on overflow, trims incomplete UTF-8 tails. The shared budget fixes the mixed-output case where separate per-stream limits exceeded the Runner's combined limit and caused HTTP 502 `invalid_executor_output`. [Output accounting](executor.go#L203-L241) · [HTTP response validation](runner.go#L270-L300)
- **Bounded admission and R01 cancellation.** Both execution endpoints share one HTTP execution slot by default. After authentication and validation, a request that finds the slot full immediately receives HTTP 503 `capacity_exceeded`. R01 registers a `context.AfterFunc` callback in `callConn` before writing the request. When the context ends, the callback closes the Unix connection and unblocks an in-flight write or read. The Runner can release its HTTP slot while the Worker still holds `executionMu` for cleanup. [HTTP admission](runner.go#L237-L268) · [Unix socket client](executor.go#L407-L463)
- **R02 stdin wait bound.** `runCommand` sets `command.WaitDelay = outputDrainTimeout` to cap the wait for stdin copying at 250 ms after the direct child exits. This lets `Cmd.Wait` return when a descendant still holds the stdin read end and the copy is blocked. The UID sweep follows. After classifying cancellation, timeout, and output overflow, the executor suppresses `exec.ErrWaitDelay` only if the direct child exited successfully. [Command supervision](executor.go#L167-L279) · [Inherited stdin regression test](executor_waitdelay_test.go)
- **Go standard-library cache seed.** The Docker build precompiles commonly used standard-library packages, removes write permissions from the seed, and sets `CODEOS_RUNNER_STDLIB_CACHE=/opt/codeos-stdlib-cache`. In the default image, `compileGo` calls `seedGoCache` before each compilation to populate a private workspace cache. A copy or ownership error aborts compilation, and the copy is rejected if a symlink is found. Offline tests cover private copying, a missing seed, and symlink rejection. [Dockerfile](Dockerfile#L27-L32) · [Go cache setup](go_executor.go#L38-L85) · [Cache tests](go_executor_test.go)

## System architecture

```mermaid
flowchart TD
    Client["Client"]
    Runner["HTTP Runner (10001:10000)<br/>Bearer authentication<br/>Server.slots (1 slot by default)<br/>UnixWorkerExecutor"]
    Worker["Linux Worker<br/>network_mode: none<br/>read_only: true<br/>cgroup v2: 1 CPU / 768 MiB / 64 tasks in the measured environment<br/>PR_SET_CHILD_SUBREAPER<br/>SandboxExecutor.executionMu"]
    Child["Sandbox process group<br/>UID/GID 10002:10002<br/>Setpgid and RLIMIT_*<br/>Python 3.12 / Go 1.26"]

    Client -->|"Loopback HTTP"| Runner
    Runner -->|"Unix domain socket /run/codeos-runner/worker.sock"| Worker
    Worker -->|"Start command as the sandbox user"| Child
```

## Execution and cancellation

```mermaid
sequenceDiagram
    participant C as Client
    participant R as HTTP Runner
    participant U as Unix socket client
    participant W as Linux Worker
    participant P as Sandbox process group

    C->>R: Send execution request
    R->>R: Authenticate and validate then acquire slot
    R->>U: Dispatch with request context
    U->>U: Dial Unix socket and register context.AfterFunc
    alt Client cancels during a blocked request write
        C-->>R: Cancel HTTP request
        R-->>U: Request context ends
        U->>U: Close connection and unblock write
        U-->>R: Return context error
        R->>R: Release HTTP slot
    else Worker receives the complete request
        U->>W: Send JSON envelope with request deadline
        W->>W: Start watchWorkerDisconnect and apply request deadline
        W->>W: Acquire executionMu and check request context
        W->>P: Start command with Setpgid and sandbox credentials
        P-->>W: Write stdout and stderr
        Note over W,P: Both streams share one 64 KiB budget
        alt Client cancels or the Runner request deadline expires
            opt Client initiates cancellation
                C-->>R: Cancel HTTP request
            end
            R-->>U: Request context ends
            U-->>W: Close Unix connection
            Note right of W: watchWorkerDisconnect cancels the Worker context
            par Runner releases its HTTP slot
                U-->>R: Return context error
                R->>R: Release HTTP slot
            and Worker stops the command
                W->>P: Send SIGKILL to the process group
            end
        else Worker request deadline or command timeout expires
            W->>P: Send SIGKILL to the process group
        else Shared output budget is exceeded while the command is running
            W->>P: Send SIGKILL to the process group
        else Direct child exits
            Note right of W: WaitDelay bounds the remaining stdin copy wait
        end
        W->>W: Collect Cmd.Wait result then signal the process group
        W->>W: Reap group children and sweep by sandbox UID
        W->>W: Drain output pipes and trim incomplete UTF-8 tails on overflow
        W->>W: Finish workspace cleanup before releasing executionMu
        opt Runner request is still active
            W-->>U: Return execution result
            U-->>R: Return Worker response
            R-->>C: Return HTTP result
            R->>R: Release HTTP slot
        end
    end
```

The Runner's request deadline defaults to 50 seconds. The Worker watches the socket for disconnects and applies the deadline carried in the request envelope. `runCommand` also sets a command deadline. For example, Python execution has a five-second limit. A command timeout on the run endpoint returns HTTP 200 with `TimeoutError` in the execution result if the request is still active. An expired Runner request context takes the HTTP 504 `execution_cancelled_or_timed_out` path. A disconnected client may never receive that response. [Runner defaults](cmd/runner/main.go#L29-L45) · [Run endpoint](runner.go#L258-L300)

## Benchmark and fault-injection results

These measurements used one Worker on an Apple M4 host with Docker Engine 29.9.3 and Compose v5.7.1. The `linux/aarch64` VM ran kernel `7.0.14-linuxkit` with cgroup v2 and reported 10 CPUs and 7.75 GiB of RAM. The Worker was limited to **1 CPU / 768 MiB / 64 tasks**. The image ran Go 1.26.8 and Python 3.12.14. The client issued and timed requests inside Docker Linux. Goroutine counts came from the measurement image built with the `evidence` build tag. The results cover a local, single-Worker workload. Public cluster throughput requires a separate measurement.

| Check | Measured result |
| --- | --- |
| Command timeout and client cancellation | Five trials each, **10/10** passed. After every trial, zero processes remained under the sandbox UID and zero zombies remained in the container. Follow-up runs succeeded **10/10** times. Median time from client cancellation to `context.Canceled` was **0.060 ms**. The first `/proc` sample showing cleanup complete arrived after a median of **25.17 ms**, with a sampling interval of about 25 ms. |
| Four isolation fault classes | **12/12** passed. Outbound TCP, HTTP, and DNS probes were blocked **3/3** times. Root filesystem writes returned `EROFS` **3/3** times. Spurious HTTP 502 responses under mixed stdout and stderr flooding fell from **3/3 to 0/3**. All three post-fix trials returned HTTP 200 with `OutputLimitError` and retained **65,536 B** in total. PID pressure reached **64 tasks** and returned `EAGAIN` **3/3** times. The Worker had zero OOM kills and restarts, and post-fault readiness and execution checks passed **12/12** times. |
| Backpressure under stepped load | **2,040** requests at concurrency **1 / 4 / 10 / 20 / 50**. At concurrency 50, **1,176/1,200** requests returned HTTP 503 `capacity_exceeded`, with rejection P50/P95/P99 of **6.65 / 10.50 / 13.22 ms**. Successful execution throughput was **20.24 runs/s**, and total response throughput was **1,012.22 RPS**. Idle goroutine counts were **5 → 5** for both the Runner and Worker. Their sampled peak process RSS at concurrency 50 was **18.95 / 31.02 MiB**, respectively. |

The cancellation trials began after the harness observed the process tree. The [R01 regression tests](executor_cancel_test.go#L23-L72) cover cancellation during a blocked write separately. The load test used a small Python workload, with three repeats per concurrency level and eight synchronized batches per repeat. Throughput divides the response count by the sum of batch durations. Total response throughput includes fast rejections, and successful execution throughput is reported separately. RSS sums samples for each service and its sandbox child processes, so shared pages can be counted more than once. [Backpressure measurement method](docs/adr/ADR-002-bounded-backpressure.md)

## Quick start with Docker Compose

Run these commands from the repository root with Docker Engine in Linux-container mode, the `docker compose` command, and Python 3 on the host.

```bash
export CODELAB_JUDGE_TOKEN="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"
docker compose up -d --build --wait
curl -fsS http://127.0.0.1:18033/internal/judge/ready
python3 examples/smoke.py
```

The readiness endpoint returns `{"status":"ready"}`. The smoke test checks HTTP 401 for an unauthenticated request, Python output of `42`, and both accepted and failed Go submissions. The default host port is `18033`. To use another port, export `CODEOS_RUNTIME_PORT` before startup and use that port in the readiness URL. [Smoke test](examples/smoke.py)

Stop the services and remove the Compose socket volume.

```bash
docker compose down -v
```

## Local tests and CI

Use Go 1.26.6 or later on a platform supported by the Go race detector.

```bash
go test -race -v ./...
```

CI runs two jobs on Ubuntu. `go-test` reads the version from `go.mod` and runs `go vet ./...` and `go test -race -count=1 -v ./...`. `docker-smoke` generates a temporary judge token, starts the Compose stack, checks readiness, runs the smoke test, and removes the containers and volumes in an `always()` step. [CI workflow](.github/workflows/ci.yml)

## Reproduce the measurements

From the repository root, run the evidence harness with the measurement files in place. The script builds measurement images in a separate Compose project and runs the timeout and cancellation checks, four fault-injection scenarios, stepped load test, Python and Go smoke tests, and Linux race and vet checks. It removes the containers and socket volume on exit. The output directory retains per-request timings, `/proc` and cgroup samples, idle goroutine counts, and logs. [Reproduction script](scripts/reproduce_evidence.sh)

```bash
./scripts/reproduce_evidence.sh after /tmp/codeos-runtime-evidence
```

To reproduce the mixed-output defect, run the same harness against the baseline commit. The baseline run exits nonzero when the mixed-output check reproduces the defect.

```bash
./scripts/reproduce_evidence.sh before /tmp/codeos-runtime-evidence 4f06bae009eb36e49972f3fdb82c5b9853d03591
```

## Architecture decisions and postmortem

- [ADR-001: Sandbox isolation and process reaping](docs/adr/ADR-001-sandbox-isolation-and-reaping.md)
- [ADR-002: Bounded backpressure](docs/adr/ADR-002-bounded-backpressure.md)
- [Postmortem: HTTP 502 under mixed stdout and stderr flooding](docs/articles/sandbox-isolation-502-postmortem.md)

## Repository layout

| Path | Responsibility |
| --- | --- |
| [cmd/runner/](cmd/runner/) | HTTP Runner and Linux Worker entry point |
| [runner.go](runner.go) | HTTP authentication, validation, admission, and response checks |
| [executor.go](executor.go), [go_executor.go](go_executor.go) | Unix socket protocol, Python execution, Go compilation, and judging |
| [go_executor_test.go](go_executor_test.go) | Offline tests for the Go standard-library cache seed |
| [executor_cancel_test.go](executor_cancel_test.go), [executor_waitdelay_test.go](executor_waitdelay_test.go) | Regression tests for blocked-write cancellation and inherited stdin |
| [subreaper_linux.go](subreaper_linux.go), [subreaper_other.go](subreaper_other.go) | Linux orphan reaping and non-Linux build stubs |
| [compose.yml](compose.yml), [Dockerfile](Dockerfile) | Two-container deployment and runtime image |
| [.github/workflows/ci.yml](.github/workflows/ci.yml) | Go vet, race detection, and Docker Compose smoke test |
| [cmd/evidence-client/](cmd/evidence-client/), [examples/](examples/), [scripts/](scripts/) | Measurement client, end-to-end examples, isolation probes, and reproduction scripts |
| [docs/adr/](docs/adr/), [docs/articles/](docs/articles/) | Architecture decision records and technical articles |

See the [MIT license](LICENSE) and [third-party notices](THIRD_PARTY_NOTICES.md).
