# memory_person

AstrBot「记忆」插件：读取 [`message_archive`](../message_archive/README.md) 插件的全量消息归档，
每天离线整理长期记忆，提供按会话隔离的检索工具、Dashboard 管理页与 3D 记忆星系；
同时支持导入旧版 markdown 记忆库并只读检索。

- 许可证：GNU AGPL-3.0（见仓库根目录 [LICENSE](../../LICENSE)）；项目总览见 [根目录 README](../../README.md)。
- 与 `message_archive` 配套使用：本插件**不监听消息、不采集消息**，只读取归档目录中已落盘的 JSONL、
  媒体 `archive_path` 与 `scope_names.json` 群名索引。消息归档默认永久保留。
- 部分交互设计、提示词与评分常量移植自作者本人另一个未公开项目 `wx-bot`。

## 功能概览

- **只读检索工具**：`memory_search` / `memory_open` 两个 LLM 工具（`memory_get` 保留为别名）；
  查询 scope 由当前消息事件解析，模型不能自行传 scope。
- **每日摘要**：每天默认 04:00（可配置）对启用且当天有消息的 scope 执行：
  抽取原子事实 → 按主体分组 → 实体消解并挂到已有档案 → 合并档案 → 同日去重 →
  写 L3 记忆点 → 关系边 → 证据复核。合并/去重前自动备份，可用 `/memory_undo` 撤销。
- **检索与引导**：默认不注入条目，只给工具和系统提示引导；`inject_count > 0` 时才会在每轮
  请求前检索并注入，`inject_budget_chars` 控制字符预算。
- **管理页**：`views/memory/index.html` 提供 scope 列表与开关、搜索、编辑正文、归档/恢复、
  永久删除、修订回滚、合并、复核与挂靠；展开条目可查看关联档案预览，并可直接在星系中定位。
- **记忆星系**：`views/memory/galaxy.html` 以 three.js + 3d-force-graph 展示会话内的实体、
  记忆点与关系边，支持星系/聚焦/时间线/健康四个视图；默认概览（可加载完整图谱）、
  1/2 跳聚焦子图、聚类折叠、节点列表、独立 Canvas 2D 视图与社区分区布局；顶部筛选/工具条
  默认折叠并记忆状态，L3 详情中的参与者 chip 可直接定位并打开对应人物档案，2D 时间线采用
  连续时间带与自适应日期轴；2D/3D 均支持人物轨道、记忆点分页与连续时间线播放，手机上
  点选密集轨道时星点本体优先于重叠文字。星盘插图、背景与前端库都随插件打包，不依赖公网 CDN。
- **旧数据导入**：支持导入旧版 markdown 记忆快照（`memory/importer.py` 与 `tools/` 下的导入工具）。

## 目录

```text
plugins/memory_person/
├── metadata.yaml
├── GALAXY_DECLUTTER.md     # 记忆星系降噪与 2D/分区浏览设计说明
├── main.py                 # Star 子类、LLM 工具、管理命令、管理页 Web API
├── _conf_schema.json
├── requirements.txt
├── memory/
│   ├── model.py            # Entry / Relation / WriteInput / 字段限额 / 复核常量
│   ├── frontmatter.py      # markdown frontmatter 编解码（与旧格式兼容）
│   ├── store.py            # 读写、revision、log、merge、复核状态机、控制台写操作
│   ├── index.py            # by_id / by_key / by_name / 倒排 token、候选评分、墓碑跳转
│   ├── search.py           # 检索打分、结果裁剪、memory_open、MemoryService
│   ├── guidance.py         # 系统提示记忆引导语
│   ├── scope.py            # 会话 scope 解析、稳定逻辑键与旧 scope 等价兼容
│   ├── importer.py         # 旧 markdown 快照导入器 + CLI
│   ├── config.py           # 配置解析与边界收敛
│   ├── ids.py              # 实体 ULID 风格 ID / 稳定记忆点 ID
│   ├── messages.py         # 只读消息归档（主目录 + 旧目录回退）
│   ├── prompts.py          # 每日摘要提示词
│   ├── llm.py              # provider 解析、超时、JSON 提取
│   ├── extract.py          # 抽取阶段：分批抽事实、重试、对半拆分
│   ├── resolve.py          # 强 key 直查 + 模型实体消解
│   ├── digest.py           # 摘要编排：分组、合并、去重、写点、关系
│   ├── dedupe.py           # 跨日评分与自动合并（合并前备份）
│   ├── relations.py        # 档案关系边
│   ├── review.py           # 证据复核队列与状态机
│   ├── backup.py           # 备份 / restore / undo
│   ├── graph.py            # 记忆图谱 JSON
│   ├── admin.py            # 管理页业务层：列表/搜索/详情/写操作
│   ├── state.py            # 每 scope 摘要启用开关
│   ├── preview_overlay.py  # 预览服务写操作的隔离持久化覆盖层
│   └── scheduler.py        # 启动补跑 + 每日定时
├── views/memory/           # Dashboard 独立插件页
│   ├── index.html          # 管理页
│   ├── app.js
│   ├── galaxy.html         # 3D 记忆星系页（参考 wx-bot 交互并适配插件接口）
│   ├── assets/
│   │   ├── admin-nebula.jpg
│   │   ├── admin-observatory.svg
│   │   ├── memory-admin.css
│   │   ├── memory-galaxy.js
│   │   ├── memory-galaxy.css
│   │   └── vendor/{three.min.js,3d-force-graph.min.js}
│   └── icon.svg
├── tools/
│   ├── legacy_import.py            # 旧会话 ID 映射规则
│   ├── import_relaybot_legacy.py   # 旧版记忆快照批量导入工具
│   └── preview_galaxy.py           # 合成数据/快照只读预览服务
└── tests/                  # pytest：导入、检索、摘要、复核、备份、管理页、插件加载
```

