# codeos-runtime

[![CI](https://github.com/pllsparrow/codeos-runtime/actions/workflows/ci.yml/badge.svg)](https://github.com/pllsparrow/codeos-runtime/actions/workflows/ci.yml)
[![Go](https://img.shields.io/badge/Go-1.26+-00ADD8?logo=go&logoColor=white)](go.mod)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

简体中文 | [English](README_EN.md)

CodeOS Runtime 是一个面向不可信 Python 3.12 和 Go 1.26 代码的执行服务。HTTP 控制面提供单次运行（`POST /internal/judge/runs`）和用例判题（`POST /internal/judge/submissions`），独立 Linux Worker 负责编译、执行和清理。两个容器通过共享 Unix domain socket 通信，部署只需 Docker Compose。

## 项目定位与核心工程挑战

- **权限拆分与资源隔离**。Runner 持有 Bearer token，以 `10001:10000` 运行，仅向宿主机回环地址发布 HTTP。Worker 断网运行，根文件系统只读，临时工作区位于有大小限制的 `tmpfs`。实测环境由 cgroup v2 将 Worker 限制为 1 CPU、768 MiB 和 64 tasks。
- **孤儿进程回收**。Sandbox 子进程以 UID/GID `10002:10002` 启动，`Setpgid` 为每次命令建立独立进程组。停止执行时先向整组发送 `SIGKILL`。Worker 启用 `PR_SET_CHILD_SUBREAPER`，收养失去父进程的后代并回收退出状态，再按专用 UID 扫尾。
- **双流输出上限**。stdout 与 stderr 共享 64 KiB 字节预算。首次越界触发进程组终止。回收后在有时限的窗口内读完管道，移除截断处未完成的 UTF-8 尾部。
- **单槽有界背压与取消穿透**。默认只有一个 HTTP 执行槽，已通过校验的请求遇到满槽时直接收到 HTTP 503 `capacity_exceeded`。R01 在 `callConn` 开始写入前通过 `context.AfterFunc` 登记关连接回调，客户端取消也能打断正在阻塞的 Unix socket 写入。
- **R02 stdin 等待上限**。执行器设置 `command.WaitDelay = outputDrainTimeout`，将直接子进程退出后等待 stdin 复制的时间限制为 250 ms，避免脱离进程组的后代持有 stdin 读端时无限阻塞 `Cmd.Wait`。`Cmd.Wait` 返回后，执行器继续按专用 UID 清理后代。
- **Go 标准库编译缓存预热**。`Dockerfile` 在镜像构建时预热常用标准库包，并设置只读种子 `CODEOS_RUNNER_STDLIB_CACHE=/opt/codeos-stdlib-cache`。默认镜像中的每次 Go 编译都通过 `seedGoCache` 把种子私有复制到本次工作区，发现符号链接时拒绝使用该副本。离线单测覆盖私有复制、种子缺失和符号链接拒绝。
- **CI 自动化**。`.github/workflows/ci.yml` 运行 `go vet`、`go test -race` 和 Docker Compose smoke test，检查服务就绪、鉴权、Python 执行和 Go 判题。

## 系统架构

```mermaid
flowchart TD
    Client["Client"]
    Runner["HTTP Control Runner (10001:10000)<br/>Bearer Auth<br/>Server.slots (1 slot)<br/>UnixWorkerExecutor"]
    Worker["Isolated Linux Worker<br/>network_mode: none<br/>read_only: true<br/>cgroup v2: 1 CPU / 768 MiB / 64 tasks<br/>PR_SET_CHILD_SUBREAPER<br/>SandboxExecutor.executionMu"]
    Child["Sandbox Child Process Group<br/>UID 10002<br/>Setpgid and RLIMIT_*<br/>Python 3.12 / Go 1.26"]

    Client -->|"Loopback HTTP"| Runner
    Runner -->|"Unix domain socket /run/codeos-runner/worker.sock"| Worker
    Worker -->|"Spawn under sandbox credentials"| Child
```

## 执行与取消时序

```mermaid
sequenceDiagram
    participant C as Client
    participant R as HTTP Control Runner
    participant U as Unix Worker Client
    participant W as Isolated Linux Worker
    participant P as Sandbox Process Group

    C->>R: Send execution request
    R->>R: Authorize and validate then acquire slot
    R->>U: Dispatch with request context
    U->>U: Dial Unix socket then register context.AfterFunc
    alt Client cancels while the request write is blocked
        C-->>R: Cancel HTTP request
        R-->>U: Cancel request context
        U->>U: Close connection and unblock write
        U-->>R: Return context error
        R->>R: Release HTTP slot
    else Worker receives the complete request
        U->>W: Send JSON envelope with deadline
        W->>W: Start watchWorkerDisconnect and acquire executionMu
        W->>P: Start command with Setpgid and sandbox UID
        P-->>W: Stream stdout and stderr
        Note over W,P: Both streams share one 64 KiB budget
        alt Command exits or exceeds the output budget
            opt Shared budget exceeded
                W->>P: killProcessGroup sends SIGKILL
            end
            W->>W: Wait for direct child and clean up descendants
            W->>W: Drain pipes and trim incomplete UTF-8 tails on overflow
            W-->>U: Return execution result
            U-->>R: Return worker response
            R-->>C: Return HTTP result
            R->>R: Release HTTP slot
        else Client cancels or a deadline expires
            alt Client cancellation or Runner deadline
                opt Client initiates cancellation
                    C-->>R: Cancel HTTP request
                end
                R-->>U: Request context ends
                U-->>W: Close Unix connection
                Note right of W: watchWorkerDisconnect cancels the Worker context
                U-->>R: Return context error
                R->>R: Release HTTP slot without waiting for Worker cleanup
            else Worker request deadline or command timeout
                W->>W: Worker context or command timer expires
            end
            W->>P: killProcessGroup sends SIGKILL to negative PGID
            W->>W: Wait for direct child
            W->>W: reapProcessGroup then terminateSandboxDescendants
            W->>W: Drain pipes and finish cleanup before unlocking executionMu
            opt Command times out while the request is still active
                W-->>U: Return TimeoutError
                U-->>R: Return worker response
                R-->>C: Return execution result
                R->>R: Release HTTP slot
            end
        end
    end
```

Worker 同时监听连接断开与信封中的请求期限。`runCommand` 另有命令级计时器，例如 Python 执行限时 5 秒。命令超时且请求仍有效时，[运行接口](runner.go#L270-L300)返回 HTTP 200，结果中的业务错误为 `TimeoutError`。Runner 请求期限到期时，服务端走 HTTP 504 `execution_cancelled_or_timed_out` 分支。客户端主动断开时，可能已经无法收到该响应。每次 Worker 执行的锁覆盖进程回收和工作区清理。

## 关键实测

Apple M4 宿主机，Docker Engine 29.9.3、Compose v5.7.1，Linux VM 为 `linux/aarch64`、内核 `7.0.14-linuxkit`、cgroup v2，报告 10 个 CPU 和 7.75 GiB 内存。Worker 配额为 **1 CPU / 768 MiB / 64 tasks**，镜像内运行 Go 1.26.8 和 Python 3.12.14。客户端请求和计时在 Docker Linux 内运行，goroutine 计数来自启用 `evidence` build tag 的测量镜像。数据范围为本机单 Worker 工作负载，公网集群 QPS 需独立测量。

| 验证项 | 实测结果 |
| --- | --- |
| 执行超时与客户端主动取消 | 各 5 次，合计 **10/10** 通过。每轮结束后 sandbox UID 进程和容器僵尸均为 0，后续正常请求 **10/10** 成功。客户端从主动取消到收到 `context.Canceled` 的中位数为 **0.060 ms**，`/proc` 首次采样观测清空中位数为 **25.17 ms**，采样间隔约 25 ms。 |
| 四类隔离故障注入 | 合计 **12/12** 通过。TCP、HTTP、DNS 出站阻断 **3/3**，根文件系统写入返回 `EROFS` **3/3**。双流混合洪水误报 HTTP 502 从 **3/3 降至 0/3**，修复后三轮均返回 HTTP 200 与业务错误 `OutputLimitError`，每轮合计留存 **65,536 B**。PID 压力 **3/3** 触达 **64 tasks** 并返回 `EAGAIN`。Worker 无 OOM kill 或重启，故障后就绪及正常执行检查 **12/12** 通过。 |
| 梯度背压 | 并发 **1 / 4 / 10 / 20 / 50** 共 **2,040** 个请求。并发 50 时，**1,176/1,200** 个请求快速返回 HTTP 503 `capacity_exceeded`，拒绝 P50/P95/P99 为 **6.65 / 10.50 / 13.22 ms**。成功执行吞吐为 **20.24 次/s**，总响应为 **1,012.22 RPS**。Runner / Worker 压测前后空闲 goroutine 数均为 **5 → 5**，并发 50 档采样峰值进程 RSS 分别为 **18.95 / 31.02 MiB**。 |

取消试验在观测到进程树后发起，写入阻塞期间的取消由 [R01 回归测试](executor_cancel_test.go#L23-L72)单独覆盖。RSS 为各服务进程与其 sandbox 子进程的采样值之和，共享页可能重复计入。总响应吞吐含快速拒绝，成功执行吞吐单独计量。

## Quick Start（Docker Compose）

在仓库根目录运行。需要 Docker Engine（Linux 容器）、`docker compose` 和宿主机 Python 3。

```bash
export CODELAB_JUDGE_TOKEN="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"
docker compose up -d --build --wait
curl -fsS http://127.0.0.1:18033/internal/judge/ready
python3 examples/smoke.py
```

`/internal/judge/ready` 返回 `{"status":"ready"}`。`examples/smoke.py` 验证未鉴权请求收到 HTTP 401、Python 输出 `42`，以及 Go 判题的通过和失败路径。默认宿主机端口为 `18033`，可在启动前导出 `CODEOS_RUNTIME_PORT` 覆盖。

停止服务并移除 Compose socket 卷。

```bash
docker compose down -v
```

## 本地单测

使用 Go 1.26.6 或更新版本，并在支持 race detector 的环境执行。

```bash
go test -race -v ./...
```

## 一键复现实测证据

从仓库根目录运行。脚本在独立 Compose 项目中构建测量镜像，执行超时与取消、四类隔离注入、梯度压测、Python/Go smoke test 及 Linux race/vet 检查，退出时清理容器和 socket 卷。输出目录保留逐请求耗时、`/proc` 和 cgroup 采样、空闲 goroutine 计数及测试日志。

```bash
./scripts/reproduce_evidence.sh after /tmp/codeos-runtime-evidence
```

复现修复前的双流输出问题时，可从同一套测量脚本读取基线提交。复现已知混合输出缺陷的基线检查会返回非零退出码。

```bash
./scripts/reproduce_evidence.sh before /tmp/codeos-runtime-evidence 4f06bae009eb36e49972f3fdb82c5b9853d03591
```

## 架构决策记录

- [ADR-001 Sandbox 隔离与进程回收](docs/adr/ADR-001-sandbox-isolation-and-reaping.md)
- [ADR-002 有界背压](docs/adr/ADR-002-bounded-backpressure.md)
- [双流输出触发 HTTP 502 的故障复盘](docs/articles/sandbox-isolation-502-postmortem.md)

## 仓库目录结构

| 路径 | 职责 |
| --- | --- |
| [cmd/runner/](cmd/runner/) | HTTP Runner 和 Linux Worker 入口 |
| [runner.go](runner.go) | HTTP 鉴权、请求校验、执行准入和响应校验 |
| [executor.go](executor.go)、[go_executor.go](go_executor.go) | Unix socket 协议、Python 执行、Go 编译与判题 |
| [go_executor_test.go](go_executor_test.go) | Go 标准库缓存种子的离线单测 |
| [executor_cancel_test.go](executor_cancel_test.go)、[executor_waitdelay_test.go](executor_waitdelay_test.go) | Unix socket 写入期取消与继承 stdin 的等待上限回归测试 |
| [subreaper_linux.go](subreaper_linux.go)、[subreaper_other.go](subreaper_other.go) | Linux 孤儿进程回收与非 Linux 构建入口 |
| [compose.yml](compose.yml)、[Dockerfile](Dockerfile) | 双容器拓扑与运行时镜像 |
| [.github/workflows/ci.yml](.github/workflows/ci.yml) | Go 静态检查、竞态检测与 Docker Compose smoke test |
| [cmd/evidence-client/](cmd/evidence-client/)、[examples/](examples/)、[scripts/](scripts/) | 测量客户端、端到端示例、隔离探针与复现脚本 |
| [docs/adr/](docs/adr/)、[docs/articles/](docs/articles/) | 架构决策记录与技术文章 |

许可证见 [MIT](LICENSE) 和 [第三方声明](THIRD_PARTY_NOTICES.md)。
