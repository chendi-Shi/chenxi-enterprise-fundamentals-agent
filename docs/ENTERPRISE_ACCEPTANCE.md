# 企业研究 Agent：要求与验收证据

## 本轮工程补强已发布，业务评价仍待本人完成

用户已明确由本人担任真实业务审阅者及日常运维负责人；不再把“尚未指定本人角色”列作缺口。真实评分、四项旧报告 P2 裁定、员工令牌交付、持续备份执行和正式运行目标仍须分别留下实际记录。现有账号不新增 `admin:governance`，没有新订阅或新数据目的地。

最新 `source-faithfulness/3` 随 `4a5f9fe` 于 2026-10-30 10:05:36 上海时间发布，阻止将选段缺失扩大为完整披露缺失或公司无法分析。发布后 87 项只读检查、新真实配对 11 项技术检查通过，Python 完整回归 633 passed / 9 skipped；新两份十条解释未重复目标范围问题，仍待本人实际评价。今天已完成 23 表发布前快照的加密备份与隔离恢复。此前 `27f229a` 的独立评价、员工生命周期及 121 项等证据继续保留，不累加为业务正确率。最新范围见 [今日验收](ACCEPTANCE_20261030.md)，历史见 [ENGINEERING_CLOSEOUT.md](ENGINEERING_CLOSEOUT.md)、[VERIFICATION.md](VERIFICATION.md)。

## 当前放行结论：仅受控试点，正式生产验收未完成

已发布真实服务并通过下列自动技术检查，不等于已达到公司日常正式投研使用标准；浏览器检查与后续修补也须单独记录。当前仅放行本人独立令牌、公司逐份批准的脱敏资料、研究员复核的受控试点。

| 正式生产验收项 | 当前证据与缺口 | 放行状态 |
|---|---|---|
| 真实核心投研用例 | 原券商未知口径保持阻断；新 /3 配对各 14 指标、4 引用、5 次模型调用，28 次数值比对通过。AI 十条复核未发现目标范围越界重复；旧问题及原报告保留，尚无本人用途或采纳决定 | 未完成 |
| A/B 业务效果 | 最新配对 token 7,243 / 7,348，两组各一份、同一参与者、真人评价为空。历史各轮分别保留；不能将用量、重复同一案例或有限模式检查当质量胜出及显著性 | 未完成 |
| 可用性与容量 | 10/29 镜像容量证据为 10/10 待审、峰值 2，81 次 gateway_busy 有界重试、无耗尽/OOM，今天没有重跑该容量测试。10/30 新部署后 87 项只读通过；当天首次就绪曾两次超时后约 94.5 秒成功。免费休眠和持续 SLA 仍未关闭 | 未完成 |
| 灾备与故障处置 | 10/30 发布前实际快照加密备份成功，并在全新本地空库恢复 23 表，摘要、所有者、审计链及检查点核验通过。它不含此后新生成的 /3 配对；评价表当时为 0 行。历史 21/16 表证据分别保留；尚无定时异地备份或约定 RPO/RTO | 部分完成 |
| 员工凭证生命周期 | v4 已有运行时撤权及权限收窄；本轮离线轮换/撤销/审计恢复完成 10 个合成员工夹具验证，Python 16 项及 Java 两个实际认证专项通过。本人承担日常运维，但仍未向真人发放、轮换或完成线上离职撤权；现有账号不增管理员权限 | 部分完成 |

SSO 不是当前必需前提：用户已经接受每人独立令牌。免费预算不授权升级付费资源；若未来需要全天稳定运行，应由公司提供满足容量目标的现有资源，或另行明确批准托管预算。上述缺口未关闭前，不将工程测试数量表述为企业生产就绪或业务正确率。

更新日期：2026-10-29。此矩阵描述代码中的执行边界和可复现测试，**不等于企业生产认证、事实正确率或收益承诺**。ReAct/Harness 运行基线 `145d5c7a6b0875355a828c5b92db11a41dae19aa` 于 11:03:03 Asia/Shanghai 发布，工作流仍为 `fundamentals-python/4`。此次 31 项只读检查通过，旧 Kioxia 报告字节保持、继续待审，现有 owner 无管理员权限。新合成任务 38 项真实 DeepSeek 检查通过：5 请求、7,198 token、5 项观察精确引用匹配，财务及必要工具成功；未批准、金额未知。此前 ee1806c 的 31/27 项记录保留为历史，不能将任何一组合成技术检查计入真人业务 A/B。此前界面小修运行提交为 bc252618（交付源码 d5c9144），11:20:45 Live、36 项只读及 Edge/应用内浏览器全新登录/列表/报告显示复验通过，0 新模型调用。首次列表异常、刷新恢复及根因未知的记录保留；不把本次成功当作持续可靠性保障。详细版本见 [VERIFICATION.md](VERIFICATION.md)。