## 安装

1. 建议同时安装 `message_archive` 与 `memory_person`：把两个插件目录复制到
   `AstrBot/data/plugins/`，或在 AstrBot WebUI 的插件页上传对应 zip。
2. 重启 AstrBot，或在 WebUI「插件」页重载；`metadata.yaml` 要求
   `astrbot_version: ">=4.30,<5"`。
3. 确认 AstrBot 配置（`data/cmd_config.json`）的 `plugin_set` 允许加载这两个插件：
   例如 `["*"]` 表示全部加载，也可以显式写入 `"memory_person"` 与 `"message_archive"`。
4. 打开插件配置，按需填写 `scope_map` / `data_dir` / 摘要 provider 等；保存后重载插件。

默认数据目录（由 `StarTools.get_data_dir("memory_person")` 解析）：

```text
<plugin_data>/memory/                     # 记忆库 store root（data_dir）
<plugin_data>/state.json                  # 每 scope 摘要启用开关
<data_dir>/backups/                       # 合并/去重前的备份（可 undo）
```

### 与 message_archive 的耦合契约

本插件读取 `message_archive` 的归档数据目录（下称 `<archive_data>`），约定如下：

```text
<archive_data>/messages/<hex(scope)>/<YYYY-MM-DD>.jsonl   # 消息记录（只读）
<archive_data>/scope_names.json                           # scope → 群名索引
<archive_data>/media/<sha 前两位>/<sha256><ext>           # 媒体文件（内容寻址）
<archive_data>/schema.json                                # 跨插件读取契约版本标记（可选）
```

- `<archive_data>` 的解析：默认取 `StarTools.get_data_dir("message_archive")`，并跟随
  `message_archive` 插件配置的 `data_dir` 覆盖（读取 AstrBot 的
  `data/config/message_archive_config.json`，相对路径相对其插件数据目录）。
  编程调用 `load_settings(..., archive_data_dir=...)` 时显式传入的 `archive_data_dir` 优先。
- 消息目录覆盖：显式配置 `messages_dir` 时**只读该目录，不回退**；留空时读
  `<archive_data>/messages`，并且逐天回退旧目录：
  `<data_dir>/messages`、`<plugin_data>/memory/messages`、`<plugin_data>/messages`
  （用于从旧版 `memory_person` 消息副本平滑升级；迁移由 `message_archive` 启动流程幂等完成）。
- 群名索引：管理页与星系页的 scope 标签优先读取 `<archive_data>/scope_names.json`
  （`scope -> {"name": "...", "updated_at": "..."}`）；索引缺失、坏 JSON 或未匹配时回退
  “群 <短id>” / 既有短 id 逻辑，不报错、不跨群误配。
- 附件：读取 `attachments[i].archive_path`（归档内绝对路径）；旧记录缺该字段或为空串时回退
  组件原 `path` 仅作兼容，不保证原路径仍存在。`message_archive` 0.4.x 起不再代管
  `forward_records` 转发索引目录，本插件也不消费该目录。
- 兼容版本：`memory_person 0.10.3` ↔ `message_archive 0.4.5`（以及更早的 0.2.x / 0.1.0
  归档记录：缺 `attachments` / `archive_*` / `group_name` / `raw_event` / `archive_event`
  字段时正常降级）。

消息记录每行一条 JSON，字段：`at`（带时区 ISO 时间）、`ts`、`day`、`scope`、`sender_id`、
`sender_name`、`message_id`、`text`、`direction`（`in`/`out`）、`at_bot`、`types`；
新记录还带 `attachments`（媒体元数据）、可选 `group_name` 与 `extra`。
本插件只读取其中文本与 ID 等字段，旧格式没有 `attachments` 也能正常读。

读回接口：`memory.messages.MessageStore.read_day(scope, day)` 与
`iter_range(scope, start, end)`，按「主归档目录 → 旧目录」逐天回退；
`find_message(scope, message_ids)` 供证据按平台消息 ID 回查（同样归档优先、旧目录回退）。
`append` 仍保留在代码里但不再由插件调用；**没有 cleanup / TTL 方法**。

### 版本说明

- 0.5.4：证据复核的 `corrected`（档案正文与证据矛盾）直接采纳修正正文并生效：
  写入 `content` 前保存 revision（管理页可回滚），同时清空 `review` / `review_patch`、
  `failed_checks` 归零并记录 `review_note`（「复核自动修正：…」）；新旧正文相同时
  只清复核状态。`unsupported` 两次自动归档与 `time_sensitive` 设 `stale_after` 不变。
