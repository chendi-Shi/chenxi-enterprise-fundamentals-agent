# ReAct 智能体循环与 Harness 执行、评测层

更新日期：2026-10-29。这里的 **ReAct 是智能体的决策—行动—观察循环**，本项目实现受限变体；本次没有改为 React 前端。后端基线 `145d5c7a6b0875355a828c5b92db11a41dae19aa` 于 **11:03:03 Asia/Shanghai** 在 Render 显示 Live，工作流仍为 `fundamentals-python/4`，31 项只读与一个新合成任务的 38 项真实模型检查通过。当前界面小修运行提交为 `bc2526182534d77c3df3d8784593cfe2b399e57f`，**11:20:45 Live、36 项只读复验通过**，未改变 Python/Java 业务逻辑，也未重跑付费模型；不能把基线真实模型检查改记为此 UI 提交的新运行。完整记录见 [VERIFICATION.md](VERIFICATION.md)。

## 各层分别做什么

| 层 | 职责 | 不应从该层推出的结论 |
|---|---|---|
| ReAct 决策循环 | 从可信任务和已验证观察中选择下一项允许的行动，执行后记录观察，再决定继续、有限补查或停止 | 不是任意工具执行权，不是模型隐藏思维链的导出，也不保证解释语义或因果为真 |
| LangGraph | 保留现有节点编排、持久检查点、中断与审校恢复，将每一步状态串起来 | 框架本身不提供财务口径、用户权限和来源真实性保证 |
| 执行 Harness | 为工具执行提供统一的受限入口，保留执行状态、尝试及资源边界，供循环读取可核验结果 | 不是能回滚任意外部副作用的沙盒，不能把超时当成远端绝未执行 |
| 评测 Harness | 在固定合成输入和可控失败下检查工具执行、依赖、重放、治理及结果契约；循环行为另由 ReAct/图测试核验 | 自动断言不是研究员盲评、真实业务正确率、企业认证或 A/B 胜负 |

## 循环中真正反馈给模型的内容

新任务使用 `react-v1` 状态；动作和观察有固定 schema。决策理由是短的代码枚举，表示“覆盖未查主题”“按允许条件补查”等可审计用途，不是自由生成的长推理正文。观察来自已执行工具及独立引用核验，只带状态、固定错误码、计数和经过验证的 citation ID。资料正文、财务数值、权限和凭证不混进这些观察字段。

```mermaid
flowchart LR
  S[固定研究快照与门禁] --> D[读取可信观察并选择允许动作]
  D --> H[Harness 与工具注册表校验执行]
  H --> O[验证输出与引用，形成结构化观察]
  O --> D
  D --> F[停止原因与已验证结果]
  F --> R[定性解读及报告，进入人工审校]
```

循环继续沿用确定性财务计算、原始快照绑定、公司/PIT 过滤、版本冲突、工具权限和引用门禁。模型不能用一个结构正确的动作修改身份、财务输入、DCF 假设或扩大资料授权。财务核心或引用门禁失败仍阻断，不能靠把失败标成“可选”绕过。

每个报告修订轮次的研究工具调用最多 6 次、规划纠错最多 2 次，整个任务允许人工修订最多 2 次。每轮每个主题最多一次额外 followup，且只在允许的空结果或暂时失败观察后发生；必须给尚未检索的必查主题保留预算，不能通过循环反复搜索同一主题而挤掉必查项。工具注册表自身的有限重试、模型结构校验重试和图层补查是不同概念，实际尝试要分别记录，不能把多次真实调用合并伪装为一次。

报告中的结构化循环记录用于回答“选了什么、工具实际返回什么、为何停止”，不会把模型自己声称“成功”当成观察。已有财务、证据、缺口和人工审校字段继续保留；停止不表示资料完整或报告获准使用。

