# 数据库加密备份与隔离恢复

本工具备份**本应用专用的整个 PostgreSQL 数据库**，包含应用、用户权限/所有者、审计、实验、队列及 LangGraph 检查点表。它不是定时服务，也未替公司配置备份存储、保留策略或灾备切换。代码和本地合成恢复演练不能替代真实备份覆盖率、RPO/RTO 或生产 SLA。

## 已实现的保护

- `scripts/backup_database.py` 不读取 `.env`、部署配置或默认云凭据。DSN 只从操作员明确指定的环境变量读取；密钥路径也由明确环境变量提供。
- 源库要求确认完整数据库名称。导出清单与 `pg_dump --snapshot` 共用一个 `REPEATABLE READ READ ONLY` 导出快照，避免清单统计和实际备份来自不同时间。
- 全库 custom 格式直接通过管道进行 AES-256-GCM 加密，不落地明文导出；每份备份使用随机 salt、nonce 和 HKDF 派生密钥。另一个派生密钥认证 manifest。完整备份上限 8 GiB，超过即失败，不静默截断。
- Manifest 保存时间、源数据库名称、非明文端点指纹、PostgreSQL 版本、全部用户表的行数与 SHA-256 摘要；不保存用户报告正文、账户密码或明文 DSN。Manifest 仍是内部运维资料，需要访问控制。
- 恢复先验证 manifest HMAC、密文哈希、GCM 标签和明文哈希，之后才调用 `pg_restore --single-transaction --exit-on-error`。恢复产生的临时明文只在指定私有 scratch 目录，退出时删除。磁盘应加密；删除不承诺 SSD 安全擦除或进程被强杀后的清理。
- 目标必须事先创建，名称为 `chenxi_restore_` 加至少 8 个小写字母/数字/下划线；必须与确认参数相同、与源库名称及端点指纹不同、没有用户对象和其他会话、PostgreSQL 主版本一致。没有 `--clean`、`DROP`、覆盖或自动切换生产参数。
- 恢复后逐表核对行数/摘要，检查资源所有者引用、完整审计 hash chain/head、检查点身份；不一致返回失败，保留目标供隔离调查，不自动删除它。
- 摘要固定 UTC、ISO 日期、浮点文本精度和 bytea hex，以 C 排序比较。同主版本跨会话默认值不同的 timestamp/float/JSONB/bytea 纳入演练。

`pg_dump` 不包含数据库集群全局角色/表空间。本工具以 `--no-owner --no-privileges` 恢复，数据库对象归恢复操作员所有；**应用表里的 tenant/subject/owner 权限数据完整保留**。PostgreSQL 角色、ACL、数据库级参数、服务密钥和外部文件需单独按公司配置管理恢复。只支持应用表位于 public 的专用数据库；外部表因无法保证外部数据完整而拒绝。不会把来源不明的备份当作可信 SQL 执行。

## 操作前准备

1. 明确运维负责人、备份执行身份、公司批准的加密存储位置和密钥保管人。备份密钥与备份文件分开保管；密钥丢失无法恢复。
2. 使用与服务端相同主版本的 PostgreSQL 客户端。当前 PG17 可使用本机 `pg_dump`/`pg_restore`，或官方 `postgres:17-alpine` 临时客户端容器。
3. 在受控运维机器安装项目依赖（包含 `cryptography>=46.0.7,<47`）。源 DSN 必须是 direct PostgreSQL 连接，不能是事务连接池。
4. 提前创建私有输出目录与 scratch 目录：Linux 0700，文件 0600；Windows 需使用 ACL 限制为运维身份。工具检查 POSIX key 文件权限，不能代替 Windows ACL 审核。
5. 用组织的秘密管理工具注入 `CHENXI_BACKUP_DATABASE_URL` 和 `CHENXI_BACKUP_KEY_FILE`。不要把 DSN、密码、key 内容放进命令参数、工单、聊天或版本库。

只在首次建立新密钥时执行，已有文件会拒绝覆盖：

```bash
python scripts/backup_database.py keygen --key-file /secure/chenxi/key-2026-10.bin
```

