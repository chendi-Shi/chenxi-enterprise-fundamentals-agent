# 晨曦基本面研究 Agent

主工程为 **Java 21 / Spring Boot 3.5 + Python / LangGraph 1.2 + FastAPI + PostgreSQL**。Java 提供网页、认证和接口授权；Python 负责持久化研究图、财务计算、结构化检索、上下文预算和人工审校。模型使用 DeepSeek，服务部署于 Render，数据与检查点保存在 Neon PostgreSQL。

**解释范围修复已上线：[打开晨曦基本面 Agent](https://chenxi-fundamentals-free.onrender.com)**。当前运行提交 `4a5f9fed341c1bfccb8c8c33acdffafb098bf978` 于 **2026-10-30 10:05:36（Asia/Shanghai）** Live，对应交付源码 `49d921cd7f15d6a2b03d01d8de01750dbb23f70f`，工作流仍为 v4，解释策略为 `source-faithfulness/3`。发布后 **87 项只读检查**及同一获批输入的新配对 **11 项技术检查**通过。两份新报告的十条解释经 AI 逐句复核，未见此前 SCOPE-01/02 范围越界重复；仍待本人评价和批准，尚未完成企业正式生产验收。详见 [2026-10-30 业务验收](docs/ACCEPTANCE_20261030.md)。

此前 `27f229a` 私有源重建于 2026-10-29 17:59:12 Live，交付源码 `c311d0e`，121 项只读检查、新真实配对 11 项及首次 77 项记录继续保留。历史检查不冒充本次新测，旧报告和审阅包没有被升级过程改写。

此前 `bc252618` 于 11:20:45 发布静态页面修补，36 项只读及浏览器全新登录、列表和报告显示复验通过；ReAct 基线 `145d5c7` 的 31/38 项检查另存。首次列表错误、刷新恢复及未确定根因的历史保留，不能用旧浏览器检查代替本次新版界面的全部交互验收。

本目录 **v4（`fundamentals-python/4`）** 包含个人令牌、持久化配对/分桶实验、真实模型用量、上下文预算、运行时撤权与配额、管理员告警收件箱，以及加密备份/隔离恢复工具。已获批官方年报案例的两份真实 DeepSeek 报告，各有 14 项通过独立复算的指标及 4 条引用，均停在人工审校；尚无人工质量评分，不宣布 A/B 胜出。原券商资料的未知口径仍保持阻断。

当前部署仅允许公司逐份批准的脱敏样本，通用 Blueprint 默认仍关闭真实资料。免费服务会休眠，尚未接公司 SSO；用户选择暂不给现有账号管理员权限。密钥、令牌、真实财务资料和私有运行输出均不进入本仓库。

10 月 30 日新真实配对每组均有 14 项 oracle 指标、4 条引用、5 次实际 DeepSeek 请求，token 为 **7,243 / 7,348**，金额未知。此前 7,015 / 7,146 token 配对的两类 P2 范围问题保留；新样本限定到本次选段，不能据此自动关闭旧报告问题、代替本人评价或宣布 A/B 胜出。新增托管费为 0，模型按量付费；Northflank 未确认注册成功、未授权仓库或迁移真实资料，服务仍使用 Render/Neon。

已发布补强包括解释忠实度策略、独立于批准的质量评价、员工令牌生命周期和用户主动唤醒连接。本次 Python 完整回归 **633 passed / 9 skipped**，独立语义边界 9/9、发布前加密备份及 23 表隔离恢复通过；此前 586/8、Java 49/1 和容量证据保持原版本归属，不累加。新页面刷新后显示两份待审、正确用量及空评价字段，未提交评分或批准。本人已担任业务审阅者与日常运维负责人，没有因此新增管理员权限；剩余用途、质量和运维判断见 [今日验收记录](docs/ACCEPTANCE_20261030.md)。

**仓库可见性纠正：**本轮检查发现既有部署源仓库为公开状态，与此前私有交付边界不一致；已通过官方接口改为私有，新交付仓库维持私有。可达历史的禁止路径及11项指定已知凭证/派生哈希检查均零命中；不能证明没有未知敏感内容或公开期间未被访问、缓存、克隆。处理范围见 [VERIFICATION.md](docs/VERIFICATION.md)，不宣称“历史无泄漏”。

从这里阅读：

- [用户全部问题、答复、证据与未完成项](docs/USER_QUESTIONS.md)
- [v4 实现及框架能力边界](docs/V4_IMPLEMENTATION.md)
- [逐次验证与实际部署记录](docs/VERIFICATION.md)
- [企业正式验收缺口](docs/ENTERPRISE_ACCEPTANCE.md)
- [可靠性修复、容器与最新云端验收](docs/RELIABILITY_ACCEPTANCE.md)
- [新仓库与线上部署的对应关系](docs/REPOSITORY_HANDOFF.md)
- [ReAct 智能体循环与 Harness 执行、评测层](docs/REACT_HARNESS.md)：519 passed / 8 skipped、Java 48 项、离线评测 17/17、当时最终镜像容量及对应云端核验通过；这是受限 ReAct 智能体循环，不是 React UI。

## 代码入口

| 文件 | 责任 |
|---|---|
| `src/fundamentals/graph.py` | 真正的 Python `StateGraph`，数据加载、规划、检索、引用校验、定性解读、报告、人工中断与恢复 |
| `src/fundamentals/tools.py` | 工具白名单、权限、Pydantic 参数、业务门禁接口、超时、有限重试、依赖图与部分失败 |
| `src/fundamentals/context.py` | 固定关键条件、精确保留数值、历史压缩、完整证据选取、超预算拒绝和缺口记录 |
| `src/fundamentals/retrieval.py` | 公司/披露日期/文档类型过滤、明确版本替代关系、历史时点、关键词相关性检索、原文定位 |
| `src/fundamentals/finance.py` | Decimal 确定性指标、口径校验、FCFF/FCFE DCF 与敏感性分析 |
| `src/fundamentals/planner.py` / `assessor.py` | 模型只能选择受控研究主题、提出有授权选段引用的暂定解释；选段可能是转述，不能冒称公司原话，不能生成计算结果或直接选择身份 |
| `src/fundamentals/model_protocol.py` | 按可信端点选择 DeepSeek JSON 模式或兼容网关的严格 Schema 协议；输出仍须本地校验 |
| `src/fundamentals/model_usage.py` | 请求局部的真实 token 用量收集、修订累计及恢复去重；缺失不估算为零 |
| `src/fundamentals/experiment_service.py` | 个人配对实验、tenant 在线分桶、私有样本与描述性统计 |
| `src/fundamentals/api.py` / `security.py` | 内部 API、签名身份、租户约束、防重放、快照、审校版本检查 |
| `src/fundamentals/storage.py` / `worker.py` | 持久化队列、租约、幂等、审计链、检查点与进程恢复 |
| `src/fundamentals/governance.py` / `operations.py` | 运行时收窄权限、暂停身份、配额、主动刷新告警和处置记录 |
| `src/fundamentals/backup.py` | PostgreSQL 快照加密备份、全新隔离目标恢复与完整性核验 |
| `java-gateway/src/main/java/com/anatole/research/` | Spring Security、固定接口路由、权限校验、签名转发 |
| `java-gateway/src/main/resources/static/` | 中文工作台：上传、任务、证据、冲突和人工审校 |

## 启动

Linux 主机需 Docker Engine 与 Compose 插件。先在安全位置创建配置：

```bash
python3 scripts/init_env.py
docker compose up -d --build
```

初始化不覆盖已有 `.env`。它为本机预览生成随机服务密钥、随机客户端令牌及对应哈希。完整令牌只保存在已忽略的 `.runtime/client-token.txt`，不写日志、不进入 Git。浏览器打开 `http://127.0.0.1:8080`，选择该令牌文件连接，再点“导入合成样例”。浏览器仅在内存保存令牌，刷新后需重新连接。

新初始化的本机配置默认 `APP_ENV=development`；未注入模型配置时，界面明确显示“规则预览”。生产配置必须使用 `APP_ENV=production`、PostgreSQL、HTTPS 模型端点和非空模型配置，否则启动失败。**配置存在不代表该研究任务的模型调用已成功**，报告另有实际模型调用结果和失败状态。

部署到远程主机时把入口置于 HTTPS 反向代理/企业访问网关之后。只暴露 Java 入口；Python 和 PostgreSQL 不应直接暴露公网。Compose 默认仅绑定主机回环地址。

## 模型与权限配置

当前选用 DeepSeek：`MODEL_BASE_URL=https://api.deepseek.com`、`MODEL_NAME=deepseek-flash`，`MODEL_API_KEY` 通过安全配置注入。仅当配置端点的 hostname 精确为 `api.deepseek.com` 时，适配器使用 `response_format={"type":"json_object"}`、`max_tokens` 和 `thinking={"type":"disabled"}`，并在提示中提供 JSON Schema 与合法 JSON 示例；这遵循 [DeepSeek JSON 模式](https://api-docs.deepseek.com/guides/json_mode/)，不是服务端严格 Schema 保证。

JSON 输出仍须通过本地 Pydantic、必查主题、身份范围及逐字引用等校验。空内容、截断、错误结构和违规解释不会作为成功结果输出，重试有上限。其他兼容端点保留原有 `json_schema` 请求协议。端点由管理员配置，用户与模型不能通过研究内容改成任意 URL。

`MODEL_API_KEY` 优先；DeepSeek 端点可使用 `DEEPSEEK_API_KEY` 作为缺省别名，绝不自动回退到 `OPENAI_API_KEY`。首轮 v4 官方年报真实配对已实际调用 DeepSeek；每组 5 次请求，供应商报告总用量分别为 4,671 / 4,978 token，报告仍待研究员审校。凭据存在、HTTP 成功、引用匹配与业务结论正确是不同层级的证据。

Java `CLIENTS_JSON` 保存 `subject`、`tenant`、令牌 SHA-256 和权限集合；Python `PRINCIPALS_JSON` 保存独立核验的身份及权限，不能含令牌。两处配置必须一致。权限包括：

`data:read`、`data:write`、`research:read`、`research:run`、`research:review`、`audit:read`、`financials:read`、`documents:read`、`experiment:manage`、`admin:governance`。其中 `experiment:manage` 用于创建 tenant 在线实验和查看该租户聚合统计，不赋予读取其他人的私有研究原文或任务的权限。治理管理使用独立的 `admin:governance`；现有线上账号未获该权限。

当前为个人独立服务令牌认证，**未接公司 SSO/员工目录**。[`scripts/manage_access.py`](scripts/manage_access.py) 用于配置新身份和令牌轮换；注册表变更需同时应用到 Java/Python 并重新部署。v4 另外提供持久化运行时暂停与权限收窄，管理员只能在注册权限上限内收缩，不能借此扩权。API、工具、模型请求和执行提交边界重新校验；已发出的远程请求无法撤回。详见 [治理说明](docs/GOVERNANCE.md)。

## 真实样本授权与数据策略

本次用户仅批准**公司已批准且已脱敏的真实样本**存储到当前 Render/Neon，并将研究所需的受限片段发送至当前 DeepSeek 服务。授权不包括其他真实资料，不代表系统能够自动脱敏或代公司完成审查。**更换存储目的地、模型供应商或模型端点，必须重新审核相应数据授权。**

默认 Blueprint 保持 `ALLOW_REAL_DATA=false`；`REAL_DATA_POLICY` 未配置时为 `synthetic_only`。管理员手动启用有限真实样本时，须同时配置：

```text
ALLOW_REAL_DATA=true
REAL_DATA_POLICY=approved_sanitized_only
```

每次真实资料上传还须由上传者本人明确确认 `approved_sanitized=true`；确认按个人资源授权持久化，相同内容去重不共享别人的确认。旧的直接上传入口继续只接收合成资料。标准 JSON/长表 CSV 可通过导入入口上传，但不自动理解任意 Excel 财务模型。数据策略纳入研究执行策略，切换后应新建研究和实验，不能跨政策继续旧检查点。

## 实验与用量

个人 **paired** 工作台将同一授权快照分别交给 A/B 两种策略；同一人重复提交归并，不伪装成新的独立样本。tenant **online** 实验按用户稳定分桶，由服务端确定组别；`experiment:manage` 管理者查看租户聚合，普通成员只看自己的样本。五五分桶不保证小样本人数相等，统计只描述已观察结果；引用覆盖不等于事实正确率，人工评分缺失时保持未知。此前评分只针对已完成报告；本轮代码另增独立质量评价，可对符合条件的稳定待审或阻断报告评价，不先要求批准。评价绑定本人、修订号和内容哈希，三项 1–5 分均须真实填写，评价不改变报告批准状态；当前发布状态见交付说明，不声称强制双盲。

`report.model_usage` 只汇总服务商返回并通过校验的 token 计数，包括收到有效 usage 的失败尝试。`partial` 合计是已知下限，`unavailable` 是未知，**未知不等于零费用**。上下文字节预算不作为计费 token，金额未估算；进程崩溃或超时可能漏掉已计费请求，记录不等于完整账单。旧 v2 报告没有此字段时不回填猜测值。机制与边界见 [企业验收矩阵](docs/ENTERPRISE_ACCEPTANCE.md) 和 [A/B 说明](docs/AB_EVALUATION.md)。

## 已实现的故障处理

| 情况 | 处理 |
|---|---|
| 模型调用不存在的工具 | 固定注册表返回 `unknown_tool`，无动态导入或任意函数执行，重新规划次数有上限 |
| 有工具但无权限 | Java 接口权限、Python 身份及工具权限分层校验；拒绝不进入处理器，不改用高权限身份 |
| 参数格式正确但含义错误 | 固定公司与研究日期、必查主题、期间/币种/会计范围、DCF 现金流与贴现率口径、引用一致性等自定义校验 |
| 多工具中某个失败 | 独立分支结果保留；依赖失败的分支跳过；核心财务/引用门禁失败阻止批准；可选解读失败明确披露 |
| 暂时性错误 | 只读工具只对显式暂时性错误或超时有限重试；写操作、权限失败、语义错误不盲目重试 |
| 上下文过长 | 固定问题、时点、口径、假设、反馈、冲突；超出固定区预算即明确失败，证据整体选取并记录遗漏 |
| 新旧文档冲突 | 显式同逻辑文档版本和替代关系；未来版本不能影响历史分析；不能确定的冲突保留并阻断批准 |
| 进程退出或重复请求 | PostgreSQL 检查点、队列租约和幂等键；审校绑定报告版本，恢复不能重复应用旧反馈 |
| 审计故障 | 工具执行关闭；日志不保存密钥、模型原始错误或完整参数；审计保存哈希及状态 |

完整机制与边界见 [架构与框架边界](docs/ARCHITECTURE.md)、[上下文策略](docs/CONTEXT.md)、[财务方法](docs/FINANCIAL_METHODS.md)、[部署运行说明](docs/OPERATIONS.md)。

## 验证

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -c constraints.txt -e '.[dev]'
.venv/bin/python -m pytest -q
cd java-gateway
mvn --batch-mode verify
```

服务启动后，在根目录执行：

```bash
.venv/bin/python scripts/smoke.py --base-url http://127.0.0.1:8080 --token-file .runtime/client-token.txt
```

本次 ReAct/Harness 版本的完整 Python 套件为 **519 passed、8 skipped、13 项第三方 deprecation warnings，84.91 秒**，Ruff E/F/I 通过；Java Docker 构建及 **48 项测试通过**。离线 Harness 17/17 通过，旧 v4 跨进程检查点恢复通过，均没有真实模型调用。此前 ee1806c 的 458/8 skip、Java 40，以及更早的 427/2 skip、Java 36 保留为各版本历史；独立数据库/驱动 11 项、Linux 多进程 1 项及其他专项不能与完整套件相加成业务正确率。

最终 ReAct/Harness 镜像在 512 MiB / 0.1 CPU 下单轮 10/10 任务到达待审、0 工具失败，领取总数 10、并发峰值 2；71 次明确 `gateway_busy` 拒绝经有限重试完成，峰值 278.105 MiB，无 OOM，规则模式零模型调用。这不是零 HTTP 错误或持续 SLA。首个候选的两次 `python_service_unavailable` 失败及两次云端预检 ReadTimeout 均保留，根因未追溯证实。旧镜像容量和进程监督通过单独保留，不充作新镜像重复验收。实际 v4 云库快照曾在独立空库恢复并通过 21 表完整性检查。各层证据见 [VERIFICATION.md](docs/VERIFICATION.md)、[CAPACITY.md](docs/CAPACITY.md)、[BACKUP_RECOVERY.md](docs/BACKUP_RECOVERY.md)。

正式使用仍需研究员质量审查、真实问题集 A/B 评价、持续可用性目标、管理员与员工凭证责任、定时异地灾备及故障响应安排。免费托管的休眠和容量限制继续保留。
