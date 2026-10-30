# 本次验证记录

历史验证起始日期：2026-10-28；最新更新：2026-10-30。**当前运行源码 `4a5f9fe` 于 10:05:36 上海 Live，解释策略 `source-faithfulness/3`；发布后 87 项只读检查及新真实配对 11 项技术检查通过，新十条解释未见此前 SCOPE-01/02 范围越界重复，仍待本人评价/批准。** 详细记录追加在本文末及 [今日业务验收](ACCEPTANCE_20261030.md)。此前 `27f229a` 的 121 项、首次 77 项及当时配对 11 项，以及 `bc252618` 的 36 项、`145d5c7` 的 31/38 项、`ee1806c` 的 31/27 项分别保留，不相加为样本数，不冒充新版新测。

以下按历史发生顺序保留各快照的结果和当时边界；最早表格不是当前测试总数，后续实际状态以对应日期记录为准。

| 项目 | 结果 | 范围 |
|---|---|---|
| Python 全套测试 | 299 passed，1 skipped，20.05 秒 | 财务与语义门禁、未知/越权工具、部分失败、上下文、文档冲突、用户隔离、任务去重、DeepSeek 协议、A/B 策略。跳过的 PostgreSQL 集成探针已另行实际执行 |
| PostgreSQL17 并发集成 | 通过，42.583 秒 | 六个独立初始化进程；失败 DDL 锁释放；六个不同幂等键提交相同任务只生成一个 canonical run；会话锁、租约更新与旧执行者 fencing |
| Java Maven verify | 30 tests，0 failures，0 errors | 真实 HTTP 转发、认证授权、签名、禁止伪造身份、未知路由、请求大小与端口 |
| 免费容器基线 | 512 MiB / 0.1 CPU 实测通过 | 峰值 262.3 MiB，冷启动 231.2 秒，上传到待审校再批准完成；Java 退出后 supervisor 退出；Python 仅回环监听。此基线早于最后的用户隔离与 DeepSeek 修改 |
| 最终免费镜像 | 构建成功 | `sha256:fbfd2e2eef7b1eaf28c4d1f2404d7dffff7d3eeb7ee276118dee01f58dd3bead`；镜像内协议模拟验收通过，下列实际云端验收已完成；Render 自行从相同源码构建，不能将本机镜像摘要当作 Render 镜像摘要 |
| 真实 DeepSeek API | 通过 | `deepseek-flash` 实际生成合法 JSON，HTTP200，finish_reason=stop；探针使用 48 输入/5 输出 token。完整研究与修订均已实际调用，定性解读状态 available；线上配对评测见下文 |
| Neon Free | 已创建，连接成功 | PostgreSQL17 Singapore，直连，客户端 TLS 已验证，应用 schema 与检查点初始化成功，上传与运行均已持久化 |
| Render Free | 已上线，HTTPS 可访问 | 用户拒绝付费配置后已取消付费部署，当前使用单个 Free Web + 外部 Neon Free；没有绑卡或创建付费 Render 资源 |
| 公网全流程 | 39/39 passed，26.637 秒 | 上传、DeepSeek 规划与解读、精确引用、未来资料排除、修订、旧审校版本 409、批准与审计链 |
| 公网用户隔离与去重 | 27/27 passed | 同租户两个真实鉴权身份，私有资源/任务双向隔离；三个并发不同幂等键归并；相同内容跨用户产生独立任务 |
| 线上 A/B | 16 个独立任务、8 对全部完成 | 4 个合成案例 × 2 次重复 × 2 策略；8 对财务结果相同，所有预设自动检查通过；8 个预期阻断，8 个非阻断报告的真实模型解读 available |

模型协议：DeepSeek 官方端点使用 JSON object 模式、max_tokens 与关闭思考，随后进行本地 Pydantic、业务语义及精确引用校验；其他网关保留 strict JSON Schema 协议。DeepSeek 端点只接受 MODEL_API_KEY 或 DEEPSEEK_API_KEY，不误用 OPENAI_API_KEY。

隔离键包含 tenant、subject 和 run；资源默认仅上传者可见；相同研究任务在同一身份下归并，其他身份不共享记忆或结果。数据库租约、会话锁和 fencing 防止过期执行者提交。这里的去重覆盖规范化研究任务，不宣称任意多 Agent 工具调用都 exactly-once。

这些测试不等于真实用户效果、企业容量或安全认证。免费服务会休眠，当前未接公司 SSO、真实内部资料、正式备份恢复与容量保障。公网仅接受合成 JSON 资料，尚未接入晨曦真实资料库。

## 实际上线记录

- 入口：https://chenxi-fundamentals-free.onrender.com
- Render 服务：`srv-dbgn4b0ae00c73cu66og`，Singapore / Free，2026-10-28 03:58:15 UTC 平台显示 Live。
- 部署提交：`8b654d46610f6dc3dedd0156dedc61af9221a9d0`；Blueprint 自动同步和源码自动部署均关闭。后续文档和验收脚本提交不表示已重新部署。
- 只暴露 Java 入口；Python 仅监听容器回环地址，Neon 直连使用 TLS。
- `/health` 200；未认证 `/api/status` 401；认证后 `environment=production`、`model_mode=gateway`、`framework=LangGraph Python`、`allow_real_data=false`。
- 公网原始验收结果在本地 `outputs/cloud-smoke.json`、`outputs/cloud-isolation.json`；已完成报告在 `outputs/cloud-smoke-report.json`。这些文件仅含合成数据，不含访问令牌。
- 浏览器已验证令牌登录、中文工作台、报告财务表与原文证据，截图 `outputs/cloud-agent-live.png`。

## 首轮线上配对结果

