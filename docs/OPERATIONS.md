# 部署与运行

本文件说明 Linux Compose 部署：Java 网关、Python API、Python worker、PostgreSQL、一次性 schema 初始化任务。当前实际运行的单容器 Render + Neon 免费方案使用 inline worker，部署步骤见 [RENDER_FREE.md](RENDER_FREE.md)，不要同时启动两套执行器。生产入口应为经过身份认证的 HTTPS 地址。Compose 不会自行申请域名或建立公司账号；实际托管、身份和模型配置须单独完成。

## 本人日常操作与本轮发布状态

用户已明确由本人担任日常运维负责人及真实业务审阅者，现有账号仍无管理员治理权限。普通工作台能查看本人研究、额度和评价，不因承担责任而取得其他员工资料或管理 API。本轮补强已随 `27f229a` 发布并从私有源重建，最终121项只读检查通过、新旧报告保持；实际员工交付与部署后轮换演练仍须记录，不能由代码上线代替。部署配置维护与公司身份批准使用实际获准渠道，见 [VERIFICATION.md](VERIFICATION.md)。

本轮发布前云库已完成一次加密备份（626.8 秒），在独立目标恢复（6.01 秒），21 表及所有者、审计链、检查点归属核验通过；源库未执行破坏性操作，恢复副本已清理。此记录不替代持续备份计划或实际故障切换，密文、密钥和私有目标地址不随源码交付。

1. 开始使用时，以本人令牌连接。新连接代码仅在点击后尝试 `/health` GET，最多 5 次、总计 90 秒，可取消；不发送凭证、不后台保活、不提交研究或模型调用。超过上限应保留失败提示，稍后由本人再次连接，不能称免费实例始终在线。
2. 提交前查看本人剩余额度、资料授权及排队情况；10 人、2 个研究执行槽不等于十项任务同时执行。只上传逐份获批脱敏内容，目标仍为现有 Render/Neon/DeepSeek。
3. 模型失败、财务阻断或来源冲突时查看具体缺口；不得靠批准按钮绕过核心门禁。结果不确定的 POST 不自行批量重放，先查询本人任务状态；只按明确重试条件操作。
4. 在个人实验工作台独立填写质量评价，另行决定批准或退回；评价不代表批准。每日记录可用时段、冷启动、排队及错误，不把一次成功当持续 SLA。
5. 发现服务不可达、额度异常或资料问题时保留脱敏时间、错误代码和版本，通过已有获准配置管理渠道处理；当前无后台邮件/短信告警，现有账号也无管理员告警入口。备份频率、保留期、密钥保管和实际恢复目标仍须落实，未因指定负责人自动完成。

每次发布还应核对部署源与交付仓库的实际 visibility，不凭名称或旧文档认定私有。本轮发现部署源公开后已改私有；可达历史的指定凭证/路径扫描未命中不等于公开期间无人读取、缓存或克隆，处理和扫描限制须保留。不要为隐藏事件而删除原始记录或自行扩大数据清理操作。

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

以下为本轮本地 CLI 操作模板；示例员工不是实际新建账号，先取得真实员工和角色确认。配置、令牌目录必须使用受限且被 Git 忽略的位置，勿把令牌写到命令参数或输出中：

```bash
python scripts/manage_access.py --config .runtime/access-config.json validate
python scripts/manage_access.py --config .runtime/access-config.json list
python scripts/manage_access.py --config .runtime/access-config.json add --subject employee-id --tenant chenxi-pilot --role researcher --token-dir .runtime/access-tokens
python scripts/manage_access.py --config .runtime/access-config.json rotate --subject employee-id --token-dir .runtime/access-tokens
python scripts/manage_access.py --config .runtime/access-config.json revoke --subject employee-id
```

轮换只替换选定人的令牌，保留其 tenant 和角色；每次令牌文件唯一，不覆盖旧文件。写入前设置 POSIX 0600 或 Windows 当前用户 ACL，操作系统互斥防止并发覆盖；可选 `--expected-registry-hash` 提供本地配置版本 CAS。旁挂 `CONFIG.access-audit.json` 是本地审计，不得把它作为远程环境变量发布。若操作在 prepared 后中断，运行同配置的 `recover`，按前后注册表摘要确认 committed/aborted；它不判断云端是否部署。

该脚本只修改本地配置。必须同步部署所有 Java 网关、Python API/worker 使用的 `CLIENTS_JSON` / `PRINCIPALS_JSON` 后，再用旧/新凭证实际验证；**旧令牌在所有旧注册表更新前可能仍有效**。保留旧令牌文件是可追溯交付记录，不是继续使用许可；安全交付、撤销验证和最终清理按公司制度处理。没有当前管理员权限时，不暗用在线治理接口绕过配置部署，也不宣称即时撤权或 SSO。

本轮本地证据为 10 个合成员工夹具的 30 次操作、Python REST 各阶段验证及真实 Java 旧/新令牌认证断言：Python 16 项、Java 两个专项通过。它不表示已向十位真人发放令牌、完成真实离职撤权或部署新注册表；不会改变既有 owner 无管理员权限的决定。

GATEWAY_REQUESTS_PER_MINUTE 默认为 240（合法范围 30–10000）。按服务端认证身份限速，返回 429 和 Retry-After；调用方不得不加区分地重试写操作。限速不代替数据库队列容量或模型预算，也不替代边缘 DDoS 防护。
