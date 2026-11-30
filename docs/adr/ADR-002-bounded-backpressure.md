# ADR-002 有界背压

## 1. 背景与痛点

一个 Linux Worker 的 CPU、内存和任务数都有固定上限。高峰期无界创建 goroutine，或把等待执行的请求留在无界队列里，会累积请求体、连接、执行上下文和压测期间的尾延迟。资源竞争又会拖慢已经接纳的作业，内存耗尽时还可能触发 OOM kill。HTTP 接入需要尽早给可执行请求一个明确的准入结果，让 Worker 的执行容量保持可预测。

## 2. 备选方案对比

| 方案 | 收益 | 代价与边界 |
| --- | --- | --- |
| 无界并发 | 入口直接移交所有请求 | 并发 fork、编译及 goroutine 数随负载增长，挤占 cgroup 资源并放大尾延迟。 |
| 有界阻塞等待队列 | 数量有限的待执行请求可吸收短峰值 | 排队期间继续持有请求和连接，消耗调用方的超时预算，还要处理超时出队。 |
| 非阻塞单槽 `chan struct{}`，满槽直接返回 503（采用） | 准入成本固定，拒绝时立即向调用方反馈容量状态 | 短峰值也会被拒绝。调度和重试由调用方或上游承担。 |
| 外部消息队列（Redis / RabbitMQ） | 可跨 Worker 调度，并支持异步交付 | 引入存储与运维依赖，还需定义作业认领、超时取消、重投和结果查询语义。 |

## 3. 最终实现细节

### 配置与准入