| 指标 | A baseline | B evidence_first |
|---|---:|---:|
| 独立任务 | 8 | 8 |
| 预期引用覆盖（有预期引用的案例） | 75% | 100% |
| 自动检查通过率 | 100% | 100% |
| 预期阻断率 | 50% | 50% |
| 平均提交到报告耗时 | 5.735 秒 | 5.488 秒 |

批次 `a00a1488a17b`，策略版本 `paired-v1`，同一 DeepSeek 模型与部署版本。两种正常案例均有真实模型观察；文档版本冲突和财务不平两个案例按设计阻断，不调用定性解读器。耗时包含排队与网络，也包含快速阻断案例。完整结果、盲审报告和待填写人工表位于 `outputs/ab/live-deepseek-paired-v1/`。

结果仅说明这些合成案例中的工程行为。没有完成人工盲审或真实用户随机实验，没有显著性结论；完整 provider usage/费用仍不可用，不将上下文估计当成计费 token。

## v3 发布前验证（2026-10-28）

新增持久化配对/在线 A/B 实验、用户固定分桶、版本绑定评分、用户私有样本与管理者聚合统计、实际 provider usage、网关限流、独立令牌管理、CSV 导入及公司批准脱敏样本逐次确认。工作流版本为 `fundamentals-python/3`。历史 v2 研究保留只读，待审历史合成测试可直接结束，不调用新工作流恢复旧检查点。

- Python 全套：`pytest -q` → **374 passed，1 skipped，45.75 秒**。随后新增的 PostgreSQL 实验集成测试不在此计数中。
- Ruff：`ruff check --select E4,E7,E9,F src tests scripts` 通过；前端 `node --check` 通过。
- Java：Maven verify **36 tests，0 failures，0 errors**；免费 Docker 镜像内构建同样通过。
- PostgreSQL 17：两个实际集成探针均通过，40.164 秒，覆盖并发迁移、任务去重、过期执行者保护、上传确认主体隔离、配对实验、评分重放、聚合投影和真实 LangGraph 检查点审校恢复。仅使用本地数据库临时 schema，运行后清理；没有使用 Neon 或真实资料。
- 本机 v3 镜像构建成功：`sha256:fc3430e43807baf170171ba7f7d548ad5d21f2212c17f0115394e0b14ad5b21e`。该摘要不是 Render 构建摘要。

发布前结果不能代替更新后的公网验证。真实业务 A/B 仍需公司批准的具体样本和研究员评价；接口验收评分不会作为业务效果结论。

真实来源核查发现未显式注明报表合并范围的资料不能默认按合并报表处理。补丁将 `FinancialRecord.scope` 缺省改为 `unknown`；时点内出现未知口径即在指标及估值前阻断，保留来源。明确口径与时点外未知记录的既有行为经回归验证。最终全套 **379 passed，2 skipped，44.34 秒**；两项 PostgreSQL opt-in 测试在此命令未提供 URL，之前已通过本地实际数据库验证。Ruff 指定门槛通过。

## v3 实际公网验收

2026-10-28，Render 发布 `f77401b0a44fb43cac177b450bda8467007b64f2`，平台 13:06:34 GMT+8 显示服务 Live；认证状态确认 `fundamentals-python/3`、`production`、真实模型网关、`allow_real_data=true` 和 `data_policy=approved_sanitized_only`。同一入口仍使用 Free；未添加付款方式或升级。

| 验收 | 结果 | 证据文件（本地 outputs，不进入源码包） |
|---|---|---|
| 研究、修订、引用、过期审校、批准、审计 | 39/39 | cloud-smoke-v3.json |
| 双用户私有资料/记忆/报告隔离、并发任务归并 | 27/27 | cloud-isolation-v3.json |
| 持久化配对与固定分桶实验、评分重放、策略不可覆盖、聚合权限、真实 provider usage | 33/33 | cloud-experiment-smoke.json |
| 获批脱敏真实样本、无确认/旧入口拒绝、未知口径阻断、禁止强行批准、跨用户拒绝 | 14/14 | approved-real-kioxia-acceptance.json |

新合成配对两组各 1 个任务，均实际调用 DeepSeek；已报告 token 为 A 4338、B 4501。接口测试提交的 3/5 分均明确标为自动接口验收，不是研究员评价。完成耗时包含排队和审校流程，不可当成纯推理延迟；单对结果不支持显著性或策略优劣结论。

获批真实样本两组各 1 份报告，报表范围未知触发 `unknown_scope`，指标为空、估值阻断、人工批准返回 422；执行状态 `waiting_review` 与报告业务状态 `blocked` 是不同维度。两组在模型调用前被拦截，实际调用尝试数为 0，没有虚构模型解读或评分。资料已进入获批 Render/Neon 范围，原 PDF、个人订阅水印和本机映射未上传。此次只证明真实缺口处理行为；需要补齐明确口径和必要历史数据才能进行有内容的业务效果对比。

浏览器实测了个人令牌登录、A/B 统计、真实/合成标签、无评分显示和业务阻断；发现的列表选中高亮不同步问题已作独立界面补丁，Node 语法与切换/乱序响应检查通过。历史合成待审任务仅结束状态并保留报告，没有删除研究证据。

最终界面版本 `af477d6768ff411ab64d302c8e870828f9ea5703` 于 13:17:32 GMT+8 在 Render 显示 Live（部署 `dep-dbgo9jui0phs738j0j5g`）。本次只修补实验列表高亮及文档，后端未改变。重启后 `/health` 200、匿名 `/api/status` 401、认证后数据策略正确；真实实验两份阻断报告及两条样本仍完整持久化。见本地 `outputs/post-deploy-v3.json`。后续仅文档提交不另触发服务部署。


## v4：在线治理、真实财务配对与恢复（2026-10-28）

