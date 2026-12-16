# message_archive

AstrBot「消息归档」插件：把**所有入站消息**（含非唤醒的群消息、撤回等事件）与
**机器人出站回复**按会话/天落盘为 JSONL，把消息链里的媒体文件按 sha256 去重复制进
归档私有目录，并代管合并转发索引目录。只做归档，不调用 LLM、不做摘要、不做
embedding。

- 许可证：GNU AGPL-3.0（见仓库根目录 [LICENSE](../../LICENSE)）；项目总览见 [根目录 README](../../README.md)。
- 与 [`memory_person`](../memory_person/README.md) 配套使用：`memory_person` 读取本插件的
  `messages/`、媒体 `archive_path` 与 `scope_names.json` 记忆/展示数据。
- 归档数据默认**永久保留**且为明文本地文件，请自行做好目录权限与备份。

## 目录结构

```text
plugins/message_archive/
├── metadata.yaml
├── _conf_schema.json
├── main.py                     # Star 子类：采集钩子、启动迁移、管理命令、运维方法
├── archive/
│   ├── config.py               # 配置解析（data_dir/媒体/保留策略）
│   ├── records.py              # 事件 → 归档记录（文本、附件、群名、golem_event）
│   ├── scope_names.py          # scope → 群名索引（scope_names.json 原子读写）
│   ├── media.py                # 媒体文件 sha256 去重归档
│   ├── store.py                # JSONL 追加/读取、scope 编解码
│   ├── query.py                # 只读查询 API（按天遍历、按 message_id 查、附件路径、群名索引）
│   ├── migration.py            # 旧 memory_person 消息副本幂等迁移
│   ├── forward_records.py      # 旧 forward_records 转发索引幂等迁移
│   ├── check.py                # 一致性校验
│   ├── retention.py            # 保留策略清理（默认永久保留）
│   └── web.py                  # Dashboard 管理页 Web API（只读浏览/查找/附件/导出）
├── views/
│   └── archive/                # Dashboard 插件页
│       ├── index.html          # 消息归档管理页
│       ├── app.js
│       ├── assets/archive-admin.css
│       └── icon.svg
├── tools/
│   ├── migrate_from_memory_person.py
│   ├── migrate_forward_records.py
│   ├── archive_check.py
│   └── archive_prune.py
├── tests/
└── README.md
```

## 安装与配置

把 `message_archive/` 放到 AstrBot 插件目录 `AstrBot/data/plugins/message_archive/`，
或在 WebUI 插件页上传 zip，然后重载/重启；`metadata.yaml` 要求
`astrbot_version: ">=4.30,<5"`。确认 `data/cmd_config.json` 的 `plugin_set` 允许加载
（例如 `["*"]` 或显式加入 `"message_archive"`）。建议与 `memory_person` 一起安装。

| 键 | 类型 | 默认 | 含义 |
| --- | --- | --- | --- |
| `capture_enabled` | bool | `true` | 监听所有入站消息与机器人出站回复并写入 JSONL |
| `data_dir` | string | `""` | 归档根目录；留空使用插件数据目录，相对路径相对于插件数据目录 |
| `media_archive_enabled` | bool | `true` | 采集时把本地媒体复制进 `media/` |
| `media_max_mb` | int | `50` | 单个媒体文件入库上限（MiB，1–4096）；超过只记 WARNING，不阻塞采集 |
| `retention_days` | int | `0` | 保留天数；`0` = 永久保留（默认，不自动删除） |
| `retention_auto` | bool | `false` | 配置保留天数后是否每天后台自动清理；默认关闭，仅手动 |

默认数据布局（`StarTools.get_data_dir("message_archive")`）：

```text
<plugin_data>/messages/<hex(scope)>/<YYYY-MM-DD>.jsonl   # 消息记录
<plugin_data>/media/<sha 前两位>/<sha256><ext>            # 媒体文件（内容寻址）
<plugin_data>/forward_records/<hex(scope)>.json            # 合并转发索引约定
<plugin_data>/scope_names.json                             # scope → 群名索引（0.2.1+）
```

- `scope` 是 AstrBot 的 `unified_msg_origin`（`platform:message_type:session_id`）；
  目录名是它的 UTF-8 hex（`scope.strip().encode("utf-8").hex()`）。