- 0.6.0：记忆星系降噪与浏览改造（设计说明见 `GALAXY_DECLUTTER.md`）：L1/L2/L3 分层入口、
  默认概览与完整图谱切换、1/2 跳聚焦子图、聚类折叠、节点列表、独立 Canvas 2D 视图、
  社区分区布局、社区命名阈值 5 次、移除时段分区；详情抽屉高度贴合内容。
- 0.6.1：2D 聚焦视图的 1 跳/2 跳参考圆环跟随相机平移与缩放。
- 0.7.0：星系页交互优化：L3 参与者 chip 可定位并打开对应人物档案；顶部筛选/工具条默认折叠
  并记忆状态；2D 时间线改为连续时间带与自适应日期轴（日宽随点数自适应、局部时间槽抖动、
  均匀散布与轻量碰撞避让）；2D 拾取支持自适应半径、最近节点吸附与标签矩形命中，时间线点击
  空白不再重置相机。
- 0.8.0 / 0.9.0：运行时 scope 默认使用与 UMO 解耦的稳定逻辑键（`scope_mode=canonical`，
  旧 UMO 数据按逻辑会话等价回退读取并幂等迁移）；审查修复与后端优化（索引/摘要/消息读取
  缓存、复核与去重边界）；预览服务写操作的隔离持久化覆盖层（草稿覆盖层、TTL、损坏降级）；
  管理页/星系前端性能优化与页内对话框统一。
- 0.10.0：深空版管理页与记忆星系。管理页新增星盘和关联档案预览，可直接在星系中定位条目；
  2D/3D 星系支持人物轨道、记忆点分页和连续时间线播放，手机上点选密集轨道时星点本体优先于
  重叠文字。沿用现有接口、配置和数据格式。
- 0.10.1：每日提取防混合加固：person 实体只认 `subject_id` 作为强 key，别名中的其他 wxid
  （含 `wechat:default/wxid_…` 前缀形式）不再提升为强 key；挂已有档案时，有 `subject_id`
  只按精确相等匹配（含 QQ 数字号），无 `subject_id` 只挂无强 key 的实体且不继承 `subject_id`；
  写入与合并前统一清洗 person 的 keys/aliases，保证单强 key 不变量，冲突强 key 会被丢弃并
  记录 warning。
- 0.10.2：实体档案上限（500）只约束活跃实体，归档与合并墓碑不占名额；计数走条目缓存，
  不逐个读文件；不迁移或改名历史归档/墓碑文件，兼容既有目录布局与管理页/图谱计数。
- 0.10.3：写后增量缓存：写入/覆盖/删除/恢复修订后按条目增量更新内存缓存并推进共享版本号，
  索引缓存按需从内存条目重建（不重读磁盘）；旧 scope 目录完整迁移到稳定逻辑键目录后写
  `.legacy-migrated.json` 内容指纹标记，指纹未变时读取与重复迁移都跳过旧目录，
  旧目录增删改或目标条目减少自动回退完整合并读取（旧 UMO 键读取保持原有优先级）。

## 配置项

### 基础与检索

| 键 | 类型 | 默认 | 含义 |
| --- | --- | --- | --- |
| `enabled` | bool | `true` | 关闭后工具返回「未启用」，不读任何文件 |
| `data_dir` | string | `""` | 记忆库根目录（store root）；留空用插件数据目录下的 `memory/`；相对路径相对于插件数据目录 |
| `scope_map` | dict | `{}` | 旧会话 ID → 新 scope（`unified_msg_origin`）映射；导入时使用 |
| `scope_map_file` | string | `""` | `conversation-map.json` 路径；与 `scope_map` 合并，`scope_map` 优先 |
| `scope_mode` | string | `canonical` | 运行时 scope 生成方式：`canonical` = 与当前 UMO 解耦的稳定逻辑键（推荐），`umo` = 沿用旧 `unified_msg_origin` |
| `unmapped_policy` | string | `legacy` | 未映射旧会话：`legacy`（`legacy:<旧ID>` 只读）/ `keep` / `skip` |
| `max_results` | int | `8` | 单次检索默认条数（1–20） |
| `max_result_bytes` | int | `4096` | `memory_search` 单次响应上限（含信封） |
| `inject_count` | int | `0` | 每轮自动注入的条数；0 = 只走工具 + 提示词引导 |
| `inject_budget_chars` | int | `800` | 自动注入的字符预算；超出后整条截断 |
| `guidance_enabled` | bool | `true` | 追加系统提示记忆引导语（只追加，不覆盖人格设定） |
| `allowed_scopes` | list | `[]` | 允许查询的 scope 白名单（UMO 或稳定逻辑键，按逻辑会话等价匹配）；空 = 所有已导入 scope |
| `page_size` | int | `50` | 管理页列表每页条数（10–200） |
| `graph_enabled` | bool | `true` | 启用记忆星系页面与图谱接口；关闭后管理页隐藏入口 |
| `backup_keep` | int | `10` | 合并前自动备份保留的份数（0 = 不清理） |