本节覆盖前文历史记录。当前发布为 `fundamentals-python/4`，仍属于公司批准样本的受控使用，不能用工程测试数量代替企业正式放行。

- 最终运行提交：`e124825d828fa4310ad47f64bf15d2a850e2945a`；Render 部署 `dep-dbgpjomi0phs738lu8a0` 于 2026-10-28 14:47:18 Asia/Shanghai 显示 Live。此前同日 v4 初版为 f7263f6。
- 公网实际返回工作流 /4；匿名 `/api/status` 为 401。按用户选择未给 pilot-owner 增加 `admin:governance`；三个管理 GET 均为 403。管理功能由本地独立管理员测试验证，不能说现有线上账号已经能使用管理员入口。
- Python 完整套件 424 passed、2 opt-in PostgreSQL skips；实际 PostgreSQL 并发初始化、治理预算、两执行租约和实验隔离探针另行通过。启动探针曾在并行负载中超时，未改断言单跑通过，原因未确定。Java 构建中 36 tests passed。
- 额度调整是迁移适配：当日已存在 25 个本人历史研究任务，初始默认 20 正确返回 429。最终默认为每人每日 30，历史计数保留；企业研究 100、个人模型 HTTP 尝试 100、企业模型尝试 500 均未提高。原失败请求有独立记录，未把拒绝算成功；普通用户界面显示本人额度和明确的额度错误。
- 获批官方年报配对实验已实际上传选定事实/短摘录并执行 DeepSeek。两份报告均为 needs_review / waiting_review；每份 14 项可用财务指标经独立 oracle 核对、4 条来源引用通过校验，未虚构缺项与 DCF。报告、私人实验标识与原始选段不打包入源码仓库。
- 同输入策略 A：5 次真实模型调用，供应商报告 4,671 token；策略 B：5 次调用、4,978 token。用量完整收到，但未估算金额。两份新鲜 GET 观测到两任务 running 重叠；严格并发上限另由本地数据库完整审计序列验证。
- 未提交人工批准或人工质量评分。单个真实配对不足以判定策略优劣；token 差异不是质量或因果改善证据。
- 受限容器 10 用户 / 2 执行测试的成功及失败记录详见 CAPACITY.md；前两轮间歇失败仍未定位，不能宣称已被修复或稳定全过。
- 更新前真实专用云库已进行 AES-GCM 加密备份，并恢复到全新、独立密码认证的本地 PostgreSQL17。16 表摘要、所有者、审计链和检查点校验通过；备份 235.0 秒，恢复含目标启动 5.67 秒。生产源库未执行破坏性操作，验证后仅清理本次隔离副本，密文保留在用户受限本机目录。未配置定时、异地留存或生产故障切换，因此不承诺 RPO/RTO。

机器证据保留在本机 ignored outputs：cloud-v4-status.json、cloud-v4-usage.json、kioxia-official-cloud-initial-budget-denial.json、kioxia-official-cloud-acceptance.json、business-report-*.json、cloud-pre-v4-backup.json、cloud-pre-v4-restore.json。源码包不含密钥、真实资料或这些报告。


补充实际恢复：包含新真实配对报告的 v4 云库快照也已备份并恢复到另一全新空库，21 表摘要、所有者、审计链及检查点验证通过。备份 532.57 秒，恢复含目标启动 9.15 秒；本地验证副本已清理，生产源库未改。证据 cloud-v4-backup.json、cloud-v4-restore.json。这仍是一次人工触发的本机演练，不是持续灾备服务。

只读 AI 内容复核记录在 real-ab-content-review.json。未见重大数字捏造或虚假引用；仍有四项措辞、分类和证据边界问题：上传材料包含编制者概述，不能等同独立核验完整年报；一处推断分类、两处解释范围需要研究员核对。该复核不是研究员签批，不是盲评，未向评分接口写入任何评价。

后续受限容器复测抓到实际 AUDIT_FINALIZE_FAILED 和 AUDIT_START_FAILED，而相应工具审计记录晚到成功落库。数据库无观察到的死锁或冲突，结合五秒等待及线程取消语义，支持审计确认超时/调度延迟解释；旧代码缺少异常分类，不能排除所有其他确认错误。修复保留强制审计，将图的等待窗口改为有界三十秒，并增加安全的 timeout/callback 分类和耗时日志。五秒以上成功确认、超时仍阻断、异常文本不泄露的回归已通过；完整套件更新为 427 passed、2 opt-in skips。

### 最终审计等待修复发布

运行提交 `b41c862449bc32c88c2b4f5c4cfe047364e474ff` 的 Render 部署 `dep-dbgq4d1srm7s73eh46k0` 于 **2026-10-28 15:23:01 Asia/Shanghai** 显示 Live，取代上文 e124825 运行版本。此次没有改变服务费用方案、管理员权限或真实资料授权范围。

- 修复镜像 `sha256:09ec9011ad3332401d8b598317c3cda7a750c89d7a5e6eef682c001c7d2fae16` 在 512 MiB / 0.1 CPU 下连续两轮严格容量测试通过；20 个任务全部工具成功，20 次同人重放归并、20 次跨用户访问拒绝通过，完整数据库审计序列重建的并发峰值均为 2，零模型调用、无 OOM。各轮时间与旧失败完整保留于 CAPACITY.md；这不是对云端持续负载或长期可用性的保证。
- 发布后进行 24 项实际公网只读检查，全部通过：健康 200、匿名状态 401、三个管理员 GET 403、工作流 /4、真实模型网关及获批脱敏资料政策正确。本人研究计数 27、模型尝试计数 10 保留，限额分别 30/100，企业模型尝试限额 500 未提高。
- 两份真实业务报告与发布前保存的 JSON 完全相同，仍为 needs_review / waiting_review；实验保留两条样本、零人工评分、零批准。没有为重启验证再调用付费模型或代替用户审核报告。证据为 ignored `outputs/post-deploy-v4-audit-fix.json`。

