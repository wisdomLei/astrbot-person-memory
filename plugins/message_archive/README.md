# message_archive

AstrBot「消息归档」插件：平台中立地归档**所有入站事件**（标准消息、非唤醒的群消息、
撤回/通知/拍一拍等空消息链事件）与**机器人出站回复**，按会话/天写入 JSONL；消息链媒体按
sha256 去重复制进归档私有目录（支持采集时下载只有远端 URL 的媒体）；向 AI 注册只读归档
查询工具（含按消息 ID 反查原文与图片），并在 LLM 请求中注入近期撤回事件上下文。
只做归档与只读查询，不调用 LLM、不做摘要、不做 embedding，也不依赖或识别任何具体平台适配器。

- 许可证：GNU AGPL-3.0（见仓库根目录 [LICENSE](../../LICENSE)）；项目总览见 [根目录 README](../../README.md)。
- 与 [`memory_person`](../memory_person/README.md) 配套使用：`memory_person` 读取本插件的
  `messages/`、媒体 `archive_path` 与 `scope_names.json` 记忆/展示数据；其它插件也可按文件格式只读共用。
- 归档数据默认**永久保留**且为明文本地文件，请自行做好目录权限与备份。

## 目录结构

```text
plugins/message_archive/
├── metadata.yaml
├── _conf_schema.json
├── main.py                     # Star 子类：采集钩子、AI 工具注册、管理命令、运维方法
├── archive/
│   ├── config.py               # 配置解析（data_dir/媒体/保留策略/AI 工具）
│   ├── records.py              # 事件 → 归档记录（标准消息链 + raw_event + archive_event）
│   ├── assistant.py            # 平台无关的 AI 归档查询逻辑（纯函数，不依赖 AstrBot）
│   ├── scope_names.py          # scope → 群名索引（scope_names.json 原子读写）
│   ├── media.py                # 媒体文件 sha256 去重归档（本地复制 + 远端 URL 下载）
│   ├── backfill.py             # 回填旧记录里只有远端 URL、未入库的附件
│   ├── store.py                # JSONL 追加/读取、scope 编解码
│   ├── stats_cache.py          # 概览/会话增量统计缓存（stats_cache.json 原子读写）
│   ├── query.py                # 只读查询 API（按天遍历、按 message_id 查、附件路径、群名索引）
│   ├── migration.py            # 旧 memory_person 消息副本幂等迁移
│   ├── check.py                # 一致性校验
│   ├── retention.py            # 保留策略清理（默认永久保留）
│   ├── size_guard.py           # 归档体积/磁盘占用护栏（超阈值只告警，不删除）
│   ├── contract.py             # 跨插件读取契约自检（schema 版本 + 必需列）
│   └── web.py                  # Dashboard 管理页 Web API（只读浏览/查找/附件/导出）
├── views/archive/              # Dashboard 插件页
├── tools/
│   ├── migrate_from_memory_person.py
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
| `capture_enabled` | bool | `true` | 监听所有入站事件与机器人出站回复并写入 JSONL |
| `data_dir` | string | `""` | 归档根目录（`messages/`、`media/` 都在其下）；留空使用插件数据目录，相对路径相对于插件数据目录 |
| `media_archive_enabled` | bool | `true` | 采集时把本地媒体复制进 `media/` |
| `media_max_mb` | int | `50` | 单个媒体文件入库上限（MiB，1–4096）；超过只记 WARNING，不阻塞采集 |
| `media_fetch_remote_enabled` | bool | `true` | 采集时下载「只有远端 URL、无本地文件」的媒体（图片/语音/视频/文件）并入库存档 |
| `media_fetch_timeout_sec` | int | `30` | 单个远端媒体下载的总超时秒数（1–600），超时只记 WARNING 并保持未入库 |
| `retention_days` | int | `0` | 保留天数；`0` = 永久保留（默认，不自动删除） |
| `retention_auto` | bool | `false` | 开启保留策略后是否每天后台自动清理；默认关闭，仅手动 |
| `retention_auto_dry_run` | bool | `false` | 自动清理是否只干跑：开启后每天只把「将删除」统计写入日志、不真删；手动 `/archive_prune` 始终默认 dry-run |
| `size_warn_mb` | int | `2048` | 归档总大小（messages/ + media/）告警阈值（MiB）；超过只写 WARNING、在管理接口提示，**不删除**；`0` 关闭 |
| `size_warn_disk_percent` | int | `80` | 归档所在磁盘已用比例告警阈值（%）；超过只告警；`0` 关闭 |
| `size_check_interval_hours` | int | `6` | 启动后定时体积/磁盘巡检间隔（小时，1–168） |
| `ai_tools_enabled` | bool | `true` | 是否向 AI 注册归档查询工具 |
| `ai_tool_cross_scope` | bool | `false` | 是否允许 AI 归档工具跨会话查询；默认关闭（只查当前事件所属会话） |

默认数据布局（`StarTools.get_data_dir("message_archive")`）：

```text
<plugin_data>/messages/<hex(scope)>/<YYYY-MM-DD>.jsonl   # 消息/事件记录
<plugin_data>/media/<sha 前两位>/<sha256><ext>            # 媒体文件（内容寻址）
<plugin_data>/scope_names.json                             # scope → 群名索引
```

- `scope` 是 AstrBot 的 `unified_msg_origin`（`platform:message_type:session_id`）；
  目录名是它的 UTF-8 hex（`scope.strip().encode("utf-8").hex()`）。
- 文件名是宿主本地时区的自然日 `YYYY-MM-DD.jsonl`。
- 媒体文件名是源文件内容的 sha256（去重键），扩展名取源文件安全的 `.ext`；同内容只存
  一份，先写 `.media-*.tmp` 再原子 `os.replace` 落位。
- **默认永久保留**：`retention_days=0` 时不自动删除任何内容；开启保留策略后也只清理
  `messages/` 与 `media/` 内的文件，根目录下其它目录只读忽略。

## 平台中立采集

### 标准事件优先 + 通用 `raw_event` 透传

- `capture_inbound` 注册为 `priority=1000`，保证在其它插件 handler 之前执行：其它插件
  可能在命令 handler 里调用 `event.stop_event()`，AstrBot 随后会跳过同一事件上排在
  后面的 handler；不提前采集的话，这类命令消息本身不会进入归档。
- 入站仍优先把 AstrBot 标准 `event.message_obj.message` 消息链渲染成文本/附件/`types`，
  字段与旧 `memory_person` 副本兼容。
- 同时从 `event.message_obj.raw_message`（缺失时回退 `event.raw_message`）取原始事件，
  做有界、JSON 安全、凭据脱敏的序列化写入记录顶层 `raw_event`；**绝不修改原对象**。
- 标准消息链为空但 `raw_message` 非空的事件（撤回、通知、拍一拍等）也会落一条记录，不再
  以任何平台专属字段（如旧版 `extra.golem_event`）作为门槛；`text` 用 `[事件]` 占位，
  `types` 追加 `event`。

`raw_event` 边界（`archive/records.py`）：

| 限制 | 值 |
| --- | --- |
| 嵌套深度 | 4 层（更深记为 `[TRUNCATED]`） |
| 单层键数 / 列表长度 | 32 / 16 |
| 单个字符串长度 | 500 字符 |
| 总节点数 / 总字符预算 | 200 / 3500 字符 |
| 最终 JSON 序列化长度 | ≤ 4000 字符（超出降级为 `{"_truncated": true, "preview": "..."}`） |

- 凭据键名大小写不敏感包含 `token` / `password` / `passwd` / `pwd` / `secret` /
  `authorization` / `cookie` / `credential` / `api_key` / `apikey` / `access_key` /
  `secret_key` / `private_key` / `session_key` 时，值统一替换为 `"[REDACTED]"`。
- 循环引用标记 `[CIRCULAR]`；不可序列化对象安全降级为截断后的字符串；空原始事件不写
  `raw_event`。

### 可选平台中立约定：`archive_event`

适配器可在 `raw_message["archive_event"]`（也兼容事件上的 `archive_event` 属性）放入一个
平台中立的平铺字典；归档只做通用校验/限长/存储/展示，不认识具体适配器，也完全不强制填充。
字段集合由本归档约定（其它消费者也可复用）：

```json
{
  "kind": "recall",
  "target_message_id": "目标消息 ID",
  "text": "事件提示文本",
  "operator_id": "操作者 ID",
  "operator_name": "操作者名称",
  "author_id": "原作者 ID",
  "author_name": "原作者名称",
  "room_id": "群/会话 ID",
  "member_revoke": false
}
```

- `kind` 缺失时按 `event` 处理；有 `archive_event` 且消息链为空时，记录 `text` 生成通用占位
  （`kind == "recall"` 为 `[撤回] <text>` 或 `[撤回消息]`，其它为 `[事件:<kind>] <text>`），
  `types` 追加事件 `kind`。
- 边界：最多 32 个字段、总字符约 4000；已知字段限长（`kind` 64、`target_message_id` 128、
  `text`/`recalled_text` 500、操作者/作者名 120 等），未知字符串字段默认 300、列表 16 项；
  嵌套对象按 `raw_event` 同规则有界脱敏（最多 600 字符）；凭据键名同样脱敏。
- 适配器可按需填这些字段（例如撤回事件填 `kind=recall`、`target_message_id`、
  操作者/作者、提示文本等）；适配器自己额外附加的事件字段归档不做特殊对待。

### 旧数据兼容

- 0.3.0 之前的记录若含 `extra.golem_event`，仍能正常读取、查询、在 Dashboard 查看和在
  AI 工具中按消息 ID 获取：`extra` 按普通 JSON 字段保留并展示（管理页以“附加信息”通用
  JSON 摘要显示），**没有任何平台专属分支**。
- `query.py` 公共只读读取接口保持兼容；旧记录没有 `raw_event` / `archive_event` 时字段缺省，
  读取方按缺失处理即可。

## 存储格式

每行一条 UTF-8 JSON（紧凑格式，`ensure_ascii=False`）。字段与旧 `memory_person`
消息副本向后兼容，并新增 `attachments` / `group_name` / `raw_event` / `archive_event` / 可选 `extra`：

| 字段 | 说明 |
| --- | --- |
| `at` | 带时区偏移的 ISO 时间（精确到秒） |
| `ts` | Unix 秒（排序用） |
| `day` | 自然日 `YYYY-MM-DD` |
| `scope` | `unified_msg_origin` |
| `sender_id` / `sender_name` | 发送者 ID / 昵称；出站为机器人 ID / `"机器人"` |
| `group_name` | 可选（0.2.1+）：群聊的最新群名（清洗限长 120 字符）；非群聊或空名省略，旧记录无此字段 |
| `message_id` | 平台消息 ID（出站没有平台 ID 时为空；撤回/事件记录是通知自身的 ID） |
| `text` | 可读文本或占位摘要（`[图片]` / `[文件 名称]` / `[引用 …]` / `[撤回] …` / `[事件]`） |
| `direction` | `in` / `out` |
| `at_bot` | 是否 @ 了机器人 |
| `types` | 组件类型列表（`text`/`image`/`voice`/`video`/`emoji`/`file`/`at`/`reply`/`forward`/`app` 等；事件含事件 kind，如 `recall`、`event`） |
| `attachments` | 媒体组件元数据列表，可能为空数组 |
| `raw_event` | 可选：通用有界脱敏的原始事件副本（入站） |
| `archive_event` | 可选：平台中立事件元数据（适配器可填，对归档不强制） |
| `extra` | 仅旧记录可能有，读取方按普通 JSON 字段兼容展示 |

### `attachments` 条目与字段契约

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

- `kind`：`image`（Image）/ `voice`（Record）/ `video`（Video）/ `file`（File）。
  Face 表情**不再作为附件**：文本占位仍是 `[表情]`、`types` 仍保留 `emoji`，但不写入
  `attachments`。
- 旧记录兼容：历史版本曾把 Face 写成 `kind=emoji`（`path` 为空）的伪附件，读取侧
  （展示/计数/预览/AI 工具/一致性校验）统一忽略 `kind == "emoji"` 的条目，因此旧记录
  也不会再显示「附件 · 文件不可用」，不计入附件数/含附件消息数。
- 优先从组件 `path` 或 `file`（本地路径 / `file://`）读本地文件入库。`path`/`file`
  只接受 `file://` URI、绝对路径、或确实存在于当前工作目录的相对路径；裸 resource_id
  （如 QQ 视频 `file` 字段）**不再被 `abspath` 伪造成不存在的本地路径**，`path` 留空、
  `file`/`url` 原样保留。
