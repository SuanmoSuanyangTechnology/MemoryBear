# 模型库迁移与回退

在 `core/model-service` 目录运行 Alembic。模型库用 `alembic_version_model` 记录版本，企业主链用 `alembic_version`。两条链分别升级。普通升级保留存量租户的渠道、凭据、模型归属和历史用量，不启动推理或切换租户。

## 完整模型链

| 顺序 | 版本 | 迁移内容 |
| --- | --- | --- |
| 1 | [0001_model_baseline](versions/0001_model_baseline.py) | 接管 `model_bases`、`model_configs`、`model_channels`、`model_usage_records`。逐表跳过已有表，新库需先有 `tenants`。降级只回退版本号。 |
| 2 | [13fc6c67d565](versions/13fc6c67d565_202612231131.py) | 供给目录同步任务、差异明细和价格版本表。补充上游目录标识、成本、上下架等字段，增加 `model_configs.channel_id` 和索引。保留原有外键。 |
| 3 | [34d61a8b129f](versions/34d61a8b129f_speedbear_custom_models.py) | 复用上一版的 `channel_id`，增加平台渠道唯一索引、自定义连接字段、用量明细和租户切换表。此版本也提供单租户预览、切换与快照回退命令。 |

```sh
uv run alembic current
uv run alembic heads
uv run alembic upgrade head
uv run alembic current
```

升级前核对目标库、当前版本和备份，确认模型链只有一个 head。遇到未知版本先核对部署记录和实际表结构，禁止用 `stamp head` 跳过迁移。模型表升级后，先部署兼容的模型服务和各业务读写端，再启用新路径。

部署时由独立的一次性迁移任务执行 `alembic upgrade head`（镜像内已包含 `alembic.ini` 与 `migrations/`，Job 使用 `model-service-secrets`、单实例运行成功后退出），成功后再滚动 model-service Deployment；应用副本启动时不执行迁移。`-x custom_model=...` 租户操作不会自动执行，仍按下方手工命令处理。

### 结构升级的保护条件

- 每个租户最多一条 `source=platform` 的 SpeedBear 渠道。停用或撤销仍占位。有重复绑定时，升级报告租户与渠道 ID 后中止。已有 `source=custom` 的旧试验库也须先核实来源。
- 渠道增加 `custom_protocol`。配置增加 `custom_removed_at` 和 `custom_indexed`，未移除的模型在同一租户和连接内按去首尾空格、转小写后的调用名唯一。旧模型不自动分配连接。
- 用量增加 `price_version_id`、`metering_state`、`metering_detail`、`invocation_id`、`call_status`、`call_completed_at`。未知 Token 保留空值。每次真实发送独立记账依据，同次调用最多一个终态。建立就绪和待完成查询索引。
- `custom_model_migrations` 按租户保留预览版本、加密恢复快照、切换标志和读端确认状态。升级不会预填租户记录。

## 存量自备模型