当次源码后的文档补充可能形成独立提交；该阶段运行版本为上述 b41c862，后续版本见下节。工程验收、获批样本的真实模型运行及一次备份恢复已完成；研究员质量签批、真实问题集 A/B 评价、持续运行目标、管理员责任及持续灾备安排仍未完成。

## 2026-10-29：可靠性修复发布与新的真实模型技术验证

Render 部署 `dep-dbhaar88v5cc73ftnpv0` 对应运行提交 **`ee1806c0475a2de4db720ed0ab2668516337d3b4`**，于 **2026-10-29 09:48:54 Asia/Shanghai** 显示 Live / Deploy succeeded。工作流仍为 `fundamentals-python/4`。本节取代之前的“修复尚未部署”状态，不改变历史检查所对应的版本。

发布包含三类可靠性补强：Java 6 槽非阻塞 HTTP 代理准入为健康请求留出线程；有效检索语料 4,000 块硬门禁保留完整来源与冲突、不静默截断；已领取研究默认 360 秒整次执行预算及 PostgreSQL 驱动/服务器超时、过期提交 fencing。机制与边界见 [RELIABILITY_ACCEPTANCE.md](RELIABILITY_ACCEPTANCE.md)。

| 证据层级 | 本次记录 | 范围与限制 |
|---|---|---|
| 完整 Python 回归 | 458 passed、8 skipped，71.94 秒 | 未提供测试数据库的完整套件；跳过不是通过 |
| 独立数据库/驱动、Linux 多进程 | 11 passed / 1 passed | 本地隔离合成夹具，前者含 6 项真实 PostgreSQL 和 5 项 socket/配置；与完整套件不简单相加 |
| Java | 40 tests passed | 含 4 项代理准入与释放检查 |
| 后加容量探针单测 | 10 passed，0.11 秒 | 独立内存 HTTP 专项，不能写成完整 468 项已跑 |
| 新镜像受限容量 | 10/10 待审，0 工具失败；10 次去重、10 次跨用户拒绝，领取 10、峰值并发 2 | 512 MiB / 0.1 CPU，内存峰值 284 MiB、无 OOM；96 次 gateway_busy 后有界重试，最大 8 次尝试、无耗尽；规则模式零模型调用 |
| 同镜像进程监督 | 通过，冷启动 157.7 秒、峰值 265 MiB，Python 仅回环，SIGTERM 退出 143，杀 Java 后容器退出 1 | 合成开发夹具及模拟批准，不能称为研究员签批；旧端口占用、重启后旧地址探测失败单独保留 |
| 新发布只读核验 | **31/31 passed** | 未产生模型调用；健康、身份、权限、资料政策、前端源码与旧真实报告完整性等 |
| 新合成任务真实模型核验 | **27/27 passed** | 绑定这次部署，实际 DeepSeek 调用、财务/工具/引用、同人去重与跨账号拒绝；无人工批准 |

本地新镜像摘要为 `sha256:e6d91da270d4f3e2b464bd2685b4ad1452e62ed0b45a75fd0f5d4731dce0829b`，不是 Render 构建摘要。容量冷启动 168.978 秒、任务创建至待审 42.230–146.935 秒、中位 104.055 秒；这些本地时长不是云端 SLA。完整失败历史及不同批次见 [CAPACITY.md](CAPACITY.md)。

31 项只读检查确认健康 200、匿名状态 401、三个管理 GET 仍 403、工作流和获批脱敏样本政策正确。既有 Kioxia 两份真实报告保持原样 `needs_review / waiting_review`，个人配对仍为两条样本，真人评分与批准均为 0；跨账号访问拒绝。前端脚本与此次源码哈希一致。证据为 ignored `outputs/post-deploy-reliability.json`，私人任务标识和报告正文不复制入仓库。

另一次**新合成任务、真实 DeepSeek** 验证于 **01:50:36–01:51:00 UTC（09:50:36–09:51:00 上海）** 完成。此时段包括脚本上传、提交、轮询及检查，不是纯模型推理耗时。`deepseek-flash` 实际请求 6 次：planner 5 次、assessor 1 次；provider 返回 prompt 4,742、completion 496、total **5,238 token**。usage 为 available，6 次均有有效记录、缺失为 0；金额 unavailable，不推算账单。5 条模型观察均匹配其给定引用，全部必要工具有记录且成功，财务校验 passed。任务最终为 `waiting_review`、报告 `needs_review`，**未批准**。

同一用户重复提交返回原任务，状态、尝试/领取计数、结果、usage 与更新时间保持；另一身份读取返回 404。上述 27 项结果为 ignored `outputs/live-reliability-smoke.json`。精确引用通过不是研究员认同模型解释，也不证明因果正确；这次合成任务不扩充 Kioxia 真实 A/B 的样本量、不构成策略胜出或业务签批。

新增托管费用为 0，Render Free 仍会休眠；本次真实模型请求按量计费，具体金额未知，不能再称本轮零模型费用。Northflank 注册页停在 Connecting，未确认注册成功、未授权仓库、未部署服务或迁移真实数据。既有资料目的地、预算和 owner 无管理员权限的决定保持。

新交付仓库此前代码同步为 `f717522`，运行版本以上述旧部署仓库 `ee1806c` 为准。后续最终文档及测试专用提交由交接记录另记，不改变已部署 runtime。**正式研究员质量签批、四项 P2 裁定、真实问题集 A/B 评价、持续运行目标和持续灾备仍未完成。**