[`runHTTP`，cmd/runner/main.go L29–45](../../cmd/runner/main.go#L29-L45) 读取 `CODEOS_RUNNER_CAPACITY` 与 `CODEOS_RUNNER_DEADLINE`，默认分别为 `1` 和 `50s`，并将 `UnixWorkerExecutor` 交给 [`New`，runner.go L81–97](../../runner.go#L81-L97)。`New` 校验容量须在 1 至 16，期限须大于零且不超过 60 秒，然后用 `make(chan struct{}, capacity)` 构造 `Server.slots`。当前 Compose 沿用入口默认值。[compose.yml L2–25](../../compose.yml#L2-L25)

[`Server.run` 与 `Server.submit`，runner.go L270–348](../../runner.go#L270-L348) 在校验通过后共享同一准入逻辑。两条路径取得槽位后立即登记 `defer release()`。`Server.submit` 在鉴权后还检查执行器的判题能力。

并发 50 时观测到的 503 P95 **10.50 ms** 覆盖客户端发起请求到收到响应的完整过程。按源码可追踪到以下阶段，实测报告没有逐阶段计时。

1. HTTP 请求解析和路由分发。[runner.go L99–122](../../runner.go#L99-L122)
2. Bearer 鉴权，使用 `subtle.ConstantTimeCompare` 比较 token。[runner.go L167–179](../../runner.go#L167-L179)
3. 校验 `Idempotency-Key` 非空且长度不超过 200 字节。该键用于 HTTP 请求标识。[runner.go L181–188](../../runner.go#L181-L188)
4. 限定请求体大小，解码 JSON，拒绝未知字段与尾随值，并校验语言、源码及输入。判题请求还校验题目信息、用例与验证器。[runner.go L190–235](../../runner.go#L190-L235)
5. [`Server.acquire`，runner.go L237–256](../../runner.go#L237-L256) 用非阻塞 `select` 尝试 `s.slots <- struct{}{}`。满槽且请求未取消时命中 `default`，直接写出 HTTP 503，响应体为 `{"detail":"capacity_exceeded"}`。返回发生在执行器调用之前，因此这条拒绝路径不拨 Unix socket、不启动子进程，也不竞争 `executionMu`。[runner.go L124–126](../../runner.go#L124-L126)、[runner.go L285–292](../../runner.go#L285-L292)

### HTTP 槽位和 Worker 锁的生命周期

准入后，`Server.acquire` 在 HTTP 请求 context 上附加期限。释放时先取消该 context，再从 `Server.slots` 取出令牌。准入阶段识别到请求已取消会返回 HTTP 408 `cancelled`。调度后，[`executionFailure`，runner.go L258–268](../../runner.go#L258-L268) 将已结束的请求 context 映射为 HTTP 504 `execution_cancelled_or_timed_out`，将其他执行器错误映射为 HTTP 503 `executor_failure`。压测只把 `capacity_exceeded` 计入容量拒绝。

[`UnixWorkerExecutor.call` 与 `callConn`，executor.go L403–459](../../executor.go#L403-L459) 拨号、传递期限、写入请求并读取响应。Stage 1 审计 R01 确认，对端未读取时，同步 JSON 写入可能阻塞在取消分支之前，使 HTTP 槽位拖到 socket deadline 才归还。修复后，`callConn` 在写入前登记 `context.AfterFunc`。取消会关闭连接，阻塞写入返回并传递 context 错误，HTTP handler 随即退出并执行 `defer release()`。

Worker 通过 [`SandboxExecutor.executionMu`，executor.go L41–48](../../executor.go#L41-L48) 序列化整个执行及清理过程。Unix 连接关闭后，Runner 可以先归还 HTTP 槽位，Worker 仍持锁完成进程清理。新获准的请求若此时到达 Worker，会等锁交接，取得锁后再检查 `ctx.Err()`。这一顺序允许两端独立收尾，并保留按专用 UID 清理后代的串行前提。[`SandboxExecutor.Run` 与 `SandboxExecutor.Submit`，executor.go L87–139](../../executor.go#L87-L139)

## 4. 实测证据

采用 [README 的单 Worker Docker Compose 环境](../../README.md#关键实测)，用小型 Python 工作负载验证同一入口的成功与容量拒绝路径。并发梯度为 1 / 4 / 10 / 20 / 50，合计 **2,040** 个请求。每档 3 次、每次 8 个同步发车批次。吞吐的分母是各批次从放行到全部收到响应的耗时之和。

| 并发 50 的响应 | 请求数 | P50 / P95 / P99 | 吞吐 |
| --- | ---: | --- | ---: |
| 所有响应 | 1,200 | 6.70 / 11.17 / 47.41 ms | 1,012.22 RPS |
| 成功执行 | 24 | 47.51 / 51.30 / 53.99 ms | 20.24 次/s |
| HTTP 503 `capacity_exceeded` | 1,176 | 6.65 / 10.50 / 13.22 ms | — |

成功样本包含 HTTP 准入、Unix 往返、Worker 执行和清理。总响应吞吐含 98% 的快速拒绝。Runner 与 Worker 压测前后的空闲 goroutine 计数均为 **5 → 5**，样本中未见持续增长。并发 50 档采样峰值进程 RSS 分别为 **18.95 MiB / 31.02 MiB**。

R01 的阻塞写入由 [`TestUnixWorkerCallCancelsBlockedWrite`，executor_cancel_test.go L23–59](../../executor_cancel_test.go#L23-L59) 单独覆盖。测试在对端不读、发送方已进入 `Write` 时取消，断言得到 `context.Canceled` 且对端观察到 EOF。历史负载与取消样本衡量的是单槽准入和运行期断开，写入期测试提供独立证据。

## 5. 代价、剩余风险与演进边界

单机单槽适合资源预算固定的低配宿主。请求在槽位前完成 Bearer 鉴权和有大小上限的 JSON 解析，因此满槽仍有 HTTP 接入成本。Worker 的 `sync.Mutex.Lock` 本身不响应取消，等待交接的 handler 仍会等到取得锁才检查 context。

增大 `CODEOS_RUNNER_CAPACITY` 只会允许更多 HTTP 请求转发到同一 Worker，`executionMu` 仍串行执行，额外请求可能在那里等待。若再放开同容器内的执行并发，`terminateSandboxDescendants` 的 UID 扫尾和 `Wait4(-1)` 将失去单作业前提。横向扩容需要多 Worker 池和调度层，把准入与各独立 Worker 的容量关联，保留作业清理边界。[ADR-001 的回收边界](ADR-001-sandbox-isolation-and-reaping.md#5-代价剩余风险与演进边界)
