# ADR-001 Sandbox 隔离与进程回收

## 1. 背景与痛点

执行器接收不可信的 Python 和 Go 源码。提交代码可以创建子进程、向两个输出流同时写入，或在父进程退出后继续占用 CPU、内存和文件描述符。HTTP 服务还需要保管 Bearer token，并在调用方断开时停止对应执行。设计需要同时约束容器权限、每次执行的进程生命周期和输出字节数。

## 2. 备选方案对比

| 方案 | 收益 | 代价与边界 |
| --- | --- | --- |
| HTTP 服务与执行器共用容器，只约束直接子进程 | 进程和部署结构简单 | HTTP 凭证、网络与执行面共用边界。直接子进程退出后仍可能有后代或管道写端存活。 |
| 独立断网 Worker，每次执行使用进程组 | 权限拆分后可独立约束 Worker，可向整组发信号 | 同组清理由 PGID 定位。脱离进程组的后代及其退出状态还需要清理。 |
| 独立断网 Worker，加进程组、subreaper 和专用 UID 扫尾（采用） | 把同组终止、孤儿收养和退出状态回收放在同一个串行执行生命周期内 | UID 扫尾和 `Wait4(-1)` 的范围是整个 Worker，部署必须维持该串行前提。 |
| 每次执行启动独立容器 | 每个作业拥有单独的容器回收边界 | 增加镜像和容器生命周期管理，需要额外的启动与调度控制面。 |

## 3. 最终实现细节

### 权限与资源边界