## 2026-10-29：ReAct/Harness 已发布，31 项只读与 38 项真实模型技术检查通过

运行提交为 **`145d5c7a6b0875355a828c5b92db11a41dae19aa`**，Render 部署 `dep-dbhbdgm1egvs73f3d0l0` 于 **2026-10-29 11:03:03 Asia/Shanghai** 显示 Live，日志及截图 `outputs/render-react-harness-live.png` 已核对。新交付仓库对应源码为 **`20d9205ebe244113f36ee0e5de94c5998e3cd255`**；后续文档提交不改变 runtime。工作流仍为 `fundamentals-python/4`，新任务运行模式为 `react-v1` / `react-harness/1`，旧 v4 检查点继续 legacy 路径。事实索引为 ignored `outputs/react-harness-release.json`，本地镜像摘要不冒充 Render 镜像摘要。

| 本轮证据 | 已确认结果 | 边界 |
|---|---|---|
| 完整 Python 回归 | 519 passed、8 skipped、13 项第三方 deprecation warnings，84.91 秒；`react-harness-pytest.txt` | skip 不算通过；后续仅两行 lint 注解和测试变量改名不改运行行为，Ruff E/F/I 通过 |
| 最终 Java 构建 | Docker `java-build` 阶段 48 项测试通过，0 failure/error/skip | 包含真实 HTTP/1.1 上游、无 Upgrade、7 种异常输入归入 4 类诊断以及日志不含敏感正文测试；保留 5/20 秒超时与 6 准入，不声称已确定之前 503 根因 |
| 离线 Harness | `harness-evaluation-release.json`：17/17 通过，0 模型调用 | 固定合成执行安全测试；不是投研语义正确率 |
| 旧 v4 跨进程恢复 | `react-upgrade-final-compatibility.json`：通过，恢复模型调用 0 | 旧 worker 写 SQLite 后退出、新 worker 恢复；财务/工具/usage/请求哈希保持，审计有效，批准是合成模拟 |
| 最终镜像受限容量 | 10/10 待审、0 工具失败、10 去重/10 跨人拒绝，领取 10/峰值 2 | 512 MiB / 0.1 CPU；数据库在预算外；规则模式零模型调用 |

最终本地镜像为 `sha256:166088a7fc39771e5bc0a2a7a0f3de3a210c3a1caa5b0c6e200968aa393bcfdc`。`outputs/react-harness-capacity-final-9d878d4a0e5f.json` 记录冷启动 174.598 秒，任务至待审 42.566–117.502 秒、中位 85.552 秒，峰值 278.105 MiB，无 OOM；308 个逻辑请求实际尝试 379 次，71 次明确 `gateway_busy` 均有界重试，最多 7 次尝试、无耗尽。这不是零 HTTP 错误、云端吞吐或正式 SLA。

失败历史继续保留：首个候选两次重复 POST 返回 `503 python_service_unavailable`，探针未自动重放这些结果不确定的写入（`react-harness-capacity-f1dd9e29f29d.json`）。同镜像诊断复跑虽通过，单次数据库/CPU 采样也不能追溯证明此前根因。随后明确 HTTP/1.1 并增加固定类别诊断，未加超时、重试或并发；最终独立镜像通过不删除旧失败。

发布前预检在 02:40:13 与 02:57:53 UTC 两次出现 ReadTimeout，分别保存在 `react-cloud-preflight-first-timeout.json`、`react-cloud-preflight-second-timeout.json`；02:59:04 UTC 的 `react-cloud-preflight.json` 才通过。免费实例唤醒/休眠边界仍需保留，不把预检通过或随后上线当作持续可用性保障。

### 绑定此运行提交的实际云端结果

`outputs/post-deploy-react-harness.json` 的 **31/31 只读检查通过**：既有 Kioxia 两份真实报告字节保持、仍为待审、0 真人评分/批准，原 owner 无管理员权限；身份、数据政策及前端版本等检查通过。此次只读检查没有模型调用，私人任务和资料标识不写入仓库。

`outputs/live-react-harness-dep-dbhbdgm1egvs73f3d0l0.json` 的 **38/38 检查通过**，使用一个新合成任务，脚本检查时段为 **03:03:58.913–03:04:28.977 UTC**。实际 `deepseek-flash` 请求 5 次（planner 4、assessor 1），provider usage 为输入 **6,550**、输出 **648**、合计 **7,198 token**，available、缺失 0；金额 unavailable，不估算为零。财务及必要工具成功，5 条定性观察通过精确引用校验，报告 `needs_review`，未批准；同人重复提交保持原结果与状态，另一身份读取拒绝。

本次 ReAct 记录 4 个研究动作与 4 项配对观察，随后以 `COVERAGE_ATTEMPTED` 停止；全部是 base 查询，不把正常成功样本当成云端 followup 故障注入覆盖。Harness 摘要为 11 actions、11 attempts、0 replay、blocked=false、verified=true，且本地 `verify_summary` 复核通过。哈希一致性不是签名或财务真值，引用存在不是业务证据充分，成功停止不等于人审批准。

本次新模型请求按量付费，金额未知；新增托管费用为 0。两次云端预检超时、首个候选两次 503 和免费实例休眠仍是限制。旧真实 A/B 未重跑、未评分、未批准，没有策略优胜结论；四项 P2、正式 SLA、持续灾备和责任安排继续待完成。

### 浏览器实际发现与最终界面小修发布

在上述 API 检查通过后，浏览器首次登录的任务列表出现 `rows is not iterable`，点击刷新任务后列表恢复正常。现场没有保存当时原始响应，因此不能断定它来自 JSON 解析失败或某个网络根因。源码可确认的边界缺口是：API 辅助函数把解析失败吞为 `{}`，列表又缺少数组形状校验，异常对象可能导致英文 JavaScript 错误并清空旧列表。