- 文件名是宿主本地时区的自然日 `YYYY-MM-DD.jsonl`。
- 媒体文件名是源文件内容的 sha256（去重键），扩展名取源文件安全的
  `.ext`（小写，字母数字，最多 10 位；没有安全扩展名为空）。同一内容只存一份，
  先写同目录 `.media-*.tmp` 临时文件并 `fsync`，再原子 `os.replace` 落位。
- **默认永久保留**：`retention_days=0` 时不自动删除任何内容；开启保留策略后也
  只清理归档自身 `messages/` 与 `media/` 内的文件（见「保留策略与运维」）。

## 存储格式

每行一条 UTF-8 JSON（紧凑格式，`ensure_ascii=False`）。字段与旧 `memory_person`
消息副本向后兼容，并新增 `attachments` / `group_name` / 可选 `extra`：

| 字段 | 说明 |
| --- | --- |
| `at` | 带时区偏移的 ISO 时间（精确到秒） |
| `ts` | Unix 秒（排序用） |
| `day` | 自然日 `YYYY-MM-DD` |
| `scope` | `unified_msg_origin` |
| `sender_id` / `sender_name` | 发送者 ID / 昵称；出站为机器人 ID / `"机器人"` |
| `group_name` | 可选（0.2.1+）：群聊的最新群名（清洗限长 120 字符）；非群聊或空名省略，旧记录无此字段 |
| `message_id` | 平台消息 ID（出站没有平台 ID 时为空；撤回事件是通知自身的 ID） |
| `text` | 可读文本或占位摘要（`[图片]` / `[文件 名称]` / `[引用 …]` / `[撤回] …`） |
| `direction` | `in` / `out` |
| `at_bot` | 是否 @ 了机器人 |
| `types` | 组件类型列表（`text` / `image` / `voice` / `video` / `emoji` / `file` / `at` / `reply` / `forward` / `app`，事件含事件 kind 如 `recall`） |
| `attachments` | 媒体组件元数据列表，可能为空数组 |
| `extra` | 可选；如 `{"golem_event": {...}}`（限长后的事件元数据） |

### `attachments` 条目与字段契约（0.2.0+）

每个媒体组件一个对象。旧字段保持原义，**新增**三个归档字段：

```json
{
  "kind": "image",
  "path": "<组件原路径或 file:// 解码后的绝对路径>",
  "file": "file:///.../xxx.jpg",
  "name": "",
  "size": 12345,
  "url": "https://example.invalid/image.jpg",
  "source": "reply",
  "archive_path": "<归档 media 内绝对路径；未入库为空串>",
  "archive_sha256": "<内容 sha256；未入库为空串>",
  "archive_size": 12345
}
```

- `kind`：`image`（Image）/ `voice`（Record）/ `video`（Video）/ `file`（File）/
  `emoji`（Face；另带 `id`）。
- `path`：本地绝对路径（组件 `path` 字段或 `file://` URI 解码得到；没有则为空串）。
- `file`：组件原始 `file` / `file_` 字段（限长 2048 字符）。
- `name`：组件名称（如 File 的文件名）。
- `size`：`path` 指向的文件存在时为其 `stat` 字节数，否则为 `0`。
- `url`：可选，非空时记录。
- `source`：可选，来自 `Reply.chain` 的附件为 `reply`，来自合并转发节点为 `forward`。
- `archive_path`：媒体成功入库后的绝对路径；未入库、开关关闭、源非本地文件、
  超过上限或复制失败时为空串。
- `archive_sha256`：入库内容的 sha256；未入库为空串。
- `archive_size`：入库字节数；未入库为 `0`。

入库范围：`kind ∈ {image, voice, video, file}` 且能从组件 `path` 或 `file`
（本地路径 / `file://`）读到本地文件。只有远端 URL / base64 / 元数据的附件**不会
触发网络下载**，保持未入库。入站与出站消息都会尝试入库；`Reply.chain` 与转发节点
里的媒体同样递归处理。入库失败（文件缺失、超上限、IO 异常）只记 WARNING，消息
记录照常写入，归档字段留空。

**旧记录兼容**：0.1.0 及更早的记录没有 `archive_*` 字段，读取方必须按「未入库」
处理（字段缺失不等于空串）；`query.attachment_path` 优先取 `archive_path`，
没有则回退组件原 `path` 仅作兼容，**不保证该路径仍存在**。`archive_path`
为空串时同样回退。