### 消息来源

| 键 | 类型 | 默认 | 含义 |
| --- | --- | --- | --- |
| `capture_enabled` | bool | `false` | **已停用**：保留仅兼容旧配置；消息采集由 `message_archive` 负责 |
| `messages_dir` | string | `""` | 消息归档目录覆盖；留空读 `message_archive` 目录并回退旧 `memory_person` 目录；显式填写则只读该目录 |

### 每日摘要

| 键 | 类型 | 默认 | 含义 |
| --- | --- | --- | --- |
| `digest_enabled` | bool | `true` | 启用每日离线摘要 |
| `digest_hour` / `digest_minute` | int | `4` / `0` | 每天开始时间（宿主本地时区或 `digest_timezone`） |
| `digest_timezone` | string | `""` | 摘要与按天分文件使用的时区，例如 `Asia/Shanghai`；空 = 宿主本地 |
| `digest_provider_id` | string | `""` | 摘要模型 provider ID（WebUI「服务提供商」里的 id）。空 = 依次尝试全局默认 → 会话默认 → 第一个聊天 provider |
| `provider_wait_seconds` | int | `60` | 启动补跑前等待宿主注册 provider 的最长秒数；0 = 不等 |
| `digest_lookback` | int | `7` | 启动/每日补跑最近多少天（不含当天） |
| `digest_workers` | int | `3` | 同一 scope 内并发整理档案数（1–8） |
| `relations_enabled` | bool | `true` | 抽取档案之间的关系边 |
| `review_enabled` | bool | `true` | 每日用原始证据复核老档案 |
| `dedupe_enabled` | bool | `true` | 跨日自动合并重复档案（合并前备份） |
| `auto_merge_score` | string | `"0.9"` | 自动合并阈值（0.5–1.0） |
| `remember_enabled` | bool | `false` | 允许模型调用 `memory_remember` 主动写入 |
| `scope_enabled` | dict | `{}` | 每 scope 开关默认值 `{scope: true/false}`（UMO 或稳定逻辑键，按逻辑会话归一并兼容旧键）；只对尚未写入 `state.json` 的 scope 生效，管理页开关优先；`legacy:` scope 永远只读 |
| `state_file` | string | `""` | scope 开关状态文件；留空用插件数据目录下的 `state.json` |

**scope 开关规则**：首次初始化（`state.json` 不存在）时，记忆库中已存在且不是
`legacy:` 的 scope 自动启用（已导入的会话）；之后新出现的会话默认
不摘要，需要在插件配置 `scope_enabled` 或管理页显式打开。管理页开关写入
`state.json`（唯一事实源）并覆盖配置默认值，同时镜像回旧版 KV `memory_scopes`
兼容旧前端；升级后首次访问管理页会把旧 KV 里开启的 scope 一次性迁移进状态
文件（`legacy_kv_migrated` 标记避免已关闭的旧键复活）。

### scope 稳定逻辑键（`scope_mode=canonical`，默认）

AstrBot 开启 `unique_session` 后，同一条群消息的 `unified_msg_origin` 会随
发送者变化（如 `platform:GroupMessage:<发送者>_<群号>`），若直接拿 UMO 当
scope，旧记忆会找不到或错位。默认的 `canonical` 模式把「逻辑归属」与当前
UMO 解耦：

- 群：`<platform_id>:group:<群号>`（群号从 `event.get_group_id()` 或旧 UMO
  的 session 后缀还原，兼容 `_` / `%` 分隔的 unique_session）；
- 私聊：`<platform_id>:private:<用户 ID>`。

兼容与迁移：

- 旧 UMO / unique_session UMO / 旧的 bare 群号 / `legacy:` scope 通过
  `scope_equivalent` 等价匹配读取，无需手动改数据即可读到旧记忆；
- 插件启动时对所有旧 scope 做**幂等迁移**（只复制到稳定键目录，目标已存在
  则跳过，绝不删除旧目录、不覆盖新数据）；迁移失败也不影响回退读取；完整迁移后在
  稳定键目录写 `.legacy-migrated.json` 内容指纹标记，旧目录内容未变时读取跳过重复
  扫描，旧目录增删改或目标条目减少自动回退完整合并读取；
- 管理页与记忆星系按逻辑会话归并行，行/目录项带 `aliases`（含旧 UMO 与稳定
  键），按任一写法请求都能匹配到同一行；`message_archive` 的群名索引与
  `scope_map` 正反向映射同样按逻辑会话匹配；
- 需要完全沿用旧行为时把 `scope_mode` 设为 `umo`（不迁移、不归并）。


## 消息副本格式

消息归档由 `message_archive` 插件写入（格式、附件元数据、只读查询约定见
`plugins/message_archive/README.md`）：

```text
<messages_root>/<hex(scope)>/<YYYY-MM-DD>.jsonl
```