- 本地没有可用文件但附件带 http/https `url` 时，若 `media_fetch_remote_enabled=true`
  会在采集时下载该 URL 再按内容寻址入库（详见下文「远端媒体下载入库」）。`Reply.chain`
  与转发节点里的媒体同样递归处理。
- 入库失败（缺失、超上限、超时、网络错误、IO 异常）只记 WARNING，记录照常写入，
  `archive_*` 留空。
- 旧记录没有 `archive_*` 字段按「未入库」处理；`query.attachment_path` 优先
  `archive_path`，缺失回退组件原 `path`（不保证仍存在）。

### 远端媒体下载入库（QQ 视频等）

部分平台（如 QQ 协议号 / OneBot）的图片/视频/语音只给临时下载地址，AstrBot 只会把
图片落盘 temp、不会下载视频，因此视频附件常常只有 `url`（rkey 会过期）而没有本地文件。

- **采集时下载**：`media_fetch_remote_enabled=true`（默认）时，附件若本地无可用文件但
  带 http/https `url`，`MediaArchiver.archive_attachment` 会下载该 URL 到临时文件，再走
  现有内容寻址入库（sha256、`media/` 目录、`archive_size`），成功后删除临时文件并填
  `archive_path/archive_sha256/archive_size`；失败只记 WARNING，保持 `archive_path` 空，
  不影响消息采集。