本次已发布 Java 6 代理槽、检索 4,000 块硬门禁及 360 秒整次执行/数据库超时/fencing 修复，见 [RELIABILITY_ACCEPTANCE.md](RELIABILITY_ACCEPTANCE.md)。新增托管费为 0，模型按量付费金额未知；Northflank 注册页 Connecting，未确认注册成功、未授权仓库或迁移真实资料。owner 权限和样本授权范围不变，后续文档/测试专用提交不自动改变运行版本。

本轮发现部署源仓库检查时为 public，已通过官方 API 改 private；交付仓库维持 private。可达历史和指定已知凭证扫描的范围及限制见 [VERIFICATION.md](VERIFICATION.md)，不能由零命中断言公开期间无人访问或没有未知敏感信息。该纠正不删除此前记录。

## 要求、实现与边界

| 用户关注的问题 | 已实现的执行控制 | 代码与可复现证据 | 仍有边界 |
|---|---|---|---|
| ReAct 决策—行动—观察循环 | 新任务以固定 action/observation/reason/stop 选择主题；每轮最多 6 研究调用、2 规划纠错，补查为每主题一次且保留未查必需主题预算；旧 v4 checkpoint 走 legacy | `react.py`、`graph.py`、`planner.py`；`test_react.py`、`test_react_graph.py`；实际云任务四动作/四观察后受控停止 | 是受限 ReAct，不输出隐藏思维链，不保证发现所有问题；COVERAGE_ATTEMPTED 与引用存在不代表业务证据充分 |
| Harness 执行和评测 | 绑定服务端身份/任务快照，跨修订累计 action/attempt/活动时间，检查点回执重放仍核查实时权限；17 固定合成安全案例 | `harness.py`、`harness_eval.py`、`test_harness.py`；云报告 11 actions/11 attempts，摘要本地复验通过；旧 worker 跨进程恢复测试 | 回执哈希不是签名或防数据库管理员改写；未提交前崩溃可能重复只读调用，不保证任意外部写 exactly-once、账单完整或真实业务正确率 |
| 模型提出不存在的工具 | 服务端注册表唯一决定工具集合；未知工具返回结构化错误；规划器只选固定主题，图边界再次验证。拒绝后重规划有上限 | `tools.py`、`graph.py`；`test_tools.py::test_unknown_tool_is_structured_and_only_offers_authorized_registry_names`；`test_graph.py::test_unknown_tool_proposal_has_structured_error_and_bounded_replans` | 自定义工具处理器是受信任服务端代码，仍需审查其实现；不允许模型临时注册工具 |
| 工具存在但越权 | 权限和身份来自服务端；执行前验证 tenant/permission；模型参数中的身份、权限字段（含嵌套字段）被拒绝；图阶段另有限定动作集合 | `test_tools.py` 的权限、tenant、嵌套身份测试；`test_graph.py::test_known_but_unauthorized_tool_never_executes_or_replans_identity`、`test_allowed_registered_financial_tool_cannot_be_invoked_from_plan_stage` | 注册表不能自动证明一个新处理器的数据库查询隔离正确；新工具仍必须绑定已授权资源 |
| JSON 正确但业务错误 | 本地 schema 后继续检查固定模板、未查主题、禁止提前停止、必查覆盖；财务另验证币种、期间、范围、PIT、重复冲突和资产负债勾稽；引用独立验证原文快照 | `test_planner.py`、`test_finance.py`；`test_graph.py::test_schema_valid_premature_stop_and_template_drift_are_rejected`、`test_schema_valid_unrelated_topic_is_rejected_before_retrieval` | 只能检查已编码业务不变量，不能保证所有语义真值。引用逐字一致不证明来源真实，也不证明模型的原因解释、预测或管理层表述成立 |
| 部分工具失败 | 并行分支保留成功结果；依赖失败的节点跳过；核心财务/引用失败阻断，不能通过标为“可选”降低门禁；可选资料/模型失败明确列缺口 | `test_tools.py::test_partial_batch_preserves_success_and_skips_failed_dependencies`、`test_critical_failure_blocks_core_even_if_model_marks_call_optional`；`test_graph.py` 的核心/可选分支失败测试 | 可选分支失败后产生的是有缺口的审校底板，不是完整研究结论；不会伪造替代结果 |
| 长上下文丢失关键约束 | 公司、分析日、会计范围、期间、问题、反馈、DCF 假设及未解决冲突原样固定；固定部分过大明确失败；历史只保留代码生成的动作/状态/引用；原文整体纳入或整体排除 | `context.py`；`test_context.py` 的 exact pinned、long history、whole quote、pinned overflow 测试；[CONTEXT.md](CONTEXT.md) | UTF-8 字节数是保守的 payload 预算，不是模型精确 token 数，且不包含系统/schema；不能保证被排除片段与问题无关，需沿保留的来源补查 |
| 新旧文档相互矛盾 | 同逻辑文档、同版本、不同内容哈希为阻断冲突；新版本必须显式 supersedes 才替代；未来可见版本排除；旧快照和替代链保留；未解决冲突不自动择一 | `retrieval.py`；`test_retrieval.py` 的版本、替代链、PIT、歧义测试；`test_graph.py::test_structural_document_version_conflict_blocks_conclusion` | 能检测结构化版本冲突；不能穷尽不同文档之间所有自然语言矛盾。模型的 potential_conflict 只是带两处引用的待核查提示 |
| 多 Agent/重复请求执行两遍 | 同一 tenant、subject 和规范化研究输入（含策略/版本等）归并到 canonical run；领取、会话锁、租约和 fencing 防止过期执行者提交；写工具不自动重试 | `test_private_work.py::test_simultaneous_distinct_submission_keys_create_one_canonical_run_and_one_claim`、`test_work_keys_isolate_actor_tenant_strategy_and_input_versions`；`test_storage.py`、`test_worker.py`；实际 PostgreSQL 探针 `test_postgres_startup.py`，见上线记录 | 去重覆盖本系统研究任务，**不承诺任意外部写操作 exactly-once**。超时前外部服务可能已经执行；后台线程/模型调用可能在取消后短暂继续，新的写工具需自己的幂等协议或补偿 |
| 个人记忆/历史串到另一用户 | 资源默认私有；访问绑定 tenant+subject；run 与 checkpoint 再绑定 request；相同公司/内容不等于授权共享；恢复前核验用户权限和快照 | `test_private_work.py::test_same_tenant_users_cannot_list_read_review_retry_or_research_private_context`、`test_identical_business_snapshot_cannot_resume_another_private_scope`；`test_worker.py` 的撤权测试 | 当前“记忆”是授权资源和研究检查点，没有跨用户共享的模型长期记忆。公司 SSO、组织岗位、共享研究范围需接入真实身份目录后确定 |
| 模型 API 失败或降级 | DeepSeek 使用官方 JSON object 协议，客户端继续本地类型、业务和引用校验；401/网络/空输出/截断/畸形 JSON 不变成成功；尝试有上限；规则模式显式标注，不冒充真实模型 | `model_protocol.py`；`test_model_protocol.py`、`test_planner.py`、`test_assessor.py`；实际 DeepSeek 调用记录见 [VERIFICATION.md](VERIFICATION.md) | 服务商可用性、延迟、限流和未来模型行为不能由应用保证；模型不可用时保留已验证的确定性结果并显示缺口，不偷偷换另一家模型 |
| 用户反馈中的凭证或资料指令外发 | API 在保存已认证输入前拒绝已识别凭证，固定返回 422 `recognized_credential_in_input`；规划器和解读器在 HTTP 前再次检查；识别 DeepSeek 长 `sk-` 样式与已知密钥字段，来源指令仅为未受信任数据；模型不能直接执行工具 | `api.py`、`test_enterprise_adversarial.py`：问题/反馈/异常标签/来源标题/定位/原文/伪造 ContextPacket 等入口中，合成密钥导致 **0 次网络调用**；`test_context.py` 的 source injection 测试 | 模式检查不是完整 DLP，不能识别任意格式秘密。默认 `ALLOW_REAL_DATA=false`；有限真实样本授权及其门禁见下节，不是任意资料外传许可 |
| 模型编造定性观察 | 模型最多读八段已验证授权选段，每段最多一千字符；最多五项观察；引用必须精确匹配已发送片段，选段可能是转述；潜在冲突要求不同对照引用；图边界独立校验。本轮 `source-faithfulness/2` 另拒绝已识别的分析局限误归管理层、现金流变化升级为质量判断和资金来源主次推断 | `assessor.py`；`test_assessor.py`、`test_assessor_faithfulness.py` 共 56 项通过；旧真实十条观察只读重放准确拒绝三条既有问题，文件未改 | 统一标为“模型暂定解读（未证实）”。规则有限，未触发不代表一般语义蕴含、因果、重要性或原始资料真实性已通过；新策略发布状态另记，旧 P2 不自动关闭 |
| A/B 消耗是否真实 | 仅保存服务商返回且通过严格整数、非负、上限、总和检查的 token usage；每个实际尝试计数，包括被本地拒绝的模型答案；按组件/模型/修订汇总；检查点重放不重复累计 | `model_usage.py`、`test_model_usage.py`；报告字段 `model_usage`；[AB_EVALUATION.md](AB_EVALUATION.md) 及本文件下节 | 不用上下文字节估算冒充 token；缺失/超时/格式无效标为未知；进程在 checkpoint 前失败可能漏记。金额无费率配置时不可用，不宣称账单完整 |
| 每人独立访问凭证与限速 | 离线 CLI 为独立 subject 生成凭证，原值只写本地文件，网关存哈希；Python/Java 身份配置一致性和歧义检查；网关按 tenant+subject 限速，超限返回 429 与 Retry-After | `scripts/manage_access.py`、`test_access_admin.py`；Java `GatewaySecurityTest`、`GatewayRateLimitTest` | CLI 改配置后须同时部署身份注册表才生效；不是公司 SSO 或自动入离职同步。限速计数在单个网关进程内，不是跨副本全局配额 |
| 标准 CSV 上传后仍受财务门禁 | `/v1/datasets/import` 复用确定性 JSON/长表 CSV 解析器，限制文件类型/大小并保留每项来源、期间、币种；上传资源绑定个人；真实样本逐次确认和所有者核验不绕过 | `api.py`、`finance.py`；`test_experiment_service.py::test_import_reuses_finance_parser_owner_gate_and_explicit_real_data_policy`；前端使用同一路径 | CSV 必须满足长表字段约定；不自动理解任意 Excel 模型、扫描财报或私有资料库格式 |
| tenant 范围线上 A/B 分桶 | 服务端按实验、tenant、subject、版本稳定哈希分桶；冻结模型/流程/策略配置，不能由客户端指定分桶；共享实验管理单独要求 `experiment:manage`；聚合不开放个人原文 | `experiment_service.py`、`storage.py`；`test_experiment_service.py::test_shared_online_assignment_is_stable_and_aggregate_never_grants_private_context`、`test_http_strategy_override_visibility_permissions_and_rating_schema` | 五五分配是分桶规则，不保证小样本人数相等或组间可比；此轮实现不等于已完成真实员工随机实验，也不能由少量样例宣称显著性 |
| 个人配对工作台与审评分离 | 同人同快照原子创建 A/B 两项、重复归并、容量不足整对回滚；旧已完成报告评分保留。本轮独立评价允许本人对稳定 waiting_review/completed/rejected/blocked 报告评价，绑定修订及语义内容哈希，完整快照保留；不改批准状态 | `test_experiment_service.py`、`test_experiment_evaluation.py`，新增与原回归合计 71 项；独立 PostgreSQL 迁移和四并发评价专项通过。本轮发布状态另记 | 三项 1–5 分必须真人填写，空缺不按零；避免只评价已批准结果的偏差，但仍可能自选择，不是强制盲法、业务正确率或 A/B 优胜证明 |