结构定义见 [react.py](../src/fundamentals/react.py)，模型适配见 [planner.py](../src/fundamentals/planner.py)。每项动作含 `id`、`kind`、`topic`、`query_profile`、`reason_code`；`kind` 为 retrieve/replan/stop，检索只能使用服务端 base/followup 查询词表。观察含 `action_id`、主题/查询配置、`status`、固定 `error_code`、`result_count`、`evidence_ids`、`attempts`。

`report.react` 的 `coverage` 区分 `required_topics`、`attempted_topics`、`evidence_topics` 和 `unresolved_topics`：尝试过一个主题不等于找到证据，找到可精确引用的片段也不等于业务证据充分。`COVERAGE_ATTEMPTED` 不能译为“事实已证实”；`BUDGET_EXHAUSTED` 不能译为“研究已完整”。

## Harness 如何限制执行和恢复

[harness.py](../src/fundamentals/harness.py) 中的 `ExecutionHarness` 是服务器创建的工具执行入口，继续委托 [ToolRegistry](../src/fundamentals/tools.py) 做工具 schema、权限、审计、依赖关系和并行控制；不是操作系统隔离环境。它绑定 tenant、subject、run 和固定请求的哈希，恢复时核对版本、政策及执行回执。

| 默认限制 | 计算口径 |
|---|---|
| 64 个 action | 当前任务所有修订累计的 Harness 执行回执上限，不是允许模型补查 64 次；ReAct 每轮仍最多 6 次研究调用 |
| 96 次 tool attempt | 每次处理器尝试单独记账，含注册表内部重试；不等于模型 HTTP 请求数，也不是金额预算 |
| 720 秒活动节点累计时间 | 记录实际活动节点耗时，不计算等待研究员审校的时间；外层 worker 每次运行的默认 360 秒预算和各层 I/O 限制仍有效，不是 720 秒端到端 SLA |
| 2,000,000 字节 Harness journal | 限制执行日志，不是整个 LangGraph 检查点或原始资料的体积限制；超限停止新增执行并返回明确门禁错误 |

回执绑定 action ID、工具、参数/依赖哈希、结果哈希及前一回执哈希。已保存的同 ID、同指纹动作可以重放结果；不同指纹不能挪用旧成功，并发中的相同 ID 也不能再执行一次。重放仍须经过生产实时权限/审计回调，不能因为命中回执就越权读取。

Harness 用于重放的完整 ToolResult 缓存保存在私有图检查点；`report.harness` 只记录哈希、状态、错误、尝试及重放摘要。财务、证据与定性解读仍按原报告契约持久保存，不能把这句话理解为报告不含资料内容。`report.harness.verified` 来自 `verify_summary()` 对摘要和回执链的一致性检查，状态与错误码也纳入哈希。它**不是数字签名、外部不可篡改审计、对数据库管理员的防护或财务正确性认证**。数据库所有权、实时权限、租约 fencing、生产审计和日额度仍是另外的必要控制。

进程在回执进入 checkpoint 前崩溃，尚未提交的只读动作可能再次执行；取消也可能不能即时终止线程或已发送的模型请求。因此 Harness 不承诺任意外部副作用 exactly-once、零重复费用或完整供应商账单。跨用户长期记忆不会因这个执行日志而开放。

## 上下文压缩和原始资料保护

ReAct 不放开已有 [context.py](../src/fundamentals/context.py) 边界：

- 公司、分析日、口径、问题、假设、反馈和未解决冲突原样固定；固定部分放不下就明确失败，不削减数字或改写假设。
- 定性解读 payload 默认预算为 6,000 个 UTF-8 字节计数单位，最多 8 段证据、每段最多 1,000 字符、12 项代码生成的历史事件。这是 payload 的保守计数，不是供应商实际 token 或整个请求窗口。
- 历史只保留动作、状态、引用等代码字段，不让模型自由摘要财务数字或来源正文。证据整条纳入或排除，并保留原引用及排除记录。
- 检索语料的 4,000 块硬门禁先完整核验快照和版本关系；超限不会只取前面部分并隐藏后续冲突。原始资料仍保存在授权资源快照中。
- 引用必须属于本次实际送入解读器的证据；某片段被预算排除后，不能在模型结论中继续引用。模型精确引用仍不证明该解释与原意相符。