后续修补明确处理响应解析和列表形状错误、保留旧列表，不增加写操作自动重试。它只涉及静态前端，不改变 ReAct/Harness 后端；这项防护补强不等于已经证明首次错误的网络或解析根因，不能用本节 31/38 项接口检查替代页面验证。

该次运行提交为 **`bc2526182534d77c3df3d8784593cfe2b399e57f`**，对应交付源码 **`d5c9144ab6ade2db0eaa4163f71e28cc1a3f8daf`**，只修改 app.js 与源码清单，Python/Java 业务源码、预算、权限未改。完整本地 Docker 构建、48 项 Java 复跑及 Node 语法检查通过；构建日志 `outputs/react-harness-ui-build.txt`，镜像 `sha256:cd3ca2546b655769864b57acd6eb971ea845440a70cca4010f1889a4ba93ecbb`。Render 部署 `dep-dbhbls08v5cc7381fe00` 于 **2026-10-29 11:20:45 Asia/Shanghai** Live。后续文档提交不改变此 runtime；容量和真实模型结果仍绑定 145d5c7/166088a 基线，没有为纯界面修改重复调用付费模型。

`outputs/post-deploy-react-harness-ui.json` 为 **36/36 只读检查通过、0 模型调用**，包括原合成报告完整保持且继续待审。实际 Edge 与应用内浏览器全新刷新、owner 登录后任务列表正常，打开既有合成报告可见 4 个主题检索与观察、停止原因，以及 `Harness · harness-v1 · 11 项动作 / 11 次工具尝试 · 回执一致性：通过`，仍处于人工审校等待状态。截图为 `outputs/render-react-harness-ui-live.png` 与 `outputs/react-harness-live-report.png`，不随源码交付；本次没有批准或评分。

这次新加载成功是浏览器复验事实，不证明首次错误根因已确定或免费服务不会再次超时。全部历史失败、受控试点范围、真实 A/B 待审与正式生产未放行状态继续保留。

## 2026-10-29：企业交付补强的本地与发布前验证

本轮用户明确由本人承担真实业务审阅与日常运维，保持免费托管、现有账号无新增管理员权限、既有 Render/Neon/DeepSeek 资料目的地。没有真人评分或批准，不把责任确认写成业务验收完成。以下先记录本地与发布前证据，实际发布另见后续小节，不将两层混为一项检查。

| 层级 | 已核对结果与受限证据 | 说明 |
|---|---|---|
| Python 完整回归 | `outputs/enterprise-closeout-pytest.txt`：586 passed、8 skipped、13 项第三方 warnings，111.12 秒 | skipped 不算通过；可能在收集后加入的 PostgreSQL 专项另记，不加成 587 个完整回归 |
| 解释忠实度专项 | assessor 新旧 56 项通过；Ruff E/F/I 通过 | 新增 24 项合成回归包含反向否定来源、未引用支持、有限纠错及固定上下文；属于完整套件子集 |
| 旧真实解释只读复核 | 两份十条观察中，拒绝三条此前已识别越界，其余七条保留；两份文件 SHA 前后相同 | 只验证已知模式，没有修改、评分或批准旧报告，也不代替真人原始来源核验 |
| 独立质量评价 | 新增及原后端回归共 71 项；独立 PostgreSQL 17 schema 迁移、四并发评价 1 项通过 | 绑定本人、修订和语义哈希；评价不审批，旧报告可按明确兼容边界评价，不回填分数 |
| 员工凭证生命周期 | `outputs/access-lifecycle-python.txt`：16 项；`outputs/access-lifecycle-java.txt`：两个真实 Java 类专项 | 10 个合成员工、30 次本地配置操作及 REST 阶段核验；非真实员工发放或生产令牌撤权 |
| Java 镜像构建 | 共 50 项测试、0 failure/error、1 skipped，即 49 passed；桥接专项另行实际通过 | 跳过项不记通过，专项与镜像测试不重复相加 |
| 浏览器连接单测 | Node 8 项通过 | 用户触发、最多五次 health GET/总计 90 秒、取消与失败边界；不是云端持续可用性 |
| 镜像内容核对 | `outputs/enterprise-image-verification.json`：31 个已安装 Python 源文件和打包静态文件与预期源码匹配 | 不把镜像构建完成当作平台 Live；源码、镜像与运行提交需分别绑定 |

本次完整运行后新增了 opt-in PostgreSQL 用例，当前 collection 为 595 项；收集数不是通过数，保留 **586 passed / 8 skipped** 的实际整套结果和独立 PostgreSQL 1 项。Ruff `E,F,I` 排除 `E501` 后通过；核心 `graph.py` 另有一条中文长行，操作脚本有既有 58 项行长样式问题，不宣称全量 Ruff 全通过，也没有为样式规则扩大运行改动。

本地镜像为 `sha256:3489baf365254a9bbec22d1c7d0a89371bcc5722d9bbb2d791f8422393d9c19a`。`outputs/enterprise-review-capacity-1ed889846e8b.json` 记录其在 **0.1 CPU / 512 MiB** 下，10 个合成用户的 10 个任务全部到达待审，0 工具失败、10 次同人重放归并、10 次跨用户拒绝、10 次领取、审计重建峰值并发 **2**。应用峰值 **303.699 MiB**，无 OOM；数据库在该应用资源预算外。冷启动 **139.321 秒**，任务至待审 **34.495–109.504 秒**，中位 **78.898 秒**，本样本 nearest-rank p95 与最大值同为 **109.504 秒**。277 个逻辑请求产生 358 次尝试，**81 次明确 gateway_busy** 均有限重试，单请求最多 9 次、0 耗尽。此为规则模式、合成资料、0 模型调用，不是零 HTTP 错误、持续云端吞吐或正式 SLA；此前失败历史保留。

