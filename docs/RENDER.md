# Render 上线草案

用户当前选择托管免费、仅模型 API 按量付费，请采用 [免费方案](RENDER_FREE.md) 和 `deploy/render-free.yaml`。本页保留付费多服务架构供独立评估，不代表用户已同意创建收费资源。

核对日期：2026-10-28。文件 [`deploy/render.yaml`](../deploy/render.yaml) 是待填配置、待平台验证的上线草案。源码已提交至专用私有仓库 `chendi-Shi/chenxi-fundamentals-agent`，Render 已获该单仓库的部署授权。控制台读取配置后要求绑定付款方式；用户暂不接受费用，因此已取消付费步骤，尚未创建云服务或数据库，模型密钥也尚未配置。真实晨曦资料没有上传。计划使用 PostgreSQL 持久化原始快照、审计、任务队列和 LangGraph 检查点，保留 Java / Python 分离架构。

```mermaid
flowchart LR
    U[浏览器 · 个人访问令牌] -->|HTTPS| J[Java Web Service]
    J -->|私网 · 签名请求| A[Python Private Service]
    A --> D[(Managed PostgreSQL)]
    W[Python Background Worker] --> D
    W -->|受控 HTTPS 调用| M[批准的模型网关]
```

Python API 使用 `pserv`，不获得公网网址；worker 持续轮询本项目的数据库队列，不监听入口端口，不需要另加 Redis。Java 使用公网 Web Service，研究接口仍须认证。公开的页面外壳和 `/health` 不代表内部研究数据公开。[Private Services](https://render.com/docs/private-services)、[Background Workers](https://render.com/docs/background-workers)

## 文件路径与入口

草案假设专用仓库根目录就是 `fundamentals-agent/`；在 Blueprint 创建界面将路径选为 `deploy/render.yaml`。若以后确实使用更大的 monorepo，将两个 Python 服务的 `rootDir` 改为 `fundamentals-agent`，Java 改为 `fundamentals-agent/java-gateway`，Blueprint 路径相应改为 `fundamentals-agent/deploy/render.yaml`。不要把本机父目录、其他项目、`.env` 或附件打包上传。[Monorepo Support](https://render.com/docs/monorepo-support)

| 组件 | 启动方式 | 端口 / 数据 |
|---|---|---|
| Python API | `uvicorn fundamentals.api:create_app --factory --host 0.0.0.0 --port 8000 --no-access-log` | 仅私网 8000 |
| Python worker | `python -m fundamentals.worker` | 不监听端口；直连 PostgreSQL |
| Java gateway | 保留 Java Dockerfile 的 `ENTRYPOINT` | `SERVER_PORT=10000`、`PORT=10000` |
| schema 初始化 | `python -m fundamentals.migrate` | API 的 pre-deploy hook |

Render 公网服务需要绑定 `0.0.0.0`；默认公开端口是 10000。草案显式配置 Java 端口，没有通过 `dockerCommand` 向 Java ENTRYPOINT 错传 shell 参数。[Web Services](https://render.com/docs/web-services)

## 应用兼容逻辑

1. **初始化已统一锁策略。** API、worker 和独立 migrate 使用同一个 PostgreSQL session schema advisory lock，在 AUTOCOMMIT 下有界尝试获取，等待上限 120 秒；拿锁后应用表在事务内创建，检查点迁移保持 autocommit，结束释放。等待者不打开事务，避免与并发索引创建互锁。已通过真实 PostgreSQL 17 中六个独立初始化进程及 DDL 失败释放锁的检查，见 [验证记录](VERIFICATION.md)。API 的 pre-deploy hook 保留显式迁移，但不是跨服务屏障；未来改表仍需版本化迁移。
2. **数据库 URL。** Blueprint 的 `connectionString` 是私网 `postgresql://...`。配置和数据库构造统一接受 `postgres://`、`postgresql://`、`postgresql+psycopg://`，规范为 SQLAlchemy 的 psycopg3 URL；检查点连接再转换成标准 `postgresql://`，保留编码密码与查询参数。不要改用事务级 PgBouncer：本应用依赖同一连接持有会话级任务锁。草案指定 `connectionPool: none`。
3. **Java 私网 URL。** Blueprint 将 API 的 `fromService.hostport` 注入 `PYTHON_HOSTPORT`，由 Java 补 `http://`，无需在首次创建前猜内部 DNS。显式 `PYTHON_URL` 仍优先，因此已有服务如保留了旧值，需要管理员确认是否清除。Blueprint 没有字符串插值，也没有给 Java ENTRYPOINT 添加 shell。
4. **模型密钥命名。** Blueprint 统一使用 `MODEL_API_KEY`。Python 同时支持 `OPENAI_API_KEY` 作为前者缺失或空字符串时的别名；不要在两处配置不同凭证。`MODEL_BASE_URL` 是兼容 Chat Completions 的根路径，`MODEL_NAME` 是明确获准模型；别名不取消生产 HTTPS / 模型配置门禁。

上述是对本仓库代码的核对结果。Render pre-deploy 在独立实例上运行，适合迁移，但不是多个服务之间的完成屏障；文件系统改动也不会带到实际服务。[Deploying on Render](https://render.com/docs/deploys)

## 配置与上线顺序

1. 确认兼容项修复后的测试版本、专用仓库、区域与费用。本草案三个服务及数据库都在新加坡；真实资料仍未启用。
2. 通过 Render 的安全配置填入 `PRINCIPALS_JSON`、`CLIENTS_JSON` 和模型三项。Java 的 subject / tenant / permissions 要与 Python 注册表一致；Java 只保存用户令牌 SHA-256，原令牌单独交付给指定使用人。`SERVICE_SECRET` 由 API 生成一次，再通过服务引用共享给 worker / Java，不能各生成一份。
3. 创建专用 PostgreSQL，禁止外部数据库连接。使用同区域内部直连地址；API / worker 共用这个数据库。草案以 `PGSSLMODE=require` 为 libpq 默认配置，要求传输加密；不要在 DSN 中覆盖成 `sslmode=disable`。Render 内部证书不支持 `verify-ca` / `verify-full`。[Postgres Connections](https://render.com/docs/postgresql-creating-connecting)
4. 确认迁移日志成功、Python API 就绪、worker 持续运行，再开放研究入口验收。服务可由同一 Blueprint 配置，初始化完成顺序必须由共享迁移锁保障，不能依赖引用或列表顺序。Java 私网地址由 Render 注入。全部先保持一个实例；除 YAML 中服务级自动部署关闭外，在 Blueprint Settings 将 **Auto Sync 设为 No**，以控制 YAML 变更带来的同步。后续 schema 变更按版本化迁移和恢复方案发布。[Blueprint 生命周期](https://render.com/docs/infrastructure-as-code)
5. 使用专属测试身份和 `examples/` 合成数据完成一次真实模型研究、拒绝输入、引用门禁、人工复核及 worker 重启恢复。`/health` 仅是组件存活/数据库检查，不能证明 worker 或模型已完成研究。

草案固定 `APP_ENV=production`、`ALLOW_REAL_DATA=false`。缺少模型地址、模型名、密钥，或模型地址不是 HTTPS 时应用必须拒绝启动；不能改成 development 以绕过“真实模型已上线”的验收。只允许合成测试资料，上传标识不构成自动识别真实资料的 DLP 保证。

`sync: false` 在首次 Blueprint 创建时要求人工填值；不要把秘密写回 YAML。后续同步不会自动补充新声明的此类变量，需在平台手工增加；它们也不自动进入预览环境，因此草案不启用预览。新建数据库的 `ipAllowList: []` 阻断公网数据库入口。Java 依旧是公网认证入口；若要求公司网络白名单或 SSO，须另行落实对应网络/身份方案，不能称本草案已经是公司内网。[Blueprint Reference](https://render.com/docs/blueprint-spec)

## 已完成的配置验证

2026-10-28 下载 [Render 官方 JSON Schema](https://render.com/schema/render.yaml.json)，使用 `Draft202012Validator` 验证本 YAML：**通过，3 个服务、1 个数据库**。Schema SHA-256 为 `8a3fb8da6b4f55fe686fbefa790e011d3dd7895f013f355953c572a21ab6494a`。本地还检查了 Dockerfile 路径、完整服务/数据库引用及引用图无环。

同一 Blueprint 内的 `fromDatabase`、`fromService.envVarKey`、`fromService.hostport` 可引用本次定义的资源；无需提前拥有 API 的资源 ID。首次创建仍必须填齐 API 的身份表、模型三项与 Java 身份令牌哈希表。API 生成的同一个服务签名密钥再共享给另外两个服务。[Blueprint Reference](https://render.com/docs/blueprint-spec)

这不等于 Render 账户级校验或部署成功。目前未运行授权后的 `render blueprints validate deploy/render.yaml`：本机未配置 Render CLI / 工作区认证。连接平台后可使用该只校验命令，或调用 [Validate Blueprint API](https://api-docs.render.com/reference/validate-blueprint) 检查账户、仓库分支、计划等约束；该接口验证配置而不创建资源。提交前还需确认账户有付费资格、同名资源未被其他 Blueprint 管理、专用 Git 仓库可访问，以及所选区域可提供实例。

## 月费用估算（USD）

| 项目 | 最小付费规格 | 月单价 |
|---|---|---:|
| Java 网关 | 0.5 CPU / 512 MB | $7 |
| Python API | 0.5 CPU / 512 MB | $7 |
| Python worker | 0.5 CPU / 512 MB | $7 |
| PostgreSQL | 0.1 CPU / 256 MB | $6 |
| 基础计算合计 | 单实例、无高可用 | **$27** |

官方定价包含 1 GB PostgreSQL 存储，额外数据库存储标价 $0.30/GB/月；草案设 1 GB 并关闭自动扩容。上述为最低合成验证配置，不是容量承诺：512 MB worker 和 256 MB 数据库必须观察峰值内存、连接数及队列，资源不足时升级。模型调用、税费、流量/构建超额、额外存储另计；按运行时间计费。[Pricing](https://render.com/pricing)

Hobby 工作区为 $0/月、限单成员；团队 Pro 工作区为 $25/月，因此同样最小计算配置的 Pro 基础合计约 **$52/月**，仍未计上述可变费用。Pro 不等于已配置企业 SSO；所需治理功能与付费计划需单独确认。新计划 ID 已在 2026 年更新，草案使用当前 ID。[Workspace Plans](https://render.com/docs/new-workspace-plans)、[Compute Plans](https://render.com/docs/compute-plans)

创建前仍需在 Render 确认当日规格与最终账单。未获得平台连接与部署权限时，本文件不代表已上线，也不提供未经验证的生产网址。
