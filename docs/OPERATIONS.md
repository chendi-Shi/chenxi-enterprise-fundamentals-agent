# 部署与运行

本文件说明 Linux Compose 部署：Java 网关、Python API、Python worker、PostgreSQL、一次性 schema 初始化任务。当前实际运行的单容器 Render + Neon 免费方案使用 inline worker，部署步骤见 [RENDER_FREE.md](RENDER_FREE.md)，不要同时启动两套执行器。生产入口应为经过身份认证的 HTTPS 地址。Compose 不会自行申请域名或建立公司账号；实际托管、身份和模型配置须单独完成。

## 配置

| 变量 | 用途 |
|---|---|
| `APP_ENV` | `development` / `test` / `production`；未知值拒绝启动 |
| `SERVICE_SECRET` | Java → Python 请求签名密钥，至少 32 字符，随机生成并安全保存 |
| `POSTGRES_PASSWORD` | Compose 数据库专用密码 |
| `PRINCIPALS_JSON` | Python 身份及权限注册表；启动时校验，不含凭证 |
| `CLIENTS_JSON` | Java 身份及令牌哈希；不给模型或浏览器 |
| `MODEL_BASE_URL` / `MODEL_NAME` / `MODEL_API_KEY` | 获准模型接口；生产必须为 HTTPS；密钥只经安全配置注入 |
| `ALLOW_REAL_DATA` | 默认 false，保持合成样例环境；启用不替代内部数据审批 |
| `GATEWAY_BIND` | 默认 `127.0.0.1`，供同机 HTTPS 代理访问 |

`init_env.py` 生成开发配置；请不要把生成的文件或令牌提交 Git、上传源码包或贴入聊天。生产应通过平台 secret 管理器或受限配置文件注入，不能使用开发样例身份长期共用。

## Linux 部署顺序

1. 构建、测试并记录镜像与源码版本。提供只含合成数据的测试环境。
2. 安全配置数据库、模型、Java/Python 身份和服务密钥；设置 `APP_ENV=production`。
3. 启动 PostgreSQL 和 `migrate`，确认迁移成功，再启动 API、worker 和 gateway。
4. 在公司 HTTPS 入口后开放 Java 网关，Python/数据库保留私网。首次通过 smoke 脚本、真实模型的引用/拒绝场景测试和人工查看报告完成验收。
5. 模型无法调用、来源冲突、财务门禁失败时应显示相应状态，不能把“有页面”或健康接口通过当作研究能力验收。

```bash
docker compose up -d --build
docker compose ps
docker compose logs --tail 100 worker python-api gateway
```

不要把配置转储到日志。用户输入、资料正文与上游错误可能包含机密，排障只导出必要字段并脱敏。

## 恢复、权限与更新

worker 使用 PostgreSQL 检查点和同一数据库连接上的任务锁；租约续期失败会取消图执行，旧 worker 无法接受最终结果。单任务默认最多五次领取尝试，防止无限反复执行。租户默认最多 100 个待执行/执行中的任务。模型外部调用有时间与次数边界，取消不能撤销已经发出的远端请求，已计费的请求也不会自动退款。

审校提交携带 `expected_revision`。旧浏览器页不能批准新版本；恢复不能重复应用上一轮审校。已失败任务通过 `/api/runs/{id}/retry` 修复后恢复，任务原始快照保持不变。若修正财务记录、文档版本或权限范围，应按实际业务新建任务。

变更身份注册表或轮换密钥后，重新部署 Java、Python API 和 worker，并同步更新两端。v4 另提供持久化运行时暂停与权限收窄，执行边界会重新检查；使用需要 `admin:governance`，当前现有账号按用户选择未获该权限。它尚未接入公司 SSO/员工目录，无法追回已经发出的远程请求。详见 [GOVERNANCE.md](GOVERNANCE.md)。

PostgreSQL 数据卷包含原始资料、审计与检查点，须使用公司批准的加密存储、备份与访问权限。备份恢复必须包含整个专用数据库；恢复后先在隔离环境验证任务、租户归属、检查点与审计。不要运行 `docker compose down -v`，它会删除数据库卷。

schema 初始化为创建当前版本表结构；不是通用版本升级迁移系统。未来改表需新增可回滚迁移与恢复演练。当前无自动历史资料删除；留存和归档期限由公司规定。

## 云端发布与人员访问

实际服务为 https://chenxi-fundamentals-free.onrender.com ，Render Free + Neon Free + DeepSeek。旧的 Railway 登录失败记录不是当前部署状态。免费服务会休眠；当前已按用户明确授权启用 approved_sanitized_only，只接受公司逐份批准的脱敏真实样本并要求本人确认。这不等于企业生产验收通过，放行状态见 ENTERPRISE_ACCEPTANCE.md；不能仅通过一个变量冒充企业审批。

每人应使用独立 subject 和令牌，不共享 pilot-owner。`scripts/manage_access.py` 可在本地准备匹配的 Java/Python 身份配置，支持 reader、researcher、experiment_manager 三种角色。只有 experiment_manager 有企业实验管理能力；这不授予读取其他员工报告的权限。

```bash
python scripts/manage_access.py list
python scripts/manage_access.py add --subject employee-id --tenant chenxi-pilot --role researcher
python scripts/manage_access.py revoke --subject employee-id
```

此脚本只改本地忽略配置。必须同步更新服务器的 CLIENTS_JSON、PRINCIPALS_JSON 并重启所有相关进程后才生效；它不是即时撤权或公司 SSO。token 文件只交付本人，不进源码包、日志或聊天。Windows 环境文件权限依赖操作系统 ACL；POSIX chmod 不能当作 Windows ACL 审核。

GATEWAY_REQUESTS_PER_MINUTE 默认为 240（合法范围 30–10000）。按服务端认证身份限速，返回 429 和 Retry-After；调用方不得不加区分地重试写操作。限速不代替数据库队列容量或模型预算，也不替代边缘 DDoS 防护。
