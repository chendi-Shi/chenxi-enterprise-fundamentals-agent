# 用户问题、实现方案与验收状态

初次整理：2026-10-28；更新：2026-10-30。本文按主题归并本会话中的问题、修正和上线要求，供私有源码仓库交接使用。明确标为“原话”的内容为可确认的用户表述；其余为问题归纳，不冒充逐字聊天记录。重复的上线催促合并记录，保留需求变化及失败历史。

本文不包含凭证、账号标识、服务器内部标识、本机绝对路径、真实财务原文或真实报告附件。链接指向仓库代码和说明；真实材料、机器原始输出与密钥不随本文入库。当前部署事实以 [VERIFICATION.md](VERIFICATION.md) 最后的验证记录为准，不能把源码提交、仓库初始提交和运行版本混为一谈。

本轮最终运行提交27f229a于2026-10-29 17:59:12上海从私有源重建Live，121项只读检查通过、0写入/0模型调用，新旧报告完整保持且待本人审阅。新真实配对另有11项技术检查通过、AI仍留两处选段范围P2；没有真人评分或批准。部署源公开状态已纠正为私有，有限历史扫描零命中不等于从未暴露，见Q33与Q37。

## 先区分几类证据

| 已有证据 | 可以说明什么 | 不能说明什么 |
|---|---|---|
| 已发布历史版本的 Python 回归 **427 passed，2 项 opt-in PostgreSQL 测试在该命令中跳过** | 当时用例中的财务、协议、权限、工具、上下文、隔离、去重、治理等约束；实际 PostgreSQL 探针另有执行记录 | 不是 427 个真实用户或业务案例，也不是所有语义错误都已覆盖 |
| 已发布历史版本的 Java **36 项测试通过** | 当时网关认证、授权、签名、路由、限速、转发和配置等实现行为 | 不是 36 次企业上线验收，也不证明研究结论正确 |
| ee1806c 发布前的本地回归：Python **458 passed、8 skipped**；Java **40 passed** | 包含网关饱和准入、检索块上限和整次执行/数据库超时等修复的回归 | skip 不算通过；后加探针 10 项独立，不称完整 468 项，不用新数字倒填旧发布 |
| ReAct/Harness 完整回归：Python **519 passed、8 skipped、13 项第三方警告**；Java **48 passed**；离线 Harness **17/17** | 固定循环、执行边界、检查点恢复、HTTP/1.1 与安全日志等已列行为通过；最终独立容量 10/10 待审、71 次 gateway_busy 有界重试完成 | 不相加成企业认证或真实业务正确率；旧候选两次其他 503、两次预检超时保留，仍无持续 SLA |
| 本轮企业交付本地回归：Python **586 passed / 8 skipped**；Java **50 项中 49 passed、1 skipped**；Node **8 项通过** | 新解释规则、独立评价、凭证生命周期和连接边界的本地源码验证；镜像内源码匹配 | 与随后 27f229a 发布的 77 项只读及新真实配对 11 项检查分开；真实 PostgreSQL 评价专项 1 项等不与全套相加 |
| 本轮独立数据库/驱动 **11 passed**、Linux 多进程 **1 passed** | 本地 PostgreSQL、协议等待、过期提交及跨进程锁/去重等行为 | 与完整套件存在重复，不相加为独立案例；不代表 Neon 或云端长期故障演练 |
| 修复后受限容器连续两轮，**每轮 10 任务、合计 20 任务**严格检查通过 | 同条件下所有工具成功、同人重放归并、跨用户拒绝、审计重建并发峰值为 2；没有 OOM | 使用合成资料和规则模式、零付费模型调用；不是 20 个真实研究问题，不证明长期云端容量或 SLA |
| 历史发布后 **24 项实际公网只读检查通过** | 当时健康、鉴权、现有用户无管理员权限、工作流及数据政策、已有报告持久化等线上状态 | 不代替最新版本检查，也不是 24 份业务报告的质量评价 |
| 2026-10-29 ee1806c 发布后 **31 项只读检查 + 27 项新合成任务真实模型检查通过** | 当时旧真实报告保持、新任务真实模型/财务/工具/引用及去重隔离通过 | 历史两组不是同一层级，不替代后来版本检查 |
| ReAct/Harness 基线 145d5c7 发布后 **31 项只读 + 38 项新合成任务检查通过** | 11:03:03 上海 Live；旧真实报告字节保持，新任务真实 DeepSeek 5 次、7,198 token，四个研究动作配对观察、Harness 11 动作/11 尝试 | 哈希一致性不等于签名或语义正确，单个合成任务不是真实业务 A/B、未批准；最终前端/运行版本另按发布记录核验 |
| 一个获批真实财务案例的 A/B 配对 | 两组均有真实 DeepSeek 调用、数值 oracle 与引用校验通过的待审报告 | 没有真人质量评分，不支持宣布 A 或 B 胜出 |

这些数字属于不同层次，不能相加包装成“通过多少项企业认证”。历史与最新线上结果见 [VERIFICATION.md](VERIFICATION.md)、[CAPACITY.md](CAPACITY.md)；三类可靠性问题及已发布修复见 [RELIABILITY_ACCEPTANCE.md](RELIABILITY_ACCEPTANCE.md)。此次 ReAct/Harness 合成任务为 DeepSeek 5 次、7,198 token；此前 ee1806c 为 6 次、5,238 token，两次按量费用均未知。新增托管费为 0，没有新增研究员评分或批准。

## 初始设计建议与实际范围

用户最初提供的设计稿强调可靠数据、确定性计算、受控规划与证据引用。后续明确选择“晨曦内部资料 + 上传财务数据”，并要求 Java/Python、实际 LangGraph、真实模型和可访问的服务。实现范围按后续选择收敛，不能把设计稿列举的候选组件全部写成已交付。

