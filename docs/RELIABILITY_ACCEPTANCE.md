# 可靠性修复、发布与验收边界

更新日期：2026-10-29。本文记录三类可靠性问题及后续 ReAct/Harness 发布。**当前界面小修运行提交 `bc2526182534d77c3df3d8784593cfe2b399e57f` 已于 11:20:45 Asia/Shanghai Live，36 项只读及浏览器复验通过。** ReAct 后端基线 `145d5c7` 于 11:03:03 Live，31 项只读及 38 项真实模型检查通过，容量和模型证据仍绑定该基线。 下文原有 ee1806c 的本地与 31/27 项发布检查保留为历史，新版本另列，不以旧通过替代。版本见 [VERIFICATION.md](VERIFICATION.md)，源码关系见 [REPOSITORY_HANDOFF.md](REPOSITORY_HANDOFF.md)。

本地规则测试和只读核验没有模型调用；最新 ReAct/Harness 合成任务实际调用 DeepSeek 5 次、7,198 token，前次 ee1806c 为 6 次、5,238 token，分别按量计费、金额未知。新增托管费为 0，没有迁移真实数据或提交研究员评分/批准。免费服务不因修复通过就具备生产 SLA；10 人、最多 2 项研究执行、免费托管和不给现有 owner 增加管理员权限等约束保持不变。

## 三类问题与修复边界

| 问题 | 已确认的缺口 | 本地修复 | 可证明的边界 |
|---|---|---|---|
| Java 慢下游占满请求线程 | 免费进程配置只有 8 个 Tomcat 请求线程；同步等待 Python 的代理请求可能占满它们，让健康请求也等待。每个请求有超时仍不足以隔离这种瞬时饱和 | 增加 6 个非阻塞代理准入槽。满额立即返回 `503 gateway_busy` 和 `Retry-After: 2`，在读取请求体、转发前拒绝；成功、校验失败、网络失败和线程中断均释放槽。`/health` 不占代理槽 | 6 是 HTTP 代理请求数，不是研究执行数；研究仍最多 2 并发。测试证明所构造的慢下游饱和时健康请求可响应，不能证明任意流量下健康永远可用；Java health 本身也不等于模型、数据库或研究任务健康 |
| 字节合法的资料放大为大量检索块 | 上传大小上限不限制段落数；大量短段落可放大为大量字典及词频表。只取前若干块会改变 BM25 语料并可能隐藏尾部版本冲突或篡改 | 完整校验原快照哈希及公司/PIT/版本关系后，对全部有效语料流式计数，最多 4,000 块；第 4,001 块触发固定码 `RETRIEVAL_CHUNK_LIMIT_EXCEEDED`。门禁在可选类型和查询过滤前执行；图边界复查不可变快照，不信任自定义 loader 的预算标志 | 超限明确阻断并在模型规划前停止，保留财务结果、完整原始来源快照和已有版本冲突；不截断后续来源来制造成功。用户需明确缩小范围后新建任务。这是资源上限，不是 4,000 块以内均可得到完整语义结论 |
| 研究准备或数据库等待无法及时结束 | 只限制图调用不能覆盖检查点连接、准备和保存等阶段。取消 Python 等待也不一定终止后台 SQL 线程；续租若没有绝对上限，卡住的执行可能长期占槽 | 已领取任务从准备、图执行到持久化及会话退出统一纳入默认 360 秒运行预算；续租不超过绝对期限。增加 PostgreSQL 驱动、服务器及连接池的有界等待；超时或不配合取消时执行器转为 unhealthy，不继续领任务；租约和事务提交前再次 fencing | 360 秒是执行预算，不是排队、冷启动和清理结束的全链路 SLA；取消和故障记录还有有界宽限。旧执行者即使晚到，也不能提交越期结果。已经发出的外部模型请求可能仍计费，不承诺任意线程或外部副作用瞬间停止 |

实现定位：

