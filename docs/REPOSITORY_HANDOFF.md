# 新仓库与线上部署对应关系

初次交接：2026-10-28；更新：2026-10-30（Asia/Shanghai）。按用户要求新建私有 GitHub 仓库，交付 Java + Python 源码、测试、部署配置及完整问题清单。以下区分初次交付、最新已发布 runtime 和后续文档/测试专用提交。

当前 runtime `4a5f9fe` 于 2026-10-30 10:05:36 上海 Live，对应交付源码 `49d921c`；解释策略 `source-faithfulness/3`。87 项发布后只读及新真实配对 11 项技术检查通过，新十条解释未见此前两类范围越界重复，仍无人评分/批准。完整记录见 [今日验收](ACCEPTANCE_20261030.md)。此前 `27f229a` / `c311d0e` 私有源重建的 121 项证据继续保留。后续文档提交另记，不改变 runtime；部署源公开状态发现与私有纠正仍如实记录，不声称历史从未暴露。

## 仓库用途

- 新交付仓库：`chendi-Shi/chenxi-enterprise-fundamentals-agent`。
- 既有部署源仓库：`chendi-Shi/chenxi-fundamentals-agent`。
- 实际服务：https://chenxi-fundamentals-free.onrender.com/ ，个人令牌登录。

**2026-10-29 可见性纠正：**新交付仓库维持 private，但本轮检查发现既有部署源仓库为 public，已按用户私有指令通过官方 API 改为 private。不能把先前新仓库的私有创建结果扩大为“两仓库始终私有”。公开期间的历史边界及扫描限制见本文末和 [VERIFICATION.md](VERIFICATION.md)。

新仓库以核验后的源码快照初始化，只提交允许发布的代码与文档，不复制工作区的全部文件或未审查 Git 历史。`SOURCE_SHA256.json` 列出交付文件摘要，便于逐文件复核。

本次新建仓库不改变现有 Render 服务所绑定的仓库、账号权限或托管方案；不会因复制源码自动新建第二套云服务。新仓库后续提交也不会自动更新当前线上服务。若后续要以新仓库作为部署来源，需要单独完成 Render 仓库接入、构建与发布验证。

## 已核验运行版本

当前运行工作流为 `fundamentals-python/4`，新任务启用 `react-v1` / `react-harness/1`，解释策略 `source-faithfulness/3`。部署源提交 **`4a5f9fed341c1bfccb8c8c33acdffafb098bf978`**，交付源码 **`49d921cd7f15d6a2b03d01d8de01750dbb23f70f`**，于 **2026-10-30 10:05:36 Asia/Shanghai** Live。本次 633 passed / 9 skipped、9/9 独立语义检查、31 项镜像内容校验和发布后 87 项只读检查分别记录；新配对每份 14 指标/4 引用/5 次模型请求，7,243 / 7,348 token。十条 AI 辅助复核未见目标范围越界重复，真人评价、批准与 A/B 优胜结论仍为空。

前一版 `source-faithfulness/2` 的部署源提交为 **`27f229a22ab6abf93a5ddcf98f4a24412804ee7f`**，交付源码 **`c311d0e144c07acd4df40d8e48f633b1029d0ba8`**。首次部署 `dep-dbhhbjm1egvs73fiumdg` 于17:48:33上海Live，77项只读及当时新真实配对11项通过；同源码私有源重建 `dep-dbhhgu8473hc73a0u6jg` 于 **2026-10-29 17:59:12 Asia/Shanghai** Live，121项只读通过，新旧报告全量保持，0写入/0模型调用。首次扩展helper跨哈希域误比失败已归档，不是运行代码故障。两仓库SHA与文档提交分别保存，报告仍待本人评价/批准。

此前纯静态页面修补 `bc2526182534d77c3df3d8784593cfe2b399e57f` 于 11:20:45 Live，对应交付源码 `d5c9144ab6ade2db0eaa4163f71e28cc1a3f8daf`；其 36 项只读及浏览器复验、0 新模型调用保留为独立历史。

ReAct 后端与真实模型验收基线为部署源 **`145d5c7a6b0875355a828c5b92db11a41dae19aa`**，于 **11:03:03 Asia/Shanghai** Live；当时对应交付源码为 **`20d9205ebe244113f36ee0e5de94c5998e3cd255`**。最终容量镜像 `166088a` 和 31/38 项验收仍绑定此基线，不因后续纯界面发布改变归属。

基线发布后 **31 项只读检查**及新合成任务的 **38 项真实 DeepSeek 检查**通过。旧 Kioxia 两份报告字节保持，仍待审、0 人评分/批准；新任务也未批准。新任务真实模型请求 5 次、7,198 token，ReAct 四个动作与观察、Harness 11 动作/11 尝试的记录校验通过。对应 `outputs/post-deploy-react-harness.json`、`outputs/live-react-harness-dep-dbhbdgm1egvs73f3d0l0.json` 与 `outputs/react-harness-release.json` 不进入源码包；证据范围见 [VERIFICATION.md](VERIFICATION.md)。

该 ReAct 基线完整回归为 Python 519 passed / 8 skipped、13 项第三方警告，Java 48 passed，Ruff E/F/I 通过；离线 Harness 17/17 和旧 v4 跨进程恢复通过。当时容量 10/10 待审、峰值 2、71 次 gateway_busy 有界重试。首个候选两次其他 503 和两次预检 ReadTimeout 均保留，根因未追溯证实。