| 初始建议 | 当前实际情况 |
|---|---|
| yfinance、SEC EDGAR/XBRL、Wind、Tushare、AkShare | 未实现这些自动数据连接器。当前入口是授权资料与标准财务 JSON/长表 CSV；官方财报案例是本地选择、核对后上传，不是自动官方数据管道 |
| ChromaDB、LlamaIndex 或向量 RAG | 未采用。当前是带公司、可见日期、版本和来源定位的词法 BM25 检索 |
| DCF、EV/EBITDA | 已有受限确定性计算，必须有匹配口径及显式输入；不自动生成现金流预测、折现率、同业清单或市场价格 |
| Altman Z-Score、Piotroski F-Score | 未实现；不能从现有字段或测试推断已经支持 |
| Rule of 40 | 仅实现软件行业、可比完整年度下的 `营收同比 + (CFO-capex)/营收` 代理版本；不是所有行业通用指标，不等于验证了公司披露口径 |
| 多角色财务、估值、风险、情绪预测 Agent | 未交付自主 persona 研究群或新闻情绪预测系统。当前是一个受控 LangGraph 研究图、工具边界和两个模型职责，并处理并发研究任务 |
| 买入/持有/卖出、自动目标价或交易 | 当前不自动给买卖评级、不触发交易；DCF 只有显式假设下的计算结果。报告提供证据、限制和人工审校入口 |
| 外部案例的方向预测准确率、幻觉降低比例或标准认证 | 未独立核验，也不作为本项目证据；不在本文复用这些无可验证出处的统计 |

实现定义见 [财务方法](FINANCIAL_METHODS.md)、[架构](ARCHITECTURE.md)、[v4 实现说明](V4_IMPLEMENTATION.md)。

## 需求、架构与上线选择

### Q01：按提供的方案构建金融基本面 Agent

- **原话：**“按这个构建一个金融基本面agent”。
- **方案：**把财务事实、确定性计算、受控规划、证据检索、暂定解释、人工审校分开；来源和失败状态随结果保留。
- **代码：**[finance.py](../src/fundamentals/finance.py)、[graph.py](../src/fundamentals/graph.py)、[retrieval.py](../src/fundamentals/retrieval.py)、[assessor.py](../src/fundamentals/assessor.py)。
- **证据：**[财务测试](../tests/test_finance.py)、[图测试](../tests/test_graph.py)；获批真实案例的计算和模型调用另见验证记录。
- **状态与未完成：**基础研究流程已实现并上线运行；自动多市场数据获取、泛化预测和全部初始指标不在当前交付范围。

### Q02：企业使用，必须用 LangGraph 并真正上线

- **原话：**“我在晨曦私募，企业使用，用langgraph 然后需要上线”。
- **关联原话：**“用的什么框架，能够解决什么问题 什么问题是框架无法解决需要自己开发的”。Spring Security 提供认证授权机制，FastAPI/Pydantic 提供接口及结构校验，LangGraph 提供图、检查点和中断恢复，PostgreSQL 提供事务与锁；财务语义、资源所有权、工具白名单、任务幂等、预算和引用核验需要项目自己开发，逐项映射见 [框架与自研边界](ARCHITECTURE.md)。
- **方案：**采用真正的 Python LangGraph，持久保存检查点、任务及人工中断；企业身份和执行约束由应用代码另行实现。
- **代码：**[graph.py](../src/fundamentals/graph.py)、[worker.py](../src/fundamentals/worker.py)、[storage.py](../src/fundamentals/storage.py)。
- **证据：**[worker 测试](../tests/test_worker.py)、[PostgreSQL 初始化测试](../tests/test_postgres_startup.py)、[PostgreSQL 实验测试](../tests/test_postgres_experiments.py)；公网运行记录。
- **状态与未完成：**实际服务已运行；LangGraph 不自动保证财务真实性、权限隔离或企业认证，不能只因使用框架就宣称正式生产就绪。

### Q03：技术栈应以 Java 和 Python 为主，而非 TypeScript 展示原型

- **问题归纳：**需要真实 Java/Python 后端与实际 Agent，不能只有页面或预设演示。
- **方案：**Java 21/Spring Boot 负责页面和网关；Python/FastAPI/LangGraph 负责研究、计算与持久化。早期 TypeScript 页面原型不作为当前服务后端。
- **代码：**[Java 网关](../java-gateway/)、[Python 应用](../src/fundamentals/api.py)、[免费容器](../deploy/Dockerfile.free)。
- **证据：**历史 Java 36 项、ee1806c 的 Java 40/Python 458/8 skip 及 31/27 公网检查各自保留；ReAct/Harness 基线为 Java 48、Python 519/8 skip、此次 31/38 公网检查。不同版本和证据层级不混计。
- **状态与未完成：**当前运行架构符合该选择；不将早期原型页面可访问视为后端 Agent 验收。

### Q04：第一版研究数据从哪里来

- **用户选择：**“晨曦内部资料 + 上传财务数据”。
- **方案：**本人上传已授权资料与标准化财务事实；资源保存所有者、公司、可见日期、版本和来源。JSON/长表 CSV 复用同一财务校验器。
- **代码：**[上传入口](../src/fundamentals/api.py)、[解析与计算](../src/fundamentals/finance.py)、[来源文档](../src/fundamentals/retrieval.py)。
- **证据：**[数据批准测试](../tests/test_data_approvals.py)、[API 安全测试](../tests/test_security_api.py)、[示例与格式](../examples/)。
- **状态与未完成：**上传路径可用；尚未把公司整个资料库接入生产，也不自动理解任意 Excel 模型或扫描 PDF。

### Q05：部署在哪里，为什么后来采用免费云方案

- **用户最初选择：**“公司内网 Linux / Docker”；后续改为实际云部署，并限定托管免费、模型 API 按量付费。
- **方案：**保留 Docker 方案，最终免费配置使用单个 Render Web 容器和 Neon PostgreSQL；同容器启动 Java、仅回环监听的 Python API 及 inline worker。
- **代码：**[render-free.yaml](../deploy/render-free.yaml)、[Dockerfile.free](../deploy/Dockerfile.free)、[free_runtime.py](../src/fundamentals/free_runtime.py)。
- **证据：**[进程监督测试](../tests/test_free_runtime.py)、[inline worker 测试](../tests/test_inline_worker.py)、实际免费部署记录。
- **状态与未完成：**已上线且没有因实现擅自升级付费托管；免费休眠、冷启动和额度限制继续存在，不能保证全天稳定运行。

### Q06：为什么反复要求继续上线，最终是否真的可用