密钥为 32 个随机字节的原始文件，不是口令或 base64 字符串。轮换时生成新 key 文件并保留旧版本；记录哪批备份对应哪一密钥，不覆盖原 key。

## 执行备份

在环境变量已由秘密管理工具设置的会话中执行：

```bash
python scripts/backup_database.py backup \
  --database-url-env CHENXI_BACKUP_DATABASE_URL \
  --key-file-env CHENXI_BACKUP_KEY_FILE \
  --output-dir /secure/chenxi/backups \
  --confirm-dedicated-database chenxi_app
```

`chenxi_app` 必须替换为实际专用源数据库名称。输出为 `.pgc.enc` 和配套 `.manifest.json`，两者缺一不可；命令退出码 0 且 JSON `status=backup_created` 才表示该次导出完成。

Windows + WSL Docker 可给上述命令增加：

```text
--postgres-client-image postgres:17-alpine --wsl-distribution Ubuntu-24.04
```

Linux Docker 可只加 `--postgres-client-image postgres:17-alpine`。容器无宿主目录挂载，密码通过环境变量传递，不写新凭据文件或命令参数。自定义 TLS 证书路径不会自动挂载；需要自定义证书时使用已配置的本机客户端。操作员账户和宿主管理员仍能读取其进程环境，须限制运维机器访问。

## 恢复到隔离目标

由数据库管理员先创建一个**空的、没有应用连接权限或流量**的恢复数据库，例如 `chenxi_restore_20261028`。不要将生产服务指向它。把目标 direct DSN 注入 `CHENXI_RESTORE_DATABASE_URL`；设置对应备份的 key 文件路径。

```bash
python scripts/backup_database.py restore \
  --target-url-env CHENXI_RESTORE_DATABASE_URL \
  --key-file-env CHENXI_BACKUP_KEY_FILE \
  --backup /secure/chenxi/backups/SELECTED.pgc.enc \
  --manifest /secure/chenxi/backups/SELECTED.pgc.enc.manifest.json \
  --confirm-empty-target chenxi_restore_20261028 \
  --scratch-dir /secure/chenxi/scratch
```

同样可以选择 Docker/WSL 客户端。`status=verified` 说明表数据与 manifest 一致、所有者/审计/检查点结构检查通过；**不自动启动 Worker**。先核对用户吊销状态、服务版本/配置、最近数据截止时间，再用同版本应用验证本人可读、其他身份不可读、历史审校仍能恢复。

恢复包含备份时的排队任务和运行租约。启动 Worker 前，负责人应评估任务重试和外部副作用风险；当前研究工具以只读方式工作，但恢复不能撤销备份时间之后已经发生的业务动作。切换线上流量是另一项明确审批/操作，工具不替代。

## 周期和失败处理运行手册

建议由负责人确认后配置：每天一次完整加密备份，发布/数据库迁移前加备份，每周抽样恢复，每月完整恢复与权限/审校流程演练。可讨论保留 7 个日备份、4 个周备份与 3 个月备份；这是待公司确定的策略，不是已运行的计划。数据保留需遵守公司要求，不能由脚本自行扩大。

- 在公司批准的独立存储中保存备份+manifest；至少一份与运行数据库不共用故障域。不要依赖 Render 免费容器文件系统保存备份。
- 定时器必须检查退出码、`status`、最近成功时间和文件对是否完整。失败或超过约定备份间隔要通知负责人；失败导出不得替代上一份成功备份。
- 连接失败：核对服务可达、direct DSN、TLS、权限和客户端主版本。认证信息不粘贴到工单。排查后重新执行产生新文件。
- `MANIFEST_AUTHENTICATION_FAILED`、校验和或 GCM 错误：停止恢复，隔离文件，不绕过检查。确认 key 版本、文件是否传输完整，再用另一份已验证备份。
- `RESOURCE_OWNER_INTEGRITY_FAILED`、`AUDIT_CHAIN_INVALID`：停止发布/恢复采纳，保留源库与审计证据，安排数据完整性调查。工具不会修复或重写数据。
- `RESTORE_TARGET_NOT_EMPTY`、源库/目标名错误：核对正确的新空库，不追加 `DROP` 或 `--clean` 以求通过。
- 恢复后摘要不一致：目标保持隔离，禁止应用接入；比较版本和导出环境，记录事故。工具不会自动回滚或清空已有证据。
- 运维日志只记录时间、结果码、文件名、大小、验证状态和负责人；不要采集原始 pg 客户端 stderr、SQL 数据或秘密。

