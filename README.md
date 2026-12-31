# AstrBot 消息归档与长期记忆插件

本仓库包含两个配套的 [AstrBot](https://github.com/AstrBotDevs/AstrBot) 插件：

- **[`message_archive`](plugins/message_archive/README.md)**（0.4.5）：全量消息/事件、媒体文件与群名索引归档。
  监听所有入站事件（含非唤醒群消息、撤回/通知/拍一拍等空消息链事件）与机器人出站回复，
  按会话/天落盘为 JSONL，媒体按 sha256 去重归档（可配置下载只有远端 URL 的媒体入库）；
  向 AI 注册只读归档查询工具并在 LLM 请求中注入近期撤回事件上下文；附带体积/磁盘护栏、
  跨插件读取契约与只读 Dashboard 管理页。不调用 LLM、不做摘要。
- **[`memory_person`](plugins/memory_person/README.md)**（0.10.3）：长期记忆。读取 `message_archive`
  的归档目录，每天离线抽取事实、合并实体档案、去重、关系边与证据复核（`corrected` 自动采纳
  修正正文并保留 revision 可回滚；person 实体保持单强 key 不变量，避免跨账号混合；实体上限
  只约束活跃实体（归档/合并墓碑不占名额），写后增量更新缓存并跳过已迁移旧 scope 目录的
  重复读取）；运行时 scope 默认使用与 UMO 解耦的稳定逻辑键（`scope_mode=canonical`）；
  提供按会话隔离的 `memory_search` / `memory_open` 工具、Dashboard 管理页与记忆星系
  （深空版界面、概览/聚焦/聚类折叠/节点列表、人物轨道与记忆点分页、2D/3D 连续时间线播放、
  社区分区视图）。

> **隐私与数据提示（重要）**
>
> - `message_archive` 会把**所有群聊/私聊消息和本地可读的媒体文件以明文**保存在 AstrBot 的
>   `plugin_data` 目录下（采集时可能下载消息里只有远端 URL 的媒体入库，可在配置中关闭）；
>   默认**永久保留**，不会自动删除。请自行限制目录权限、做好备份与清理。
> - `memory_person` 的每日摘要会把当天消息发送给**你配置的 LLM provider**；摘要结果与记忆库
>   同样以明文 markdown 存在本地。
> - 归档与记忆数据默认位于 `AstrBot/data/plugin_data/message_archive/` 与
>   `AstrBot/data/plugin_data/memory_person/`（可用插件配置的 `data_dir` 覆盖）。请勿把
>   这些数据目录提交到任何代码仓库；仓库的 `.gitignore` 已忽略常见数据/缓存路径。
> - 两个插件默认不联网（除调用你配置的 LLM 与加载本地页面资源外），不存密钥、不上传数据。

## 功能概览

### message_archive

- 全量入站事件/出站回复归档为按天 JSONL；保留文本、发送者、消息 ID、@ 状态、组件类型、
  群名、附件元数据，以及有界脱敏的通用 `raw_event` 与平台中立的 `archive_event`
  （撤回/通知/拍一拍等事件元数据；适配器可按通用约定填充）。
- 媒体（图片/语音/视频/文件）按内容 sha256 去重复制到 `media/`，记录 `archive_path`、
  `archive_sha256`、`archive_size`；可选下载只有远端 URL 的媒体入库（`media_fetch_remote_enabled`），
  并支持旧记录远端媒体回填。
- 维护 `scope_names.json` 群名索引：采集时记录群名、后台从平台接口补存，管理页/管理命令可刷新群名；
  支持旧 `memory_person` 消息副本的幂等迁移。
- AI 归档查询工具（`archive_search_messages` / `archive_get_message` / `archive_recent_messages`，
  默认只查当前会话、可按配置允许跨会话；图片可按消息 ID 返回）；在 LLM 请求中注入近期撤回事件
  上下文（有界、会话隔离、30 分钟 TTL）。
- 体积/磁盘占用护栏（超阈值只告警不删除）、跨插件只读读取契约（启动写 `schema.json` 版本标记，
  校验必需列）、增量统计缓存、一致性校验、可选保留策略清理（默认永久保留，支持自动清理只干跑）
  与只读 Dashboard 管理页。
- 管理命令：`/archive_status`、`/archive_check`、`/archive_prune [天数] [--apply]`。

### memory_person

- `memory_search`、`memory_open`（别名 `memory_get`）只读 LLM 工具；scope 由当前事件解析，
  跨会话严格隔离，模型不能自行指定 scope。
- 每日摘要（默认 04:00，可配置）：抽取原子事实 → 实体消解 → 合并档案 → 去重 → 写记忆点 →
  关系边 → 证据复核；`corrected`（正文与证据矛盾）自动采纳修正正文并保留修订可回滚；
  合并/去重前自动备份，可用 `/memory_undo` 撤销。person 实体只认 `subject_id` 为强 key、
  别名不带他人 wxid，挂档与写入/合并都会清洗 keys/aliases，避免同一人物被错误混合。
- 稳定逻辑 scope（默认 `scope_mode=canonical`）：群聊为 `<platform_id>:group:<群号>`、私聊为
  `<platform_id>:private:<用户ID>`，与 AstrBot `unique_session` 下的 UMO 变化解耦；旧 UMO
  数据按逻辑会话等价回退读取并幂等迁移，设 `scope_mode=umo` 可完全沿用旧行为。
- 实体档案上限只约束活跃实体（归档/合并墓碑不占名额）；写操作增量更新条目缓存，完整迁移的
  旧 scope 目录按内容指纹跳过重复读取，旧目录变化自动回退完整合并读取。
- 检索打分与提示词引导参考作者本人项目 `wx-bot`；默认只提供工具与系统提示引导，不注入条目，
  可通过 `inject_count` / `inject_budget_chars` 开启受限注入。
- Dashboard 管理页：scope 开关、搜索、筛选/分页、正文编辑、归档/恢复、永久删除、修订回滚、
  合并、复核；展开条目可查看关联星盘并「在星系中定位」；前端性能优化与页内对话框/提示
  （不依赖原生弹窗）；预览服务写操作使用隔离的持久化覆盖层（带 TTL，不污染只读快照）。
- 记忆星系：three.js + 3d-force-graph 本地 vendor（另含独立 Canvas 2D 视图），支持
  星系/聚焦/时间线/健康视图、默认概览与完整图谱切换、1/2 跳聚焦、聚类折叠、节点列表与
  社区分区布局；顶部筛选/工具条默认折叠并记忆状态，参与者 chip 可定位对应人物档案，
  2D 时间线采用连续时间带与自适应日期轴；2D/3D 均支持人物轨道、记忆点分页与连续时间线
  播放，手机上点选密集轨道时星点本体优先于重叠文字；scope 标签优先使用 `message_archive`
  的 `scope_names.json` 群名。
- 旧版 markdown 记忆库导入器（含批量会话映射工具）。
- 管理命令：`/memory_digest [YYYY-MM-DD] [--force]`、`/memory_undo`。

## 架构：两个插件通过文件目录耦合

两者**刻意不做跨插件 import**，而是通过稳定的归档目录与 JSONL/JSON 字段约定协作，建议配套安装。
`memory_person` 0.5.x 已不再采集消息，所有消息与媒体由 `message_archive` 写入。

### 数据布局

`message_archive` 数据目录（记为 `<archive_data>`，默认
`AstrBot/data/plugin_data/message_archive/`，可由其配置 `data_dir` 覆盖）：

```text
<archive_data>/messages/<hex(scope)>/<YYYY-MM-DD>.jsonl   # 消息记录（只读契约）
<archive_data>/media/<sha 前两位>/<sha256><ext>           # 媒体文件（内容寻址）
<archive_data>/scope_names.json                           # scope → 群名索引
<archive_data>/schema.json                                # 跨插件读取契约版本标记
```

- `scope` 是 AstrBot 的 `unified_msg_origin`（`platform:message_type:session_id`），目录名是
  UTF-8 hex；日期按宿主本地时区的自然日切分。
- 消息每行一条 JSON，字段包含 `at`、`ts`、`day`、`scope`、`sender_id`、`sender_name`、
  `message_id`、`text`、`direction`、`at_bot`、`types`，以及 `attachments`、可选 `group_name`、
  `raw_event`、`archive_event`（旧记录可能带 `extra`）。完整字段契约见
  [`plugins/message_archive/README.md`](plugins/message_archive/README.md)。
- `attachments[i].archive_path` 是归档内媒体的绝对路径；旧记录没有该字段或为空串时，
  读取方回退组件原 `path`（仅兼容，不保证仍存在）。
- `scope_names.json` 为 `scope -> {"name": "...", "updated_at": "..."}`；索引缺失/坏 JSON 时
  读取方回退“群 <短id>”/私聊短 id。
- `schema.json` 由 `message_archive` 在启动时原子写出/确认（`schema_version` 与必需字段列表）；
  读取方可据此判断归档格式版本，格式不兼容时 `/archive_status` 与管理页会给出明确告警。
- `message_archive` 不再代管 `forward_records` 转发索引目录，也不再读写其它插件的数据目录。

### memory_person 的目录解析与覆盖

1. 归档数据根目录 `<archive_data>`：默认由 `StarTools.get_data_dir("message_archive")` 推导，
   并跟随 `message_archive` 配置中的 `data_dir` 覆盖（读取
   `AstrBot/data/config/message_archive_config.json`，相对路径相对其插件数据目录）。
   编程调用 `load_settings(..., archive_data_dir=...)` 或管理接口的 `archive_data_dir`
   参数可显式覆盖。
2. 消息目录：显式配置 `memory_person.messages_dir` 时**只读该目录、不回退**；留空时读取
   `<archive_data>/messages`。
3. 归档读不到时的旧目录回退（逐天回退）：
   `<memory_person data_dir>/messages`、`<plugin_data>/memory/messages`、
   `<plugin_data>/messages`。旧消息由 `message_archive` 启动时幂等迁移，即使尚未迁移或启动
   顺序不同，`memory_person` 也能读到历史记录。
4. 群名索引读取 `<archive_data>/scope_names.json`（显式 `archive_data_dir` 优先），不写该文件。

### 兼容版本表

| `memory_person` | `message_archive` | 说明 |
| --- | --- | --- |
| 0.10.3 | 0.4.5 | 当前配套版本：实体上限只约束活跃实体（归档/墓碑不占名额）+ 写后增量缓存 + 已迁移旧 scope 目录跳过重复读取；接口、配置与数据格式不变 |
| 0.10.1 | 0.4.5 | 深空管理页与记忆星系（人物轨道/分页/时间线播放）+ 每日提取防混合加固（person 单强 key 不变量）；接口、配置与数据格式不变 |
| 0.9.0 | 0.4.5 | 稳定逻辑 scope（`scope_mode=canonical`）、预览写操作持久化、后端/前端优化；读取 `messages/`、媒体 `archive_path`、`scope_names.json`；兼容 `raw_event` / `archive_event` 与旧记录 |
| 0.8.0 | 0.4.4 | 稳定逻辑 scope 与 `message_archive` 远端媒体/群名/AI 工具/护栏/读取契约；不含 0.9.0 的后端优化与预览持久化 |
| 0.7.0 | 0.2.1 | 星系交互优化与 2D 连续时间带（不含稳定逻辑 scope） |
| 0.6.0 | 0.2.1 | 同上（不含星系交互优化与 2D 连续时间带） |
| 0.5.3 | 0.2.1 | 同上（不含星系降噪与复核自动采纳修正） |
| 0.5.0–0.5.2 | 0.2.0 | 消息采集已迁到 `message_archive`；无 `group_name` / `scope_names.json` 时回退短 id |
| ≤0.4.x | — | 旧版 `memory_person` 自带消息采集；升级后由 `message_archive` 迁移旧消息副本 |

## 安装

要求：**AstrBot >=4.30,<5**（已在 4.30.4 上验证）；Python 3.11+。运行时不依赖额外第三方 Python 包
（仅使用标准库与 AstrBot 公开 API）。

方式一：复制目录

```text
AstrBot/data/plugins/
├── memory_person/      # 复制本仓库 plugins/memory_person
└── message_archive/    # 复制本仓库 plugins/message_archive
```

方式二：上传 zip（可用 `python tools/build_release_zips.py` 生成到 `dist/`）
在 AstrBot WebUI「插件」页上传两个插件 zip，然后重载。

启用步骤：

1. 重启 AstrBot，或在 WebUI「插件」页重载插件。
2. 确认 AstrBot 配置 `data/cmd_config.json` 的 `plugin_set` 允许这两个插件生效：
   `["*"]`（AstrBot 默认，表示使用所有可用插件）即可；若使用白名单，加入
   `"memory_person"` 与 `"message_archive"`。
3. 在 WebUI 打开两个插件的配置页按需调整参数（`message_archive` 默认即开启采集与媒体归档；
   `memory_person` 默认启用每日摘要，摘要模型可填 `digest_provider_id`，留空按宿主默认解析）。
4. 首次使用时，为非 `legacy:` 的已有记忆会话自动开启摘要；新出现的会话默认不摘要，
   需在记忆管理页或 `scope_enabled` 中开启。运行时 scope 默认使用稳定逻辑键
   （`scope_mode=canonical`），旧 UMO 记忆会自动等价匹配并幂等迁移。

配置项完整列表见各插件 README：
[`memory_person` 配置](plugins/memory_person/README.md#配置项) /
[`message_archive` 配置](plugins/message_archive/README.md#安装与配置)。

## 页面与使用

- **消息归档管理页**（`message_archive` 插件页「消息归档」）：概览统计（含体积/磁盘护栏与
  跨插件读取契约状态）、会话列表（优先显示群名索引）、按天浏览（默认最新在前）、全文过滤、
  按消息 ID 查找、附件预览/下载（远端媒体未入库时显示占位与链接）、事件记录通用展示、
  单日导出（管理员），以及管理员「刷新群名」与「回填远端媒体」。
- **记忆管理页**（`memory_person` 插件页「记忆」）：scope 列表与开关（兼容稳定逻辑键与旧 UMO）、
  搜索、筛选/分页、条目正文编辑、归档/恢复、永久删除、修订回滚、合并与复核；展开条目可查看
  关联星盘并「在星系中定位」。
- **记忆星系**（记忆管理页右上角「打开记忆星系」）：3D 力导向图与独立 2D Canvas 视图展示会话、
  类型、实体与记忆点，默认概览并按需加载完整图谱；支持搜索、类型过滤、1/2 跳聚焦、聚类折叠、
  节点列表、自由/社区分区布局、时间线/健康视图、节点详情抽屉与审核队列；人物聚焦后可在轨道上
  分页查看记忆，时间线支持连续播放、暂停与拖动进度（2D 沿横轴、3D 沿 Z 轴展示日期）；
  管理页可「在星系中定位」到指定条目。scope 名称优先显示归档群名索引中的真实群名（旧会话/缺失索引回退短 id）。
  页面资源完全本地化（`assets/vendor/`），不依赖公网；确认/输入使用页内对话框。
- 以上页面以 AstrBot Dashboard 登录态鉴权；写操作仅 Dashboard 管理员（当前登录名等于
  `dashboard.username`）。

## 测试与 CI

在仓库根目录运行（需要 `pytest`；可选安装 AstrBot 源码以启用插件加载相关用例）：

```powershell
# 无 AstrBot 源码：插件加载相关用例自动跳过
python -m pytest plugins/memory_person/tests plugins/message_archive/tests -q

# 指定 AstrBot 源码目录（4.30.4 已验证）
$env:ASTRBOT_SOURCE_ROOT = "C:\path\to\AstrBot"
python -m pytest plugins/memory_person/tests plugins/message_archive/tests -q
```

也可分别执行 `pytest plugins/memory_person/tests` 与 `pytest plugins/message_archive/tests`。
`plugins/memory_person/tests` 另含两套可选的浏览器交互回归（需 Node.js、Playwright 与本机
Chromium），使用合成数据，用法见 [`plugins/memory_person/README.md`](plugins/memory_person/README.md#测试)。
测试数据全部为合成值（如 `123@chatroom`、`wxid_sender`、`example.invalid`），不包含真实账号、
群号、昵称或消息。

泄露扫描：

```powershell
python tools/check_no_leaks.py --all
```

CI（[`.github/workflows/ci.yml`](.github/workflows/ci.yml)）使用公开 GitHub Actions 在
Python 3.11 / 3.12 上运行两套 pytest 与泄露扫描，不依赖任何私有资源。

## 已知限制

- **耦合**：两个插件通过文件目录/字段契约协作，版本不匹配或手动改动归档格式可能导致读取失败；
  当前配套版本为 `memory_person 0.10.3` ↔ `message_archive 0.4.5`。
- **平台版本**：仅支持 AstrBot `>=4.30,<5`，并依赖其插件页 Web API、事件钩子与 LLM 工具接口。
- **星系的前端依赖**：记忆星系依赖仓库内 vendor 的 three.js / 3d-force-graph（约 1.4 MB），
  不联网加载 CDN；全量大图（数千节点）建议使用默认概览，避免一次拉取完整图谱。
- **明文与保留**：归档与记忆默认明文、永久保留；保留策略默认只演练，需显式 `--apply` 才删除。
- **LLM 成本与隐私**：每日摘要会按天把消息发送给你配置的 LLM provider；不做向量检索/embedding。
- **不处理 AstrBot 内置 `platform_message_history`**；跨平台/旧会话映射需人工配置 `scope_map`。

## 许可证与致谢

- 本项目以 **GNU AGPL-3.0** 发布，全文见 [LICENSE](LICENSE)。
- 第三方组件与许可证（three.js、3d-force-graph 等）见 [THIRD_PARTY.md](THIRD_PARTY.md)。
- 感谢 [AstrBot](https://github.com/AstrBotDevs/AstrBot) 提供插件平台。
- `memory_person` 的部分交互设计、提示词与评分常量移植自作者本人的私有项目 `wx-bot`。
- 记忆星系的交互思路受 3d-memory-sea（MIT）与 LivingMemory 启发；本仓库不包含其代码或资源。