- **问题归纳：**多次催促继续部署、验证和修复，不要停留在方案、代码包或“可以上线”的口头承诺。这里合并重复催促，不省略失败记录。
- **方案：**分别验证构建、容器启动、公网鉴权、资料上传、真实模型研究、持久化及重启后的报告保持；业务报告状态和执行状态分别展示。
- **代码：**[服务入口](../src/fundamentals/api.py)、[云研究探针](../scripts/smoke.py)、[真实业务探针](../scripts/cloud_business_acceptance.py)。
- **证据：**[验证记录](VERIFICATION.md)：ReAct/Harness 基线于 2026-10-29 11:03:03 上海 Live，31 项只读及一个新合成任务的 38 项真实模型检查通过；前次 ee1806c 的 31/27 和更早 24 项分别保留。浏览器实际检查及后续界面修补另记，不把 API 通过冒充页面通过。
- **状态与未完成：**服务实际运行，获批案例已产生真实模型待审报告；这仍不等于研究员已认可结论或公司正式放行。后续文档提交不代表运行版本已更新。

### Q07：Railway 与 GitHub 认证失败怎么办

- **用户报告的原始报错：**`Error authenticating with GitHub`。
- **方案：**将该部署路径记为阻断，不把认证失败或未完成流程写成成功上线；最终采用已经验证的 Render/Neon 路径。
- **代码与配置：**[当前免费部署配置](../deploy/render-free.yaml)、[部署说明](RENDER_FREE.md)。
- **证据：**会话中的用户报错和后续实际 Render 验证属于不同记录；当前没有能证明 Railway OAuth 根因的技术诊断证据。
- **状态与未完成：**不能声称 Railway 的 GitHub 认证问题已修复，也不猜测是账号、Cookie 或权限设置导致。新建私有 GitHub 仓库是后续源码交付任务，不自动解决该历史报错。

## Agent 边界与财务正确性

### Q08：哪些逻辑写死，哪些由模型决定；怎样区别于普通 workflow

- **问题归纳：**需要知道模型真实参与什么、连续工具调用怎样受控，以及执行途中如何调整路径。
- **方案：**代码锁定公司、日期、财务输入、问题模板和必查主题；模型在允许主题中选择下一步，并对已有证据给暂定定性观察。异常触发补查，失败触发受限重规划；当前最多六次研究补查、两次重规划、两次人工修订。
- **代码：**[planner.py](../src/fundamentals/planner.py)、[graph.py](../src/fundamentals/graph.py)、[assessor.py](../src/fundamentals/assessor.py)。
- **证据：**[规划器测试](../tests/test_planner.py)、[图测试](../tests/test_graph.py)；真实 A/B 中主题顺序确实不同。
- **状态与未完成：**模型可以调整允许范围内的补查顺序，不能自由改身份、财务假设或发明工具；没有实现任意模板切换、自主投资决策或多 persona 预测群。

### Q09：工具参数格式不正确、JSON 多字段或空响应怎么办

- **问题归纳：**模型可能输出格式错误、缺字段、添加未定义字段，或供应商返回空内容/截断内容。
- **方案：**工具与模型输出均通过本地 Pydantic/JSON 约束；拒绝未定义字段、非法类型、非有限数值和无效结构。模型结构重试有上限，最终失败显式呈现。
- **代码：**[tools.py](../src/fundamentals/tools.py)、[model_protocol.py](../src/fundamentals/model_protocol.py)、[planner.py](../src/fundamentals/planner.py)、[assessor.py](../src/fundamentals/assessor.py)。
- **证据：**[工具测试](../tests/test_tools.py)、[模型协议测试](../tests/test_model_protocol.py)、[解读器测试](../tests/test_assessor.py)。
- **状态与未完成：**格式门禁已实现；合法 JSON 仍可能业务错误，所以不能只有 schema 校验。

### Q10：格式正确，但单位、期间、合并口径或计算逻辑错误怎么办

- **问题归纳：**需要防止元/万元混用、累计数当单季度、期末数代替平均余额、预测当实际，以及用缺项凑完整表格。
- **方案：**每个事实附币种、scale、期间、basis、scope、available_at 和来源；平均存量要求精确期初期末；未知口径阻断；重复矛盾、报表不平和币种不匹配阻断；缺项保持 unavailable。
- **代码：**[finance.py](../src/fundamentals/finance.py)、[财务方法](FINANCIAL_METHODS.md)。
- **证据：**[财务测试](../tests/test_finance.py)；首份获批真实摘要因未知口径在模型调用前阻断，后续使用明确口径官方来源另建数据集，未修改原摘要口径来“过关”。
- **状态与未完成：**能拒绝这些已定义错误；源数值与原披露逐项核对仍需明确流程，不能保证穷尽所有业务语义。

### Q11：模型算数、估值假设或输出润色会不会污染结果

- **问题归纳：**避免模型换单位、舍入、编造同业或隐含生成 DCF 参数。
- **方案：**财务运算及结果组装由 Decimal 和代码执行；DCF 必须显式给 FCFF/FCFE、匹配折现率和权益桥接；CFO-capex 明确为非 FCFF 的代理指标。
- **代码：**[finance.py](../src/fundamentals/finance.py)、[graph.py](../src/fundamentals/graph.py)、[assessor.py](../src/fundamentals/assessor.py)。
- **证据：**[DCF 与期间测试](../tests/test_finance.py)；真实样本未请求 DCF，输出不虚构估值。
- **状态与未完成：**当前公式可以独立验算；不自动抓同业倍数、不证明假设合理，也不以语言模型生成目标价。

### Q12：模型调用不存在的工具怎么办

- **问题归纳：**工具名幻觉、未注册操作或连续调用越过允许路径怎么办。
- **方案：**执行只经注册表；校验已登记名称、参数、权限、超时与返回结构。主题到检索动作的映射由代码持有，模型不能发任意工具请求。
- **代码：**[tools.py](../src/fundamentals/tools.py)、[graph.py](../src/fundamentals/graph.py)。
- **证据：**[工具测试](../tests/test_tools.py)、[企业对抗测试](../tests/test_enterprise_adversarial.py)。
- **状态与未完成：**未知工具不会被执行；未来新增有外部写入副作用的工具仍须独立设计权限、幂等和补偿。

### Q13：越权、来源提示注入或反馈中的密钥会不会被执行/外发