- 网关：[GatewayController.java](../java-gateway/src/main/java/com/anatole/research/GatewayController.java)，免费线程配置：[free_runtime.py](../src/fundamentals/free_runtime.py)。
- 检索：[retrieval.py](../src/fundamentals/retrieval.py) 的 `MAX_CANDIDATE_CHUNKS`、`validate_retrieval_budget`、`_bounded_corpus_chunks`；图再次核验：[graph.py](../src/fundamentals/graph.py)。
- 整次执行：[worker.py](../src/fundamentals/worker.py) 的 `execute_run`、`_db_call`、`_cancel_tasks`；配置：[config.py](../src/fundamentals/config.py)；驱动：[db_safety.py](../src/fundamentals/db_safety.py)；租约和最终提交：[storage.py](../src/fundamentals/storage.py)。

## 时间上限不是一个统一的超时值

以下是当前源码中的默认值，作用范围不同，不应相加当成承诺的响应时间，也不能只依赖最外层 `asyncio` 取消：

| 位置 | 默认值 | 含义 |
|---|---:|---|
| 网关下游连接 / 单请求 | 5 秒 / 20 秒 | HTTP 连接与代理请求等待；研究由异步队列执行，不要求报告在一次提交请求内生成 |
| 已领取研究运行预算 | 360 秒 | `RUN_TIMEOUT_SECONDS` 可配置为 30–1,800 的整数；从本次执行开始计，不包含排队等待 |
| worker 心跳 / 普通数据库调用等待 | 10 秒 / 20 秒 | 无法确认租约或数据库操作时停止继续领取，而非累积更多未知后台工作 |
| PostgreSQL 建连 / 连接池取连接 | 5 秒 / 5 秒 | 驱动连接及资源获取上限 |
| 常规 SQL / 锁等待 / 空闲事务 | 15 秒 / 5 秒 / 30 秒 | 服务器侧约束；迁移语句另为 120 秒，不能误写成所有 SQL 都统一 15 秒 |
| TCP 无响应 / 已连接协议 I/O | 15 秒 / 20 秒 | TCP 保护之外，再限制仍有 TCP ACK 但不返回 PostgreSQL 协议数据的对端 |
| 运行取消宽限 | 10 秒 | 无法完成取消时明确 unhealthy，由进程监督/独立 worker 退出处理，不静默继续研究 |

驱动配置保留原 DSN 的合法作用域选项，再附加安全上限；输入中的 `statement_timeout=0` 不能覆盖应用上限。连接由拥有它的线程/协程关闭，不用另一个 watchdog 与活跃 libpq 调用竞态关闭句柄。租约检查同时覆盖最终审计期间才过期的情况，过期后报告与相关完成事件须一起回滚。

## ee1806c 发布前后证据（历史，保留原批次）