每行一条 JSON，字段：`at`（带时区 ISO 时间）、`ts`、`day`、`scope`、
`sender_id`、`sender_name`、`message_id`、`text`、`direction`（`in`/`out`）、
`at_bot`、`types`；新记录还带 `attachments`（媒体元数据）与可选 `extra`。
本插件只读取其中 `text` / `message_id` 等既有字段，旧格式没有 `attachments`
也能正常读。

读回接口：`memory.messages.MessageStore.read_day(scope, day)` 与
`iter_range(scope, start, end)`，按「主归档目录 → 旧目录」逐天回退；
`find_message(scope, message_ids)` 供证据按平台消息 ID 回查（同样归档优先、
旧目录回退）。附件路径用 `attachment_path` / `record_attachment_paths` 读取：
优先归档内稳定的 `archive_path`，旧记录缺该字段时回退组件原 `path`/`file`。
`append` 仍保留在代码里但不再由插件调用。**没有 cleanup / TTL 方法**。

> 0.5.1：补充归档附件路径辅助与 `find_message` 证据回查；不改变存储布局，
> 仍由 `message_archive` 统一写入与迁移。
>
> 0.5.2：修复记忆图谱收件箱（`_graph_inbox`）对 `DedupePair` 的属性访问
> （`pair.a` / `pair.b` / `pair.score` / `pair.reasons`）；有疑重复对时
> `build_graph` / `graph_payload` 不再抛 `TypeError`，并补充回归测试。
>
> 0.5.3：管理页与记忆星系的 scope 标签优先读取 `message_archive` 的
> `<archive_data>/scope_names.json` 群名索引（复用归档数据目录推导，显式配置
> `archive_data_dir` 优先），找不到时回退“群 <短id>”/既有短 id 逻辑。scope 列表、
> `graph_catalog` 与单 scope `graph_payload`/`build_graph` 使用同一名称；索引缺失、
> 坏 JSON 或未匹配时不报错。匹配先精确、再 `scope_map` 正反向，最后按
> `unified_msg_origin` 结构规范化（仅同平台/同会话/同类型或旧 bare id 对应唯一
> canonical 时匹配，多候选歧义回退，不跨群/跨平台误配）。
>
> 0.5.4：证据复核的 `corrected`（档案正文与证据矛盾）直接采纳修正正文并生效：
> 写入 `content` 前保存 revision（管理页可回滚），同时清空 `review` / `review_patch`、
> `failed_checks` 归零并记录 `review_note`（「复核自动修正：…」）；新旧正文相同时
> 只清复核状态。`unsupported` 两次自动归档与 `time_sensitive` 设 `stale_after` 不变。
>
> 0.6.0：合入记忆星系降噪与浏览改造（`GALAXY_DECLUTTER.md`：L1/L2/L3 分层入口、
> 社区命名阈值 5 次、移除时段分区等）及详情抽屉高度贴合内容修复。
>
> 0.6.1：2D 聚焦视图的 1 跳/2 跳参考圆环跟随相机平移与缩放（此前拖动后圆环停在居中位置）。
>
> 0.7.0：星系页交互优化：L3 参与者 chip 可定位并打开对应人物档案；顶部筛选/工具条默认折叠并记忆状态；
> 2D 时间线改为连续时间带与自适应日期轴：按日期连续铺开、日宽随点数自适应，节点用局部时间槽抖动与
> 黄金比例序列均匀散布并做轻量碰撞松弛；2D 拾取支持自适应半径、最近节点吸附与标签矩形命中，
> 时间线点击空白不再重置相机（3D 视图行为保持不变）。

## 摘要流水线

1. **抽取**：每天消息按 150 条一批抽原子事实（`extract.py`）；可重试错误最多 3 次，
   无法一次回答的批次对半拆到 40 条。
2. **清洗/分组**：剔除昵称产生的噪音、重复事实，修正错误归属；按主体分组，
   并把 `related` 主体也加入分组。
3. **实体消解**：强 key（wxid / `@chatroom` 等）直接查索引；其余每 12 条一批
   交给模型，只接受提示里提供过的候选 ID。
4. **挂已有档案 + 合并**：按 wxid/名称/别名挂到已有档案；模型重写档案，
   宿主决定 ID、合并别名、按 union-find 折叠同日重复；事件/对象再做一次模型去重。
5. **写入**：先写实体（覆盖前存 revision），再合并被吸收档案，最后写稳定 ID
   的 L3 记忆点（重跑覆盖，不重复）。任一阶段失败不写天标记，下次补跑。
6. **关系边**：只接受候选档案里的端点，每档案每天最多 20 条边。
7. **复核**：每晚最多 25 条/scope；证据优先从 `message_archive` 回查记忆点当天与档案
   名称/别名相关的原始消息（最多 8 条，读不到消息时降级为只用记忆点），无证据也没有
   记忆点时直接标记 `unverified` 并在 7 天冷却期内不再进入队列；`corrected` 按模型返回
   的字段修正（有 `content` 改正文、有 `summary` 改摘要，只给 summary 时不会覆盖正文；
   覆盖前保留 revision，可在管理页回滚），`unsupported` 连续两次自动归档，`time_sensitive`
   设 `stale_after`。

