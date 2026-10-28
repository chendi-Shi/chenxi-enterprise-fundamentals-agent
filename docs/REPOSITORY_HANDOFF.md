# 新仓库与线上部署对应关系

日期：2026-10-28（Asia/Shanghai）。本次按用户要求新建私有 GitHub 仓库，交付 Java + Python 源码、测试、部署配置及完整问题清单。

## 仓库用途

- 新交付仓库：`chendi-Shi/chenxi-enterprise-fundamentals-agent`。
- 既有部署源仓库：`chendi-Shi/chenxi-fundamentals-agent`。
- 实际服务：https://chenxi-fundamentals-free.onrender.com/ ，个人令牌登录。

新仓库以核验后的源码快照初始化，只提交允许发布的代码与文档，不复制工作区的全部文件或未审查 Git 历史。`SOURCE_SHA256.json` 列出交付文件摘要，便于逐文件复核。

本次新建仓库不改变现有 Render 服务所绑定的仓库、账号权限或托管方案；不会因复制源码自动新建第二套云服务。新仓库后续提交也不会自动更新当前线上服务。若后续要以新仓库作为部署来源，需要单独完成 Render 仓库接入、构建与发布验证。

## 已核验运行版本

当前运行工作流为 `fundamentals-python/4`。线上源提交为旧部署仓库中的 `b41c862449bc32c88c2b4f5c4cfe047364e474ff`，2026-10-28 15:23:01 显示 Live。之后旧仓库提交 `cfe38f941656de7c36e1cdceea0ba49aa7ef9834` 只补充验收记录。本次新仓库增加问答文档并更新 README，运行代码维持该部署版本；新仓库自己的提交 SHA 不等于旧仓库的部署 SHA。

发布后 24 项只读检查通过；最后一次公网复查健康与认证状态均为 200。真实报告、用量及权限保持。完整技术证据、失败记录与限制见 [VERIFICATION.md](VERIFICATION.md)。这里的检查属于当次观测，不构成全天可用性保证。

## 内容与隐私边界

仓库包括 `src/`、`java-gateway/`、`tests/`、`scripts/`、`deploy/`、`docs/`、合成 `examples/fixtures`、依赖约束与容器配置。问答文档整理用户要求与实施决定，不发布完整聊天导出。

不包含模型密钥、个人访问令牌、数据库连接凭据、实际身份注册表、`.runtime/`、真实输入资料、原始 PDF、私人模型报告、数据库快照或备份密钥。代码中的合成测试身份/样例不是生产凭据。获批资料可在指定运行服务中使用，不代表可以转存 GitHub。

恢复环境需通过安全配置注入自己的数据库、服务密钥、身份注册表和模型密钥。仓库里的运行说明与示例不能代替公司对实际资料、人员权限及运维责任的批准。

## 阅读顺序

1. [所有用户问题与实施状态](USER_QUESTIONS.md)：问题、答复、实现、验证与未完成项。
2. [v4 实现与业务边界](V4_IMPLEMENTATION.md)：框架提供什么、项目自己实现什么。
3. [企业验收矩阵](ENTERPRISE_ACCEPTANCE.md)：正式生产的剩余条件。
4. [部署运行说明](OPERATIONS.md)、[免费部署配置](RENDER_FREE.md)、[治理](GOVERNANCE.md)、[备份恢复](BACKUP_RECOVERY.md)。