- **问题归纳：**用户、模型或资料正文不能借改参数访问其他人资料；反馈中的凭证不能被直接送给模型。
- **方案：**身份由服务端注册和签名提供，正文不能覆盖；资料指令是不可信数据。已认证 JSON 保存前及模型 HTTP 发送前检查已识别凭证/权限材料，拒绝时返回固定错误。
- **代码：**[security.py](../src/fundamentals/security.py)、[api.py](../src/fundamentals/api.py)、[context.py](../src/fundamentals/context.py)、[Java 网关](../java-gateway/src/main/java/)。
- **证据：**[安全 API 测试](../tests/test_security_api.py)、[企业对抗测试](../tests/test_enterprise_adversarial.py)；合成凭证命中时验证零模型网络调用。
- **状态与未完成：**已实现模式和权限门禁；不是完整 DLP，不能识别任意形式秘密，也不能替公司自动脱敏或审批资料。

### Q14：部分工具失败、审计失败和超时怎么办

- **问题归纳：**某分支失败不能让错误继续级联，也不能把部分成功伪装成全部成功。
- **方案：**核心财务失败阻断；可选检索或模型失败保留已验证数字并标明缺口。审计仍是强制门禁。受限 CPU 下曾出现审计确认超过五秒而数据库随后落库的现象，图将确认等待改为有界三十秒并记录安全错误分类。
- **代码：**[tools.py](../src/fundamentals/tools.py)、[graph.py](../src/fundamentals/graph.py)、[worker.py](../src/fundamentals/worker.py)。
- **证据：**[工具回归](../tests/test_tools.py)、[图回归](../tests/test_graph.py)、[容量失败与修复记录](CAPACITY.md)。
- **状态与未完成：**修复后两轮严格检查通过；旧失败仍保留。超时不等于远端或后台线程未执行，不能宣称所有间歇故障已被穷尽或取消具有任意副作用回滚能力。
- **后续补强，已随 ee1806c 发布：**默认 360 秒预算覆盖已领取任务的准备、图、保存及会话退出；续租不能超过绝对期限；PostgreSQL 驱动、SQL/锁及协议 I/O 均有界，过期执行者在最终提交前再次被拒。不能把 360 秒称为含排队/冷启动/清理的响应 SLA，详见 [可靠性验收](RELIABILITY_ACCEPTANCE.md)。

## 上下文、检索与协作

### Q15：长上下文怎样压缩，关键约束会不会丢失

- **问题归纳：**长历史、长报告、多轮补查之后，需要保留公司、日期、口径、假设、反馈与未解冲突。
- **方案：**固定字段完整保留；引用按分数整条选择；历史只保存动作、状态、引用，失败优先。默认预算按序列化 UTF-8 字节计 6,000 单位，最多八段、每段千字符、十二项历史；固定部分超预算则报错。
- **代码：**[context.py](../src/fundamentals/context.py)、[上下文说明](CONTEXT.md)。
- **证据：**[上下文测试](../tests/test_context.py) 使用两千项历史、超长假设、冲突及证据排除；真实两报告均记录历史十四项压成十二项、预算值 5,995、四段证据全保留。
- **状态与未完成：**这是确定性选择和结构化压缩，不是模型摘要；字节预算不是供应商 token。尚未用完整长年报证明语义信息损失率，不能宣称一个未测量的压缩提升比例。

### Q16：压缩真的送进模型，还是只在日志里记录

- **问题归纳：**需要实际调用链证据，不能只展示一个压缩模块。
- **方案：**图从可信研究快照构建 ContextPacket，传给 assessor；再次验证预算和引用后，将 payload 序列化进实际 user message。规划器另用较小的主题/异常标签上下文。
- **代码：**[graph.py](../src/fundamentals/graph.py)、[assessor.py](../src/fundamentals/assessor.py)、[planner.py](../src/fundamentals/planner.py)。
- **证据：**[assessor 测试](../tests/test_assessor.py) 断言 HTTP 请求正文等于传入 packet，并验证高精度固定假设未被改写；真实模型报告保存 context_summary 和实际 usage。
- **状态与未完成：**压缩确实进入定性模型请求；预算不包含额外 system prompt、schema 与重试消息，不能当作完整请求长度保证。

### Q17：结构化检索怎么做，如何避免找错公司或资料

- **问题归纳：**检索应限定公司、分析日、文档类型和来源位置，而非无限制搜材料。
- **方案：**先筛公司、可见日期和版本，再按词法 BM25 排序；按页与段落保留定位、内容哈希和引用 ID；已验证片段才能进入模型。
- **优势与取舍：**结构化检索先缩小资料候选范围，降低跨公司、未来资料和过期版本混入的机会；上下文压缩再减少重复历史和超预算输入。两者分别解决“选哪些资料”和“怎样装入请求”，不把减少输入直接等同质量提升。
- **代码：**[retrieval.py](../src/fundamentals/retrieval.py)、[graph.py](../src/fundamentals/graph.py)。
- **证据：**[检索测试](../tests/test_retrieval.py)、[图测试](../tests/test_graph.py)。
- **状态与未完成：**未使用向量数据库或语义重排。上游窗口是千字符、百字符重叠，可能在句中分块；“完整引用”指完整检索片段，不代表整段论证完整或证据语义充分。
- **后续补强，已随 ee1806c 发布：**字节合法的短段落资料也可能放大成过量块，现按完整有效语料设置 4,000 块硬门禁；先完成全部快照和版本检查，再计数，不能借早停隐藏尾部冲突或截取前 4,000 块继续给结论。超限在模型规划前明确阻断，保留完整来源和财务结果。

### Q18：新旧文档冲突怎么办

- **问题归纳：**新文件不能只因日期较晚就静默覆盖旧文件，模型也不能强行圆场。
- **方案：**同逻辑文档、同版本但不同哈希产生结构阻断；只有明确、合法的 supersedes 才替代；未来可见文件排除，旧快照及替代链保留；未解冲突进入固定上下文。
- **代码：**[retrieval.py](../src/fundamentals/retrieval.py)、[context.py](../src/fundamentals/context.py)、[graph.py](../src/fundamentals/graph.py)。
- **证据：**[版本与替代测试](../tests/test_retrieval.py)、[冲突固定字段测试](../tests/test_context.py)。
- **状态与未完成：**结构冲突可强制处理；无法自动穷尽不同资料间全部自然语言矛盾。模型的潜在冲突提示须带两处引用，仍待研究员判断。