`outputs/enterprise-review-predeploy-backup.json` 和 `outputs/enterprise-review-predeploy-restore.json` 记录发布前实际云库加密备份 **626.8 秒**、隔离恢复 **6.01 秒**。21 张表、资源所有者、审计链和检查点身份均核验通过；源库破坏性操作 **0**，本次隔离恢复副本已删除。它是一次真实恢复演练，不能推定定时备份、异地留存、故障接管或公司 RPO/RTO 已落实。

**截至上述发布前验证阶段尚未部署、未做新真实配对**，这些本地检查和备份没有调用付费模型。后续实际模型结果另记，不能把本阶段零模型请求推广为整个发布周期零模型费用。

代码包括 `source-faithfulness/2`，将选段转述与原始公司表述分开，并拒绝三种已识别的无证据升级；新实验与 canonical 工作带策略版本，旧执行策略和旧报告不改。独立 `quality-1to5-v1` 评价不以事先批准为前提，完整报告快照与内容绑定留存；离线审阅包校验验收记录、各策略 request_hash、修订和哈希，表格保持空白。操作和剩余人工门禁见 [ENGINEERING_CLOSEOUT.md](ENGINEERING_CLOSEOUT.md)。

### 本轮首次实际发布与新真实配对

运行提交 **`27f229a22ab6abf93a5ddcf98f4a24412804ee7f`**，交付源码 **`c311d0e144c07acd4df40d8e48f633b1029d0ba8`**。Render 部署 `dep-dbhhbjm1egvs73fiumdg` 于 **2026-10-29 17:48:33 Asia/Shanghai** Live，截图 `outputs/render-enterprise-review-live.png` 已核对。首轮 **77/77 只读检查通过**，包括原报告完整保持、无人评分/批准、新解释策略、身份权限、跨人隔离和静态文件哈希，0模型调用；原记录已归档为 `outputs/post-deploy-enterprise-review.previous-20261029T100006311808Z.json`，不被最终记录覆盖。

随后在同一已批准官方年报选定事实/短摘录范围，新建真实 DeepSeek 配对；`outputs/enterprise-review-real-pair.json` **11 项技术检查全部通过**。两组各有 **14 项 oracle 指标、4 条引用、5 次真实请求**（规划四次、解读一次）。A usage 为输入 6,422、输出 593、总计 **7,015 token**；B 为输入 6,552、输出 594、总计 **7,146 token**，均 available、无缺失，金额 unavailable。轮询最大观察到同时 running 两项，不是原子数据库快照或持续压力测试。

两份新报告均 needs_review / waiting_review；旧报告未替换，真人评价、旧评分与批准均未提交。受限审阅包 `outputs/enterprise-review-human-packet-20261029/reviewer/review.html` 及空白 CSV 已生成；原始报告、映射、私有标识与选段不进入源码仓库。

`outputs/enterprise-review-real-content-audit.json` 是 **AI 复核，非研究员评分或独立盲审**：十条观察精确引用及新门禁通过、报告文件哈希不变，未重复上一轮四类具体表现；未在所审十条解释中发现 P0/P1 捏造或把潜在风险写成已发生，但这不是完整语义认证。仍有两处 P2 范围限定：两组单一分部推断和一组毛利率贡献未拆分，应明确只依据本次授权选段，不穷尽完整年报披露。AI 参与选段、oracle 和实现，不能替本人裁定或宣布 A/B 优胜；旧四项 P2 也不自动结案。本次真实请求按量付费，金额未知，新增托管费为零。

### 部署源可见性发现、纠正与历史扫描边界

本轮只读核对发现既有部署源仓库 `chenxi-fundamentals-agent` 为 **public**，与此前私有交付边界不一致。已按用户指令通过官方 API 改为 **private**，记录 `outputs/deployment-repository-visibility.json`；新交付仓库 `chenxi-enterprise-fundamentals-agent` 维持 private。不能把当前私有状态反写成从未公开。

`outputs/enterprise-source-delivery-verification.json` 核对两个仓库当前均 private，HEAD 与对应远端一致，138 项树文件一致、137 项清单文件摘要全部匹配。部署源可达历史扫描 **20 commits / 325 blobs**，交付仓库 **8 commits / 213 blobs**；禁止路径命中 **0**，对 **11 项指定已知凭证或派生哈希**精确匹配命中 **0**。这些是限定路径与已知值检查，**不证明没有未知密钥、业务正文、不可达对象，也不能证明公开期间未被读取、缓存或克隆**。不得将零命中写成“历史无泄漏”。

同一 `27f229a` 从已改为私有的部署源重新构建成功，最终部署 `dep-dbhhgu8473hc73a0u6jg` 于 **2026-10-29 17:59:12 Asia/Shanghai** Live；截图 `outputs/render-enterprise-review-private-source-live.png`。它验证私有源仍可构建部署；不新建实验、不重复模型。首次17:48:33发布保留，平台Live与下面应用复验分层记录。

最终扩展只读复验首次在93项记录中未通过，触发 `new_report_request_policy_pending`；此前新报告完整等值检查已通过。源码核对确认是新增验收 helper 跨哈希域误比：run外层哈希覆盖完整envelope，报告内哈希覆盖规范化ResearchRequest，原配对验收保存后者。helper改为同域比较，仍强制报告全量等值及验收记录的 `report_sha256`，没有放宽完整性。已部署代码和报告未改；原失败JSON保留在 `outputs/post-deploy-enterprise-review.previous-20261029T100241461771Z.json`，不记作通过，也不归为运行代码故障。

