# 免费托管方案：Render Free + Neon Free

核对日期：2026-10-29。按“托管免费、模型 API 按量付费”的要求，使用 [`deploy/render-free.yaml`](../deploy/render-free.yaml)：一个 Render Free Web Service，容器内运行 Java 网关、Python API 和 inline LangGraph worker；Neon Free 保存资料快照、队列、审计和检查点。原有 [`render.yaml`](../deploy/render.yaml) 付费多服务配置保留为独立方案，不能与免费配置同时部署。

这是会休眠、受免费配额约束的试运行环境。`APP_ENV=production` 启用非空模型配置、HTTPS 模型端点等应用门禁，不代表免费平台提供生产 SLA。**v4（`fundamentals-python/4`）最新运行提交 ee1806c 已于 2026-10-29 09:48:54 上海发布，31 项只读及另一个新合成任务的 27 项真实模型检查通过；获批官方年报两份真实报告仍原样待人工审校。** 历史发布独立保留。默认 Blueprint 仍关闭真实资料；当前部署根据用户明确授权，开启下文限定的公司批准脱敏样本策略。详细进度以 [验证记录](VERIFICATION.md) 为准。

## 免费边界

| 项目 | 采用方式 | 配额与结果 |
|---|---|---|
| Render | Hobby 工作区、单个 `plan: free` web | 工作区每月 750 免费实例小时；无人访问 15 分钟后休眠，下一次访问冷启动 |
| Neon | Free 项目、直接 PostgreSQL 连接 | 每项目每月 100 CU-hours、1 GB 数据库空间、5 GB 外传流量；空闲 5 分钟休眠 |
| 模型 API | 获准凭证安全注入 | 按实际调用计费；托管免费不包含模型额度 |