受控观察只是给下一步行动提供有限反馈，不替代解读器已有的 ContextPacket，也不将省下的上下文字节冒充计费 token。用量统计只汇总经过校验的真实 provider usage；缺失不算零，金额无可靠依据时不可用。

## 旧 v4 任务、报告与去重

工作流版本、研究请求 schema、请求哈希及原执行政策不因这次功能添加而改写。服务端的运行版本参与新提交的 canonical work key，使新建任务能够使用 ReAct；这个版本不是客户端可选的权限或自由参数。

已有 `run_id`、显式旧 idempotency key 的重放及不带 `react_version` 的旧 v4 检查点保留 legacy 路径。已待审报告不补造 ReAct 历史，不因部署自动重新调用模型、批准或评分；旧报告的读取、修订与批准仍需原身份、快照和修订号校验。服务端 `agent_runtime_version=react-harness/1` 参与新提交的 canonical work key，普通新提交可以建立新版本工作，不会直接把旧版结果计为新循环的成功；显式旧 key 仍保留原幂等语义。

这里的兼容专指仍满足既有执行政策的 v4。更早的 v2/v3 或政策不匹配检查点仍按现有门禁处理；不能把“旧 v4 兼容”写成任意旧任务都可恢复。

## 本地操作与可复现评测

安装项目依赖后，在项目根目录执行。以下命令使用 Windows 虚拟环境；Linux 将解释器路径改为 `.venv/bin/python`。

```powershell
.venv\Scripts\python.exe -X utf8 -m pytest tests/test_react.py tests/test_react_graph.py tests/test_harness.py -q
.venv\Scripts\python.exe -X utf8 scripts/evaluate_harness.py --output outputs/harness-evaluation-local.json
```

CLI 见 [evaluate_harness.py](../scripts/evaluate_harness.py)，固定评测定义见 [harness_eval.py](../src/fundamentals/harness_eval.py)，相关测试见 [test_react.py](../tests/test_react.py)、[test_react_graph.py](../tests/test_react_graph.py)、[test_harness.py](../tests/test_harness.py) 和 [test_graph.py](../tests/test_graph.py)。输出文件若已存在，CLI 拒绝覆盖；复跑应更换文件名，保留此前失败记录。退出码 0 表示全部固定案例断言通过，1 表示至少一项失败。

评测无需 token 或模型配置，不调用外部模型，不连接生产库，也没有 live 开关。17 个案例覆盖：未知工具、越权、参数语义、身份覆盖、可选依赖失败、核心失败、只读重试、写操作不重试、action/attempt 预算、检查点重放及冲突、私有范围、回执不一致、执行期限、审计失败即拒绝、SQLite 持久预算/撤权，以及并发 canonical 去重/租约提交校验。工具处理器使用固定合成结果；治理案例中的 provider effect 也是脚本事件。

JSON 输出记录 `suite_version`、`harness_version`、相关源码 SHA-256、`mode=offline_scripted`、`data_basis=synthetic_only`、`real_model_calls=0`、逐案例断言与汇总。检查点恢复和本地 SQLite 成功不证明生产 PostgreSQL、供应商或托管服务可用；`passed` 仅指这些已声明断言通过，不是投资结论正确率。

## 本轮已确认的证据与未完成项