### Q19：个人历史或记忆会不会串到其他用户

- **问题归纳：**同一公司、同一团队甚至同一上传内容，都不应默认共享私人资料和研究历史。
- **方案：**资源、任务、实验样本与检查点绑定 tenant、subject、研究快照；恢复前重新核对权限。相同内容不等于相同授权。
- **代码：**[storage.py](../src/fundamentals/storage.py)、[security.py](../src/fundamentals/security.py)、[worker.py](../src/fundamentals/worker.py)。
- **证据：**[个人隔离测试](../tests/test_private_work.py)、[云隔离脚本](../scripts/cloud_isolation_smoke.py)、公网双身份隔离记录。
- **状态与未完成：**当前“记忆”是授权资源和任务状态，不是跨员工共享长期模型记忆；未接公司 SSO/岗位目录，不宣称自动入离职同步。

### Q20：多个 Agent 或重复点击会不会执行两次

- **问题归纳：**并发提交、超时重放、worker 重启和过期执行者不能重复生成同一人的同一任务结果。
- **方案：**work key 包含身份、标准化研究输入、策略及政策版本；数据库原子领取、会话锁、租约和 fencing 控制执行与提交。A/B 的两个策略有意形成不同任务，不误归并。
- **代码：**[storage.py](../src/fundamentals/storage.py)、[worker.py](../src/fundamentals/worker.py)、[experiment_service.py](../src/fundamentals/experiment_service.py)。
- **证据：**[去重测试](../tests/test_private_work.py)、[存储测试](../tests/test_storage.py)、真实 PostgreSQL 并发探针、严格容量重放检查。
- **状态与未完成：**覆盖本系统研究任务去重；不承诺任何外部写工具都 exactly-once，也不保证已发送模型请求在进程崩溃后不会产生未知费用。

### Q21：工具链能否追溯、重放和定位问题

- **问题归纳：**要能查清规划、来源、工具、模型与人工操作，不能只看最终自然语言结论。
- **方案：**保存研究快照、工具状态、引用、模型用量、人工修订及审计链；错误分类不回传原始敏感异常。模型输出在各执行边界再次校验。
- **代码：**[tools.py](../src/fundamentals/tools.py)、[storage.py](../src/fundamentals/storage.py)、[graph.py](../src/fundamentals/graph.py)、[model_usage.py](../src/fundamentals/model_usage.py)。
- **证据：**[工具测试](../tests/test_tools.py)、[存储测试](../tests/test_storage.py)、[实际恢复说明](BACKUP_RECOVERY.md)。
- **状态与未完成：**可验证应用审计序列及快照；不把应用哈希链说成外部不可篡改存储、监管认证或完整服务商账务流水。

## 模型、成本与 A/B

### Q22：明确使用 DeepSeek，并且要实际模型而不是规则演示

- **问题归纳：**停止此前 OpenAI 配置流程，切换 DeepSeek 并验证真实调用。
- **方案：**可信端点配置选择 DeepSeek 方言：JSON object 请求、合法 JSON 示例、显式 token 上限与关闭思考；仍由本地 schema、主题与引用门禁判定是否可用。
- **代码：**[model_protocol.py](../src/fundamentals/model_protocol.py)、[config.py](../src/fundamentals/config.py)、[planner.py](../src/fundamentals/planner.py)、[assessor.py](../src/fundamentals/assessor.py)。
- **证据：**[协议测试](../tests/test_model_protocol.py)、真实 DeepSeek 与云研究记录。
- **状态与未完成：**真实调用已完成；错误、超时、畸形回答或规则回退不冒充成功。不会因失败偷偷换供应商；更换模型或资料外发目的地须重新核对授权。
- **最新验证：**ReAct/Harness 基线的新合成任务 38 项检查通过；`deepseek-flash` 实际请求 5 次，usage available、无缺失，6,550 prompt + 648 completion = 7,198 token。5 条观察引用匹配且必要工具成功，报告仍待审；金额未知，不当作业务签字或免费调用。ee1806c 的 6 次/5,238 token 是前次记录，不混作本轮。

### Q23：模型成本怎样计量和限制，未知用量是不是零

- **问题归纳：**托管免费不代表模型免费；需要看到真实 token、尝试次数和个人/企业额度。
- **方案：**严格验证供应商返回 usage，按组件与修订汇总；缺失或无效记录标 partial/unavailable。每次 HTTP 尝试前持久预留调用额度，包括重试；额度拒绝保持拒绝，不靠降低断言过关。
- **代码：**[model_usage.py](../src/fundamentals/model_usage.py)、[governance.py](../src/fundamentals/governance.py)、[storage.py](../src/fundamentals/storage.py)。
- **证据：**[用量测试](../tests/test_model_usage.py)、[治理测试](../tests/test_governance.py)、线上 usage 与额度记录。
- **状态与未完成：**未知不是零，partial 合计是已知下限；进程崩溃可能漏记 usage，额度预留可能保守多计。未配置有版本的计费规则，不估算金额，也不声称与供应商账单完全一致。

### Q24：如何优化 Agent，A/B 实际比较什么

- **问题归纳：**优化必须可测，不能单凭换 prompt、增加 Agent 或感觉更好。
- **方案：**A 为 baseline；B 在相同门禁下优先不同逻辑来源，并让规划器优先补查目前没有词匹配支持的必查主题。财务计算、上下文预算、引用校验相同。
- **代码：**[strategies.py](../src/fundamentals/strategies.py)、[retrieval.py](../src/fundamentals/retrieval.py)、[planner.py](../src/fundamentals/planner.py)、[实验服务](../src/fundamentals/experiment_service.py)。
- **证据：**[A/B 说明](AB_EVALUATION.md)、[实验测试](../tests/test_experiments.py)、[实验服务测试](../tests/test_experiment_service.py)。
- **状态与未完成：**B 的词匹配不是语义验证，也不免除必查主题。当前 A/B 不是压缩算法对比；不能宣称大模型已被微调或自动学习了历史反馈。

### Q25：真实 A/B 跑了吗，哪个更好

