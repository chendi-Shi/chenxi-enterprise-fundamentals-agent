# 新仓库与线上部署对应关系

初次交接：2026-10-28；更新：2026-10-29（Asia/Shanghai）。按用户要求新建私有 GitHub 仓库，交付 Java + Python 源码、测试、部署配置及完整问题清单。以下区分初次交付、最新已发布 runtime 和后续文档/测试专用提交。

## 仓库用途

- 新交付仓库：`chendi-Shi/chenxi-enterprise-fundamentals-agent`。
- 既有部署源仓库：`chendi-Shi/chenxi-fundamentals-agent`。
- 实际服务：https://chenxi-fundamentals-free.onrender.com/ ，个人令牌登录。

新仓库以核验后的源码快照初始化，只提交允许发布的代码与文档，不复制工作区的全部文件或未审查 Git 历史。`SOURCE_SHA256.json` 列出交付文件摘要，便于逐文件复核。

本次新建仓库不改变现有 Render 服务所绑定的仓库、账号权限或托管方案；不会因复制源码自动新建第二套云服务。新仓库后续提交也不会自动更新当前线上服务。若后续要以新仓库作为部署来源，需要单独完成 Render 仓库接入、构建与发布验证。

## 已核验运行版本

当前运行工作流为 `fundamentals-python/4`，新任务启用 `react-v1` / `react-harness/1`。当前部署源提交 **`bc2526182534d77c3df3d8784593cfe2b399e57f`** 于 **2026-10-29 11:20:45 Asia/Shanghai** 在 Render 显示 Live；对应新交付仓库源码为 **`d5c9144ab6ade2db0eaa4163f71e28cc1a3f8daf`**。该提交只补强静态页面，36 项只读复验及 Edge/应用内浏览器全新加载、登录、列表/报告显示通过，0 新模型调用，报告仍待人审。两个仓库的 SHA 不同，后续文档提交不能替换 runtime SHA。

ReAct 后端与真实模型验收基线为部署源 **`145d5c7a6b0875355a828c5b92db11a41dae19aa`**，于 **11:03:03 Asia/Shanghai** Live；当时对应交付源码为 **`20d9205ebe244113f36ee0e5de94c5998e3cd255`**。最终容量镜像 `166088a` 和 31/38 项验收仍绑定此基线，不因后续纯界面发布改变归属。

基线发布后 **31 项只读检查**及新合成任务的 **38 项真实 DeepSeek 检查**通过。旧 Kioxia 两份报告字节保持，仍待审、0 人评分/批准；新任务也未批准。新任务真实模型请求 5 次、7,198 token，ReAct 四个动作与观察、Harness 11 动作/11 尝试的记录校验通过。对应 `outputs/post-deploy-react-harness.json`、`outputs/live-react-harness-dep-dbhbdgm1egvs73f3d0l0.json` 与 `outputs/react-harness-release.json` 不进入源码包；证据范围见 [VERIFICATION.md](VERIFICATION.md)。

本次完整回归为 Python 519 passed / 8 skipped、13 项第三方警告，Java 48 passed，Ruff E/F/I 通过；离线 Harness 17/17 和旧 v4 跨进程恢复通过。最终镜像容量 10/10 待审、0 工具失败、并发峰值 2、71 次明确 gateway_busy 后有界重试，无 OOM。首个候选的两次其他 503 和两次云端预检 ReadTimeout 均保留，未追溯证实根因；不构成全天可用性保证。

历史对应关系继续保留：10 月 28 日运行版本 `b41c862` 与其文档补充 `cfe38f9`；10 月 29 日 09:48:54 发布的 `ee1806c` 与当时新仓库源码 `f717522`。前一次发布的 31/27 项检查、再早的 24 项检查均不能替代本次 31/38 项检查。旧 v4 检查点不会因新运行版本自动重跑模型或改变待审报告。

## 前一次可靠性发布的历史证据

10 月 28 日继续验收发现三类可靠性问题：慢下游代理可能占满 Java 请求线程、合法大小的短段落语料可能放大成过量检索块、整次研究准备或数据库等待可能超出原有局部超时边界。最新源码分别增加 6 个非阻塞代理准入槽、4,000 块完整有效语料硬门禁、默认 360 秒整次执行预算及 PostgreSQL 驱动超时/提交 fencing。详细机制和未覆盖边界见 [RELIABILITY_ACCEPTANCE.md](RELIABILITY_ACCEPTANCE.md)。

ee1806c 发布前本地记录为 Python **458 passed、8 skipped**，独立数据库/驱动 **11 passed**、Linux 多进程 **1 passed**、Java **40 passed**；后加容量探针单测 **10 passed** 不能相加冒充完整 468 项。当时完整镜像的单轮 10 人/2 执行容量及进程监督均通过。它们、历史 427/2 skip / Java 36 / 20 项容量任务和当时 31/27 公网检查属于不同批次和层级，不相加为业务认证数，也不替代当前 145d5c7 的结果。

ee1806c 的合成任务真实请求 DeepSeek 6 次、5,238 token；当前 145d5c7 的新任务为 5 次、7,198 token，两次均按量计费且具体金额未知。后续最终文档提交以实际推送记录为准，不改变上文当前已部署的 bc252618 runtime，也不自动部署新交付仓库。

`SOURCE_SHA256.json` 描述它生成时的交付快照，后续修改不能继续使用旧清单证明当前文件一致；新交付应重新生成并核对清单、提交和部署关系。文档更新本身不执行推送或部署。

Northflank 注册页仍为 Connecting，未确认注册成功、未授权仓库、未部署或迁移真实数据。新增托管费为 0，另行完成的 DeepSeek 验证按量计费金额未知。Render/Neon 服务和用户既有资料授权不因注册尝试改变；免费沙盒不等于生产 SLA。现有 owner 无管理员权限的决定保持，真实业务报告没有因代码发布而被批准。

## 内容与隐私边界

仓库包括 `src/`、`java-gateway/`、`tests/`、`scripts/`、`deploy/`、`docs/`、合成 `examples/fixtures`、依赖约束与容器配置。问答文档整理用户要求与实施决定，不发布完整聊天导出。

不包含模型密钥、个人访问令牌、数据库连接凭据、实际身份注册表、`.runtime/`、真实输入资料、原始 PDF、私人模型报告、数据库快照或备份密钥。代码中的合成测试身份/样例不是生产凭据。获批资料可在指定运行服务中使用，不代表可以转存 GitHub。

恢复环境需通过安全配置注入自己的数据库、服务密钥、身份注册表和模型密钥。仓库里的运行说明与示例不能代替公司对实际资料、人员权限及运维责任的批准。

## 阅读顺序

1. [所有用户问题与实施状态](USER_QUESTIONS.md)：问题、答复、实现、验证与未完成项。
2. [v4 实现与业务边界](V4_IMPLEMENTATION.md)：框架提供什么、项目自己实现什么。
3. [企业验收矩阵](ENTERPRISE_ACCEPTANCE.md)：正式生产的剩余条件。
4. [可靠性修复与发布验收](RELIABILITY_ACCEPTANCE.md)、[具体业务验收与盲审表](PRODUCTION_BUSINESS_ACCEPTANCE.md)：本地与云端证据、持续运行边界和待人审事项。
5. [部署运行说明](OPERATIONS.md)、[免费部署配置](RENDER_FREE.md)、[治理](GOVERNANCE.md)、[备份恢复](BACKUP_RECOVERY.md)。