| 执行批次 | 记录结果 | 解释 |
|---|---|---|
| 本轮完整 Python 回归 | **458 passed、8 skipped，71.94 秒** | 当次未提供 `TEST_POSTGRES_URL`；跳过不是通过，涉及实际数据库的条件测试另记。此次文档工作核对源码和已有记录，没有代跑整套测试 |
| 本轮数据库/驱动验证 | **11 passed，11.51 秒** | `test_database_safety.py`：6 项使用实际本地 PostgreSQL，5 项是本地 socket/配置检查（含参数化计数）。不能与完整套件简单相加成独立业务用例数 |
| 本轮 Linux 多进程验证 | **1 passed，11.257 秒** | `test_postgres_startup.py` 在 Linux 容器只读挂载最新源码执行；不是新免费镜像的完整验收，也不是公网、Neon 或长期服务压力测试 |
| 本轮 Java 回归 | **40 tests passed** | 包含 4 项新准入/释放测试；本地构建证据与后续发布检查分别记录 |
| 后加探针单元测试 | **10 passed，0.11 秒** | `test_capacity_probe.py` 仅使用内存 HTTP 模拟，验证明确 gateway_busy 重试及计数、未知结果不重放；不能与此前 458 项相加冒充重新跑过的 468 项完整套件 |
| 2026-10-29 完整新镜像容量 | **10/10 待审、0 工具失败、并发峰值 2** | 本地 512 MiB / 0.1 CPU，规则模式和合成资料；发生 96 次明确 gateway_busy 拒绝后有限重试，没有重试耗尽，不是零 HTTP 错误或云端 SLA |
| 同镜像进程监督 smoke | **通过**；启动 157.7 秒、峰值 265.0 MiB | 独立本地合成流程：Python 仅回环、SIGTERM 退出 143、杀 Java 后容器退出 1；审校完成是模拟批准，不能当作真人签批或生产配置验收 |
| 既有线上发布对应回归 | Python 427 passed、2 opt-in skips；Java 36 passed | 保留历史版本证据，不用新的数字倒填旧发布 |
| 既有受限容量 | 连续两轮，每轮 10 任务，合计 20 任务；规则模式、零模型调用 | 当时版本的严格检查，包含全部工具成功、同人去重、跨用户拒绝和并发峰值 2；不能自动当作这次修复的全栈复测 |
| 既有发布后核验 | 24 项公网只读检查 | 历史发布的状态检查，不用于替代最新检查 |
| 当次发布只读核验 | **31/31 passed** | 绑定 ee1806c，旧真实报告原样保留、权限不变，无新增模型调用 |
| 当次合成任务真实模型核验 | **27/27 passed** | 6 次实际 DeepSeek 请求、5,238 token，5 项观察引用匹配；财务和必要工具成功，仍待审，不是业务签批 |

没有通过调整上限、删除冲突、关闭审计或跳过权限来把失败改成成功。早期失败及其已知/未知根因继续保留在 [CAPACITY.md](CAPACITY.md)。本轮三类问题与之前“五秒审计确认”修复是不同层次，不回溯声称所有旧故障都具有同一根因。

上述数据库测试使用新建、只监听回环地址的 PostgreSQL 17 合成夹具，结束后仅清理本次夹具，未操作原有数据库或云库。实际 LangGraph 检查点关闭后重开与批准恢复的测试使用 RulePlanner/RuleAssessor 和合成身份，零模型 HTTP；其中的测试批准不是研究员批准真实报告。Linux 专项还覆盖六进程初始化锁、DDL 失败回滚、会话锁、六进程 canonical 去重及过期租约恢复。原始结果留在当次工具输出，未另行落盘专用 `outputs` 日志，不能补造日志路径。

## 可复现断言