修正后的最终 `outputs/post-deploy-enterprise-review.json` **121/121检查全部通过，write_requests=0、model_calls=0**，绑定上述私有源部署及同一runtime。新旧四份真实报告和既有合成报告全量一致，待审状态保留、0旧评分/0独立评价/0批准；新Harness、内容哈希、解释策略、服务端身份隔离和权限核验通过。121是检查项而非研究任务数，不能与首轮77、失败记录93或真实配对11相加。本人真实审阅、新两处范围P2、员工交付与持续运行目标仍未完成。


## 2026-10-30：来源实证、解释范围修复和新真实配对

运行源码 `4a5f9fed341c1bfccb8c8c33acdffafb098bf978` 于 **2026-10-30 10:05:36 Asia/Shanghai** 在 Render 显示 Live；对应交付源码为 `49d921cd7f15d6a2b03d01d8de01750dbb23f70f`。平台日志与所构建提交记录在 `outputs/acceptance-20261030-render-live.json`，截图 `outputs/render-scope-v3-live.png`。工作流仍为 `fundamentals-python/4`，解释策略更新为 `source-faithfulness/3`；旧报告、旧检查点和既有审阅包不改写。后续文档提交不改变这里的运行版本。

本日源页核验发现，已授权 FY2025 物理第 85 页明确按应用披露收入，第 86 页确有对应表。单一报告分部不能推导应用收入无法分析；旧解释的 SCOPE-01 不应原样放行，SCOPE-02 的毛利率贡献缺失也应限本次选段。这是 AI 复核意见，不替用户拒绝、评分或批准。已核对 10 个授权页、23 条字段映射和 27 项来源行检查，14 项精确分数复算与旧两份报告共 28 次比对通过；金融数字通过与定性解释需修正是两个不同结论。

- 本地完整命令 `.venv\Scripts\python.exe -m pytest -q`：**633 passed、9 skipped、13 warnings，79.53 秒**，原输出 `outputs/acceptance-20261030-pytest-final.txt`。9 个 skipped 不记通过；不与旧全套或专项相加。
- 独立语义边界 **9/9** 通过，见 `outputs/acceptance-20261030-scope-review-after-fix.json`。旧十条观察用新门禁重放拒绝四条、保留六条，见 `outputs/assessment-policy3-replay-final.json`；两份旧报告字节不变，没有偷偷修订旧输出。有限规则不构成所有自然语言正确性的保证。
- 本地镜像 `sha256:63561912b63935c89b154eeb792dc87cf2167ca6352cbbf28a9859cec8c76101` 的 31 项已安装 Python 模块及静态资源与预期一致，见 `outputs/acceptance-20261030-image-verification.json`。该摘要不是 Render 构建镜像摘要；未将历史容量测试换标成此新镜像的负载测试。
- 发布后 **87 项只读检查**通过，共 38 次 GET、18.266 秒，0 写入/0 模型调用；该次 health 200、0.882 秒。证据 `outputs/acceptance-20261030-policy3-online.json`。发布前另有 87 项结果，不能相加为 174 个样本或持续可用率证据。已核查的 5 份目标报告（4 真实、1 合成）内容保持，评价和批准没有变化。
- 新真实配对 **11/11 技术检查**通过，两组使用同一获批资料及分析日；每份 14 项指标、4 条引用、5 次实际 DeepSeek 请求，token **7,243 / 7,348**，均 `needs_review`，无人工评价/评分/批准。各组一份、同一使用者，轮询观察到最大 2 项 running，但不是原子数据库快照或持续吞吐测试。证据 `outputs/acceptance-20261030-scope-v3-real-pair.json`。
- 新报告另存的 AI 复核见 `outputs/acceptance-20261030-scope-v3-content-audit.json` / `.html`：十条引句精确匹配，28 次指标及必要来源比对通过，未见 SCOPE-01/02 在当前输出再现，未识别新的实质解释问题；34 个原资料、新旧报告及审阅包保护文件哈希不变。复核者参与过输入/实现且知道策略，**不是独立研究员盲评**。税前利润精度、单一发行人来源与研究用途充分性仍待本人判断，不能称全部语义已证实。
- 新审阅包保留空表。刷新验证标签页重新连接后，页面显示本日 2 项任务/10 次模型请求、每组 1 待审/0 独立评价与正确 token，三评分和理由初始为空，按钮明确“提交评价，不批准报告”。见 `outputs/acceptance-20261030-live-ui.json` 与截图 `outputs/acceptance-20261030-live-evaluation.png`。旧验证标签页刷新前显示过时界面，刷新后恢复当前版本，未改代码或用户原审阅页；这里只记录实际显示检查，不称全交互完成。

发布前第一次备份辅助连接失败，诊断为 URI 空格编码与 libpq 处理不一致；失败和合成往返诊断保留。第二次加密备份耗时 346.47 秒，隔离本地恢复 7.43 秒，23 张表摘要、归属、审计链及检查点身份通过，源库 0 写入/0 生产恢复/0 模型调用，临时明文与恢复副本已清理。证据 `outputs/acceptance-20261030-backup.json`、`acceptance-20261030-backup-diagnostic.json`、`acceptance-20261030-backup-attempt2.json`、`acceptance-20261030-restore.json`；一次恢复不是持续 RPO/RTO、异地故障切换或 SLA 承诺。

此次真实配对共 10 次已记录模型请求、14,591 token，usage 均 available，无已记录调用缺失，**金额仍未知**。本地复核及备份零模型调用不能概括成整个验收零费用。没有新增托管订阅、迁移数据目的地或管理员授权。最终本人评价、批准及持续运行目标仍未完成，具体清单见 [ACCEPTANCE_20261030.md](ACCEPTANCE_20261030.md)。
