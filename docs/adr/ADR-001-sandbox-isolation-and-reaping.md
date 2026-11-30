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

两个容器共享 socket 卷。`ServeWorker` 将 socket 目录设为 `root:10000`、权限 `0750`，socket 设为 `10001:10000`、权限 `0660`。专用 sandbox UID 无法进入目录连接或移除 socket。[executor.go L473–495](../../executor.go#L473-L495)

`UnixWorkerExecutor.call` 与 `callConn` 把请求期限写入 JSON 信封，用 `DialContext` 拨号，并配置 socket deadline。R01 在同步编码写入前登记 `context.AfterFunc`。当请求 context 结束，回调关闭连接，解除正在等待的写入或读取。写入失败时优先返回已有的 `ctx.Err()`，常规路径保留带上下文的传输错误。退出时停止回调并关闭连接。[executor.go L407–463](../../executor.go#L407-L463)

`handleWorkerConnection` 与 `watchWorkerDisconnect` 在完整解码后创建 Worker 请求 context，监听连接断开，并应用信封中的期限。连接关闭会使监听读取返回，随后触发 Worker 侧取消。若写入中断且 Worker 未收到完整信封，解码错误路径直接结束该连接。[executor.go L512–526](../../executor.go#L512-L526)、[executor.go L563–567](../../executor.go#L563-L567)

### 终止进程组与回收孤儿

[`runWorker`，cmd/runner/main.go L58–71](../../cmd/runner/main.go#L58-L71) 在创建执行器前启用 [`EnableChildSubreaper`，subreaper_linux.go L15–17](../../subreaper_linux.go#L15-L17)，用 `PR_SET_CHILD_SUBREAPER` 让失去直接父进程的后代重新归属 Worker。[`SandboxExecutor.Run` 与 `SandboxExecutor.Submit`，executor.go L87–139](../../executor.go#L87-L139) 共用 `executionMu`，锁覆盖命令执行、后代回收和工作区清理。

- `runCommand` 以 `SysProcAttr{Setpgid: true, Credential: ...}` 启动命令。子进程的 UID/GID 为 `10002:10002`，首领 PID 也是新进程组的 PGID。Python 通过 `pythonWrapper` 设置 `RLIMIT_*`。Go 通过 `goLauncher` 设置 CPU、文件大小、文件描述符、任务数与 core dump 限制，并依靠 Worker cgroup 限制实际内存。[executor.go L173–201](../../executor.go#L173-L201)、[executor.go L333–347](../../executor.go#L333-L347)、[go_executor.go L61–65](../../go_executor.go#L61-L65)
- `runCommand` 在取消、超时或输出越界时调用 `killProcessGroup`，通过 `syscall.Kill(-process.Pid, syscall.SIGKILL)` 终止整组，组信号失败时尝试终止直接子进程。收到 `Cmd.Wait` 的结果后，再发送组信号清理仍存活的组成员。正常退出也走这段收尾。[executor.go L208–227](../../executor.go#L208-L227)、[executor.go L324–331](../../executor.go#L324-L331)
- [`reapProcessGroup`，subreaper_linux.go L19–37](../../subreaper_linux.go#L19-L37) 在有界窗口内调用 `Wait4(-process.Pid, WNOHANG)` 回收已被收养的同组后代。随后 [`terminateSandboxDescendants`，subreaper_linux.go L39–75](../../subreaper_linux.go#L39-L75) 扫描 `/proc`，向仍使用 sandbox UID 的进程发 `SIGKILL`，并通过 `Wait4(-1, WNOHANG)` 回收其余退出状态。这一步也覆盖已脱离原进程组的 sandbox 后代。

### R02 `WaitDelay` 边界修复

`runCommand` 以 `strings.Reader` 提供 stdin，`os/exec` 通过管道复制输入。后代持有读端且复制受阻时，`command.WaitDelay = outputDrainTimeout` 将直接子进程退出后的复制等待限制为 250 ms，使 `Cmd.Wait` 能返回并进入后代清理。[executor.go L34](../../executor.go#L34)、[executor.go L174](../../executor.go#L174)、[executor.go L176](../../executor.go#L176)、[executor.go L208–227](../../executor.go#L208-L227)

取消、命令超时和输出越界优先生成相应结果。随后仅在 `errors.Is(waitErr, exec.ErrWaitDelay)` 且直接子进程成功退出时清除等待错误，保留进程的成功结果和退出码。[executor.go L243–261](../../executor.go#L243-L261)、[executor.go L262–264](../../executor.go#L262-L264)、[executor.go L265–279](../../executor.go#L265-L279)

继承 stdin 的回归测试 `TestWaitDelayWithInheritedStdin` 断言后代仍持有读端时，直接子进程成功退出，且 `Cmd.Wait` 能在测试时限内返回 `exec.ErrWaitDelay`。测试覆盖 `os/exec` 的等待行为。[executor_waitdelay_test.go L13–42](../../executor_waitdelay_test.go#L13-L42)、[executor_waitdelay_test.go L44–67](../../executor_waitdelay_test.go#L44-L67)

### 双流共用 64 KiB 输出预算

[`maxOutputBytes`，runner.go L18–23](../../runner.go#L18-L23) 为 `65_536`。早期版本给 stdout 和 stderr 各分配 64 KiB，混合洪水可让合计留存超过 HTTP 契约。即使 Worker 已生成 `OutputLimitError`，[`Server.run`，runner.go L285–299](../../runner.go#L285-L299) 仍会因两流字节数合计超标返回 HTTP 502 `invalid_executor_output`，覆盖原本可返回给调用方的执行结果。

`executionOutput.read` 与 `executionOutput.append` 让两个管道读者分别累积数据，并通过互斥锁从同一份剩余预算领取字节。首次丢弃字节时关闭 `overflow`，唤醒执行监督逻辑。恰好达到上限时仍可正常返回。[executor.go L289–313](../../executor.go#L289-L313)

`runCommand` 自行持有 stdout/stderr 的管道读端，直接子进程的 `Wait` 不会提前关闭它们。后代清理后，执行器为两个读端另设一个 250 ms 读取窗口。发生越界时，`removeIncompleteUTF8Tail` 移除两条流尾部的不完整 UTF-8 字符前缀，再生成输出结果。[executor.go L182–207](../../executor.go#L182-L207)、[executor.go L228–241](../../executor.go#L228-L241)、[executor.go L315–322](../../executor.go#L315-L322)

[executor_output_test.go L9–42](../../executor_output_test.go#L9-L42) 中，`TestExecutionOutputSharesOneByteBudget` 断言双流合计恰为 65,536 B、流内容未串写且越界通知已发出。`TestExecutionOutputExactLimitAndIncompleteUTF8` 断言满额时保留完整字符且不触发超额，超额后的不完整字符尾部会被移除。

### Go 标准库编译缓存

当前独立仓库的 `Dockerfile` 在镜像构建时使用与 sandbox 编译匹配的参数，将常用标准库包预热到 `/opt/codeos-stdlib-cache`，通过 `chmod -R a-w` 移除所有写权限，再设置 `CODEOS_RUNNER_STDLIB_CACHE=/opt/codeos-stdlib-cache`。[Dockerfile L27–32](../../Dockerfile#L27-L32)

`compileGo` 每次创建新的编译工作区。在配置 `CODEOS_RUNNER_STDLIB_CACHE` 的默认镜像中，编译前调用 `seedGoCache(seed, workspace, os.Chown)`，并将工作区的 `cache` 目录用作 `GOCACHE`。[go_executor.go L70–79](../../go_executor.go#L70-L79)、[go_executor.go L38–39](../../go_executor.go#L38-L39)、[go_executor.go L85](../../go_executor.go#L85)

`seedGoCache` 先用 `os.CopyFS` 复制种子，再用 `filepath.WalkDir` 遍历副本，发现符号链接就报错，对其余条目调用 `chown` 交给 sandbox UID/GID。复制或改属主失败会终止本次编译。[go_executor.go L42–59](../../go_executor.go#L42-L59)

三个离线单测均已通过，改属主调用由注入的函数检查。

- `TestSeedGoCacheCopiesPrivatelyWithoutModifyingSeed` 检查副本可写、改属主参数正确且种子的内容与权限保持原样。[go_executor_test.go L11–84](../../go_executor_test.go#L11-L84)
- `TestSeedGoCachePropagatesMissingSeedError` 检查种子缺失时返回包装了 `os.ErrNotExist` 的复制错误。[go_executor_test.go L86–96](../../go_executor_test.go#L86-L96)
- `TestSeedGoCacheRejectsSymlinksBeforeChown` 检查拒绝符号链接且跳过对该链接的改属主调用。[go_executor_test.go L98–112](../../go_executor_test.go#L98-L112)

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

- **stdin 等待与后代清理**。`WaitDelay` 只约束直接子进程退出后 `Cmd.Wait` 内的管道等待。脱离进程组的后代仍依赖随后的 `terminateSandboxDescendants` 终止并回收。后代清理完成后，stdout/stderr 还有独立的 250 ms 读取窗口。[executor.go L173–176](../../executor.go#L173-L176)、[executor.go L208–236](../../executor.go#L208-L236)、[subreaper_linux.go L39–75](../../subreaper_linux.go#L39-L75)
- **串行与进程身份**。`Wait4(-1)` 和按 UID 扫尾依赖单 Worker 容器内只有一个持锁执行器。首领退出后的数值 PGID 复用，以及从 `/proc` 读取 UID 到按 PID 发信号之间，仍存在进程身份变化的窗口。未来扩大同容器并行度前，需要按作业识别并回收进程集合。[executor.go L87–116](../../executor.go#L87-L116)、[subreaper_linux.go L19–75](../../subreaper_linux.go#L19-L75)
- **两流共用截断标记**。共用的 `limited` 只记录本次命令是否超额。一条流超额时，另一条流自身原有的不完整 UTF-8 尾部也可能被裁掉。若改为逐流标记，还需验证非法 UTF-8 经 Unix JSON 序列化被替换后，响应仍符合 Runner 的字节预算。[executor.go L236–241](../../executor.go#L236-L241)、[executor.go L303–322](../../executor.go#L303-L322)、[runner.go L294–298](../../runner.go#L294-L298)
- **连接、停机与目录回收**。Worker 在解码完整信封前依赖 socket 权限和客户端收尾，服务端缺少逐连接 I/O deadline。`runHTTP` 异步调用 `Shutdown`，Worker 的监听循环关闭后也不等待已经接入的 handler。目录删除是限时的尽力清理，`cleanupGo` 会忽略执行、改属主及删除错误。[executor.go L496–526](../../executor.go#L496-L526)、[cmd/runner/main.go L45–55](../../cmd/runner/main.go#L45-L55)、[go_executor.go L143–160](../../go_executor.go#L143-L160)
- **非 Linux 平台 fail-closed**。非 Linux 构建提供 subreaper 桩函数，`NewSandboxExecutor` 和 `Ready` 会拒绝该平台。实际执行需要 Linux Worker。[subreaper_other.go L10–14](../../subreaper_other.go#L10-L14)、[executor.go L50–64](../../executor.go#L50-L64)
- **Go 缓存复制成本与性能证据**。每次编译复制种子，占用本次工作区的空间和 I/O。父工作台镜像的历史 `fmt` 工作负载中，完整 Go 提交的中位耗时由 **7.758 s 降至 0.644 s**，包括缓存复制、执行和结果持久化。每组各 3 次，镜像构建时的预热成本在计时之外。当前独立仓库已内置种子，私有复制行为已通过离线单测。更新后的 Docker 端到端耗时仍需构建新镜像实测。[Dockerfile L27–32](../../Dockerfile#L27-L32)、[go_executor.go L66–85](../../go_executor.go#L66-L85)、[go_executor_test.go L11–112](../../go_executor_test.go#L11-L112)