- **问题归纳：**合成接口测试不能代替真实业务样本，需要看到真实模型和可解释的差异。
- **方案：**对同一人、同一授权财务快照建立 personal paired；tenant online 另按用户稳定分桶。配置冻结，不能由请求随意覆盖策略；评分与报告修订绑定。
- **代码：**[experiment_service.py](../src/fundamentals/experiment_service.py)、[真实业务脚本](../scripts/cloud_business_acceptance.py)。
- **证据：**官方真实案例两组均为待审：每份 14 项可用指标经独立 oracle 校验、4 条引用、5 次实际模型调用；A 为 4,671 token，B 为 4,978 token。没有提交真人批准或质量评分。
- **状态与未完成：**不能判胜。单个配对、相同四段选定证据和 token 差异不证明质量提升；AI 内容复核不是研究员评价，也不是盲评。个人工作台隐藏显式策略标签，但普通任务仍可查看策略，不宣称严格双盲。

## 企业使用、真实资料与运维

### Q26：公司批准的脱敏真实样本能否使用

- **问题归纳：**只允许公司批准、已脱敏的具体材料存当前 Render/Neon，并将必要片段发 DeepSeek；每次由本人确认。
- **方案：**默认仍为 synthetic_only。真实资料要求环境开关、approved_sanitized_only 政策、逐次上传确认和资源所有者批准记录同时成立；数据政策进入执行快照，变化后不复用旧政策任务。
- **代码：**[config.py](../src/fundamentals/config.py)、[上传 API](../src/fundamentals/api.py)、[storage.py](../src/fundamentals/storage.py)。
- **证据：**[数据批准测试](../tests/test_data_approvals.py)、真实上传门禁与跨用户核验。
- **状态与未完成：**会话已批准具体券商历史摘要，以及两份 KIOXIA 官方年报的选定历史事实和必要短摘录；没有授权整份网盘或任意内部材料。未上传原 PDF、水印身份或本机映射；本仓库也不包含真实选段。系统不会自动完成公司审批或脱敏。

### Q27：遇到真实样本数据缺口时怎么解决

- **问题归纳：**不能为了展示成功，猜测合并口径、把预测当 actual，或从别表挪用定义。
- **方案：**首份未知范围摘要原样保留 unknown 并阻断；后来经新授权选择官方明确合并的历史表，独立构建财务输入与精确数值 oracle。现金资本开支定义、集团利润/权益口径及缺项明确列出。
- **代码：**[finance.py](../src/fundamentals/finance.py)、[真实业务校验脚本](../scripts/cloud_business_acceptance.py)、[脚本对抗测试](../tests/test_cloud_business_acceptance.py)。
- **证据：**本地 27 项来源检查、23 个事实、14 项 Fraction 预期值通过；云报告同样通过所选 oracle。本文不复制真实财务数值或原文。
- **状态与未完成：**得到可审校底稿；英文年报选段包含明确标注的编制者概述，不是模型独立读懂完整年报。研究员仍须核对原始材料与模型解释。

### Q28：支持十人、最多两个研究任务并发吗

- **问题归纳：**目标是十位使用者、两个研究执行槽，不能混淆在线人数、排队和正在执行数量。
- **方案：**数据库全局执行租约限制并发，worker 配置只允许一或二；用户和任务仍独立隔离，超额任务排队。
- **代码：**[storage.py](../src/fundamentals/storage.py)、[worker.py](../src/fundamentals/worker.py)、[容量探针](../tests/free_capacity_probe.py)。
- **证据：**512 MiB/0.1 CPU 修复镜像连续两轮严格验证，每轮十个独立任务；全部工具成功，两轮合计二十次重放归并、二十次跨用户拒绝，审计重建峰值均为二。真实模型配对另观察到两个任务 running。
- **状态与未完成：**这是有界环境证据，不是十人长期云端并发 SLA。严格容量测试零模型调用；真实双任务观察不是原子数据库压力测试，也不能外推持续模型延迟、更多资料或更多用户。
- **后续补强，已随 ee1806c 发布：**Java 另外限制 6 个同步 HTTP 代理请求，满额立即 503，为 8 线程免费配置中的 health 留出容量；它与 2 个研究执行槽、10 名用户是三个不同概念。新镜像另有单轮 10/10 待审、0 工具失败，96 次明确 gateway_busy 经有限重试完成；这不保证任意过载下健康永远响应或云端持续吞吐。

### Q29：要不要给现有账号管理员权限

- **用户决定归纳：**不授予现有试点负责人账号新增管理员治理权限。
- **方案：**保留治理与告警实现，但尊重当前身份配置；运行时只允许收窄已注册权限或暂停账号，不让模型或普通用户提权。
- **代码：**[governance.py](../src/fundamentals/governance.py)、[管理 API](../src/fundamentals/api.py)、[管理界面](../java-gateway/src/main/resources/static/app.js)。
- **证据：**[治理测试](../tests/test_governance.py)、[管理测试](../tests/test_access_admin.py)；现有线上身份访问三个管理 GET 均返回 403。
- **状态与未完成：**功能存在不等于当前用户有管理入口。本人已接受日常运维责任，但现有账号仍不增权；配置维护通过已有获准渠道处理，真实员工令牌发放、同步部署后的轮换及离职撤权仍须实际完成。

### Q30：备份恢复是否真正做过

- **问题归纳：**数据库不能只依靠服务还在运行，需验证可恢复，同时不破坏生产源库。
- **方案：**操作员显式触发 PostgreSQL 加密备份；使用独立密钥和认证完整性校验；只向隔离空库恢复，检查数据摘要、所有者、审计与检查点。
- **代码：**[backup.py](../src/fundamentals/backup.py)、[备份 CLI](../scripts/backup_database.py)、[恢复演练](../scripts/rehearse_backup.py)。
- **证据：**[备份测试](../tests/test_backup.py)、[恢复记录](BACKUP_RECOVERY.md)、验证记录中的真实专用云库备份与独立空库恢复。
- **状态与未完成：**实际演练已完成且未破坏生产源库；尚未形成定时异地留存、轮换责任、持续生产切换或公司 RPO/RTO 承诺。密文与密钥均不入源码仓库。

### Q31：告警、额度、故障处置能否日常使用