### 群名与 `scope_names.json` 索引（0.2.1+）

- 采集入站/出站消息时从 `event.message_obj.group.group_name` 取群名（兼容包装事件上的
  `event.group` 与原始报文里的可靠群名字段）；清洗控制字符、折叠空白并限长 120 字符后
  写入记录顶层 `group_name`。非群聊、空群名或仅空白时不写该字段，私聊昵称不会写入。
- 插件维护 `<data_root>/scope_names.json`：顶层为 `scope -> {"name": "...", "updated_at": "..."}`，
  只增改不删除，同名重复采集不重写文件，群名变化时最新值覆盖旧值并更新 `updated_at`。
  写入用同目录 `.scope_names-*.tmp` 临时文件 + `fsync` + `os.replace` 原子落盘。
- 采集成功追加记录后同步更新索引；`initialize()` 时从已有记录的 `group_name` 回填最新群名
  （有扫描条数/天数/耗时上限）。索引更新失败只告警，不影响消息归档。
- 旧记录没有 `group_name` 时仍可读；读取方找不到索引时应回退原有短 id/发送者名逻辑，
  缺失文件、坏 JSON 或单条畸形记录都按缺失处理，不抛异常。

### 撤回等事件记录

入站消息链为空、但 `event.message_obj.raw_message["golem_event"]` 存在时仍会写一条：

- `direction = "in"`，`text` 用事件摘要占位（撤回为 `[撤回] <提示语>`，其他为 `[事件:<kind>] …`）；
- `types` 含事件 kind（撤回为 `recall`）；
- `extra.golem_event` 保存限长后的事件字段（单字段默认 ≤300 字符，`recalled_text` ≤500、
  `text` ≤200，最多 32 个字段、总计约 4 KB；嵌套对象不写入）。

## 只读查询 API（供其他插件按路径读取）

其他插件**不要依赖跨插件 import**；约定就是上面的目录与字段格式，可直接按文件读。
本插件提供 `archive/query.py` 作为参考实现（调用方可复制同类逻辑）：

- `encode_scope(scope)` / `decode_scope(name)`：scope ↔ 目录名。
- `scope_dir(messages_root, scope)` / `day_path(messages_root, scope, day)`。
- `list_scopes(messages_root)` / `list_days(messages_root, scope)`。
- `iter_records(messages_root, scope, day)` / `read_day(...)` / `iter_range(..., start, end)` /
  `iter_all_records(messages_root)`（产出 `(scope, day, record)`）。
- `find_message(messages_root, message_id, *, scope=None, days=None)`：按平台 message_id
  查询（无文本摘要的空记录会被跳过；跨会话时按目录顺序搜索）。
- `day_counts(messages_root, scope, day)` / `summary_by_day(messages_root, scope)`：
  按天汇总 `{total, in, out, with_attachments, attachments}`。
- `archive_stats(messages_root)`：文件数 / 大小 / 会话数 / 天数。
- `scope_names(messages_root)`：读取 `<messages_root>/../scope_names.json`，返回
  `{scope: 群名}`（缺失/坏 JSON 返回 `{}`）；`scope_name(messages_root, scope)` 精确取单个群名。
- 附件路径 helper：`attachment_archive_path(attachment)`（只取 `archive_path`）、
  `attachment_path(attachment)`（`archive_path` 优先，回退 `path`）、
  `record_attachment_paths(record, kinds=...)`。

## 旧数据迁移

### 1. 旧 `memory_person` 消息副本

插件 `initialize()` 时自动执行幂等迁移：

- 目标：本插件 `messages/` 目录；
- 来源：旧 `memory_person` 配置的 `messages_dir` / `data_dir/messages`，以及默认的
  `plugin_data/memory_person/memory/messages`、`plugin_data/memory_person/messages`；
- 只复制目标不存在（或缺失）的 `*.jsonl`；不删除源文件、不覆盖已存在文件；
- 目录名必须是合法 hex scope，文件名必须匹配 `YYYY-MM-DD.jsonl`，每行必须是
  JSON 对象，否则跳过并打 WARNING；
- 先写入目标目录临时文件再原子落位，单个文件失败只记日志不影响其余文件；
- 完成后 INFO 记录复制/跳过/坏文件/失败数量。

独立 CLI（离线执行/演练）：