[compose.yml L2–31](../../compose.yml#L2-L31) 中，`runner` 以 `10001:10000` 运行，持有 Bearer token，仅向宿主机回环地址发布端口。根文件系统只读，使用 `cap_drop: ["ALL"]` 和 `no-new-privileges:true`。

[compose.yml L33–52](../../compose.yml#L33-L52) 中，`worker` 的监督进程以 `0:0` 运行，配置 `network_mode: none`、`read_only: true`、`cap_drop: ["ALL"]` 和 `cap_add: ["CHOWN", "KILL", "SETGID", "SETUID"]`，并启用 `no-new-privileges:true`。保留的 capabilities 用于改属主、发送信号及切换执行凭据。临时工作区位于有大小限制的 `tmpfs`。Compose 的 `cpus: 1.0`、`mem_limit: 768m` 和 `pids_limit: 64` 在实测环境中由 cgroup v2 实施，对应 **1 CPU / 768 MiB / 64 tasks**。这些是整个 Worker 的配额。

### Unix domain socket 与取消

两个容器共享 socket 卷。[`ServeWorker`，executor.go L462–505](../../executor.go#L462-L505) 将 socket 目录设为 `root:10000`、权限 `0750`，socket 设为 `10001:10000`、权限 `0660`。专用 sandbox UID 无法进入目录连接或移除 socket。

[`UnixWorkerExecutor.call` 与 `callConn`，executor.go L403–459](../../executor.go#L403-L459) 把请求期限写入 JSON 信封，用 `DialContext` 拨号，并配置 socket deadline。R01 在同步编码写入前登记 `context.AfterFunc`。当请求 context 结束，回调关闭连接，解除正在等待的写入或读取。写入失败时优先返回已有的 `ctx.Err()`，常规路径保留带上下文的传输错误。退出时停止回调并关闭连接。

[`handleWorkerConnection` 与 `watchWorkerDisconnect`，executor.go L508–563](../../executor.go#L508-L563) 在完整解码后创建 Worker 请求 context，监听连接断开，并应用信封中的期限。连接关闭会使监听读取返回，随后触发 Worker 侧取消。若写入中断且 Worker 未收到完整信封，解码错误路径直接结束该连接。

### 终止进程组与回收孤儿

[`runWorker`，cmd/runner/main.go L58–71](../../cmd/runner/main.go#L58-L71) 在创建执行器前启用 [`EnableChildSubreaper`，subreaper_linux.go L15–17](../../subreaper_linux.go#L15-L17)，用 `PR_SET_CHILD_SUBREAPER` 让失去直接父进程的后代重新归属 Worker。[`SandboxExecutor.Run` 与 `SandboxExecutor.Submit`，executor.go L87–139](../../executor.go#L87-L139) 共用 `executionMu`，锁覆盖命令执行、后代回收和工作区清理。

- [`runCommand`，executor.go L167–208](../../executor.go#L167-L208) 以 `SysProcAttr{Setpgid: true, Credential: ...}` 启动命令。子进程的 UID/GID 为 `10002:10002`，首领 PID 也是新进程组的 PGID。Python 通过 [`pythonWrapper`，executor.go L329–343](../../executor.go#L329-L343) 设置 `RLIMIT_*`。Go 通过 [`goLauncher`，go_executor.go L41–45](../../go_executor.go#L41-L45) 设置 CPU、文件大小、文件描述符、任务数与 core dump 限制，并依靠 Worker cgroup 限制实际内存。
- [`runCommand`，executor.go L210–240](../../executor.go#L210-L240) 在取消、超时或输出越界时调用 [`killProcessGroup`，executor.go L320–327](../../executor.go#L320-L327)，通过 `syscall.Kill(-process.Pid, syscall.SIGKILL)` 终止整组，组信号失败时尝试终止直接子进程。收到 `Cmd.Wait` 的结果后，再发送组信号清理仍存活的组成员。正常退出也走这段收尾。
- [`reapProcessGroup`，subreaper_linux.go L19–37](../../subreaper_linux.go#L19-L37) 在有界窗口内调用 `Wait4(-process.Pid, WNOHANG)` 回收已被收养的同组后代。随后 [`terminateSandboxDescendants`，subreaper_linux.go L39–75](../../subreaper_linux.go#L39-L75) 扫描 `/proc`，向仍使用 sandbox UID 的进程发 `SIGKILL`，并通过 `Wait4(-1, WNOHANG)` 回收其余退出状态。这一步也覆盖已脱离原进程组的 sandbox 后代。

### 双流共用 64 KiB 输出预算

[`maxOutputBytes`，runner.go L18–23](../../runner.go#L18-L23) 为 `65_536`。早期版本给 stdout 和 stderr 各分配 64 KiB，混合洪水可让合计留存超过 HTTP 契约。即使 Worker 已生成 `OutputLimitError`，[`Server.run`，runner.go L285–299](../../runner.go#L285-L299) 仍会因两流字节数合计超标返回 HTTP 502 `invalid_executor_output`，覆盖原本可返回给调用方的执行结果。

[`executionOutput.read` 与 `executionOutput.append`，executor.go L278–309](../../executor.go#L278-L309) 让两个管道读者分别累积数据，并通过互斥锁从同一份剩余预算领取字节。首次丢弃字节时关闭 `overflow`，唤醒执行监督逻辑。恰好达到上限时仍可正常返回。[`runCommand`，executor.go L181–259](../../executor.go#L181-L259) 自行持有管道读端，直接子进程的 `Wait` 不会提前关闭它们。收尾后使用 [executor.go L25–39](../../executor.go#L25-L39) 定义的 `outputDrainTimeout = 250ms` 限制管道读完的等待时间。发生越界时，[`removeIncompleteUTF8Tail`，executor.go L311–318](../../executor.go#L311-L318) 移除两条流尾部的不完整 UTF-8 字符前缀，再生成输出结果。

[executor_output_test.go L9–42](../../executor_output_test.go#L9-L42) 中，`TestExecutionOutputSharesOneByteBudget` 断言双流合计恰为 65,536 B、流内容未串写且越界通知已发出。`TestExecutionOutputExactLimitAndIncompleteUTF8` 断言满额时保留完整字符且不触发超额，超额后的不完整字符尾部会被移除。

## 4. 实测证据

数据来自 [README 的单 Worker Docker Compose 实测](../../README.md#关键实测)。原始采样和检查日志可用 [复现脚本](../../scripts/reproduce_evidence.sh) 生成。

| 场景 | 观察 |
| --- | --- |
| 命令超时与客户端取消 | 各 5 次，合计 10/10 通过。执行时观测到三代同 PGID 进程，结束后 sandbox UID 进程和容器僵尸均为 0，后续正常执行 10/10。客户端取消返回中位数 0.060 ms，首次采样观测清空中位数 25.17 ms，`/proc` 采样间隔约 25 ms。 |
| 断网和只读根文件系统 | TCP、HTTP、DNS 出站探针 3/3 被阻断，根文件系统写入探针 3/3 得到 `EROFS`。工作区临时文件可正常读写。 |
| 混合 stdout 与 stderr 洪水 | 基线 3/3 返回 HTTP 502。修复后 0/3 返回 502，三轮均返回 HTTP 200，业务错误为 `OutputLimitError`，每轮留存两流合计 65,536 B。 |
| PID 压力与恢复 | 3/3 达到 cgroup 的 64 tasks 上限并收到 `EAGAIN`。四类故障后就绪和正常执行检查共 12/12 通过，Worker 无 OOM kill 和重启。 |

上表的主动取消发生在观测到进程树之后。R01 写入期由 [executor_cancel_test.go L23–72](../../executor_cancel_test.go#L23-L72) 覆盖。测试让 `net.Pipe` 对端停止读取，在发送进入 `Write` 后取消，断言调用返回 `context.Canceled` 且对端读到 EOF。另一个用例断言非取消写入错误保留传输错误。

## 5. 代价、剩余风险与演进边界

- **stdin 复制与清理顺序**。`runCommand` 使用 `strings.Reader`，`os/exec` 为此建立 stdin pipe 和复制 goroutine。若后代保留读端且复制受阻，`Cmd.Wait` 可能在直接子进程退出后继续等复制完成。当前 `WaitDelay` 为零，UID 扫尾和 stdout/stderr 的 250 ms drain 又在 `waitDone` 之后。普通同组场景由组强杀处理，这个等待边界仍然存在。[executor.go L167–235](../../executor.go#L167-L235)
- **串行与进程身份**。`Wait4(-1)` 和按 UID 扫尾依赖单 Worker 容器内只有一个持锁执行器。首领退出后的数值 PGID 复用，以及从 `/proc` 读取 UID 到按 PID 发信号之间，仍存在进程身份变化的窗口。未来扩大同容器并行度前，需要按作业识别并回收进程集合。[executor.go L87–116](../../executor.go#L87-L116)、[subreaper_linux.go L19–75](../../subreaper_linux.go#L19-L75)
- **两流共用截断标记**。共用的 `limited` 只记录本次命令是否超额。一条流超额时，另一条流自身原有的不完整 UTF-8 尾部也可能被裁掉。若改为逐流标记，还需验证非法 UTF-8 经 Unix JSON 序列化被替换后，响应仍符合 Runner 的字节预算。[executor.go L235–241](../../executor.go#L235-L241)、[executor.go L299–318](../../executor.go#L299-L318)、[runner.go L294–298](../../runner.go#L294-L298)
- **连接、停机与目录回收**。Worker 在解码完整信封前依赖 socket 权限和客户端收尾，服务端缺少逐连接 I/O deadline。`runHTTP` 异步调用 `Shutdown`，Worker 的监听循环关闭后也不等待已经接入的 handler。目录删除是限时的尽力清理，`cleanupGo` 会忽略执行、改属主及删除错误。[executor.go L492–522](../../executor.go#L492-L522)、[cmd/runner/main.go L45–55](../../cmd/runner/main.go#L45-L55)、[go_executor.go L118–135](../../go_executor.go#L118-L135)
- **非 Linux 平台 fail-closed**。非 Linux 构建提供 subreaper 桩函数，`NewSandboxExecutor` 和 `Ready` 会拒绝该平台。实际执行需要 Linux Worker。[subreaper_other.go L10–14](../../subreaper_other.go#L10-L14)、[executor.go L50–64](../../executor.go#L50-L64)
- **Go 标准库缓存是演进项**。父工作台镜像实测过 `CODEOS_RUNNER_STDLIB_CACHE` 方案。镜像构建时预热只读标准库缓存种子，每个编译工作区用 `os.CopyFS` 复制一份私有可写缓存，保留工作区隔离。在本地 `fmt` 工作负载中，完整 Go 提交的中位耗时由 **7.758 s 降至 0.644 s**，包含缓存复制、执行和结果持久化。每组各 3 次，镜像构建时的预热成本在计时之外。当前独立仓库为保持最小构建基线，`go_executor.go` 和 `Dockerfile` 尚未内置种子。每个工作区使用新建目录下的私有 `GOCACHE`，镜像复制 Go 工具链即可运行。[go_executor.go L25–60](../../go_executor.go#L25-L60)、[Dockerfile L1–27](../../Dockerfile#L1-L27)