10 月 29 日企业补强为 Python 586 passed / 8 skipped、Java 49 passed / 1 skipped、Node 8 项；独立真实 PostgreSQL 评价 1 项另记，Ruff E/F/I 排除 E501 后通过，不称全量无样式问题。本地镜像 `3489baf` 容量 10/10 待审、无工具失败、峰值 2、81 次 gateway_busy 有界重试、无耗尽/OOM。当时新真实配对各 14 指标/4 引用/5 模型请求，token 7,015 / 7,146；AI 留两处选段范围 P2，未人工评分或批准。完整历史证据见 [ENGINEERING_CLOSEOUT.md](ENGINEERING_CLOSEOUT.md)，不替代 10 月 30 日新版本记录。

历史对应关系继续保留：10 月 28 日运行版本 `b41c862` 与其文档补充 `cfe38f9`；10 月 29 日 09:48:54 发布的 `ee1806c` 与当时新仓库源码 `f717522`。前一次发布的 31/27 项检查、再早的 24 项检查均不能替代当时 31/38 项或后续新版检查。旧 v4 检查点不会因新运行版本自动重跑模型或改变待审报告。

## 前一次可靠性发布的历史证据

10 月 28 日继续验收发现三类可靠性问题：慢下游代理可能占满 Java 请求线程、合法大小的短段落语料可能放大成过量检索块、整次研究准备或数据库等待可能超出原有局部超时边界。最新源码分别增加 6 个非阻塞代理准入槽、4,000 块完整有效语料硬门禁、默认 360 秒整次执行预算及 PostgreSQL 驱动超时/提交 fencing。详细机制和未覆盖边界见 [RELIABILITY_ACCEPTANCE.md](RELIABILITY_ACCEPTANCE.md)。

ee1806c 发布前本地记录为 Python **458 passed、8 skipped**，独立数据库/驱动 **11 passed**、Linux 多进程 **1 passed**、Java **40 passed**；后加容量探针单测 **10 passed** 不能相加冒充完整 468 项。当时完整镜像的单轮 10 人/2 执行容量及进程监督均通过。它们、历史 427/2 skip / Java 36 / 20 项容量任务和当时 31/27 公网检查属于不同批次和层级，不相加为业务认证数，也不替代当时 145d5c7 的结果。

ee1806c 的合成任务真实请求 DeepSeek 6 次、5,238 token，145d5c7 的合成任务为 5 次、7,198 token；它们与各次真实配对分别保留，均不据 token 推算金额。后续文档提交以实际推送记录为准，不改变当前 4a5f9fe runtime，也不自动部署新交付仓库。

`SOURCE_SHA256.json` 描述它生成时的交付快照，后续修改不能继续使用旧清单证明当前文件一致；新交付应重新生成并核对清单、提交和部署关系。文档更新本身不执行推送或部署。

Northflank 注册页仍为 Connecting，未确认注册成功、未授权仓库、未部署或迁移真实数据。新增托管费为 0，另行完成的 DeepSeek 验证按量计费金额未知。Render/Neon 服务和用户既有资料授权不因注册尝试改变；免费沙盒不等于生产 SLA。现有 owner 无管理员权限的决定保持，真实业务报告没有因代码发布而被批准。

## 内容与隐私边界

仓库包括 `src/`、`java-gateway/`、`tests/`、`scripts/`、`deploy/`、`docs/`、合成 `examples/fixtures`、依赖约束与容器配置。问答文档整理用户要求与实施决定，不发布完整聊天导出。

交付打包规则排除模型密钥、个人访问令牌、数据库连接凭据、实际身份注册表、`.runtime/`、真实输入资料、原始 PDF、私人模型报告、数据库快照和备份密钥。代码中的合成测试身份/样例不是生产凭据；获批资料可在指定运行服务使用，不代表可以转存 GitHub。这些规则不构成历史所有内容均无敏感信息的保证。

10 月 29 日受限记录 `outputs/enterprise-source-delivery-verification.json` 核对当时两仓库 private、HEAD 与远端一致、138 项树文件一致、137 项清单文件摘要匹配。可达历史扫描为部署源 20 commits / 325 blobs、交付仓库 8 commits / 213 blobs；禁止路径和 11 项指定已知凭证/派生哈希精确匹配均 0 命中。扫描不证明没有未知秘密或业务正文，不覆盖其他人的缓存、克隆、不可达对象或公开期间访问情况；不能把“零命中”称为“历史无泄漏”。

恢复环境需通过安全配置注入自己的数据库、服务密钥、身份注册表和模型密钥。仓库里的运行说明与示例不能代替公司对实际资料、人员权限及运维责任的批准。

## 阅读顺序

1. [所有用户问题与实施状态](USER_QUESTIONS.md)：问题、答复、实现、验证与未完成项。
2. [v4 实现与业务边界](V4_IMPLEMENTATION.md)：框架提供什么、项目自己实现什么。
3. [企业验收矩阵](ENTERPRISE_ACCEPTANCE.md)：正式生产的剩余条件。
4. [可靠性修复与发布验收](RELIABILITY_ACCEPTANCE.md)、[具体业务验收与盲审表](PRODUCTION_BUSINESS_ACCEPTANCE.md)：本地与云端证据、持续运行边界和待人审事项。
5. [部署运行说明](OPERATIONS.md)、[免费部署配置](RENDER_FREE.md)、[治理](GOVERNANCE.md)、[备份恢复](BACKUP_RECOVERY.md)。