目前没有自动备份调度、异地保留或备份失败通知由本工具安装。只有在定时任务运行、独立存储和定期恢复证据齐备后，才能评估实际 RPO/RTO；下面的小型演练时间不是任何生产承诺。

## 本地合成恢复演练

`scripts/rehearse_backup.py` 只接受显式 loopback PostgreSQL 地址，使用仓库完全虚构样例、规则规划器，零模型调用。创建独立源/目标库，执行真实 LangGraph 到待审校，备份→空库恢复→核对所有者隔离与审计→从恢复检查点批准完成；也验证源库和非空库拒绝。数据库保留在独立测试容器内，不删除现有数据库。

本地容器须专用于演练，名字以 `chenxi-backup-rehearsal-` 开头。示例只适用于全合成、loopback 隔离容器；不能用 trust 认证部署真实数据：

```text
docker run --rm -d --name chenxi-backup-rehearsal-local -p 127.0.0.1:55437:5432 -e POSTGRES_HOST_AUTH_METHOD=trust postgres:17-alpine
```

将此本地容器地址设置在 `CHENXI_SYNTHETIC_BACKUP_URL` 后运行：

```text
python scripts/rehearse_backup.py --local-admin-url-env CHENXI_SYNTHETIC_BACKUP_URL --docker-container chenxi-backup-rehearsal-local --output-dir outputs/backup-rehearsal
```

Windows 使用 WSL Docker 时加 `--wsl`。演练 JSON 写到 ignored `outputs/backup-rehearsal/rehearsal-result.json`，加密文件与测试 key 也在 ignored 目录；不得提交仓库或上传云端。

2026-10-28 最终本地 PG17 合成演练通过：21 张表（20 张应用/检查点表加 1 张格式探针）逐表一致；所有者隔离、审计链、跨默认时区/日期/浮点设置的 timestamp/float/JSONB/bytea 摘要均通过，待审任务从恢复检查点批准至 completed。备份 2.740 秒、恢复核验 3.139 秒、密文 105,055 字节，零模型调用。此记录仅代表该单个小型样例；机器可读证据见本地演练 JSON。

同日主部署操作员另行完成已授权的云端 pre-v4 快照：Neon 全库加密备份 235.0 秒、密文 1,923,188 字节；恢复到本地独立密码认证 PG17 并初始化共 5.67 秒。该快照的 16 张表摘要、所有者、审计链、检查点检查通过；源库未修改，隔离恢复副本已按标签核对后清理，密文保留在用户受限目录。证据为 ignored `outputs/cloud-pre-v4-backup.json` 与 `outputs/cloud-pre-v4-restore.json`，由主操作员记录。该次手动验证仍不代表定时备份已经建立，也不构成恢复时限保证。

同日 v4 更新后，包含新真实配对报告的云库快照也已加密备份，并在另一独立、全新、密码认证的 PostgreSQL17 空库恢复。21 张表摘要、所有者、审计链及检查点核验通过；备份 532.57 秒，恢复含目标启动 9.15 秒。生产源库未改，恢复副本已清理。证据为 ignored `outputs/cloud-v4-backup.json` 与 `outputs/cloud-v4-restore.json`。备份密文及密钥位于同一本机，尚无持续异地灾备或定时调度，不能把这次演练当作 RPO/RTO 承诺。

## 官方依据

- [PostgreSQL 17 pg_dump](https://www.postgresql.org/docs/17/app-pgdump.html)：一致性导出、导出快照、custom archive；全局角色/表空间需另行管理。
- [PostgreSQL 17 pg_restore](https://www.postgresql.org/docs/17/app-pgrestore.html)：custom archive 恢复、单事务、源库 SQL 的信任边界；本工具不使用 clean/create。
- [cryptography GCM 文档](https://cryptography.io/en/latest/hazmat/primitives/symmetric-encryption/)：随机 IV、附加认证数据及认证完成前不可使用解密数据；工具在完整验证后才恢复。