| 验证项 | 测试文件与关键用例 | 通过条件 |
|---|---|---|
| 健康请求与代理饱和隔离 | [GatewayCapacityTest.java](../java-gateway/src/test/java/com/anatole/research/GatewayCapacityTest.java)：`saturatedRealTomcatKeepsHealthResponsiveAndRejectsWithoutReadingOrForwarding` | 真实 Tomcat 中六项慢下游请求占槽，第七项返回固定 503、不读正文、不转发；同时 health 200；释放后代理可继续成功 |
| 准入槽无泄漏 | 同文件的 `validationRejectionsReleaseAdmission`、`transportFailuresReleaseAdmission`、`interruptedCallsRestoreFlagAndReleaseAdmission` | 重复校验拒绝、传输失败或中断后仍能受理；中断标志保留 |
| 语料硬边界和排序完整性 | [test_retrieval.py](../tests/test_retrieval.py)：`test_chunk_budget_is_global_and_exact_boundary_keeps_original_bm25_scores`、`test_legal_byte_sized_paragraph_amplification_fails_with_fixed_code_and_bounded_memory` | 恰好 4,000 块保持完整 BM25 语料和预期分数；超限固定拒绝，不返回部分排名 |
| 尾部来源及版本不可藏匿 | 同文件的 `test_all_snapshot_hashes_are_checked_before_overflow_can_hide_later_tampering`、`test_ambiguous_large_version_is_not_hidden_to_fit_budget`；[test_graph.py](../tests/test_graph.py) 预算边界测试 | 不能借提前超限跳过后续篡改；冲突保留；伪造或省略预算标志的自定义 loader 不能绕图门禁 |
| 准备阶段卡住也结束 | [test_worker.py](../tests/test_worker.py)：`test_preparation_stall_has_absolute_deadline_and_cannot_renew_forever` | 加速的故障注入截止后停止续租，旧 token 无法写结果，新 token 可进入受控恢复；不是只给 graph 加超时 |
| 心跳或取消不能结束 | 同文件的 timed_out_heartbeat、uncooperative_graph、unhealthy_standalone_cli 用例 | worker 明确 unhealthy，不继续领取；独立 worker 即使存在卡住的线程也按故障退出 |
| 真驱动与数据库有界等待 | [test_database_safety.py](../tests/test_database_safety.py)：协议 ACK 无响应、建连无握手、长 SQL、锁等待和检查点会话测试 | 真实驱动/数据库结束等待，连接池或会话能够恢复；不靠 mock 声称远端 SQL 已终止 |
| 过期提交及事务回滚 | 同文件的 `test_postgres_absolute_lease_deadline_fences_late_writer_and_allows_recovery`、`test_postgres_result_expiring_during_audit_rolls_back_report_and_events` | 过期者不能续租/写报告；最终审计期间过期也回滚报告及完成事件，审计链继续可验证 |

本地复现可以运行下面的命令；没有设置测试数据库时，依赖它的测试会按设计跳过，必须如实保留 skip。数据库验证只允许显式提供的本地可丢弃测试库，不能把当前真实云库连接填入 `TEST_POSTGRES_URL`，也不要把连接串写入文档或命令历史。

```powershell
.venv\Scripts\python.exe -X utf8 -m pytest tests/test_retrieval.py tests/test_graph.py tests/test_worker.py tests/test_config.py tests/test_database_safety.py -q
```

本轮完整 Python 命令是 `.venv\Scripts\python.exe -m pytest -q`；实际数据库专项为 `.venv\Scripts\python.exe -m pytest tests/test_database_safety.py -q`，后者执行前由测试操作者在当前进程配置上述独立本地测试库。Linux 中在已配置同类隔离测试库、只读挂载源码的环境运行 `python -m unittest discover -s tests -p test_postgres_startup.py -v`。不在文档内保存本机挂载路径或数据库连接串。

在具有 Java 21/Maven 的测试环境中，从 `java-gateway` 执行 `mvn -B verify`。上述命令描述复现入口及已执行方法，不代表本次文档编辑另执行过它们；新增或改变测试后以实际当次输出为准。

## 2026-10-29 新镜像容量与候选状态

已读取核对 ignored `outputs/free-capacity-reliability-90a47e690258.json`，镜像为 `sha256:e6d91da270d4f3e2b464bd2685b4ad1452e62ed0b45a75fd0f5d4731dce0829b`。10 个合成用户的任务全部到达待审，报告内工具失败为 0；10 次同人重放去重、10 次跨账号读取拒绝通过，审计领取总次数 10、并发峰值 2。内存峰值 284.0 MiB，无 OOM，模型调用为 0。

冷启动 168.978 秒，创建任务至待审为 42.230–146.935 秒，中位数 104.055 秒，含排队及规则执行。316 项逻辑 HTTP 请求实际尝试 412 次，其中 96 次明确 `503 gateway_busy`，均按 2 秒退避做有限重试；观测最大 8 次尝试，无重试耗尽。探针最多允许 12 次重试，仅限服务端明确未转发的该错误，未知写入结果不重放。**不能把最终 10/10 完成写成零错误、无排队或生产 SLA 达标。** 路由分布、严格判据及完整历史见 [CAPACITY.md](CAPACITY.md)。