```powershell
python plugins/message_archive/tools/migrate_from_memory_person.py `
  --target <归档 messages 目录> `
  --source <旧 messages 目录> [--source ...] [--json]
```

不传参数时按 AstrBot 插件数据目录自动推导目标与来源。

### 2. 合并转发索引（`forward_records`）

约定：合并转发记录索引写到 `<message_archive data_dir>/forward_records/<hex(scope)>.json`，
格式为 `{"version":1,"scope":...,"entries":{...}}`。本插件**不解析具体适配器的报文**，
只约定并代管该目录；写入方在自己的插件数据目录写入失败时可回退旧目录，读取时归档优先、
旧目录回退。`memory_person` 不消费该索引内容，但保持同一目录约定。

为兼容旧版 `wechat_golem` 插件（另一个独立项目，不包含在本仓库），启动迁移
（`initialize()`）与独立 CLI 会把旧
`plugin_data/wechat_golem/forward_records/*.json`（以及嵌套旧路径
`plugin_data/wechat_golem/wechat_golem/forward_records/`）复制进归档：

- 只接受文件名 stem 为合法 hex scope 的 `.json`，且必须是合法 JSON 对象
  （≤16 MiB；`entries` 若存在必须是对象），坏文件跳过并打 WARNING；
- 只复制目标缺失文件：幂等、不覆盖已有目标、不删除源文件；原子落位；
- 独立 CLI：

```powershell
python plugins/message_archive/tools/migrate_forward_records.py `
  --target <归档 forward_records 目录> `
  --wechat-plugin-data <旧插件数据目录> [--source <旧索引目录> ...] [--json]
```

不传参数时按 `message_archive` 配置与默认插件数据目录推导。

迁移后旧目录仍保留可读，回退链路不影响回退；确认归档目录完整后可自行决定是否
归档旧目录（本插件不会删除）。

## 保留策略与运维

### 保留策略

默认 `retention_days=0` = **永久保留**，任何自动/手动清理都不会删除内容。
配置 `retention_days=N`（>0）后：

- 删除日期早于 `今天 - N 天` 的整日消息文件（`<scope>/<YYYY-MM-DD>.jsonl`）；
- 媒体文件按「剩余消息是否引用 + 文件 mtime」判断：未被任何保留消息引用且
  mtime 早于截止日零点（含残留 `.media-*.tmp`）才删除；被保留消息引用的媒体
  无论多旧都不删；
- 只处理合法 scope 目录与归档自身 `messages/`、`media/` 下的文件，路径校验
  必须在根目录内；不触碰 `forward_records/` 和目录外路径；
- 默认仅演练（dry-run），只有显式 `--apply` / `dry_run=False` 才真正删除；
- `retention_auto=true` 且 `retention_days>0` 时，后台任务每天执行一次真正清理；
  默认 `false`，由管理员手动触发。

CLI（默认 dry-run）：

```powershell
python plugins/message_archive/tools/archive_prune.py --days 30            # 演练
python plugins/message_archive/tools/archive_prune.py --days 30 --apply    # 执行
python plugins/message_archive/tools/archive_prune.py --json               # 读取配置天数
```

### 一致性校验

检查项：每条 JSONL 行可解析为对象；带 `archive_*` 的附件 `archive_path` 位于
`media/` 内、文件存在、大小与 sha256 匹配；只有 `archive_sha256` 没有
`archive_path` 计为缺失；旧记录没有 `archive_*` 计为 `legacy`（不算错误）；
统计未入库附件、孤儿媒体（未被引用）、临时文件。只读，不修改文件。

CLI：

```powershell
python plugins/message_archive/tools/archive_check.py            # 摘要
python plugins/message_archive/tools/archive_check.py --json     # JSON，ok=false 退出码 1
python plugins/message_archive/tools/archive_check.py --root <归档数据根目录>
```

也可以从插件实例调用 `plugin.check_consistency()`。

### 管理命令

管理员可在聊天里发送：

```text
/archive_status                     # 归档目录、采集/媒体/转发索引/保留策略状态与统计
/archive_check                      # 一致性校验摘要（同 CLI）
/archive_prune [天数] [--apply]     # 默认 dry-run；省略天数用 retention_days
```

`/archive_prune` 支持 `7`、`--days=7`、`-d 7`、`--days 7`；未配置
`retention_days` 且未传天数时提示未启用。建议先 dry-run 查看统计，再 `--apply`。

