# 从一次双流洪水 HTTP 502 说起：用 Go、Unix Socket 与 Linux Subreaper 构建断网代码沙箱

## 1. 引子：一个反直觉的 HTTP 502

故障现场很简单。一段 Python 循环交替向标准输出写入一块 ASCII 文本，再向标准错误写入一块。程序无需网络，也无需创建额外进程。它只是持续产生输出，直到沙箱介入。按运行接口的约定，这次请求应收到 HTTP 200，响应里 `result.ok` 为 `false`，错误类型是 `OutputLimitError`。基线压测的三轮请求却全部收到了 HTTP 502，`detail` 为 `invalid_executor_output`。几乎同样的执行过程，在响应跨过 Worker 和 HTTP 入口的边界后变了性质。[README 实测记录](../../README.md#关键实测) · [ADR-001 实测证据](../adr/ADR-001-sandbox-isolation-and-reaping.md#4-实测证据)

502 的产生位置在 `Server.run`。它调用执行器，处理请求取消和执行器返回的 Go error，随后校验 `RunResult`。HTTP 接受执行结果的条件包括 `len(result.Stdout)+len(result.Stderr) <= 65_536`，以及两条字符串均为有效 UTF-8。这里的 `len` 数字节。校验在序列化 HTTP 成功响应之前完成，执行结果里已有的业务错误也得通过。两个输出字段合计超长时，入口直接返回 502，调用方看不到 Worker 已经填好的 `OutputLimitError`。[输出上限定义](../../runner.go#L18-L23) · [运行接口的响应校验](../../runner.go#L270-L300)

旧版的两个管道读者各自按 64 KiB 截断。任何一路读到超出自身预算的字节，都可以唤醒监督者终止进程。交替写入刚好暴露了这个计量单位的错位。一条流用完了自己的额度，另一条流在此之前也可能保留了大量数据。停止进程可以阻止接下来继续写，却无法改变已经留在两个缓冲区里的字节数。两条流各自都在局部上限以内，拼成一个 `RunResult` 时却越过了入口的总上限。只测 stdout 的用例很难区分这两种预算，因为 stderr 为空时，两种算法会得出同一个结果。[ADR-001 的旧版根因与新契约](../adr/ADR-001-sandbox-isolation-and-reaping.md#双流共用-64-kib-输出预算)

这次修复保留了 HTTP 层的校验，把字节分配提前到 Worker 捕获输出时。执行器要交付的除了一个合理的错误类型，还有一份满足契约的错误结果。围绕这份结果，整个调用链还有三件事要做完。提交代码只能触及给它划定的权限和资源，停止执行后要收回进程和描述符，过载或断连时要把执行机会尽快还回去。故障注入因此同时检查响应和后续请求，避免只修响应码而遗漏执行残留。[输出监督与收尾](../../executor.go#L203-L264) · [ADR-001 实测证据](../adr/ADR-001-sandbox-isolation-and-reaping.md#4-实测证据)

## 2. 第一道防线：双容器权限拆分与断网只读边界

```mermaid
flowchart TD
    Client["调用方"]
    Runner["runner (10001:10000)<br/>Bearer 鉴权与 HTTP 准入"]
    Socket["共享卷 /run/codeos-runner/worker.sock<br/>目录 0750 / Socket 0660"]
    Worker["worker (0:0)<br/>network_mode: none<br/>read_only: true"]
    Child["沙箱进程组 (10002:10002)<br/>Python / Go"]

    Client -->|"宿主机回环地址上的 HTTP"| Runner
    Runner -->|"通过 Unix Socket 发送 JSON"| Socket
    Socket -->|"Worker 监听"| Worker
    Worker -->|"切换凭据后启动"| Child
```

`runner` 负责处理 HTTP、校验 Bearer token 和决定是否接纳请求。Compose 让它以 `10001:10000` 运行，并只把 HTTP 端口发布到宿主机回环地址。它的根文件系统只读，全部 Linux capabilities 被移除，并启用了 `no-new-privileges:true`。`CODELAB_JUDGE_TOKEN` 在 Compose 中仅传给 Runner。进入 Worker 的 JSON 信封携带执行相关字段及请求期限，令牌留在负责 HTTP 鉴权的一侧。[Runner 配置](../../compose.yml#L2-L31) · [Bearer 鉴权](../../runner.go#L167-L179) · [Worker 信封与调用](../../executor.go#L350-L376)

`worker` 需要能启动低权限的程序、清理工作区以及终止进程。因此由 `0:0` 的监督进程操作，先 `cap_drop: ["ALL"]`，再以 `cap_add: ["CHOWN", "KILL", "SETGID", "SETUID"]` 只加回改属主、发信号和切换执行凭据所需的能力。提交的代码以 `10002:10002` 运行。根文件系统的 `read_only: true` 保护镜像内容，`/tmp` 的限额 tmpfs 提供写入空间，挂载选项允许在其中执行 Go 编译生成的程序。网络用 `network_mode: none` 隔离，Worker 仍可通过两个容器共同挂载的卷接收 Unix Socket 请求。Socket 是文件系统中的通信端点，这条路径无需给 Worker 配置可出站的网络。[Worker 配置](../../compose.yml#L33-L56) · [执行凭据](../../executor.go#L167-L195) · [Go 二进制的运行入口](../../go_executor.go#L101-L111)

共享卷还要同时完成授权和隔离。Worker 启动时，`ServeWorker` 把目录设为 `root:10000`、模式 `0750`，把 socket 设为 `10001:10000`、模式 `0660`。Runner 可以进入目录并连接 socket，组权限在目录上只有读取和搜索，不能移除目录中的条目。沙箱 UID/GID 与两者都不同，连搜索这个目录的权限也没有。目录和 socket 的位分别约束能否抵达路径、能否连接端点。只盯着 socket 本身的模式，会遗漏由上级目录决定的删除权限。[Socket 创建与授权](../../executor.go#L465-L495)

Compose 的 `cpus: 1.0`、`mem_limit: 768m`、`pids_limit: 64` 在报告的 cgroup v2 环境中对应 **1 CPU / 768 MiB / 64 tasks**。它们限制的是整个 Worker，监督进程、语言运行时及其线程和子进程都在这笔账里。Python 包装器另设 CPU、地址空间、文件描述符、文件大小、进程数等 `RLIMIT_*`。Go 启动器也设置 CPU、文件大小、描述符、任务数和 core dump 限制，实际内存由 Worker cgroup 约束。故障注入里，TCP、HTTP、DNS 出站探针三轮均被阻断，根文件系统写入三轮均得到 `EROFS`，工作区临时文件仍可读写。PID 压力三轮都触达 64 tasks 并收到 `EAGAIN`。加上双流洪水，四类故障后的就绪检查和正常执行检查合计 12/12 通过，期间 Worker 没有 OOM kill 或重启。[资源配置](../../compose.yml#L41-L52) · [Python 资源限制](../../executor.go#L333-L347) · [Go 启动器](../../go_executor.go#L61-L65) · [README 实测记录](../../README.md#关键实测)

## 3. 第二道防线：为什么 `cmd.Process.Kill()` 杀不干净？从 `Setpgid` 到 `PR_SET_CHILD_SUBREAPER`

超时与取消实验使用三代沙箱进程。提交程序启动子进程，子进程再启动孙进程，最后一代忽略 `SIGTERM`。监测先确认三代进程在同一个 PGID，再等待命令超时，或主动取消客户端请求。进程树告诉我们谁是谁的父进程，PGID 则告诉内核一次信号要发给哪一组。给直接子进程调用 `Process.Kill()` 只向那个 PID 发信号。直接子进程一旦退出，仍在运行的后代会被重新托管，继续占用任务配额，也可能继续持有管道描述符。仅确认直接子进程退出，这两类占用都还可能存在。[ADR-001 进程组清理](../adr/ADR-001-sandbox-isolation-and-reaping.md#终止进程组与回收孤儿) · [ADR-001 实测证据](../adr/ADR-001-sandbox-isolation-and-reaping.md#4-实测证据)

清理从命令启动前开始。`runCommand` 设置 `Setpgid: true`，为命令创建独立进程组，首领 PID 同时是 PGID。在 Worker 启动时，`EnableChildSubreaper` 已用 `prctl(PR_SET_CHILD_SUBREAPER, 1, ...)` 将监督进程标为 subreaper。后代失去直接父进程时，最近还存活的 subreaper 祖先进程可以收养它们。这样，Worker 除了能向同组进程发信号，还能对被收养的后代执行 `Wait4`，取走它们的退出状态。终止活进程和回收已经退出的进程是两次不同的内核操作。后者未完成时，退出的任务仍可能以僵尸状态留在进程表里。[Worker 初始化](../../cmd/runner/main.go#L58-L72) · [Linux subreaper](../../subreaper_linux.go#L15-L37) · [Setpgid 配置](../../executor.go#L173-L181)

收尾的顺序也有讲究。监督者在收到命令超时、请求取消或输出越界通知时，调用 `killProcessGroup`，用 `syscall.Kill(-process.Pid, syscall.SIGKILL)` 向进程组广播。负 PID 在这里指进程组，`SIGKILL` 也无需等孙进程配合处理 `SIGTERM`。组信号失败时再尝试杀直接子进程。等到 `Cmd.Wait` 的结果后，监督者再发一次组信号，正常退出同样走这一步。这样，首领已经退出、组内仍有人存活时，也有机会清理余下成员。[等待和终止顺序](../../executor.go#L208-L227) · [组信号实现](../../executor.go#L324-L331)

接下来，`reapProcessGroup` 用 `Wait4(-pgid, WNOHANG)` 在有界窗口内收取同组子进程的退出状态，直到没有可等待的同组子进程或窗口耗尽。之后 `terminateSandboxDescendants` 扫描 `/proc`，读取进程状态中的真实 UID，对仍使用 sandbox UID 的进程发 `SIGKILL`，并用 `Wait4(-1, WNOHANG)` 回收其余退出状态。进程组之外仍留在该 UID 下的后代也在扫尾范围内。这一轮有 500 ms 的截止条件，代码以扫描和回收尽力收尾。它之所以可以用 UID 识别这批任务，是因为 `Run` 和 `Submit` 共用 `executionMu`，同一 Worker 在清理期间仍由当前请求持有执行锁。[Linux 回收与扫尾](../../subreaper_linux.go#L19-L75) · [执行锁覆盖范围](../../executor.go#L87-L139)

R02 抓到的是一个进入扫尾之前的等待环。代码用 `strings.NewReader(stdin)` 给 `Cmd.Stdin` 提供输入，`os/exec` 因此需要经管道复制。如果数据尚未写完、后代继承着 stdin 读端却一直不读，直接子进程即使成功退出，`Cmd.Wait` 也可能继续等复制协程。此时清理函数还排在 `Wait` 之后，而让复制结束的那个读端恰好握在待清理的后代手上。把 `command.WaitDelay` 设为 `outputDrainTimeout`，给直接子进程退出后的复制等待设定了 250 ms 的上限。获得 `Wait` 结果后，监督者才能继续按组和 UID 回收。结果分类先处理已选中的取消或超时分支，再处理已发现的输出越界。只有在直接子进程确实成功退出时，才把 `exec.ErrWaitDelay` 从最终结果中清掉，保留成功状态与退出码。[R02 设计记录](../adr/ADR-001-sandbox-isolation-and-reaping.md#r02-waitdelay-边界修复) · [等待错误归类](../../executor.go#L243-L279)

继承 stdin 的回归测试用专门的子进程留住读端，让足量输入压住复制路径，然后断言直接子进程成功退出且 `Wait` 返回 `exec.ErrWaitDelay`。Docker 实验提供另一种证据。超时和主动取消各做五次，共 10/10 通过，结束后采样里 sandbox UID 的进程数和容器僵尸数均为零，后续正常请求 10/10 成功。主动取消到客户端返回的中位数是 0.060 ms，从取消到首次采样看到进程清零的中位数是 25.17 ms。后一个数字受约 25 ms 的 `/proc` 采样间隔影响，描述的是观测时刻。客户端先拿到取消结果、Worker 随后收尾，在这个模型里是正常的。[stdin 回归测试](../../executor_waitdelay_test.go#L13-L67) · [README 实测记录](../../README.md#关键实测)

## 4. 第三道防线：双流共享 64 KiB 预算与 UTF-8 截断对齐

Python 包装器里的 `RLIMIT_FSIZE` 和 HTTP 输出上限碰巧使用了同一个常量，但两者约束的对象不同。文件大小限制管普通文件的写入，标准输出和标准错误在这里都接到管道，累计留存要由读者计量。HTTP 检查的也是解码后的两个字符串字段之和，外层 JSON 的字段名、引号和转义还有自己的传输开销。把预算放到 Worker 的管道读者，一方面能在超额时尽快中止执行，另一方面让生成的结果直接符合这条字段级契约。[Python 包装器](../../executor.go#L333-L347) · [输出捕获与监督](../../executor.go#L182-L222) · [HTTP 响应校验](../../runner.go#L294-L299)

共享预算的核心在 `executionOutput.read` 和 `executionOutput.append`，加上状态定义约三十行。两个 reader 仍独立读取，各持有自己的流缓冲，所以 stdout 与 stderr 会按原来的字段返回。共享状态由同一把 mutex 保护，保存 `remaining`、`limited` 和 `overflow`。初始预算是 `maxOutputBytes`。每次读到数据，即使同一次 `Read` 还返回了结束错误，也先把读到的前缀交给 `append`，再决定是否结束读取。[初始化与管道读者](../../executor.go#L203-L207) · [约三十行的共享预算实现](../../executor.go#L282-L313)

预算的更新可以写成两步。先在锁内计算 `kept := min(len(chunk), output.remaining)`，再把 `kept` 从余额中扣除，只把这段前缀追加到对应输出流。每一笔扣款与追加在同一临界区完成，两条流的总留存由这个不变量约束。两个 reader 谁先拿到锁，就先从余额里取字节，两流各占多少取决于实际读到数据的顺序和调度。实现保留每条流自身的先后顺序，也保留 stdout 和 stderr 的区别。接口承诺的是合计上限，调用方如果需要还原跨流时间顺序，现有这两个字符串字段没有携带那份信息。[共享扣减与独立结果](../../executor.go#L289-L313) · [HTTP 输出契约](../../runner.go#L294-L299)

余额恰好变成零时，已经读到的字节全部保留，命令可以成功结束。只有出现第一个无法保留的字节时，`append` 才设置 `limited` 并关闭 `overflow`。关闭 channel 可以让监督者观察到持续有效的越界状态，读者无需等监督者接收，互斥锁也保证只关闭一次。监督者若先收到越界通知，就立刻走组终止路径。若命令已经退出、`select` 先收到的是 `Wait` 结果，收尾之后依然会读取 `output.limited`，管道里最后一块数据带来的越界判定仍可进入结果。监督信号解决何时停止执行，最终状态决定怎样呈现结果。[预算耗尽与越界通知](../../executor.go#L303-L313) · [监督与结果分类](../../executor.go#L208-L264)

能否看见最后一块数据，取决于读端归谁管理。旧实现使用 `StdoutPipe` 和 `StderrPipe`，`Cmd.Wait` 可以在读者消费完缓冲数据前关闭它管理的管道。当前代码显式创建两个 `os.Pipe`，只把写端交给命令，启动后立即关闭 Worker 持有的写端副本。读端由执行器持有，读者照常读，与等待命令退出并行。通过分别持有输出读端和 `Cmd.Wait`，程序退出后仍有机会读完内核管道中已排队的字节。Worker 完成后代清理后，给两个读端设置同一个 250 ms 的读取截止时刻，设置失败就关闭对应读端，再收齐两个结果。即使某个残留写端让读者等不到 EOF，排空过程也有上限。这里的 250 ms 从后代清理之后开始计时，R02 的 `WaitDelay` 则约束 `Cmd.Wait` 内部的 stdin 复制等待。[管道所有权与启动](../../executor.go#L173-L209) · [清理后的排空窗口](../../executor.go#L223-L241) · [ADR-001 对两个窗口的说明](../adr/ADR-001-sandbox-isolation-and-reaping.md#5-代价剩余风险与演进边界)

共享预算按字节切割，最后一次追加可能留下半个 UTF-8 字符。发生越界后，`removeIncompleteUTF8Tail` 在两条流末端检查可能的字符起始字节，通过 `utf8.RuneStart` 和 `utf8.FullRune` 找到末尾未完成的前缀，把它从留存中移除。单测里的 `é文` 只分到三个字节，前两个字节组成完整的 `é`，第三个是 `文` 的开头，最终只返回 `é`。另一个用例把刚好三个字节的 `中` 完整保留，并确认没有触发越界。这个裁剪只处理末尾的不完整字符前缀，共享的 `limited` 为真时两流都执行裁剪。对于原始输出中的其他非法 UTF-8，Unix JSON 序列化的替换行为仍可能影响入口看到的字节数，HTTP 层因此继续检查其收到的结果。[尾部裁剪](../../executor.go#L236-L241) · [UTF-8 前缀检测](../../executor.go#L315-L322) · [边界单测](../../executor_output_test.go#L30-L42) · [ADR-001 对编码边界的说明](../adr/ADR-001-sandbox-isolation-and-reaping.md#5-代价剩余风险与演进边界)

还有一条单测让两个 reader 分别读取 40 KiB 的不同字符，断言合计恰为 65,536 B、两路内容没有串写，并确认越界通知已发出。混合洪水的 HTTP 对照则验证调用方真正收到的结果。基线三轮是 3/3 个 502，修复后为 **0/3**。修复后的三轮都返回 HTTP 200 与 `OutputLimitError`，两流每次合计留存 65,536 B。样本写的是 ASCII，因此无需为字符边界扣掉尾部字节。用约三十行共享预算代码对齐生产端和入口，手动管理管道则让收尾得到稳定的读取边界，两部分分别修复了计量和生命周期。[双流单测](../../executor_output_test.go#L9-L28) · [README 实测记录](../../README.md#关键实测)

## 5. 第四道防线：非阻塞单槽背压与写入期取消穿透（R01 实录）

```mermaid
sequenceDiagram
    participant C as 调用方
    participant R as Runner
    participant U as Unix客户端
    participant W as Worker

    C->>R: 发起执行请求
    R->>R: 鉴权并校验请求体
    alt 槽位已满
        R-->>C: "HTTP 503 capacity_exceeded"
    else 取得执行槽位
        R->>U: 下发带期限的执行请求
        U->>U: 拨号并登记取消回调
        alt 写入阻塞时调用方取消
            C-->>R: 断开请求
            R-->>U: 取消请求上下文
            U->>U: 关闭连接并解除写入阻塞
            U-->>R: 返回上下文错误
            R->>R: 归还执行槽位
        else Worker完整解码信封
            U->>W: 交付请求
            W->>W: 监听断连并持锁执行
            alt 执行期间请求结束
                R-->>U: 取消请求上下文
                U-->>W: 关闭连接
                U-->>R: 返回上下文错误
                R->>R: 归还执行槽位
                W->>W: 取消执行并持锁清理
            else 请求仍在有效期内
                W->>W: 完成执行与清理
                W-->>U: 返回执行结果
                U-->>R: 交付结果
                R-->>C: 返回响应
                R->>R: 归还执行槽位
            end
        end
    end
```

默认启动配置把 `Server.slots` 建成容量为一的 `chan struct{}`。运行和判题路径先完成 Bearer 鉴权、请求标识校验和带大小上限的 JSON 解析，再进入同一个 `Server.acquire`。入口用 `select` 尝试往槽里放一个令牌，同时检查请求取消。满槽且请求仍有效时，`default` 立即返回 HTTP 503 `capacity_exceeded`，因此这条请求到此为止，无需拨 socket、启动命令或在 Worker 等锁。抢到槽位之后才给请求 context 附加执行期限，并登记 `defer release()`，退出时先取消该 context，再归还令牌。单槽约束的是进入执行路径的 HTTP 请求，槽前的鉴权、解析和校验仍有开销。[默认容量与期限](../../cmd/runner/main.go#L29-L45) · [槽位定义](../../runner.go#L81-L97) · [准入及两个调用入口](../../runner.go#L237-L348)

梯度压测用了并发 1、4、10、20、50，共 2,040 个请求。每档三次，每次八个同步发车批次。并发 50 时，1,200 个请求里有 1,176 个收到容量 503，拒绝 P95 为 **10.50 ms**。这是从客户端发起请求到接收响应的时延，包含槽前的 HTTP 处理。该档有 24 个成功执行，成功吞吐是 **20.24 次/s**。总响应吞吐 **1,012.22 RPS** 把快速拒绝也算在内。吞吐的分母取各批次从放行到全部收到响应的耗时之和。Runner 和 Worker 在压测前后的空闲 goroutine 计数各为 **5 → 5**，这轮采样没有看到压测结束后仍持续增长的 goroutine 数。采样来自带 `evidence` build tag 的测量镜像。整组数据对应 Docker Linux 内发起的请求、小型 Python 样本和一个受限的 Worker，读吞吐数字时应保留这三个条件。[ADR-002 的压测口径和分位数](../adr/ADR-002-bounded-backpressure.md#4-实测证据) · [README 实测环境](../../README.md#关键实测)

R01 是代码审计发现的另一条阻塞路径。`UnixWorkerExecutor.call` 用 `DialContext` 建连，把请求期限带入 JSON 信封，再进入 `callConn`。拨号可取消，连接也有 deadline，但发送请求是同步的 `json.NewEncoder(connection).Encode(envelope)`。对端暂时不读时，发送可能卡在底层 `Write`。旧路径的取消 `select` 排在写入之后，程序根本还没走到那里。于是客户端已经取消，写入仍可能拖到 socket deadline 才返回，负责归还槽位的 HTTP handler 也无法提前退出。[ADR-002 的 R01 记录](../adr/ADR-002-bounded-backpressure.md#http-槽位和-worker-锁的生命周期) · [当前拨号和收发实现](../../executor.go#L407-L463)

现在 `callConn` 在编码前用 `context.AfterFunc` 登记关闭连接的回调。取消让回调关闭连接，将阻塞的 `Write` 唤醒。编码返回错误时先检查 `ctx.Err()`，已有取消或超时原因就把它返回，否则保留包装后的传输错误。读响应期间，关闭连接也会唤醒读取，函数退出时则停止回调并关闭连接。回归测试用 `net.Pipe` 让对端不读，等发送方进入 `Write` 再取消，断言得到 `context.Canceled`，随后对端读到 EOF。另一用例保留非取消写入错误。两个断言把写入期取消与正常传输失败区分开，压测里的运行期取消另有自己的证据。[取消回调及错误返回](../../executor.go#L423-L463) · [R01 回归测试](../../executor_cancel_test.go#L23-L72)

在 Worker 一侧，`handleWorkerConnection` 完整解码后才创建请求 context，启动 `watchWorkerDisconnect`，并应用信封中的期限。解码未完成就断开时，解码出错直接返回。完整请求进入执行后，监听读返回会触发 Worker 的取消。Runner 可以先释放 HTTP 槽位，Worker 仍持锁清理进程和工作区。若新请求此时已到达，会等待锁交接，取得锁后再检查自己的 context。对还在连接上的调用方，命令自身超时可作为 HTTP 200 中的 `TimeoutError` 交付。Runner 已派发的请求若自身 context 到期，则走 HTTP 504 `execution_cancelled_or_timed_out` 分支，主动断开的客户端可能已经收不到响应。[Worker 解码、执行和断连监听](../../executor.go#L512-L567) · [Worker 锁内的取消检查](../../executor.go#L87-L116) · [HTTP 错误映射](../../runner.go#L258-L268)

## 6. Go 编译提速与工程边界反思

Go 的首次编译往往得为标准库构建缓存。每次提交使用独立工作区，这份工作原本可能反复做。镜像构建时的 `Dockerfile` 用 `GOENV=off`、`GOWORK=off`、`GO111MODULE=off` 和 `CGO_ENABLED=0`，配合 `go build -p=1 -trimpath` 预热 `fmt`、`bufio`、`encoding/json` 等常用包。预热目录通过 `chmod -R a-w` 设为只读，环境变量 `CODEOS_RUNNER_STDLIB_CACHE` 指向它。运行时的编译参数与种子对齐，并将 `GOPROXY`、`GOSUMDB` 设为 `off`。可复用部分在造镜像时生成，每次执行仍拥有私有的可写缓存。[Dockerfile 的种子构建](../../Dockerfile#L25-L32) · [Go 编译环境](../../go_executor.go#L38-L39) · [Go 编译命令](../../go_executor.go#L66-L85)

`compileGo` 创建工作区后，调用 `seedGoCache`。函数用 `os.CopyFS` 把种子放进工作区的 `cache`，遍历副本时拒绝符号链接，对其余条目执行 `chown`，交给沙箱 UID/GID。这让 Go 工具链能在自己的 `GOCACHE` 继续写入，写入只影响本次工作区。复制或改属主失败都会向本次编译返回错误。离线单测用注入的改属主函数检查每个条目分配到了正确的 UID/GID，也验证了副本可独立修改、种子缺失会报错、遇到符号链接会拒绝且不对它改属主。[种子复制与改属主](../../go_executor.go#L42-L59) · [缓存单测](../../go_executor_test.go#L11-L112)

ADR 记录过一组父工作台的历史数据。使用 `fmt` 的完整 Go 提交，中位耗时从 **7.758 s 降到 0.644 s**，每组各三次。这里测量的是从提交到结果持久化的整条路径，包含缓存复制和执行，镜像构建期预热在计时之外。当前独立仓库内置了种子，并用单测验证私有复制。它的新版 Docker 端到端耗时仍需构建新镜像另测。每次复制也会花费工作区容量与 I/O，负载换成不同标准库包组合后，复制成本和编译收益需要一起测量。[ADR-001 的 Go 缓存历史测量](../adr/ADR-001-sandbox-isolation-and-reaping.md#5-代价剩余风险与演进边界)

单机串行设计让执行生命周期有清晰的归属。把 HTTP 容量调大，更多请求只会在同一 Worker 争用 `executionMu`。倘若再允许同容器并行执行，按 UID 发信号可能波及另一作业，`Wait4(-1)` 也可能收走另一执行流程要等待的子进程状态。当前实现在首领退出后仍使用数值 PGID，扫描 `/proc` 到按 PID 发信号之间也存在身份变化窗口。与现有回收方式兼容的扩容方向是调度到多个独立 Worker，以各自空闲槽位作为准入依据，每个 Worker 保持串行的清理边界。如果未来走向同 Worker 多作业，首先得有可区分、可回收的作业级进程归属，然后才能放开并行。[ADR-001 的进程身份与清理边界](../adr/ADR-001-sandbox-isolation-and-reaping.md#5-代价剩余风险与演进边界) · [ADR-002 的扩容边界](../adr/ADR-002-bounded-backpressure.md#5-代价剩余风险与演进边界)

## 7. 如何 3 分钟本地一键复现全部实验

从仓库根目录开始。启动和验证各是一组可直接复制的命令。实际耗时取决于镜像拉取、构建缓存和宿主机资源，尤其是第一次构建。Compose 使用 Linux 容器，宿主机需要 Docker Engine、Compose 和 Python 3。先生成本地令牌，再起服务，观察就绪接口并运行 smoke test。默认宿主机端口是 18033，以下命令显式设置它，让 Compose 和 smoke test 使用同一个端口。[README 快速启动](../../README.md#quick-startdocker-compose) · [Compose 端口配置](../../compose.yml#L12-L19)

```bash
export CODELAB_JUDGE_TOKEN="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"
export CODEOS_RUNTIME_PORT=18033
docker compose up -d --build --wait
curl -fsS http://127.0.0.1:18033/internal/judge/ready
python3 examples/smoke.py
```

就绪接口应返回 `{"status":"ready"}`。Smoke test 会检查未鉴权执行返回 HTTP 401、Python 运行输出 `42`，以及 Go 判题的通过和失败分支。需要停止这组服务时，可以在这个本地实验项目中执行 `docker compose down -v`，同时移除 socket 卷。用 Go 1.26.6 或更新版本，在支持 race detector 的环境运行以下测试，直接检查共享输出预算、阻塞写入取消、stdin 等待和标准库缓存复制等逻辑。[Smoke test](../../examples/smoke.py) · [本地单测说明](../../README.md#本地单测)

```bash
go test -race -v ./...
```

完整的故障注入和压测依赖 README 所列的证据脚本及配套测量文件，运行前需要一并取得。脚本在独立 Compose 项目中构建测量镜像并分配端口，执行命令超时与主动取消、四类隔离注入、梯度背压、Python/Go smoke test 以及 Linux race 和 vet 检查。输出目录保留逐请求耗时、`/proc` 与 cgroup 采样、空闲 goroutine 计数和检查日志。脚本退出时清理实验容器与 socket 卷。[README 证据复现命令](../../README.md#一键复现实测证据)

```bash
./scripts/reproduce_evidence.sh after /tmp/codeos-runtime-evidence
```

要对照旧版，保留当前测量工具，把 README 标出的基线提交作为最后一个参数。基线的已知缺陷会使混合输出检查返回非零退出码。比对时先看两轮的 HTTP 状态、业务错误和 stdout/stderr 合计字节数，再看后续就绪和执行是否恢复。这样能同时检查错误响应有没有正确跨层交付、下一次执行还能不能开始。历史 Go 缓存耗时来自前一节所述的完整提交测量，当前脚本的 Go smoke test 用于核对运行和判题路径。[README 基线命令](../../README.md#一键复现实测证据) · [ADR-001 的实验范围](../adr/ADR-001-sandbox-isolation-and-reaping.md#4-实测证据)

```bash
./scripts/reproduce_evidence.sh before /tmp/codeos-runtime-evidence 4f06bae009eb36e49972f3fdb82c5b9853d03591
```
