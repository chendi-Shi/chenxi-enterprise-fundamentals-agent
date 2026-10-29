# 可靠性修复与待发布验收

更新日期：2026-10-29。本文记录 10 月 28 日继续验收时发现的三类问题，以及对应的本地修复与回归。**这些新增修复尚未部署，不能用本地测试结果更新线上服务的验收状态。** 已核验的历史线上版本、真实报告及发布后检查见 [VERIFICATION.md](VERIFICATION.md)；源码与部署关系见 [REPOSITORY_HANDOFF.md](REPOSITORY_HANDOFF.md)。

本轮没有新增付费模型调用、没有迁移真实数据、没有提交研究员评分或批准。免费沙盒可供受控验证，不因修复通过就具备生产 SLA。用户确认的 10 人、最多 2 项研究执行、免费托管、DeepSeek 按量付费和不给现有 owner 增加管理员权限等约束保持不变。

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

## 本轮本地证据与历史证据分列

| 执行批次 | 记录结果 | 解释 |
|---|---|---|
| 本轮完整 Python 回归 | **458 passed、8 skipped，71.94 秒** | 当次未提供 `TEST_POSTGRES_URL`；跳过不是通过，涉及实际数据库的条件测试另记。此次文档工作核对源码和已有记录，没有代跑整套测试 |
| 本轮数据库/驱动验证 | **11 passed，11.51 秒** | `test_database_safety.py`：6 项使用实际本地 PostgreSQL，5 项是本地 socket/配置检查（含参数化计数）。不能与完整套件简单相加成独立业务用例数 |
| 本轮 Linux 多进程验证 | **1 passed，11.257 秒** | `test_postgres_startup.py` 在 Linux 容器只读挂载最新源码执行；不是新免费镜像的完整验收，也不是公网、Neon 或长期服务压力测试 |
| 本轮 Java 回归 | **40 tests passed** | 包含 4 项新准入/释放测试；是本地构建证据，尚未发布 |
| 既有线上发布对应回归 | Python 427 passed、2 opt-in skips；Java 36 passed | 保留历史版本证据，不用新的数字倒填旧发布 |
| 既有受限容量 | 连续两轮，每轮 10 任务，合计 20 任务；规则模式、零模型调用 | 当时版本的严格检查，包含全部工具成功、同人去重、跨用户拒绝和并发峰值 2；不能自动当作这次修复的全栈复测 |
| 既有发布后核验 | 24 项公网只读检查 | 当时已发布服务的状态检查，不证明当前未发布修复已经在线生效 |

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

## 发布前后尚需留下的记录

1. 固定本轮源码和镜像摘要，记录上述本地测试对应版本；在受限容器中复查进程监督及 10 人/2 执行路径，不能沿用旧镜像的 20 项通过作为新镜像结论。
2. 由主任务完成实际发布，核对运行版本与部署健康；仅源码提交或构建成功不能把“尚未部署”改成“已上线”。
3. 发布后核对匿名拒绝、当前 owner 无管理员权限、资料政策、既有报告/来源/用量保留。必要的故障注入使用隔离合成环境，不拿真实资料或生产库做破坏性演练。
4. 人工质量与四项 P2 继续按 [PRODUCTION_BUSINESS_ACCEPTANCE.md](PRODUCTION_BUSINESS_ACCEPTANCE.md) 审阅；技术修复、免费沙盒可访问和自动测试均不构成人工批准。
5. 免费休眠、冷启动、长期模型限流及持续恢复目标仍须单独接受。当前无用户已同意的正式 SLA，也没有用新托管平台替代这一门禁。

## Northflank 尝试的准确状态

本轮仅进行了注册尝试，**尚未授权仓库、尚未部署服务、尚未迁移真实数据**。没有证据可写成已经完成迁移或解决当前平台的可用性问题；本轮新增付费为 0。原 Render/Neon 目的地及真实样本授权保持，平台注册不等于允许将既有真实资料复制到新平台。后续是否采用其免费沙盒、如何接仓库及能否满足约定运行目标，均需按实际后续结果更新。