### 备份与注意点

- 归档目录是自包含的：备份 `<data_dir>/` 即可同时覆盖消息、媒体与转发索引。
- 手动清理前先跑 `archive_check`；`media` 是内容寻址共享存储，不要按单条消息
  手动删除单个媒体文件，否则其它消息的 `archive_path` 会失效。
- 媒体复制只在采集时发生；旧记录（0.1.0 及之前）不会回填 `archive_*`，如需
  手工回填可从旧 `path` 复制后补字段并重启/跑校验。
- 删除消息/媒体不会删除旧 `memory_person` 副本或旧转发索引（迁移不删源）；
  如需释放旧盘空间请自行确认后清理旧目录。

## Dashboard 管理页（归档浏览）

`metadata.yaml` 声明了一个 Dashboard 插件页 `archive`：

```yaml
views:
  - name: archive
    target: plugin_page
    title: 消息归档
    icon: views/archive/icon.svg
```

在 AstrBot Dashboard 的「插件」页打开 `message_archive` 插件，进入它的页面菜单
选择「消息归档」即可（页面以 sandbox iframe 方式加载 `views/archive/index.html`；
也可直接访问 View 的 content URL，页面会回退到同源请求并沿用 Dashboard 登录 Cookie）。

页面提供：

- 概览：会话数、有记录天数、文件数、总大小、消息数、媒体附件数、采集开关、归档数据目录、迁移状态（优先读取数据目录里的 `migration_report.json` / `migration_status.json` / `migration.json`，否则按旧目录重新统计）；
- 左侧会话列表：优先显示记录里最新的 `group_name`/会话名字段，其次 `scope_names.json` 索引，再次私聊最近发送者名，拿不到时才显示 scope 编码，不猜测；按天汇总与概览的 `by_scope` 使用同一优先级；
- 按会话 + 日期浏览消息：默认最新在前（后端 `/messages` 默认 `sort=desc`，按时间倒序分页，最新消息在第 1 页第 1 条；可选 `sort=asc`），默认 50 条/页、上限 200，支持前一天/后一天、每页条数切换；`ref` 仍是记录在当天 JSONL 里的下标，按 `message_id` 查找定位不受影响；
- 全文关键字过滤（当前会话所选日期，或最多 31 天的有限日期范围；过滤结果同样最新在前；受记录数/字节数/耗时预算限制，截断时页面会标注“已截断”及原因）；
- 按 `message_id` 精确/模糊查找（跨会话，受命中数/扫描量/耗时预算限制，点击命中项可定位到对应会话、日期与消息）；
- 附件：图片显示缩略图并可预览原图（Pillow 可用时在内存中生成缩略图，不改动原文件；Pillow 不可用时在大小上限内返回原图 base64），文件显示名称与大小并可下载；路径不存在或不可用时显示“文件不可用”占位；不支持预览的类型提供元数据与下载；
- 导出（仅 Dashboard 管理员）：单会话 + 单日，导出 JSONL 或 JSON 数组；单次上限 10 MB / 20000 条记录；导出顺序保持记录原始时间正序（旧→新），不随页面倒序改变；
- 只读：不修改 JSONL、不提供删除归档功能（清理由人工/保留工具负责）。

### 路由与鉴权

Dashboard 通过 `/api/v1/plugins/extensions/message_archive/<endpoint>` 转发到插件
注册的 Web API（全部为 `GET`）：

| 路由 | 作用 | 鉴权 |
| --- | --- | --- |
| `GET /message_archive/stats` | 概览统计、采集开关、数据目录、迁移状态、按会话/天汇总 | Dashboard 登录 |
| `GET /message_archive/sessions` | 会话列表（可读名、天数、消息/附件计数、日期列表） | Dashboard 登录 |
| `GET /message_archive/days?scope=` | 某会话按天汇总（消息/入出/附件计数，受预算限制） | Dashboard 登录 |
| `GET /message_archive/messages?scope=&day=&limit=&offset=&q=&start=&end=&sort=` | 消息分页（默认 `sort=desc` 最新在前，`sort=asc` 可选）；带 `q` 时为关键字过滤（单日或 `start`~`end` ≤ 31 天） | Dashboard 登录 |
| `GET /message_archive/find?q=&mode=auto|exact|fuzzy&scope=&limit=` | 按 `message_id` 查找（跨会话或指定会话），返回定位信息 `scope/day/ref` | Dashboard 登录 |
| `GET /message_archive/attachment?scope=&day=&ref=&idx=&inline=&thumb=` | 附件元数据；`inline=1` 时返回 base64 预览/缩略图 | Dashboard 登录 |
| `GET /message_archive/download?scope=&day=&ref=&idx=` | 附件原文件下载 | Dashboard 登录 |
| `GET /message_archive/export?scope=&day=&format=jsonl|json` | 导出单会话单日记录内容 | Dashboard 管理员 |