## Token 用量字段与恢复语义

`report.model_usage` 包含：

- `status`：`available` 表示已记录尝试都返回有效 usage；`partial` 表示只有部分尝试有有效 usage；没有有效计数时为 `unavailable`。
- `attempt_count`、`reported_attempt_count`、`missing_usage_attempt_count`：本研究各次修订累计的实际记录数。
- `totals`：有效计数的 `prompt_tokens`、`completion_tokens`、`total_tokens`；无有效计数为 `null`。`partial` 的总计只是已知下限，缺失不当作零。
- `by_component`：区分 planner/assessor、服务商域名、配置模型；`by_revision`：区分修订。每组的 `reported_attempt_count=0` 时，零合计只代表没有已知计数。
- `cost.status=unavailable`：不从猜测的模型费率换算金额。

请求局部 collector 随异步任务/线程传递，结束时封存。超时线程的晚到响应不能改另一任务或已保存报告。内部 UUID 标识每次实际 HTTP 尝试，事件和该图节点的结果一并进入检查点；同一事件重放只算一次，修订的新请求单独计数，批准恢复不再次调用模型。未知 usage 不阻断有效研究结果。

上述设计不是账务流水：进程在收到响应后、检查点提交前崩溃可能丢失计数；服务商可能对没有返回响应的请求计费。需要对账时，应读取服务商账单与服务器运行记录，不能把 `available` 解读为完整收费证明。旧报告没有此字段仍显示不可用，不回填猜测值。