## 合并、备份与 undo

- 自动合并阈值为评分 ≥ 0.9 且共享强 key；名称相似但无强 key 的只进健康队列。
- 每轮去重在第一次合并前把整个 scope 复制到 `<store>/backups/<时间戳>-dedupe/`
  （同一轮的所有合并共享这一份备份；`backup_keep=0` 表示不清理旧备份）。
- 管理命令（需要 AstrBot 管理员权限）：

```text
/memory_digest [YYYY-MM-DD] [--force]   # 手动补跑某天摘要
/memory_undo                            # 恢复最近一份备份
```

`memory_undo` 会覆盖回备份内容，并删除备份之后新出现的 entities/points/
revisions/extract 文件，因此合并墓碑也会被撤销。

## 导入旧数据

旧的 markdown 记忆快照可以直接导入（源目录只读、幂等）。在 `plugins/memory_person`
目录或设置好 `PYTHONPATH` 后执行：

```powershell
python -m memory.importer `
  --from C:\path\to\snapshot\memory `
  --to   C:\path\to\AstrBot\data\plugin_data\memory_person `
  --conversation-map C:\path\to\conversation-map.json
```

- `--to` 是插件数据目录，store 写到其下 `memory/`。
- 未映射会话按 `unmapped_policy` 放到 `legacy:<旧ID>`（默认）、保留旧 ID 或跳过。
- 导入幂等；`.index.json`、`extract/`、`log.jsonl` 只检查不导入。
- 导入后的字段（30 个 Entry 字段、ID、revision）与写入链路完全兼容。

若需要从旧版助手（`RelayBot` 布局）的 hex 桶目录批量导入并自动映射会话，可使用
`tools/import_relaybot_legacy.py`（映射规则在 `tools/legacy_import.py`）：

```powershell
python tools/import_relaybot_legacy.py `
  --from   C:\path\to\RelayBot\data\plugins\memory\memory `
  --target C:\path\to\AstrBot\data\plugin_data\memory_person `
  --dry-run
```

去掉 `--dry-run` 才会真正写库；重复执行不会产生重复文档。

## 工具契约

### `memory_search`

参数 `query`（具体关键词，不能为空；空白分词 AND）、`limit`（1–20）。
返回 `{"entries":[{id,type,name,summary,updatedAt}],"truncated":false,"bytes":N}`。
排序参考 `wx-bot` 的候选评分阶梯；只查当前会话；结果只作为内部背景，不得原样复述。

### `memory_open`

参数 `id`（`memory_search` 返回的 ID）。返回完整正文、元数据、`relations`、
最近 5 条修订（`revisions` / `revisionCount`）以及排版后的 `text`。
归档/已合并/不存在返回 `{"error": "…"}`。

### `memory_get`

`memory_open` 的兼容别名，参数与返回结构相同。

### 系统提示引导

启用 scope 时，插件在每轮 LLM 请求前把【记忆】引导语**追加**到
`system_prompt`（不覆盖人格设定）：要求模型先 `memory_search`、必要时
`memory_open`，并禁止列举/复述/导出记忆。`guidance_enabled=false` 可关闭。
`inject_count=0`（默认）时不会注入任何条目。

### `memory_remember`（默认关闭）

参数 `content`、`type`（person/event/topic/place/item）、`name`、`summary`。
只有 `remember_enabled=true` 时才写入一条记忆点；默认日常写入只靠每日摘要。

## 管理页与接口

Dashboard 的 `views/memory/` 提供两个页面。`metadata.yaml` 声明：

```yaml
views:
  - name: memory
    target: plugin_page
    title: 记忆
    icon: views/memory/icon.svg
```

- 管理页 `index.html`：scope 列表与开关、搜索（名称/摘要/正文/标签）、筛选、分页、正文编辑、
  归档/恢复、永久删除、最近修订回滚、合并与复核；展开条目可查看关联星盘并「在星系中定位」；
- 星系页 `galaxy.html`：基于 three.js / 3d-force-graph 与独立 Canvas 2D 渲染器的记忆星系，
  交互与数据形态参考 `wx-bot` 的星系控制台并适配为 AstrBot 插件页：
  - 直接加载本地 `assets/vendor/` 下的库，不依赖公网 CDN；
  - 首次只请求 `graph?catalog=1` 获取 scope 目录，选中后再拉取单个 scope 的图谱数据
    （默认 `overview=1&limit=600` 概览，可加载完整图谱与切回概览）；
  - 支持星系/聚焦/时间线/健康四个视图、搜索、类型过滤、悬停一跳邻域、节点详情抽屉与审核队列；
  - 支持 3D/2D 切换、自由布局/社区分区布局、1/2 跳聚焦子图、聚类折叠（按聚类/按类型）、
    节点列表、近期时间过滤与边显示策略；管理页列表/详情提供「在星系中定位」深链；
  - 2D/3D 均支持人物轨道、记忆点分页与连续时间线播放（2D 沿横轴、3D 沿 Z 轴展示日期），
    手机上点选密集轨道时星点本体优先于重叠文字；星盘插图与背景随插件打包；
  - 管理页与星系页的确认/输入均使用页内对话框，不依赖 `window.confirm` / `window.prompt`；
  - 前端把旧控制台路径（`/api/memory/graph`、`/memory/*`）映射到插件 API 前缀；
    在 AstrBot sandbox iframe 中通过 `window.AstrBotPluginView` bridge 调接口，直接打开
    view URL 时回退到带 `/api/v1/plugins/extensions/memory_person/` 前缀的同源 fetch，
    沿用 Dashboard 登录 Cookie；
  - scope 标签由后端返回（`scope_label`）：优先 `message_archive` 的 `scope_names.json`
    中的群名，缺失/坏索引/未匹配时回退“群 <短id>”或既有私聊/旧会话短 id 标签；
    管理页列表与星系 catalog、单 scope 图谱名称一致；