代码当时分别推送到旧部署仓库 `ee1806c`、新交付仓库 `f717522`；Render 已发布前者，当次 31 项只读及 27 项新合成任务真实模型检查另有记录。该轮容量是当时完整镜像的一轮实际结果，不沿用历史镜像的两轮通过；业务人审和正式持续运行放行仍未完成，后续文档/测试专用提交不自动改变 runtime。

同一最终镜像的完整进程监督 smoke 随后已通过，原始输出为 ignored `outputs/free-runtime-reliability-port-refresh.txt`：0.1 CPU / 512 MiB、启动 157.7 秒、峰值 265.0 MiB，合成研究到待审及模拟批准恢复均完成，Python 仅回环监听，SIGTERM 后容器退出 143，重启后杀 Java 子进程导致全容器退出 1。其初始动态端口为 32781，重启后为 32782。该测试使用本地开发配置、合成身份和独立数据库，零模型调用；不能当作正式研究批准或云端全流程。

两次早期探针失败未删除：固定 8082 被占用；随后动态端口探针重启时复用旧地址导致健康检查超时。独立 Docker 夹具另证实 stop/start 后映射由 32779 变为 32780；探针现在每次重启重读 `docker port`，保留 `published_endpoints` 和最新 `local_url`。首次失败的工具输出是证据，空的 `free-runtime-reliability.txt` 不是完整日志；旧动态端口文件保留部分运行日志且没有通过标记，新的完整成功结果单独保存。详见 [CAPACITY.md](CAPACITY.md)，不把探针错误或本地重跑通过外推为云平台故障已解决。

## ee1806c 云端历史证据与持续门禁

发布对应的 ignored `outputs/post-deploy-reliability.json` 确认 31 项全部通过；原 Kioxia 两份真实报告原样保留、仍待人审，0 评分、0 批准，现有 owner 的管理请求仍 403。`outputs/live-reliability-smoke.json` 的 27 项检查使用新合成资料，01:50:36–01:51:00 UTC 执行，`deepseek-flash` 5 次 planner 和 1 次 assessor 共 6 请求，prompt 4,742 / completion 496 / total 5,238 token，usage available、无缺失；金额不可用。5 项观察精确引用匹配，财务及全部必要工具通过，报告 `needs_review`，未批准。

同人重复提交复用原任务且状态、尝试、结果、usage 和更新时间保持，另一身份访问 404。该任务不是新增真实业务样本，不是人审，也不支持 A/B 优胜结论。免费休眠与持续负载边界仍在；本记录不公布私人任务 ID 或数据原文。

1. 本轮源码候选、镜像摘要、单轮 10 人/2 执行容量和完整进程监督 smoke 已记录；新版本持续容量仍需另外记录，不能沿用旧镜像的 20 项通过作为新镜像结论。
2. 新部署及上述两组公网技术检查已完成并绑定 ee1806c；后续运行代码变更仍需重新发布验证，不能以文档/测试提交代替。
3. 本次已核对匿名拒绝、当前 owner 无管理员权限、资料政策、既有报告/来源/用量保留。后续故障注入继续使用隔离合成环境，不拿真实资料或生产库做破坏性演练。
4. 人工质量与四项 P2 继续按 [PRODUCTION_BUSINESS_ACCEPTANCE.md](PRODUCTION_BUSINESS_ACCEPTANCE.md) 审阅；技术修复、免费沙盒可访问和自动测试均不构成人工批准。
5. 免费休眠、冷启动、长期模型限流及持续恢复目标仍须单独接受。当前无用户已同意的正式 SLA，也没有用新托管平台替代这一门禁。

## 2026-10-29：ReAct/Harness 最终版本的可靠性证据