- **问题归纳：**要能看到执行器、排队、租约、容量和额度异常，并记录处理结果。
- **方案：**管理员主动刷新时生成租户聚合观测；告警可确认，条件消失后解决，复发重新打开。近期更新的报告失败解释数量按实际统计口径说明，不称作对应时段模型调用失败次数。
- **代码：**[operations.py](../src/fundamentals/operations.py)、[治理模块](../src/fundamentals/governance.py)、[运维说明](OPERATIONS.md)。
- **证据：**[运维测试](../tests/test_operations.py)、[治理测试](../tests/test_governance.py)。
- **状态与未完成：**当前在线身份没有管理员入口；页面刷新收件箱不是全天外部监控，休眠/服务不可达时无法自行告警。没有配置邮件、短信、值班通知或连续保障承诺。

### Q32：这到底能否作为企业正式生产系统

- **问题归纳：**用户多次质疑“企业可用”与“已上线”是否只是工程完成，需要实质验收。
- **方案：**把工程门禁、真实材料流程、模型输出质量、负载表现、身份责任与持续运维分别验收；保留失败和缺口，不用测试数量代替业务签字。
- **代码与清单：**[企业验收矩阵](ENTERPRISE_ACCEPTANCE.md)、[具体业务验收与待审表](PRODUCTION_BUSINESS_ACCEPTANCE.md)、[可靠性修复验收](RELIABILITY_ACCEPTANCE.md)、[验证记录](VERIFICATION.md)。
- **证据：**工程回归、公网服务、获批真实模型配对、有界容量与一次实际备份恢复已具备各自记录。
- **状态与未完成：**当前是获批样本的受控使用。本人已担任业务审阅与日常运维负责人，实际质量签批、真实问题集 A/B 评价、跨时段持续负载、公司响应/恢复目标及持续灾备执行记录仍未完成，不宣称正式企业生产已全面验收。

### Q33：将代码和问过的问题放到新的私有 GitHub 仓库

- **问题归纳：**新建私有源码仓库，把本会话提出的问题、实际方案、证据与剩余工作一并保存。
- **方案：**本文作为问题索引；提交应用、测试、部署模板和说明，排除凭证、环境文件、真实资料、原始机器输出和本机运行附件。私有性仍须由仓库创建结果确认，不能只凭目录名称。
- **代码与交付规则：**[源码打包脚本](../scripts/package_source.py)、[忽略规则](../.gitignore)、本文及 [README](../README.md)。
- **证据：**新的私有仓库已由实际 GitHub 创建操作确认；推送结果另以仓库交接记录确认，不能把本文生成视为推送成功。
- **状态与纠正：**新交付仓库维持私有，但本轮核对发现既有部署源仓库为公开状态，已按用户指令通过官方 API 改为私有。两仓库可达历史的禁止路径及 11 项指定已知凭证/派生哈希检查均零命中，不能证明没有未知敏感内容或公开期间无人访问、缓存、克隆。实际范围见 [验证记录](VERIFICATION.md) 与 [仓库交接](REPOSITORY_HANDOFF.md)。源码推送不自动表示部署更新，也不替用户评分或批准。

### Q34：继续补齐企业正式验收，不能用此前通过掩盖新问题

- **问题归纳：**用户要求继续做实质可靠性和业务验收，保留真实失败，不把免费环境能运行等同正式生产。
- **发现与方案：**10 月 28 日后续验收发现慢代理挤占健康线程、短段落检索资源放大，以及准备/数据库等待不受完整期限保护三类问题。修复分别为 Java 6 槽非阻塞准入、4,000 块完整语料硬门禁、360 秒整次执行及数据库驱动超时/fencing；原版本冲突、来源快照、权限和审计门禁均保留。
- **代码：**[GatewayController.java](../java-gateway/src/main/java/com/anatole/research/GatewayController.java)、[retrieval.py](../src/fundamentals/retrieval.py)、[worker.py](../src/fundamentals/worker.py)、[db_safety.py](../src/fundamentals/db_safety.py)、[storage.py](../src/fundamentals/storage.py)。
- **证据：**本地 Python 458 passed / 8 skipped，独立数据库/驱动 11 passed、Linux 多进程 1 passed，Java 40 passed；后加探针 10 项独立。新完整镜像容量及进程监督通过，ee1806c 已于 2026-10-29 09:48:54 上海发布，31 项只读、27 项新合成任务真实模型检查通过，详见 [RELIABILITY_ACCEPTANCE.md](RELIABILITY_ACCEPTANCE.md)。
- **状态与未完成：**发布和上述技术检查已完成，未沿用旧版本 24 项检查替代。Kioxia 两份真实报告原样待审、0 人评分/批准，四项 P2 仍需研究员裁定；未约定的 SLA、持续灾备和责任安排不代用户签署。

### Q35：尝试 Northflank 是否代表已经迁移或取得生产保障

- **过程归纳：**本轮尝试新托管平台注册，须与仓库授权、构建发布和真实资料迁移分别记录。
- **实际状态：**Northflank 注册页停在 Connecting，未确认注册成功、未授权仓库、未部署或迁移真实数据。新增托管费为 0；另行完成的 Render/DeepSeek 验证有 6 次按量模型请求，金额未知。当前真实资料仍按既有 Render/Neon 和 DeepSeek 授权范围使用。
- **交付与证据边界：**见 [仓库交接](REPOSITORY_HANDOFF.md)、[可靠性验收](RELIABILITY_ACCEPTANCE.md)。不把平台页面或注册操作当成功上线，也不据此推断当前平台故障已解决。
- **状态与未完成：**若后续采用新的目的地，仍需核对具体授权、实际部署和运行目标；免费沙盒不构成生产 SLA，不据平台注册改变 owner 权限或批准真实报告。

### Q36：增加 ReAct 智能体循环和 Harness 执行与评测层