| 证据 | 本地结果及适用范围 |
|---|---|
| 完整 Python 回归 | `.venv\Scripts\python.exe -m pytest -q`：519 passed、8 skipped、13 项第三方 deprecation warnings，84.91 秒；证据 `outputs/react-harness-pytest.txt`。跳过项不算通过，不与以下专项数量相加 |
| 最终源码静态检查 | Ruff `--select E,F,I` 通过；完整回归后仅增加两行 lint 注解、重命名测试局部变量，不改变运行行为 |
| ReAct、图、规划与实验回归 | `.venv\Scripts\python.exe -m pytest tests/test_react.py tests/test_react_graph.py tests/test_graph.py tests/test_planner.py tests/test_experiments.py -q`：83 passed，12.28 秒；其中 ReAct 两文件共 17 项，验证空结果后真实切换查询、暂时失败后有限补查、引用失败阻断、修订累计和日志缺失拒绝，不是 83 份真实投研报告 |
| 固定离线 Harness 评测 | 最终源码重新执行后 `outputs/harness-evaluation-release.json`：17/17 案例通过，真实模型调用为 0；先前 `harness-evaluation-20261029-integration.json` 和 `harness-evaluation-20261029-checkpoint-bounds.json` 保留为历史，不用旧源码哈希替代当前记录 |
| Harness 边界专项 | `tests/test_harness.py`：34 passed，2.20 秒；含小预算下拒绝记录仍能恢复、并行结果预留和尝试计数的新增测试 |
| 最终联合专项复跑 | 上述三文件 pytest 命令：51 passed，13 warnings，10.11 秒；在日志大小边界修复后共同验证 ReAct、实际图和 Harness。这与 83 项回归有重叠，不累加成独立覆盖数量 |
| 旧 v4 跨进程恢复 | 最终源码复跑 `outputs/react-upgrade-final-compatibility.json` 通过：旧提交 `170f1ae` 的 worker 保存合成 SQLite 检查点并退出，当前 worker 恢复后模拟批准成功；财务、工具结果、usage 和 request hash 保留，审计链有效，恢复模型调用为 0。先前 `react-upgrade-compatibility.json` 保留为历史 |
| Java 构建与回归 | 本轮最终 Java 构建阶段及 48 项测试通过（含 HTTP/1.1 真实上游和脱敏错误分类测试）；不代替 Python 新循环测试、完整镜像容量或云端验证 |

上述原始输出保存在本地验收目录，未随仓库公开。跨进程恢复测试的“批准”仅为合成程序操作，**不是对任何真实报告的人审批准**。ReAct 后端基线完整回归、镜像容量和实际模型核验绑定 `145d5c7` / 交付源码 `20d9205`；当前界面小修运行提交为 `bc2526182534d77c3df3d8784593cfe2b399e57f`，对应交付源码 `d5c9144ab6ade2db0eaa4163f71e28cc1a3f8daf`。后续文档提交不改变 runtime，交付 SHA 不当作部署 SHA。

本轮复核曾发现：超限后用错误回执替换大结果，错误回执本身仍可能超过 journal 预算，导致保存后无法用同预算恢复。现已在执行前为并行中的拒绝回执及元数据预留空间，返回后重新核对其他在途预留，导出再做硬校验；不能把“返回失败码”误当作“状态一定可恢复”。这项修复仍属于本地证据。

## 容量复测与保留的失败

首个新镜像 `661b49d` 在 512 MiB / 0.1 CPU 下第一次容量探针失败：10 个不同用户的任务均已提交，随后两次重复 POST 返回 `503 python_service_unavailable`。探针没有自动重试这些结果不确定的写请求，原始失败保存在 `outputs/react-harness-capacity-f1dd9e29f29d.json`。

同镜像诊断复跑通过（`outputs/react-harness-capacity-diagnostic-4dad83cdd34d.json`）：10 个任务到达待审、最大 2 个活跃领取、10 次同人归并与 10 次跨人拒绝；峰值 282.953 MiB、无 OOM，研究到待审最大 138.532 秒。一次性采样记录 `outputs/react-harness-capacity-metrics.json` 显示当时无 PostgreSQL 锁等待/阻塞/死锁、容器无重启，但 CPU 配额持续耗尽。不能用这次采样证明此前两次失败的具体原因，也不能用复跑成功删除失败记录。