- 下载遵守 `media_max_mb`（流式读取，超过上限立即中止并清理临时文件）、
  `media_fetch_timeout_sec`（socket 超时 + 读取过程总时限），带 `User-Agent`，跟随重定向，
  只允许 http/https（重定向到非 http(s) 拒绝）。
- **不阻塞事件循环**：采集处把「构建记录 + 归档媒体（含下载）」放进 `asyncio.to_thread`，
  并用一把 `asyncio.Lock` 串行化采集任务，保证同一归档的 JSONL 写入顺序与到达顺序一致；
  下载期间事件循环照常处理其它消息与 LLM 请求。
- **回填旧记录**：管理员在归档管理页点「回填远端媒体」（或调用插件方法
  `backfill_remote_media(dry_run=False)` / `POST /message_archive/backfill_remote`），扫描
  所有 scope/天里 `archive_path` 为空、无有效本地文件、带 http(s) `url` 的附件，下载入库
  并就地更新该记录行的 `archive_path/archive_sha256/archive_size`（`size` 也补）。天文件
  采用临时文件 + `fsync` + `os.replace` 原子写回，坏行原样保留；与采集追加共用 store 锁，
  避免并发丢写。url 已过期下载失败计入 `failed`，不删除记录。统计返回
  `{scanned, candidates, archived, failed, skipped, bytes}`。