## 历史回归记录与当前工作流边界

此前边界与新增统计验证使用以下命令（项目根目录，Windows）；当前代码仍可执行这些测试路径，但新增测试后重新运行的数量可能不同：

```powershell
.\.venv\Scripts\python.exe -m pytest tests/test_tools.py tests/test_planner.py tests/test_assessor.py tests/test_context.py tests/test_retrieval.py tests/test_graph.py tests/test_model_protocol.py tests/test_model_usage.py tests/test_enterprise_adversarial.py tests/test_worker.py -q
```

历史记录：上述边界回归当次为 **210 passed**；另一组组合当次为 **110 passed**，均不触发真实模型 API，不相加或当作完整套件。历史审计等待版本为 **427 passed / 2 skips**、部署后 **24 项只读检查**；ee1806c 为 **458 passed / 8 skips**、Java **40 passed**、公网 **31/27**。最新 ReAct/Harness 为 **519 passed / 8 skips、13 项第三方警告，84.91 秒**，Ruff E/F/I 通过、Java **48 passed**、离线 Harness **17/17**；此版本公网 **31 项只读 + 一个新合成任务的 38 项真实模型检查**属于另两层证据。数据库/驱动 **11 passed**、Linux 多进程 **1 passed**、此前独立探针 **10 passed** 与完整套件可能重叠，不相加为独立覆盖数。用户隔离/去重和 PostgreSQL 跨进程结论须结合具体测试，不能把 SQLite 单元测试称为生产并发证明。