ReAct 后端基线为 `145d5c7`，对应交付仓库源码 `20d9205`，后续纯界面发布不改变下述容量与模型证据归属。完整 Python 为 519 passed / 8 skipped、13 项第三方警告，84.91 秒，Ruff E/F/I 通过；最终 Java Docker 构建 48 项通过，离线 Harness 17/17 及旧 v4 跨进程恢复通过。准确命令和范围见 [REACT_HARNESS.md](REACT_HARNESS.md)。本轮新机制不撤销财务、权限、引用、审计和 360 秒 worker 门禁。

最终本地镜像 `sha256:166088a7fc39771e5bc0a2a7a0f3de3a210c3a1caa5b0c6e200968aa393bcfdc` 在 512 MiB / 0.1 CPU、10 合成用户、2 执行槽下通过一轮容量：10/10 待审、0 工具失败、10 次同人归并/10 次跨人拒绝，领取 10、峰值 2；冷启动 174.598 秒、任务至待审中位 85.552/最大 117.502 秒，278.105 MiB 峰值、无 OOM。308 个逻辑请求发生 379 次尝试，其中 71 次 gateway_busy 按已有边界有限重试，最多 7 次尝试、无耗尽。数据库在应用预算外，规则模式零模型调用，不等于云端持续吞吐。

首个候选曾发生两次 `503 python_service_unavailable`，结果不确定的写请求没有被自动重放；同镜像诊断复跑通过、数据库无锁等待的单次采样和 CPU 限流观察不能追溯证明失败根因。最终 Java 明确 HTTP/1.1、增加仅固定类别/异常类名/代理耗时的诊断，未延长超时或改变 6 准入，不把协议调整称为已证实根因修复。发布前又有两次免费实例唤醒/预检 ReadTimeout，第三次才通过；全部失败记录与证据路径见 [CAPACITY.md](CAPACITY.md)，不能删成零错误。

本次 Live 对应的 `outputs/post-deploy-react-harness.json` 为 31/31 通过，旧真实报告字节保持、仍待审且无人评分，owner 管理权限未增加。新合成任务 `outputs/live-react-harness-dep-dbhbdgm1egvs73f3d0l0.json` 为 38/38 通过，03:03:58.913–03:04:28.977 UTC 检查；真实 DeepSeek 5 次（4 planner、1 assessor）、7,198 token（6,550 输入/648 输出），usage available/缺失 0、金额未知。5 条观察精确引用通过，财务和必要工具成功，报告 needs_review，未批准。

ReAct 四个研究动作与配对观察后以 COVERAGE_ATTEMPTED 停止，Harness 11 actions/11 attempts、0 replay、blocked=false，摘要通过本地 verify_summary。哈希一致性与引用存在不是充分业务证据，正常成功路径不代替云端故障注入。新技术验收不改变四项 P2、人审、真实 A/B、持续 SLA、定时灾备和责任安排尚未完成的状态。

### 最终界面小修的独立验证

当前运行提交 bc252618、交付源码 d5c9144 于 11:20:45 Asia/Shanghai Live，36 项只读检查通过、0 新模型调用。首次浏览器列表出现 rows is not iterable，刷新恢复，未保存原始响应，因此网络/解析根因不作定论；修补只增加响应解析、数组形状错误提示并保留旧列表。Edge 与应用内浏览器全新加载、登录、任务列表和报告显示复验通过，Harness 11 动作/11 尝试及待审状态正确。容量和付费模型证据仍绑定 145d5c7 基线，没有重跑模型或人工批准；详细记录见 [VERIFICATION.md](VERIFICATION.md)。

## Northflank 尝试的准确状态

注册页停在 **Connecting，未确认注册成功**；尚未授权仓库、部署服务或迁移真实数据。没有证据可写成已迁移或已解决平台可用性问题。新增托管费为 0，但另行完成的 Render/DeepSeek 验证产生按量模型请求，金额未知。原 Render/Neon 目的地及真实样本授权保持；平台注册尝试不授权将真实资料复制到新平台，免费沙盒也不等于生产 SLA。