- **问题归纳：**用户要的是 ReAct 决策—行动—观察循环，以及约束执行、记录结果和评测的 Harness，不是 React 前端重写。
- **方案：**用固定动作、观察和理由代码记录受控补查循环，观察经工具及引用门禁产生；Harness 对执行契约、尝试和评测结果提供统一边界。沿用财务确定性计算、上下文预算、个人权限、原始快照和人工审校，不开放任意工具或导出模型隐藏思维链。
- **实现与操作：**见 [REACT_HARNESS.md](REACT_HARNESS.md)。新 canonical 工作与旧 v4 检查点采用明确版本兼容路径，不改写已有待审报告或自动重跑旧模型调用。
- **该次发布证据：**完整 Python 回归为 519 passed、8 skipped、13 项第三方 deprecation warnings，84.91 秒，Ruff E/F/I 通过，Java 48 项通过；离线 Harness 17/17、旧 v4 跨进程恢复通过，恢复模型调用 0，模拟批准不算真人批准。此前专项与全量有重叠，不相加。最终镜像容量 10/10 待审、0 工具失败、峰值 2；71 次 gateway_busy 有界重试完成。运行基线 145d5c7 于 11:03:03 上海 Live，此次 31 项只读和一个新合成任务的 38 项真实模型检查通过，5 次请求/7,198 token，报告仍待审。基线交付源码 20d9205 与运行 SHA 分开。该次静态界面小修 runtime 为 bc252618、交付源码 d5c9144，11:20:45 上海 Live，36 项只读及全新浏览器登录/列表/报告复验通过，0 新模型调用。后续文档提交不改变 runtime。
- **失败与局限：**首个候选容量的两次 `python_service_unavailable` 未自动重放，根因未追溯证实；两次云端预检 ReadTimeout 后第三次才通过。HTTP/1.1 与安全日志补强不等于证明上述故障根因。COVERAGE_ATTEMPTED 不是业务完整，Harness 哈希不是签名，未完成真实 A/B、人审或 SLA；首次浏览器任务列表报 rows is not iterable，刷新后恢复，未保存原始响应、根因未知；前端增加解析/数组形状保护、保留旧列表后已发布并通过全新加载复验，未增加写操作自动重试。具体证据见上述文档与 [VERIFICATION.md](VERIFICATION.md)。

### Q37：继续做到企业正式验收，由本人审阅并承担日常运维

- **问题与决定归纳：**继续完成实际报告质量和 A/B 评价，不能只重复工程通过；用户本人明确担任真实业务审阅者和日常运维负责人，保持免费方案、每人独立令牌和现有账号无管理员权限，不新增资料目的地。
- **具体补强：**解释策略 `source-faithfulness/2` 将上传概述与公司原话分开，拒绝三类已识别的无证据语义升级；新增独立于批准的质量评价，允许符合条件的稳定待审/阻断报告进入本人评价，绑定内容哈希与修订；离线审阅包保留空表，不伪填分数；员工令牌支持安全轮换、撤销、本地审计与中断恢复；连接只在本人点击时进行有界 health GET，不后台保活、不自动重试写入。
- **代码：**[assessor.py](../src/fundamentals/assessor.py)、[实验服务](../src/fundamentals/experiment_service.py)、[审阅包](../scripts/prepare_review_packet.py)、[员工凭证 CLI](../scripts/manage_access.py)、[连接边界](../java-gateway/src/main/resources/static/connection.js)。
- **已确认的本地证据：**解释器新旧测试 56 项；员工生命周期 Python 16 项和 Java 两个实际认证专项，10 个合成员工的 30 次操作与各阶段 REST 验证。它们不是十位真人完成入职，且专项与完整套件可能重叠，不相加。完整发布证据另见 [本轮交付](ENGINEERING_CLOSEOUT.md) 与 [验证记录](VERIFICATION.md)。
- **10 月 29 日证据：**27f229a私有源重建后最终121项只读检查通过、0写入/0模型调用，新旧报告完整保持；首次77项和当时新获批真实配对11项分别保留。两份各14项oracle指标、4引用、5次模型请求，token7,015/7,146，无真人评分或批准。AI十条复核未重复旧四类具体表现，但新增两处选段范围P2；旧问题不自动结案。扩展验收helper首次跨哈希域误比失败已保留，修正同域比较后复验通过，未改运行代码或报告。
- **10 月 30 日继续验收与实际修复：**已授权原页明确仍按应用披露收入，不能用单一分部推导应用收入无法分析。23条字段、14项独立复算指标及两份28次数值比对通过，但据此不放行范围过宽的旧解释。`source-faithfulness/3` 收紧同分句选段范围和管理层归因，完整回归633 passed/9 skipped、独立9/9；新runtime `4a5f9fe` 于10:05:36上海Live，对应交付源码`49d921c`，发布后87项只读通过。新真实配对11项技术检查通过，每份14指标/4引用/5模型请求，token7,243/7,348；十条新解释AI复核未见两类范围越界重复，仍无本人评分/批准，不宣称A/B胜出。第二次加密备份和23表隔离恢复通过，首轮辅助URI编码失败记录保留；新页面刷新后评分/理由为空、评价不等于批准。具体证据与剩余判断见 [2026-10-30 业务验收](ACCEPTANCE_20261030.md)。
- **仍需本人实际决定：**对拟采用的新报告填写真实评分、理由与限定用途，再单独决定批准或退回；旧四项问题及后来两类范围问题保留，不因新报告改善自动关闭。仍须确认真实员工角色和安全交付、持续备份及可接受恢复安排。本人已接受责任不等于已经评分、已分发令牌或已约定 SLA。没有新增订阅、迁移或管理员授权。

### Q38：继续 A/B 实验，要看到真实策略差异和失败

- **已执行：**2026-10-30 在当前 `4a5f9fe` 新建四题八份真实 DeepSeek 报告，预先冻结问题与检查口径，同一获批来源、权限、日期和政策，未上传新资料，未选择性重跑。
- **实际结果：**毛利题两组可用，现金流题两组只部分回答；偿债、分部披露题四份解读失败。四对财务相同、112 项数值及必要来源比对通过，不能据此称八份业务回答均成功。39 次模型请求、63,510 token；A 29,702 / B 33,808，金额未知。详见 [A/B 实验记录](AB_EVALUATION.md)。
- **未解决事项：**失败记录缺少按次 HTTP 状态及固定拒绝码，只能定位到解读阶段；安全诊断尚待开发，不能猜测为特定规则错误。当前一个发行人和一个逻辑文档无法充分检验跨来源优势，四题各一次且无真人评分，不宣布赢家或正式业务验收完成。所有失败、空白人审与报告哈希保留在本机证据包，真实报告不推入源码库。

## 后续维护方式

新问题沿用编号追加，状态改变时附对应部署或测试记录；历史失败不删除。问题归纳、实现事实、自动技术验收和研究员判断分别保存。对真实研究的“批准”与“评分”只能由获得权限的实际研究员作出，缺失状态保持缺失。