上述早期回归曾对应工作流 `fundamentals-python/3`，当前线上工作流已为 `fundamentals-python/4`。历史报告保留阅读，但不同模型/工作流策略的检查点不能当作当前版本报告继续批准或修订；应重新提交研究。worker 拒绝旧版本及缺失策略标识，`test_worker.py::test_legacy_policy_cannot_resume_but_previous_report_remains_readable` 验证这两个情况。最终部署后只读核验确认 /4 正确，原有两份真实报告 JSON 保持不变，仍待审校、零人工评分、零批准；没有为重启核验额外调用模型。

## 本次已批准的真实样本范围

用户明确批准：**仅公司已批准且已脱敏的真实样本**可以存储在当前 Render/Neon，并将研究所需的受限检索片段发送给 DeepSeek；暂采用每人独立 token。后续另明确授权查找夸克样本，并确认了一份具体材料的历史财务表和必要短摘录。此授权不扩展到未经公司批准、未经脱敏或其他真实资料，不允许将整份网盘目录批量上传。

代码默认仍是 `ALLOW_REAL_DATA=false`、`REAL_DATA_POLICY=synthetic_only`。只有同时设置 `ALLOW_REAL_DATA=true` 与 `REAL_DATA_POLICY=approved_sanitized_only`，并通过上传入口的显式 `approved_sanitized=true` 确认与个人资源授权核验，才允许相应真实样本。生产环境的 PostgreSQL、HTTPS 模型端点及身份配置要求继续有效；同一进程的 inline worker 不改变这些资料门禁。数据开关和策略写入 `execution_policy.data_policy`，切换策略后不得复用旧政策研究或旧实验配置。

上传确认是用户对该样本范围的声明，**不代表系统自动脱敏、检查全部敏感内容或替公司完成批准**。凭证模式过滤不能替代人工脱敏与原始财报核验。后续企业保障仍需落实员工入离职与岗位管理、保留和删除制度、持续备份恢复安排、容量/SLA 与审计责任人；SSO 可后续接入，当前已接受每人独立令牌。已完成的工程检查、有限真实样本运行和手动恢复演练，不代表这些持续保障已经建立。