接口（Dashboard 转发到 `/api/v1/plugins/extensions/memory_person/…`）：

| 方法 | 路由 | 作用 |
| --- | --- | --- |
| GET | `scopes` | scope 列表、开关、条数、分页大小、是否管理员 |
| POST | `scope` | 开/关某个 scope（写入 StateStore `state.json`，并镜像到 KV `memory_scopes` 兼容旧版；首次访问管理页会把旧 KV 一次性迁移进状态文件） |
| GET | `entries` | `scope/q/archived/limit/offset/kind` 列表与搜索 |
| GET | `entry` | 单条完整正文 + 最近修订 |
| GET | `revisions` | 修订文件名列表（新 → 旧） |
| POST | `edit` | 编辑正文（`author=console`，覆盖前存 revision） |
| POST | `archive` | 归档/恢复 |
| POST | `delete` | 永久删除条目与全部修订 |
| POST | `restore` | 回滚到指定 revision（先保存当前版本） |
| POST | `merge` | 合并档案（先备份 scope，可 `/memory_undo` 撤销） |
| POST | `review` | 设置/清除复核标记 |
| POST | `link` | 挂靠/摘除记忆点的归属档案 |
| GET | `graph` | `?catalog=1` 目录，或 `?scope=` 图谱数据（可加 `overview=1&limit=N` 概览裁剪） |

星系页还使用 `/memory/*` 兼容路由（`memory/edit`、`memory/merge` 等），语义与上表一致。
鉴权：读操作要求 Dashboard 登录；写操作要求当前用户名等于 Dashboard 配置里的
`dashboard.username`（单用户模型即管理员）。

## 能力与边界

**能：**

- 导入旧 markdown 快照（entities / points / revisions 全字段保留）；
- 按会话只读检索、按 id 读取；跨会话严格隔离；
- 旧会话 → 新 scope 的可配置映射；未映射走 `legacy:` 只读 scope；
- 可选每轮注入最近记忆（默认关闭）；
- 按会话读取 `message_archive` 归档（含旧目录回退）并每日离线摘要、合并/去重/关系边/证据复核
  （合并与去重前备份，可 undo；矛盾修正自动采纳并保留修订可回滚）；
- 管理页浏览/搜索/编辑/归档/删除/回滚；星系页查看图谱、定位条目、合并、复核、挂靠。

**不能 / 已知限制：**

- 不做 embedding / 向量检索，不联网，不存密钥；
- 不做消息采集与消息 TTL / 自动删除；消息归档由 `message_archive` 负责并默认永久保留；
- 摘要会把当天消息发送给用户配置的 LLM provider；
- 复核得出 `corrected` 时自动改写正文/摘要（只返回哪个字段就只改哪个；保留 revision 可回滚），不保留待人工确认的草稿；
- 不处理 AstrBot 的 `platform_message_history`；
- 不解决「旧微信群 vs 新平台群」的语义错位，映射必须人工决定；
- 3D 记忆星系依赖仓库内置的 vendor 前端库（three.js / 3d-force-graph），离线可用但体积较大；
- 仅支持 AstrBot 4.30.x（`astrbot_version: ">=4.30,<5"`），依赖其插件页 Web API / 事件与 LLM 工具接口。

## 测试

在仓库根目录执行（需要 Python 3.11+ 与 `pytest`；如装有 AstrBot 源码，可用
`ASTRBOT_SOURCE_ROOT` 指向它以启用插件加载相关用例，未找到时这些用例自动跳过）：

```powershell
$env:ASTRBOT_SOURCE_ROOT = "C:\path\to\AstrBot"
python -m pytest plugins/memory_person/tests -q
```

浏览器回归（可选，需要 Node.js、Playwright 与本机 Chromium）在 `plugins/memory_person` 下执行：

```powershell
node tests/admin_browser.cjs
```

该脚本会自动启动临时合成数据服务检查管理页。星系交互测试请在一个终端执行
`python tools/preview_galaxy.py --host 127.0.0.1 --port 8765 --no-persist`，在另一终端执行
`node tests/galaxy_interactions.cjs http://127.0.0.1:8765`，完成后按 Ctrl+C 关闭临时服务。
两套浏览器测试均使用合成数据，请勿指向真实快照或生产环境。