- **读取/展示**：`public_attachment` 带回 `url` 与 `remote`；旧记录假路径文件不存在但
  有 url 时 `reason=remote_only`，管理页显示「远端媒体（未归档）」+ 可点击链接
  （`rel="noopener noreferrer"`、`target=_blank`），不再显示「本地文件已不存在」。已入库
  的视频照常可用（下载按钮）。

### 群名与 `scope_names.json` 索引

- 采集入站/出站事件时优先从 `event.message_obj.group.group_name` 取群名（兼容包装事件
  `event.group` 与原始报文里的通用群名字段 `room_name`/`chatroom_name`/`group_name`），
  清洗控制字符、折叠空白并限长 120 后写顶层 `group_name`；私聊不写。
- **采集时后台补存群名**：若群会话事件里没有群名（如 OneBot/QQ 协议号只给 `group_id`、
  不给 `group_name`），采集写盘后在后台任务里 `await event.get_group()`
  取群名（AstrBot 平台事件可重写此方法，如 aiocqhttp 会调用 `get_group_info`），
  成功后写入 `scope_names.json` 并在进程内缓存；同一 `scope` 去重、失败重试有节流
  （默认 600 秒），取不到或抛异常都静默跳过，绝不阻塞或影响采集主流程。
- **管理端「刷新群名」**：管理员在归档管理页点「刷新群名」，对历史群会话逐个通过
  `context.get_platform_inst(platform_id)` 拿适配器、按 `group_id` 从平台接口回填群名
  （优先 `get_group`，其次 OneBot 风格 `get_client().call_action("get_group_info")`），
  取不到就保留原样（`skipped`）。
- `<data_root>/scope_names.json` 顶层 `scope -> {"name": "...", "updated_at": "..."}`，
  只增改不删除，原子写入；采集后同步更新，启动时从已有记录回填（有扫描预算上限）；
  失败只告警。会话列表与会话可读名按「记录群名 → `scope_names` 索引 → 私聊发送者名」
  依次回退，群会话缺名时前端显示 scope 编码。

## AI 归档查询工具（AstrBot `@filter.llm_tool`）

插件向 AstrBot 注册三个只读、平台无关的 LLM 工具。全部返回有界 JSON（`ok` / `error` /
`code` 可读错误，不向对话循环抛异常）；逻辑集中在 `archive/assistant.py`，方便纯 Python 单测。

### 权限与隔离

- 默认**只允许查询当前事件所属会话** `event.unified_msg_origin`；群聊不能读别的群或私聊。
- 显式传入其它 `scope` 或 `scope="*"` 时，必须管理员在插件配置开启
  `ai_tool_cross_scope=true`，否则返回 `{"ok": false, "error": "跨会话查询未启用…"}`。
- 管理员可设 `ai_tools_enabled=false` 关闭全部工具。
- 只读归档文件与归档媒体，不发微信消息、不访问网络、不写文件。

### 1. `archive_search_messages` — 搜索归档消息

| 参数 | 类型 | 默认 | 说明 |
| --- | --- | --- | --- |
| `query` | string | `""` | 关键词；匹配正文、发送者 ID/昵称、消息 ID、附件名/文件/类型、`archive_event` 常见文本字段与旧 `extra` 通用字符串字段；留空表示不按关键词过滤 |
| `start_date` | string | `""` | 起始日期 `YYYY-MM-DD`（可留空） |
| `end_date` | string | `""` | 结束日期 `YYYY-MM-DD`（可留空）；起止都给出时跨度最多 366 天 |
| `sender` | string | `""` | 发送者昵称或 ID 子串 |
| `scope` | string | `""` | 会话 scope；留空=当前会话，跨会话需开启配置，`*`/`all` 表示全部会话 |
| `limit` | number | `20` | 每页条数 `1–50`（超出自动收敛上限） |
| `offset` | number | `0` | 翻页偏移 `0–10000` |

- 默认按时间**新→旧**输出精简记录：`scope`、`day`、`at`、`ts`、`sender_id`、
  `sender_name`、`group_name?`、`message_id`、`direction`、`text` 摘要（≤200 字符，带
  `text_truncated`）、`is_event`、`types`、`attachment_count`、`event_kind?`。
- 返回 `messages`、`returned`、`has_more`、`truncated` / `truncated_reason` / `hint`、
  `scan`（扫描天数/记录数/字节/耗时预算摘要）。**扫描预算触顶时会明确标注**：`truncated=true`、
  `scan_truncated=true`、`truncated_reason` 为 `days`/`records`/`bytes`/`time` 之一，并在
  `coverage` 里给出实际覆盖的会话、天数与日期范围（`day_range`）、`complete=false`，`hint`
  提示结果不完整；命中太多或输出超过 9000 字符时同样截断并给出提示。用 `offset` 翻页或缩小范围。