后续 Java 变更明确使用 Python 服务支持的 HTTP/1.1，并记录固定失败类别、异常类名及代理耗时；不记录消息、堆栈、URL、身份、令牌或正文。5 秒连接、20 秒请求、6 个转发准入和不自动重试写请求的规则保持。该变更改善协议匹配与诊断，不能称为已经证实上述 503 根因；最终镜像容量及云端发布证据另行记录。

最终镜像 `sha256:166088a7fc39771e5bc0a2a7a0f3de3a210c3a1caa5b0c6e200968aa393bcfdc` 的独立复测通过，证据 `outputs/react-harness-capacity-final-9d878d4a0e5f.json`：10/10 待审、0 工具失败、10 次同人去重和 10 次跨人拒绝，领取 10/峰值并发 2；冷启动 174.598 秒、任务至待审 42.566–117.502 秒、中位 85.552 秒，峰值 278.105 MiB、无 OOM。308 项逻辑 HTTP 请求发生 379 次尝试，71 次明确 gateway_busy 经有界重试完成，最多 7 次尝试、无耗尽。规则模式零模型调用，不代表真实模型容量或持续可用率。

云端发布前两次免费实例唤醒/预检分别出现 ReadTimeout，原始 `outputs/react-cloud-preflight-first-timeout.json`、`outputs/react-cloud-preflight-second-timeout.json` 保留；第三次 `react-cloud-preflight.json` 才通过。它们不是新版本发布通过的证据，也不能根据随后成功就声称休眠影响已消失。

## 此次云端运行证据

`outputs/post-deploy-react-harness.json` 记录 31/31 只读检查通过：旧 Kioxia 两份真实报告字节保持、继续待审、0 人评分/批准，现有 owner 仍无管理员权限。`outputs/live-react-harness-dep-dbhbdgm1egvs73f3d0l0.json` 的新合成任务 38/38 检查通过，脚本时段为 03:03:58.913–03:04:28.977 UTC；这不是纯推理延迟或持续吞吐测试。

真实 `deepseek-flash` 共 5 次请求（4 planner、1 assessor），用量为 6,550 输入、648 输出、合计 7,198 token；usage available，缺失 0，金额 unavailable。财务和必要工具通过，5 条解读精确引用校验通过，报告 `needs_review`，未人工批准。

`report.react` 中 4 个研究动作都有配对观察，随后以 `COVERAGE_ATTEMPTED` 停止；本次都是 base 查询，没有用该正常成功样本声称云端 followup 故障路径已验证。`report.harness` 有 11 个动作、11 次工具尝试，0 replay、blocked=false、verified=true，并通过本地 `verify_summary` 复验。该哈希结果表示记录一致，引用覆盖表示选段存在，均不是语义真值或签批。

当前界面小修 bc252618 于 11:20:45 Live，36 项只读检查及 Edge、应用内浏览器的全新加载/登录/列表/报告显示复验通过，0 新模型调用。首次列表 `rows is not iterable` 与刷新恢复的观察保留，原始响应未采集；修补增加解析及数组形状保护并保留旧列表，不证明首次故障根因已确定。当前报告仍可见四项检索与观察、Harness 11 动作/11 尝试及回执一致性通过，未人工批准。

## 业务限制

新代码已部署并完成上述技术核验。离线评测的零模型调用与此次云端 5 次按量调用分别记账，不能合称发布全程免费；具体费用未知。没有提交真人评分或批准，也未用这一个合成任务证明 ReAct 改善了真实投研质量。

当前 Kioxia 两份真实报告保持待审，四项 P2 仍需研究员判断。ReAct 和 Harness 可以让路径、失败、预算与结果契约更可观察，不能自动关闭这些语义问题、完成真实 A/B、提供生产 SLA，或改变免费托管、真实资料授权和 owner 无管理员权限的决定。