覆盖：导入器（计数、字段保留、幂等、畸形 `.index.json`、缺/坏 revision、空目录、scope 映射、
三种未映射策略、重复映射、目标在源内、dry-run、坏条目）；检索（中文、空查询、超长查询、AND、
bigram、排序、归档/墓碑、越权 scope、跨会话、结果裁剪、`memory_get` 截断）；scope 解析；
配置边界；消息归档读取与旧目录回退、不再注册采集钩子、抽取重试/拆批、事实清洗与分组、
实体合并、摘要流水线、关系边、跨日去重、备份/undo、复核状态机、旧数据兼容写入、
调度时间计算；管理页（列表/搜索/分页、编辑与修订回滚、归档/删除、复核保持 `updated_at`、
合并墓碑与重指向、去重评分、图谱节点/边/统计/收件箱、星系降噪（节点权重/聚类/概览裁剪、
2D 与社区分区约束、详情抽屉高度）、预览服务（合成数据与快照只读）、scope 标签读取
`message_archive` 群名索引与回退/规范化匹配不跨群、参数校验、鉴权与返回结构）；
相关度阶梯、`memory_open` 结构与修订、注入字符预算、提示词引导、默认 0 条不注入、
scope 关闭时工具拒绝；稳定逻辑 scope（unique_session 切换同群仍读旧记忆、旧 UMO /
unique_session / 稳定键等价匹配、新旧数据共存同 ID 优先、迁移幂等且不覆盖稳定键、
消息别名合并去重、StateStore 旧键规范化、管理页/星系页归并与 `aliases`、
`scope_mode=umo` 保持旧行为）；后端优化（索引/摘要/消息读取缓存、复核与去重边界）、
预览写操作持久化（覆盖层隔离、TTL、损坏降级、快照只读）、页内对话框回归、
前端性能约束（星系按需加载 3D、渲染与交互）；person 实体单强 key 不变量与每日提取防混合加固
（`subject_id` 精确挂档、别名过滤、写入/合并清洗，见 `tests/test_digest_hardening.py`）；
实体上限（活跃计数、归档/墓碑不占名额、墓碑链与管理页/图谱计数）与增量缓存（写/覆盖/删除/
合并/等价 scope 与整读逐字段对照、旧目录迁移后跳过重复读取及回退，见 `tests/test_entity_limit.py`、
`tests/test_store_incremental_cache.py`）；
插件加载与工具调用。测试数据全部为合成值。

## 设计说明

1. **存储只用 markdown，没有 SQLite**：markdown 主存 + 内存索引，当前数据规模下全量扫描足够，不引入 FTS5。
2. **运行时 scope 默认用稳定逻辑键（`scope_mode=canonical`）**：早期直接使用
   `unified_msg_origin`，但 AstrBot 开启 `unique_session` 后同一条群消息的 UMO 会随发送者变化。
   现在默认把逻辑归属（`platform:group:<群号>` / `platform:private:<用户ID>`）与当前 UMO 解耦，
   旧 UMO 数据通过等价匹配回退读取并幂等迁移；设 `scope_mode=umo` 可退回旧行为。
   `memory_person` 的旧会话映射在导入旧数据时使用。
3. **工具名**：对外提供 `memory_open`，同时保留 `memory_get` 别名兼容旧调用。
4. **打分**：在 120/80/60/40/20 阶梯基础上，为 id/tag/participants/type/kind 补了较小权重；
   CJK bigram 采用「去掉空白后所有 bigram 命中」的宽松召回。
5. **未映射旧会话默认 `legacy:<旧ID>`**，可用 `unmapped_policy=keep` 保留旧 ID 或 `skip` 跳过。
6. **`.index.json` 只检查不导入**：畸形文件只计入 `ignored`。
7. **响应上限 4 KiB**：`max_result_bytes` 控制 `memory_search` 返回体积。
8. **每轮注入默认关闭**：`inject_count=0`，避免无谓占用上下文；需要时再开启。
9. **`data_dir` 是 store root，导入器 `--to` 是插件数据目录**：两种语义在配置与 CLI 帮助里分别写明。
10. **页面不用 `window.confirm/prompt/alert`**：AstrBot 插件页沙箱没有 `allow-modals`，原生弹窗会被静默吞掉。
    管理页与星系页的确认/输入统一使用页内对话框（`app.js` 的 `openModal/confirmAction/promptText`
    与 `memory-galaxy.js` 的 `openDialog/confirmDialog/promptDialog`），删除/归档/合并/重命名/编辑正文等
    操作在 sandbox iframe 中都可正常完成；回归检查见 `tests/test_views_dialogs.py`。
11. **消息采集已迁到 `message_archive`**：本插件不再注册消息采集钩子；旧 `capture_enabled` 配置键保留但无效，
    旧消息目录只读回退，迁移由 `message_archive` 启动流程负责。

## 许可证

本项目以 GNU Affero General Public License v3.0（AGPL-3.0）发布，详见仓库根目录
[LICENSE](../../LICENSE)。依赖的第三方前端库许可见 [THIRD_PARTY.md](../../THIRD_PARTY.md)。