- 扫描预算：最多 366 个文件天、20000 条记录、8 MiB、约 1.5 秒。

### 2. `archive_get_message` — 按消息 ID 取完整记录（撤回反查核心入口）

| 参数 | 类型 | 默认 | 说明 |
| --- | --- | --- | --- |
| `message_id` | string | 必填 | 要查询的消息 ID（例如撤回事件 `archive_event.target_message_id` 或被撤回消息 ID） |
| `scope` | string | `""` | 会话 scope；留空=当前会话，跨会话需开启配置，`*` 跨全部会话查找 |
| `include_images` | boolean | `true` | 是否把图片内容返回给模型；`false` 时只返回元数据与 `archive_path` |

返回 `record`：

- `scope`/`day`/`at`/`ts`/`group_name`/`sender_id`/`sender_name`/`message_id`/`direction`/
  `at_bot`/`types`/`is_event`；
- `text`：完整正文（最多 4000 字符，超出带 `text_truncated`）；
- `attachments`：最多 20 个附件，含 `index`、`kind`、`name`、`display_name`、`size`、
  `mime`、`is_image`、`available`、`reason`、`archive_path`（归档媒体路径）、`sha256`，
  以及图片返回时的 `image_returned: true` 或跳过原因 `image_skipped`
  （`too_large`/`image_limit`/`total_limit`/`read_error`/`missing` 等）；
- `archive_event`：经校验/脱敏的事件摘要；`raw_event_summary`：`keys` + 有界 JSON 预览
  （凭据已脱敏）；旧记录 `extra` 以同样安全的 `extra_summary` 泛化展示；
- 顶部 `images_returned`、`images_available`、`scan`。文本载荷总长限制约 10000 字符，
  超出时优先缩短正文/附件列表并标记 `output_truncated` / `attachments_truncated`。

**图片可读性（视觉模型）**：工具查询到可用图片附件时，若运行环境有 `mcp` 包，返回
`mcp.types.CallToolResult(content=[TextContent(JSON), ImageContent(type="image", data=<base64>,
mimeType=<mime>), ...])`。AstrBot 4.30.4 的本地工具执行器会识别 `ImageContent`：支持
`image` modality 的 provider 会收到图片（以 data URL 附到工具结果），模型可直接看撤回
原图；不支持视觉或没有 `mcp` 时自动降级为仅文本 JSON，其中仍给出 `archive_path` 与附件
元数据。图片限制：单次最多 4 张、单张 ≤6 MiB、合计 ≤12 MiB；文件缺失/损坏/非图片时
降级为元数据与原因，不影响记录正文返回。

### 3. `archive_recent_messages` — 近期消息/事件列表

| 参数 | 类型 | 默认 | 说明 |
| --- | --- | --- | --- |
| `day` | string | `""` | 指定日期 `YYYY-MM-DD`；留空从最近日期向前取 |
| `scope` | string | `""` | 同搜索工具 |
| `limit` | number | `20` | `1–50` |
| `offset` | number | `0` | `0–10000` |
| `events_only` | boolean | `false` | 是否只返回事件类记录（`archive_event` 存在、非标准事件类型或 `[撤回`/`[事件` 占位） |

返回结构与搜索一致（`action="recent"`），同样有输出/扫描预算截断提示。

## 近期撤回事件上下文提示（LLM 请求注入）

AstrBot 的消息历史通常不会收录空消息链的撤回事件，因此插件在
`MessageArchivePlugin` 注册 `@filter.on_llm_request()`，只依据**本插件归档自己的
记录与平台中立 `archive_event` 约定**为当前会话补充近期撤回上下文，不依赖、不 import
任何平台适配器：

- 触发条件：当前事件所属会话 `unified_msg_origin` 的归档里存在
  `archive_event.kind == "recall"` 且时间戳在最近 **30 分钟**（TTL）内的记录；
  需要 `ai_tools_enabled=true`（工具关闭时不注入指向工具的话术）。
- 会话隔离：只读取当前会话自己的 JSONL；即使开启 `ai_tool_cross_scope`，该提示
  也不会注入其他会话的撤回事件。无相关事件、旧记录仅有 `extra.golem_event` 或归档
  目录损坏时都不注入、不影响正常请求。
- 有界：最多取最近 **5** 条；相同 `target_message_id` 去重（保留最新提示）；提示行
  按时间从旧到新；扫描天数按 TTL 计算（跨午夜最多覆盖前后两天），并受记录数 5000、
  字节 4 MiB、耗时约 0.5 秒的扫描预算约束；字段长度在摘要中截断。
- 注入格式：以 `<recent_message_recalls>...</recent_message_recalls>` 块追加到
  `req.system_prompt` 末尾（已有同标记时不重复追加），原文案平台中立、不含任何平台名。
  每条摘要给出被撤回消息 ID、操作者、原作者（与操作者不同或仅知 ID 时）、撤回提示，
  若 `archive_event` 里带有 `recalled_text` 也会一并展示；块头明确提示 AI 如需查看被
  撤回消息的原文、附件或原图，可调用本插件工具 `archive_get_message`（`message_id`
  传入被撤回消息 ID）。