鉴权：读操作要求 Dashboard 已登录（`request.username` 非空）；导出要求当前登录名等于
`dashboard.username`（单用户模型即管理员）。附件路径**只**从归档记录里按
`(scope, day, ref, idx)` 取出，请求参数不能传文件路径；`archive_path` 必须位于归档
`messages/` 或 `media/` 目录内，旧记录的 `path` 只接受记录中明确列出的绝对路径，
拒绝含 `..`、NUL、相对路径或不存在的路径。预览用 `ref` 是当天合法 JSON 记录的下标，
与 `/messages` 返回的 `ref` 一致。

### 附件字段兼容约定

- 附件优先使用 `attachments[i].archive_path`（归档绝对路径），旧记录没有该字段时回退 `attachments[i].path`；`archive_path` 存在但文件不可用时不会静默回退到旧路径，而是标记“文件不可用”；
- 文件大小优先用 `archive_size`（其次 `size`，文件存在时用实际 `stat` 大小），sha256 读取 `archive_sha256` 仅作展示/提示；
- 不依赖 `forward_records` 等新结构即可展示已有记录；新字段若落在记录里会按普通 JSON 字段展示/保留在导出中。

## 已知限制

- 只归档 AstrBot 事件里可见的消息与本地可读的媒体文件；远端 URL、base64 等不会触发下载入库。
- 媒体按内容 sha256 去重存一份；删除单个媒体文件会影响所有引用它的消息，请使用保留工具或整体备份。
- 不提供加密存储：`messages/`、`media/`、`scope_names.json` 都是明文，请限制目录权限。
- 仅支持 AstrBot 4.30.x（`astrbot_version: ">=4.30,<5"`）。

## 测试

在仓库根目录执行（需要 Python 3.11+ 与 `pytest`；如装有 AstrBot 源码，可用
`ASTRBOT_SOURCE_ROOT` 指向它以启用插件加载相关用例，未找到时这些用例自动跳过）：

```powershell
$env:ASTRBOT_SOURCE_ROOT = "C:\path\to\AstrBot"
python -m pytest plugins/message_archive/tests -q
```

覆盖：记录字段与附件提取（含 `Reply.chain`、Face、出站）、媒体入库/去重/超限/
失败隔离与字段契约、群名写入与 `scope_names.json` 原子更新/回填/坏 JSON 降级、
查询 helper（含 `scope_names`/`scope_name`）、撤回/事件记录与 `extra` 限长、存储与 scope 编解码、
消息与转发索引迁移幂等/不覆盖/坏文件跳过、一致性校验（坏行/缺失/大小/sha/越界/
孤儿/临时）、保留策略 dry-run/apply/路径范围、插件采集开关与失败隔离、命令输出；
`test_web.py` 覆盖管理页后端（临时归档目录 + 合成数据）：概览/会话/按天汇总、
会话名优先级（最新记录群名 → `scope_names` 索引 → 私聊发送者名）与索引缺失/坏 JSON 回退、
默认倒序分页不重不漏与 `sort=asc`、过滤后倒序顺序、空日、关键字过滤与预算截断、
按 `message_id` 查找与命中上限、附件 `archive_path`/旧 `path` 回退、路径穿越/归档目录外拒绝、
图片缩略图不改原文件、导出格式与范围上限、未登录 401 / 非管理员导出 403 / 管理员导出成功、
路由注册与插件初始化。测试数据全部为合成值。

## 许可证

本项目以 GNU Affero General Public License v3.0（AGPL-3.0）发布，详见仓库根目录
[LICENSE](../../LICENSE)。项目总览与致谢见 [根目录 README](../../README.md) 和
[THIRD_PARTY.md](../../THIRD_PARTY.md)。