Render 免费实例小时耗尽后暂停至下月；文件系统随休眠/重启丢失，所以不使用本地 SQLite 保存研究。免费 Web 不接收其他 Render 服务的私网入口，容器内部 Java → `127.0.0.1:8000` 不依赖这项平台能力。[Render Free](https://render.com/docs/free)

**托管零费用必须核实账号计费状态。** Render 即使服务选择 Free，只要账户已有付款方式，带宽或构建超额仍可能收费；构建 spend limit 不是覆盖带宽的总账单硬上限。本方案要求使用无付款方式的 Hobby 工作区、不升级、不购买存储或额外服务。额度不足时接受停服或停新构建；若平台要求付款方式才能继续，不得自动添加或升级。[Render Billing FAQ](https://render.com/docs/faq)

Neon Free 无使用期限、无需信用卡。计算或外传额度用完会暂停 compute，直到下个账期或明确升级；空间上限会使增加存储的操作失败，配额本身不删除数据。本项目不自动升级付费计划。当前免费额度不能沿用旧版 0.5 GB / 50 CU-hours 说明。[Neon Pricing](https://neon.com/pricing)、[Neon Plans](https://neon.com/docs/introduction/plans)

## 部署配置

专用 Git 仓库根目录直接包含 `pyproject.toml` 与 `java-gateway/`，`rootDir` 为 `.`，Blueprint 路径选 `deploy/render-free.yaml`。解压源码包时外层文件夹名为 `fundamentals-agent/`，不要把它再次填作专用仓库里的子目录。镜像为 `deploy/Dockerfile.free`，只公开 Java 的 `PORT=10000`；Python 绑定 loopback 8000。免费服务不配置付费 pre-deploy hook；Python 启动阶段初始化应用表、检查点及 inline worker，监督进程确认内部健康后再启动 Java，并在任一子进程退出时停止整个容器。不要再启动独立常驻 worker。v4 已实际部署此结构；严格受限容器容量结果及云端验证须分别阅读，不能混为云端持续负载测试。

Blueprint 已预设 `MODEL_BASE_URL=https://api.deepseek.com` 和 `MODEL_NAME=deepseek-flash`。首次安全填写四项：`DATABASE_URL`、`PRINCIPALS_JSON`、`CLIENTS_JSON`、`MODEL_API_KEY`。`SERVICE_SECRET` 随机生成一次，由同容器服务共享。身份表的租户、用户与权限保持一致；Java 保存访问令牌哈希，每位使用者的原令牌独立交付，不能共用管理员令牌。数据库和模型密钥不进入 Git、网页或日志。

可通过 [`scripts/manage_access.py`](../scripts/manage_access.py) 配置新个人身份与令牌轮换，随后同时应用 Java/Python 两份注册表并重新部署。v4 另有持久化运行时暂停与权限收窄，需要独立 `admin:governance`；当前用户选择暂不授予现有账号此权限。常规研究权限与 `experiment:manage` 分开：后者允许管理 tenant 在线实验并查看聚合，不允许读取其他用户的私有报告。尚未接公司 SSO/员工目录，已发出的外部请求无法通过撤权追回，详见 [GOVERNANCE.md](GOVERNANCE.md)。

DeepSeek 请求使用 `json_object`、`max_tokens` 和关闭思考模式，并附带 Schema 和 JSON 示例；响应必须继续通过本地 Pydantic、研究主题与逐字引用等强校验，不能把 JSON 格式正确当作事实正确。[DeepSeek JSON 模式](https://api-docs.deepseek.com/guides/json_mode/)。`MODEL_API_KEY` 优先；只有 DeepSeek 端点可回退到 `DEEPSEEK_API_KEY`，不会自动使用 `OPENAI_API_KEY`。Blueprint 统一使用 `MODEL_API_KEY`，不必同时配置多个别名。

在 Neon 连接窗口关闭 **Connection pooling**，复制 **direct** URL；主机名不能带 `-pooler`。保留 `sslmode=require` 等 SSL 参数。Neon 的事务池不支持本应用所依赖的会话级 advisory lock；不能为减少连接而切换至 pooler。应用层仍应限制直连并发、及时关闭连接。[Neon Connection Pooling](https://neon.com/docs/connect/connection-pooling)

不应用付费 Blueprint，不添加 Render Postgres。关闭 Blueprint Auto Sync，保留手工审核后的部署。两种语言同容器意味着共享资源和故障边界，免费方案没有多服务隔离或高可用承诺。

## 有限真实样本与默认关闭策略

本次用户仅批准**公司已批准且已脱敏的真实样本**存储在当前 Render/Neon，并向当前 DeepSeek 发送研究所需受限片段。不得上传其他真实资料。更换存储目的地、模型供应商或端点时，必须重新审核相应授权；原授权不能自动沿用。

Blueprint 默认仍为 `ALLOW_REAL_DATA=false`，未配置的 `REAL_DATA_POLICY` 默认为 `synthetic_only`。只对上述已获授权范围手动设置以下两项：

```text
ALLOW_REAL_DATA=true
REAL_DATA_POLICY=approved_sanitized_only
```

两项必须同时满足；仅开启第一项会拒绝启动。生产 PostgreSQL、HTTPS 和身份门禁仍然生效。每次真实上传须由上传者本人显式确认 `approved_sanitized=true`；确认随个人资源授权保存，不因内容去重授予别人。旧直接上传入口继续仅支持合成资料；v3 使用带确认的导入入口接收标准 JSON/长表 CSV 及资料。

确认不代表系统自动脱敏、核验全部敏感内容或替公司批准。资料保留/删除、备份恢复、访问人员和原始财报核验仍需明确责任。数据策略属于 `execution_policy`，更改后新建研究/实验，不跨政策恢复旧报告。部署后核对 `/api/status` 的工作流版本、`allow_real_data` 和 `data_policy`，不能仅以本地配置文件判断线上已生效。

## v3 实验和模型用量

个人 paired 实验对同一人的同一授权快照创建 A/B 两项，重复提交归并；tenant online 实验由服务器按用户稳定分桶，成员只见自己的样本，`experiment:manage` 管理者可见租户聚合。五五规则不保证小样本均衡；描述性统计与人工评分不是统计显著性或事实正确性保证。已完成的 v2 十六次合成配对任务不等于 v3 在线用户实验已验收。

`model_usage` 只累计服务商实际返回的有效 token 数。`partial` 是已知下限，缺失或 `unavailable` 不等于零；不把上下文预算换算成账单，不根据模型名称猜费用。超时或检查点保存前崩溃可能漏记已计费调用，金额保持不可用。详见 [企业验收矩阵](ENTERPRISE_ACCEPTANCE.md)。

## 空闲策略与数据库额度

Neon 空闲 5 分钟休眠，但持续查询会重新计算空闲时间；“没有研究任务”不等于数据库没有活动。普通独立 worker 的每秒 `claim_run` 不适用于免费模式。[Scale to Zero](https://neon.com/docs/introduction/scale-to-zero)

若保持最小 0.25 CU 连续运行，30 天是 `0.25 × 24 × 30 = 180 CU-hours`，高于免费 100；可使用的活跃时间约 400 小时。所有分支共享项目计算额度。这是容量估算，不保证月末仍有余额。[Neon Plans](https://neon.com/docs/introduction/plans)

本项目选择以下策略，部署版本必须包含并验证它们：

1. **事件唤醒。** inline worker 启动恢复扫描；创建、修订、重试成功提交事务后唤醒内存事件。空队列不每秒执行 SQL；用户查看未完成任务时可以触发恢复，单纯页面终态展示不持续查库。
2. **空闲后备扫描 1800 秒。** 用于恢复旧 worker 尚未过期的持久化租约；不能因为首次扫描为空永远等待。没有新请求时，旧任务恢复最长会等约 30 分钟加冷启动；用户回来查看未完成任务可提早唤醒。事件清除和扫描顺序必须防止漏提交。
3. **执行结束释放。** saver、任务锁、续租只覆盖执行；完成、失败或人工复核中断后关闭 saver，释放锁并结束事务。空闲不持有事务、不执行数据库 keepalive。连接池必须能丢弃 Neon 休眠后失效的连接；空闲释放池连接有帮助，但不能替代停止查询。[Neon 长连接说明](https://neon.com/blog/using-neons-auto-suspend-with-long-running-applications)
4. **健康检查不查库。** Render 检查公开 Java `/health`；内部存活探测也不得循环 SQL。数据库 readiness 在业务需要时按需检查。浏览器只在可见且选中任务处于 `queued` / `running` 时自动刷新；待审校、完成、退回、阻断、失败或页面隐藏后停止，保留手动刷新。
5. **不做保活。** Render 休眠时结束 inline worker 和子进程，不能搬到别处继续轮询；重启从 Neon 恢复，不依赖临时文件。不添加外部定时 ping 来阻止免费服务休眠。

1800 秒后备扫描并非无开销：若 Render 一整月持续在线，每次查询后使 Neon 活跃约 5 分钟，最小算力下简化估算为 `180 × 5/30 ≈ 30 CU-hours/月`，真实研究和浏览请求还会增加用量。使用更高 CU 时消耗更快。Render 无人访问后睡眠会停止后备扫描；实际是否进入休眠必须到 Neon 控制台验收。

## 可用性与验收

Render 可能休眠、重启或限制较高的外部请求量。休眠期间不会按时执行后台研究或通知；下次访问启动容器后再恢复。已发出的模型请求不能撤销，恢复可能再次调用模型并产生正常 API 费用。平台暂停或模型错误应显示失败/待恢复，不自动增加托管预算。

v3 部署后的验收顺序：核对两家平台都在 Free → 配置真实模型和个人身份 → 合成样例研究、引用校验、人工复核 → 验证数据政策与逐次本人确认不能绕过 → 实验隔离及用量字段 → 重启恢复 → 隐藏页面检查自动刷新停止 → 不访问时检查数据库休眠和配额。记录空队列 SQL 次数、恢复延迟及完整容器峰值内存；只设置 `INLINE_WORKER=true` 不算通过这些检查。真实样本仅在明确范围和具体文件确定后上传。

历史本机基线在 **512 MiB / 0.1 CPU** 下完成合成上传、研究、模拟批准和故障退出测试：峰值 **262.3 MiB**、冷启动 **231.2 秒**、SIGTERM 退出 143、终止 Java 后容器退出 1、无 OOM。最新完整镜像的独立进程 smoke 为 **157.7 秒 / 265 MiB**，同样的监督退出断言通过；新单轮容量为 10/10 待审、0 工具失败、284 MiB，96 次明确 gateway_busy 经有限重试完成。上述均是规则模式、合成资料、零模型调用，不能冒充人审或云端吞吐/SLA；旧端口和容量失败保留于 [CAPACITY.md](CAPACITY.md)。

2026-10-28 使用 [Render 官方 JSON Schema](https://render.com/schema/render.yaml.json) 和 Draft202012Validator 验证：免费 / 付费两个 YAML 均通过。免费文件还检查为单个 `web/free`、无数据库资源/磁盘/付费 pre-deploy hook、Dockerfile 存在、生产模型门禁与合成数据开关正确。Schema SHA-256：`8a3fb8da6b4f55fe686fbefa790e011d3dd7895f013f355953c572a21ab6494a`。

Schema 校验不能确认账号 Free 状态、Neon 剩余额度、模型权限、容器内存或真实部署结果。最终仍需账号级验证与安全配置。

## 当前实际部署

2026-10-28 **v2** 已发布至 [免费试运行入口](https://chenxi-fundamentals-free.onrender.com)，部署提交 `8b654d4`。Render Free 与 Neon Free 已配置，未绑 Render 付款卡；DeepSeek 按量调用已通过完整研究流程。公网流程 39 项和用户隔离 27 项检查通过；16 个配对合成任务完成。Blueprint Auto Sync 已关闭，源码 Auto Deploy 为 off。

**当前 v4 运行提交 `ee1806c0475a2de4db720ed0ab2668516337d3b4` 已发布并完成技术核验**。发布前 Python 完整回归 458 passed / 8 skipped、Java 40 passed，独立数据库/驱动 11 passed、Linux 多进程 1 passed；后加探针 10 项独立，不称完整 468 项。部署后 31 项只读核验通过，Kioxia 两份报告原样待审、0 人评分/批准。新合成任务真实 deepseek-flash 的 27 项检查通过，6 次请求、5,238 token、usage available 无缺失、5 项观察引用匹配且必要工具成功；同人重放不变、另一身份 404，报告仍未批准。不同层级不相加为企业认证数。

本次无新增托管费，但 6 次模型请求按量计费，金额未知，不能写零模型费用。Render Free 仍休眠；Northflank 注册页停在 Connecting，未确认注册成功、未授权仓库或迁移真实资料。SSO、owner 管理员权限、资料授权和正式 SLA 均未因发布变更。新仓库代码同步 f717522，后续文档/测试专用提交不改变已部署 runtime；运行代码变更仍需手动发布及实际核验。历史 v2/v3、427/2 skip、Java 36、24 项公网检查独立保留，见 [验证记录](VERIFICATION.md)、[仓库交付说明](REPOSITORY_HANDOFF.md)。