- 示例：

```text
<recent_message_recalls>
以下为本会话最近 30 分钟内的消息撤回事件（来自消息归档的平台中立 archive_event）：
如需查看被撤回消息的原文、附件或原图，请调用工具 archive_get_message，把对应的被撤回消息 ID 作为 message_id 传入查询。
- 被撤回消息 ID：123456；操作者：某甲；原作者：某乙；撤回提示："某乙" 撤回了一条消息
</recent_message_recalls>
```

## 只读查询 API（供其他插件按路径读取）

其他插件**不要依赖跨插件 import**；约定就是上述目录与字段格式，可直接按文件读。
`archive/query.py` 是参考实现：`encode_scope`/`decode_scope`、`scope_dir`/`day_path`、
`list_scopes`/`list_days`、`iter_records`/`read_day`/`iter_range`/`iter_all_records`、
`find_message`、`day_counts`/`summary_by_day`、`archive_stats`、`scope_names`/`scope_name`、
`attachment_archive_path`/`attachment_path`/`record_attachment_paths`。

### 跨插件读取契约（schema 版本 + 必需列）

读取方（`memory_person` 等其它插件）直接按文件读，一旦记录格式不兼容
（字段改名/类型变化/scope 编码变化）会**静默读空**。为此本插件提供：

- **版本标记**：启动时在归档根目录写出/确认 `schema.json`
  （`{"schema_version": 1, "required_fields": [...], "attachment_fields": [...]}`，
  原子写入；已存在且版本一致时不动，版本不同则**不覆盖**并 WARNING）。读取方与运维
  可据此快速判断格式版本。
- **必需列契约**：`ESSENTIAL_FIELDS = ("at","ts","day","scope","text")`——读取方依赖
  这些列；缺失或类型不符会导致读空/读坏。
- **只读自检**：`archive/contract.py` 的 `verify_read_contract(data_root)` 按预算抽样
  扫描现有记录，检查必需列是否存在且类型正确、scope 目录能否解码。返回 `ok` /
  `compatible` / `records_checked` / `missing_fields` / `errors` 等；**格式不兼容时
  给出明确 `errors`（如「必填字段 text 缺失或类型不符：N 条记录」）而不是静默通过**。
  无记录时 `ok=true` 但 `checked=false`。
- **触发点**：`initialize()` 启动自检（不兼容记 `logger.error`）、`/archive_status`
  与 `/archive_check` 命令末尾的「读取契约」行、管理页 `/stats` 的 `contract` 字段。
  Python 侧可调用 `plugin.verify_read_contract()`。


## 旧数据迁移

插件 `initialize()` 时自动执行幂等迁移旧 `memory_person` 消息副本：

- 目标：本插件 `messages/`；来源：旧 `memory_person` 配置的 `messages_dir` /
  `data_dir/messages`，以及默认的 `plugin_data/memory_person/memory/messages`、
  `plugin_data/memory_person/messages`；
- 只复制目标缺失的 `*.jsonl`，不删除源、不覆盖已有文件；目录名须为合法 hex scope，
  文件名须为 `YYYY-MM-DD.jsonl`，每行须为 JSON 对象，否则跳过并 WARNING；原子落位。
- 独立 CLI：

```powershell
python plugins/message_archive/tools/migrate_from_memory_person.py `
  --target <归档 messages 目录> --source <旧 messages 目录> [--source ...] [--json]