**回填字段**　`model_configs.channel_id` 是数据库实际列，指向同一租户的 `model_channels.id`。[ModelConfig.custom_channel_id](../src/models/models_model.py#L145) 是它的 ORM 别名。普通 `upgrade head` 保留原值，`preview` 只读。核验通过后，`apply` 在同一版本内按租户批量写入归属，`rollback` 按加密快照恢复原值。平台模型和分组自身不填自备连接 ID。

纯平台租户和新建连接跳过本节。只有已经升级到模型链 head 的库支持下列在线命令。`-x custom_model` 只执行指定租户的操作，不会顺带升级数据库。预览、切换、重试和回退都不改变模型库版本号。

1. 确认模型服务和执行迁移的进程使用相同的模型库、`MODEL_CREDENTIALS_KEY`、地址白名单、向量分批和选路配置。保管原加密主密钥，回退需要使用。
2. 核对 `MEMORY_INTERNAL_TOKEN` 及同一环境的 `IDENTITY_SERVICE_BASE_URL`、`APPLICATION_SERVICE_BASE_URL`、`MEM_KNOWLEDGE_BASE_URL`、`MEMORY_PROFILE_BASE_URL`、`MODEL_SERVICE_BASE_URL`。引用由业务服务批量核验，接口异常或结果不完整时停止。
3. 切换和回退还需要与模型副本一致的 Redis 和渠道失效订阅配置。`READERS` 为实际订阅的进程总数，操作期间保持订阅实例稳定。以下变量中的 `TENANT_ID` 指目标租户 UUID，`EVIDENCE` 指仅授权人员可读的核验文件路径。

### 只读预览

```sh
uv run alembic -x custom_model=preview -x tenant_id="$TENANT_ID" upgrade head
uv run alembic -x custom_model=preview -x tenant_id="$TENANT_ID" -x evidence="$EVIDENCE" upgrade head
```

第一次预览通常有待核验项，输出报告后以非零状态退出。根据 `snapshot_version` 和实际部署资料完成核验，再带核验文件预览。核对原首选、近 30 天有记录的实际命中、建议归属、失去的备用渠道、公开依赖、分组顺序和向量建库证据。报告只用于核对，不向供应商发试调。仅当 `can_migrate=true` 且有待切换渠道时，使用第二次输出的 `preview_version` 作为 `VERSION`。

核验文件为 JSON 对象。不要写入明文密钥、请求头、带身份信息的 URL 或请求正文。按实际资料填写，不能用默认通过值代替核验。

| 顶层字段 | 内容 |
| --- | --- |
| `snapshot_version` | 首次预览的快照版本。换 Key、改配置或改变引用后需重新核对。 |
| `channels` | 按渠道 ID 记录 `record_id`、`source=tenant`、`protocol=openai`、原实际 `address`。SpeedBear 手动渠道还须确认 `platform_usage_excluded`。仅核实可公开的备注才设 `remark_public`。 |
| `models` | 按配置 ID 记录 `record_id`、`channel_id`，核实 `service`、`account`、`model_access`、`parameters`、`capabilities`。对话核实 `path=chat/completions`、`non_stream`、`stream`、`tools`、`multimodal`。空类型只允许已确认的 `maintenance_only`。 |
| `models` 中的向量配置 | 核实 `path=embeddings`，`original_input` 和 `target_input` 中的 `encoding`、`pretokenized`、`batch_size`、`preprocessing` 必须一致。已有建库数据时附 `space`。 |
| `indexes` | 按向量配置或分组 ID 记录 `record_id` 和 `builds`。按引用位置核对 `member_ref`、`channel_id`、`deployment`、`revision`、`dimensions`、`encoding`、`preprocessing`。混合组还要核对 `platform_members`，更换成员或部署要提供等价依据。 |

### 按租户切换

```sh
uv run alembic -x custom_model=apply -x tenant_id="$TENANT_ID" -x evidence="$EVIDENCE" -x preview_version="$VERSION" -x readers="$READERS" upgrade head
```

先核验预览，再暂停目标租户并排空在途请求。按固定顺序加锁复核，优先分配启用的通用渠道，其次是精确覆盖调用名的渠道。同类依次比较优先级、有效覆盖数、登记时间、渠道 ID。保留原模型、渠道、分组 ID、凭据、供应商、地址语义和启停状态。仅修改自备渠道来源、协议、连接资料和清单，填写配置归属与向量标记，为能唯一识别的自备组员补配置 ID。平台成员和分组顺序不变，未选中的手动渠道保留为空连接。

同一事务验证变更结果、实际选路和引用，失败时整租户回滚。提交后所有读端清缓存并回读确认，再恢复访问。若提交结果未知或 `pending=true`，先核对数据库、引用服务和读端，再以原方向、原租户和原版本重跑。已提交批次只核对和补确认。禁止直接修改状态或改用新版本覆盖。

### 按租户回退

```sh
uv run alembic -x custom_model=rollback -x tenant_id="$TENANT_ID" -x preview_version="$VERSION" -x readers="$READERS" upgrade head
```

使用切换时的预览版本。重新排空租户，核验迁后配置和引用指纹，从加密快照恢复原渠道来源、清单、配置归属、向量标记和分组参数。存在迁后增量时停止，避免覆盖新模型、凭据或业务引用。平台渠道和历史用量不参与恢复。

## 结构降级

单个租户恢复旧入口时只执行上面的租户回退。确需撤销本期数据库版本时，先完成所有租户回退与读端确认，停用依赖新结构的写入，再从 `34d61a8b129f` 降一级。

```sh
uv run alembic downgrade 13fc6c67d565
```

降级先锁版本行，等待并发租户操作结束，再锁业务表。发现仍有已切换或待确认的租户、自定义渠道、移除或建库标记、平台调用明细时中止，保留数据供核对。降至 `13fc6c67d565` 后仍保留供给、定价和原有 `channel_id`。