```

不传参数时按 AstrBot 插件数据目录自动推导目标与来源。

本插件不读写其它插件的数据目录，也不代管任何适配器的转发/索引数据。

## 保留策略与运维

默认 `retention_days=0` = **永久保留**，任何自动/手动清理都不会删除内容。配置
`retention_days=N`（>0）后：

- 删除早于 `今天 - N 天` 的整日消息 JSONL；
- 媒体按「剩余消息是否引用 + 文件 mtime」判断，仅删除无引用且过期媒体及残留
  `.media-*.tmp`；只处理 `messages/` 与 `media/` 内路径，根目录其它目录不触碰；
- 默认 dry-run，显式 `--apply` / `dry_run=False` 才删除；`retention_auto=true` 时每天
  后台执行一次：**先写干跑预演日志（将删除的统计），再真正删除**；
  若 `retention_auto_dry_run=true`，自动任务只做干跑、日志记录后不删除。

### 体积 / 磁盘护栏（只告警，不删除）

默认永久保留会持续增长，因此 `archive/size_guard.py` 在**启动时与定时**
（`size_check_interval_hours`，默认每 6 小时）统计 `messages/`+`media/` 体积与归档所在
磁盘已用比例：

- 超过 `size_warn_mb`（默认 2048 MiB）或磁盘已用 `size_warn_disk_percent`（默认 80%）时，
  写 **WARNING 日志**，并在管理页 `/stats` 的 `size_guard` 字段、`/archive_status` 命令中
  展示告警；**只告警、绝不自动删除**。
- `size_warn_mb=0` / `size_warn_disk_percent=0` 可分别关闭对应阈值；磁盘用量读取失败
  不误报（只在报告里记录 error）。

```powershell
python plugins/message_archive/tools/archive_prune.py --days 30            # 演练
python plugins/message_archive/tools/archive_prune.py --days 30 --apply    # 执行
python plugins/message_archive/tools/archive_check.py [--json] [--root PATH]
```

## Dashboard 管理页

在 AstrBot Dashboard 的「插件」页打开 `message_archive` 插件，进入它的页面菜单
选择「消息归档」即可（页面以 sandbox iframe 方式加载 `views/archive/index.html`；
也可直接访问 View 的 content URL，页面会回退到同源请求并沿用 Dashboard 登录 Cookie）。

页面提供：

- 概览：会话数、有记录天数、文件数、总大小、消息数、媒体附件数、采集开关、归档数据目录、迁移状态（优先读取数据目录里的 `migration_report.json` / `migration_status.json` / `migration.json`，否则按旧目录重新统计），以及**体积/磁盘护栏**与**跨插件读取契约**状态和告警条；
- 左侧会话列表：优先显示记录里最新的 `group_name`/会话名字段，其次 `scope_names.json` 索引，再次私聊最近发送者名，拿不到时才显示 scope 编码，不猜测；按天汇总与概览的 `by_scope` 使用同一优先级；
- 按会话 + 日期浏览消息：默认最新在前（后端 `/messages` 默认 `sort=desc`，按时间倒序分页，最新消息在第 1 页第 1 条；可选 `sort=asc`），默认 50 条/页、上限 200，支持前一天/后一天、每页条数切换；`ref` 仍是记录在当天 JSONL 里的下标，按 `message_id` 查找定位不受影响；
- 全文关键字过滤（当前会话所选日期，或最多 31 天的有限日期范围；过滤结果同样最新在前；受记录数/字节数/耗时预算限制，截断时页面会标注“已截断”及原因）；
- 按 `message_id` 精确/模糊查找（跨会话，受命中数/扫描量/耗时预算限制，点击命中项可定位到对应会话、日期与消息）；
- 附件：图片显示缩略图并可预览原图（Pillow 可用时在内存中生成缩略图，不改动原文件；Pillow 不可用时在大小上限内返回原图 base64），文件显示名称与大小并可下载；路径不存在或不可用时显示“文件不可用”占位，旧记录假路径但有远端 URL 时显示「远端媒体（未归档）」与可点击链接；不支持预览的类型提供元数据与下载；
- 事件记录通用展示：`archive_event` 显示 `kind/text/target_message_id/操作者/作者`，旧 `extra` 以普通 JSON 摘要展示，`raw_event` 在无 `archive_event` 的事件记录里显示 JSON 摘要——不含任何平台专属分支；
- 管理员「刷新群名」（POST `/message_archive/refresh_names`）：对历史群会话逐个从平台接口回填群名到 `scope_names.json`，取不到保留原样；
- 管理员「回填远端媒体」（POST `/message_archive/backfill_remote`）：把只有远端 URL、未入库的附件下载进归档并回写记录；
- 导出（仅 Dashboard 管理员）：单会话 + 单日，导出 JSONL 或 JSON 数组；单次上限 10 MB / 20000 条记录；导出顺序保持记录原始时间正序（旧→新），不随页面倒序改变；
- 只读：不修改 JSONL、不提供删除归档功能（清理由人工/保留工具负责）。

### 路由与鉴权

Dashboard 通过 `/api/v1/plugins/extensions/message_archive/<endpoint>` 转发到插件
注册的 Web API（读接口为 `GET`，刷新群名与回填远端媒体为 `POST`）：

| 路由 | 作用 | 鉴权 |
| --- | --- | --- |
| `GET /message_archive/stats` | 概览统计、采集开关、数据目录、迁移状态、按会话/天汇总（含 `size_guard` 与 `contract` 字段） | Dashboard 登录 |
| `GET /message_archive/sessions` | 会话列表（可读名、天数、消息/附件计数、日期列表） | Dashboard 登录 |
| `GET /message_archive/days?scope=` | 某会话按天汇总（消息/入出/附件计数，受预算限制） | Dashboard 登录 |
| `GET /message_archive/messages?scope=&day=&limit=&offset=&q=&start=&end=&sort=` | 消息分页（默认 `sort=desc` 最新在前，`sort=asc` 可选）；带 `q` 时为关键字过滤（单日或 `start`~`end` ≤ 31 天） | Dashboard 登录 |
| `GET /message_archive/find?q=&mode=auto|exact|fuzzy&scope=&limit=` | 按 `message_id` 查找（跨会话或指定会话），返回定位信息 `scope/day/ref` | Dashboard 登录 |
| `GET /message_archive/attachment?scope=&day=&ref=&idx=&inline=&thumb=` | 附件元数据；`inline=1` 时返回 base64 预览/缩略图 | Dashboard 登录 |
| `GET /message_archive/download?scope=&day=&ref=&idx=` | 附件原文件下载 | Dashboard 登录 |
| `GET /message_archive/export?scope=&day=&format=jsonl|json` | 导出单会话单日记录内容 | Dashboard 管理员 |
| `POST /message_archive/refresh_names` | 从平台接口回填历史群会话群名到 `scope_names.json` | Dashboard 管理员 |
| `POST /message_archive/backfill_remote` | 下载只有远端 URL 的附件入库并回写记录 | Dashboard 管理员 |

鉴权：读操作要求 Dashboard 已登录（`request.username` 非空）；导出、刷新群名与回填远端媒体
要求当前登录名等于 `dashboard.username`（单用户模型即管理员）。附件路径**只**从归档记录里按
`(scope, day, ref, idx)` 取出，请求参数不能传文件路径；`archive_path` 必须位于归档
`messages/` 或 `media/` 目录内，旧记录的 `path` 只接受记录中明确列出的绝对路径，
拒绝含 `..`、NUL、相对路径或不存在的路径。预览用 `ref` 是当天合法 JSON 记录的下标，
与 `/messages` 返回的 `ref` 一致。

### 附件字段兼容约定

- 附件优先使用 `attachments[i].archive_path`（归档绝对路径），旧记录没有该字段时回退 `attachments[i].path`；`archive_path` 存在但文件不可用时不会静默回退到旧路径，而是标记“文件不可用”；
- 文件大小优先用 `archive_size`（其次 `size`，文件存在时用实际 `stat` 大小），sha256 读取 `archive_sha256` 仅作展示/提示；
- 新字段若落在记录里会按普通 JSON 字段展示/保留在导出中。

## 平台中立约定

本插件平台中立，不 import、不引用任何具体平台适配器。适配器只负责投递事件并按通用约定
在 `raw_message["archive_event"]` 提供数据（`kind=recall`、`target_message_id`、操作者/
作者、提示文本等），不读取本插件目录，也不负责 AI 提示词；面向 AI 的撤回上下文提示由本
插件自己的 `on_llm_request` 钩子依据归档记录生成（见上文）。旧版本归档里残留的
`extra.golem_event` 数据仍可只读查看。

## 已知限制

- 只归档 AstrBot 事件里可见的消息与可读取的媒体文件；只有远端 URL 的媒体仅在开启 `media_fetch_remote_enabled` 且下载成功时入库（过期/受保护 URL、base64 内联数据不入库）。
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

覆盖：记录构造（标准链、附件提取（含 `Reply.chain`、Face、出站）、`raw_event` 深度/数量/
字符串/总长边界与凭据脱敏、不修改原对象、`archive_event` 校验限长、空链 raw-only 事件）、
媒体入库/去重/超限/失败隔离与字段契约（含远端 URL 下载入库与回填）、群名写入与
`scope_names.json` 原子更新/后台补存/刷新群名/坏 JSON 降级、查询 helper（含
`scope_names`/`scope_name`）、存储与 scope 编解码、旧消息副本迁移幂等/不覆盖/坏文件跳过、
一致性校验（坏行/缺失/大小/sha/越界/孤儿/临时）、保留策略（dry-run/apply/路径范围/
`retention_auto_dry_run`）、体积/磁盘护栏（超阈值告警、阈值关闭、磁盘读取失败不误报）、
跨插件读取契约（schema 版本标记、必需列缺失/类型不符、版本不匹配、无记录时安全通过）、
插件采集开关与失败隔离、命令输出；`test_web.py` 覆盖管理页后端（临时归档目录 + 合成数据）：
概览/会话/按天汇总（含 `size_guard`/`contract` 字段与旧 `extra.golem_event` 记录只读兼容）、
会话名优先级（最新记录群名 → `scope_names` 索引 → 私聊发送者名）与索引缺失/坏 JSON 回退、
默认倒序分页不重不漏与 `sort=asc`、过滤后倒序顺序、空日、关键字过滤与预算截断、
按 `message_id` 查找与命中上限、附件 `archive_path`/旧 `path` 回退、路径穿越/归档目录外拒绝、
图片缩略图不改原文件、导出格式与范围上限、未登录 401 / 非管理员导出 403 / 管理员导出成功、
路由注册与插件初始化；AI 工具逻辑（搜索/日期/发送者/分页/有界截断与
`truncated`/`scan_truncated`/`coverage` 标记、按 ID 获取完整记录与附件元数据、图片返回与降级、
跨会话隔离默认关闭/开启后可用、非法输入安全失败、损坏/缺文件降级），以及近期撤回事件提示
（摘要格式、TTL/条数/去重上限、跨午夜、会话隔离、无撤回/旧记录不注入、幂等追加与关闭工具
不注入）。测试数据全部为合成值（含远端媒体用本地临时 HTTP 服务）。

## 许可证

本项目以 GNU Affero General Public License v3.0（AGPL-3.0）发布，详见仓库根目录
[LICENSE](../../LICENSE)。项目总览与致谢见 [根目录 README](../../README.md) 和
[THIRD_PARTY.md](../../THIRD_PARTY.md)。
