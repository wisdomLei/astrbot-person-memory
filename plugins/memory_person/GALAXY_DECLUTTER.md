# 记忆星系页降噪与浏览改造（P0 + P1 + P2）

本文记录 `memory_person` 记忆星系页的降噪与浏览改造设计。改动范围仅限
`plugins/memory_person/`；前端保持原生 JS 与现有 vendored `three` / `3d-force-graph`，
未引入新依赖或构建链；页面交互统一使用页内对话框/提示，不依赖 `window.alert/confirm/prompt`。

## 后端改动与兼容性

- 节点新增字段：`degree`（连接度）、`importance`（综合权重，随图层级与记忆点/关系/置信度等变化）、
  `community`、`communityLabel`。
- 边新增字段：`weight`（`layer` / `relation` / `mention` / `loose` 分别计算；归档边权重减半）。
- 顶层新增 `clusters`：按显式关系 + 非热词共享标签（2..40 个实体）并查集聚类；≥4 实体的连通块
  独立成簇，小连通块按类型按权重每 12 个合桶；记忆点通过 `entityId` 继承所属簇，未挂靠为
  `c|<type>|unlinked`。
- `overview_graph(graph, limit)`：保留全部 root/type hub，约 55% 预算给 L2 实体、其余给 L3
  记忆点，按 `(type, community)` 均衡轮流选取高权重节点，并只保留两端都在选中集合内的边；
  响应增加 `overview` 元数据（`active`、`limit`、`totalNodes`、`visibleNodes`、`collapsedNodes`、
  `totalEdges`、`visibleEdges`、`collapsedByType`、`collapsedByCommunity`、`clusters`
  隐藏/可见计数）。`limit` 限制在 24..5000，默认 600。
- `admin.graph_payload(..., overview=False, limit=None)` 新增可选参数；`main.py` 的 `api_graph`
  解析 query `overview` 与 `limit`。未传参数时返回结构与旧版兼容（仅新增字段，旧字段全部保留）。

## 前端改动要点

### P0 降噪

1. **边裁剪**：每个节点只保留最强 top-K（默认 `edgeK=6`）且两端都接受的边，并有最低权重阈值
   `edgeThreshold=0.15`；远景/聚焦/选中/搜索时只强调或只绘制相关边；交给力导向布局的 link
   也是裁剪后的边集合，切换边策略时重新热启动模拟并保持节点位置稳定。工具条支持“智能边 /
   全部边 / 隐藏关系边”。
2. **标签防重叠与分级**：优先级为 hover > selected > 悬停/选中边端点 > 搜索命中 > hover 邻居 >
   root/type > 普通节点（按权重/连接度）> 簇标签；使用约 `104×16px` 网格占用区间避让，标签预算
   随相机距离缩放（`72 * 840/camDist` 并 clamp 10..96，远景 LOD 再减半）；太远太小的节点不标；
   簇标签仅在成员 ≥6 时显示且样式淡于普通标签。
3. **点大小/亮度 LOD**：L2/L3 基础大小随 `importance` 变化
   （`2.3+2.4*sqrt(imp/max)` / `5.0+3.6*sqrt(imp/max)`）；按节点距相机 `<560` / `>1450` 分为
   near/mid/far，远处用 dim 材质并缩小，近处略放大加亮；仅选中/悬停/搜索/聚焦子图高亮，其余按
   状态变暗或 ghost；悬停有短气泡（节点/边/团簇均支持）。
4. **工具条**：底部提供只看近期（全部 / 最近 7 天 / 最近 30 天）、边显示策略、标签开关、
   布局模式、聚类折叠、聚焦跳数（1/2/全图）、节点列表、退出聚焦等控件；保留类型筛选、搜索、
   时间线、健康视图、视图切换与主题切换；右下角显示可见节点/总节点、可见边/总边。
5. **详情抽屉**：高度贴合内容而不是拉满视口；内容超出时抽屉内部滚动，头部保持固定。

### P1 浏览

6. **默认概览模式**：`loadScope` 默认请求 `overview=1&limit=600`；顶部显示“当前为概览，已折叠 X
   个节点”，点击“加载完整图谱”先走页内确认对话框，再显示加载状态与计时，完成后提示耗时并可切回
   概览；概览/完整图谱分别缓存（`${scope}|${mode}`），`trimToMaxPoints` 默认兜底 5000 节点并可在
   URL 用 `maxPoints` 调整。
7. **聚焦子图**：点击节点、搜索回车、深链定位或 `setFocusHops` 后，仅突出中心节点的 N 跳邻域
   （默认 1 跳，可切 2 跳/全图），其余节点很淡或隐藏、无关边隐藏；空白点击 / Esc / “退出聚焦”
   按钮均可退出；不可达节点使用 `UNREACHABLE_HOP` 处理避免误亮。
8. **聚类折叠**：工具条“聚类折叠”可选“不折叠 / 按聚类折叠 / 按类型折叠”；每个簇是带计数标签的
   半透明球体/光晕，默认只显示 `HUB_NODE_LIMIT=14` 个枢纽节点（按权重/连接度取）及 root/type
   节点；搜索命中节点会临时显示；点击团簇球体（或通过节点列表/深链定位到簇内节点）会展开该簇成员
   并保留簇内边，再次点击收起；簇折叠仅在“星系”视图生效，聚焦/时间线/健康视图自动保持原样。
9. **节点列表与管理页定位**：新增节点列表弹窗（搜索、按权重/连接度/名称排序、显示前 300 个、
   点击直接定位/聚焦并自动展开所属簇）；管理页列表项和详情区增加“在星系中定位”链接，用
   `galaxyHref(scope, entryId)` 经 `URLSearchParams` 转义生成
   `galaxy.html?scope=<scope>&focus=<entry_id>`；星系页读取 `focus` 参数，先按 ID 解析（兼容裸 ID
   自动补 `e|scope|id` / `p|scope|id` / `t|scope|id`），概览中找不到时自动加载完整图谱后再定位。
10. **性能**：全量大图时力导向只接收裁剪后的边；概览默认 600 节点；标签选择结果按相机距离/
    交互状态节流缓存；LOD 与簇球位置定期更新；`pagehide` / `beforeunload` 调用 `cleanupGalaxy`
    释放材质、团簇对象与动画帧；保留 scope 切换、类型筛选、时间线、健康审核队列、编辑/合并/
    复核队列等原有行为。

## P2：真 2D 视图与社区分区布局

### 1. 真 2D 视图（独立 Canvas 渲染器）

- 2D 不是把 3D 投影压平：`galaxy.html` 新增 `#graph2d` / `#graph2dCanvas`，`memory-galaxy.js`
  使用 `getContext("2d")` 独立绘制节点、边、团簇框、时间轴与分区；2D 模式下不创建
  `ForceGraph3D` / WebGL renderer（`window.__GALAXY__.stats().webgl === false`，
  `stats().camera === null`）。
- **确定性平面力导向布局**：自由布局按类型扇区与 hash 生成确定性锚点（root/type hub/L2/L3 分层），
  配合空间网格近似斥力、碰撞避免、裁剪后的连边弹簧和锚点重力；单次布局由固定 alpha 衰减迭代
  收敛，不依赖随机数，重复切入 2D 或重载同一数据得到一致布局。
- **交互**：Canvas 支持拖拽平移、滚轮缩放、双指捏合缩放（指针捕获）；区分点击与拖动，点击走
  2D 候选拾取（节点 → 团簇 → 边），重叠时复用页内 `pickMenu`；支持悬浮高亮、气泡提示、点击空白
  清空选择。
- **浏览能力**：2D 下复用边裁剪策略（`edgePolicy` / `linkVisibleFor`）、标签网格避让
  （`selectLabels2D` / `updateLabels2D`，按缩放预算与优先级）、类型筛选、近期时间过滤（7/30 天）、
  搜索、节点列表、健康视图、时间线滑杆；聚类折叠在 2D 中绘制带计数的虚线团簇圆并支持点击展开/
  收起；聚焦子图在 2D 中按 1/2 跳做径向环布局；时间线在 2D 中沿水平时间轴铺开并绘制日期刻度。
- **3D/2D 懒初始化与资源释放**：`ensure3DGraph()` 仅在需要 3D 时构建 `ForceGraph3D`、材质与几何；
  切到 2D 时 `dispose3DResources()` 调用 `graph._destructor()`、`renderer.forceContextLoss()`、
  `renderer.dispose()`，释放 3D 材质/几何/贴图、轴线、团簇对象与分区对象，并清空 `#graph` DOM；
  切回 3D 时按需重建并重新灌入当前 scope 数据，保持 `scope`、`selectedId`、`selectedEdge`、查询、
  类型过滤、聚类展开状态、概览/全量模式与布局模式。
- **兼容性**：`applyVisuals` 在无 3D 对象时仍先计算 `n.__vis`，2D 绘制直接复用可见性/高亮语义；
  聚焦、时间线、聚类折叠、健康视图、主题切换、窗口缩放均按 2D/3D 分支处理。

### 2. 社区分区布局（时段分区已移除）

- 工具条 `layoutSelect` 提供 `自由布局`（`force`）/ `社区分区`（`community`）两种布局；支持 URL
  `?layout=force|community` 与 localStorage 持久化；旧的 `?layout=time` 与已保存的 `time` 偏好会
  安全回退到 `community`；切换后页内 toast 提示并重新布局。
- **确定性分区**：`community` 按节点 `community` 分组（按 key 排序保证稳定），生成规则网格区域
  （`cols=ceil(sqrt(N))`，末行居中），每个区域有固定中心、边界、淡色与计数，不依赖力导向随机散布。
- **节点约束**：区域内节点按 id 排序后用确定性向日葵排布生成目标点；2D 对分区节点施加强目标引力
  （并做区域边界夹紧），3D 提高目标重力系数并通过 `galaxyForce` 做区域边界夹紧，节点不会随机
  游走出分区。
- **视觉**：2D 用 Canvas 绘制分区淡色填充（alpha 约 0.075）与虚线边界；3D 在场景中创建
  `PlaneGeometry` 半透明平面与 `LineLoop` 边界线（`partitionGroup`），2D/3D 都生成分区中心标签
  （`className: "region"`、`.g-label.region` 样式），分区标签始终显示并占据标签网格让普通节点标签
  避让；3D 分区布局切换为抬高相机视角，保证网格完整入镜。
- **兼容性**：概览/全量与聚类折叠下分区仍按当前 scope 数据确定性重建；聚焦子图保持径向跳数布局
  并隐藏分区覆盖层，返回星系视图后恢复；时间线保持自身时间轴；2D/3D 切换保持当前布局模式并重算
  对应目标/场景对象；主题切换时 3D 分区材质同步重建。

### 3. 本地预览工具 `tools/preview_galaxy.py`

- 默认不传参数时在内存中生成 5 个合成 scope（主 scope 约 4500 节点 / 27000 边 / 多类型 /
  多社区 / 最近 60+ 天），不连接 AstrBot、不读写真实数据；默认监听 `127.0.0.1:8790`，
  支持 `--host` / `--port` / `--no-warm`。
- `--snapshot <快照根目录>` 与 `--data-dir <memory_person 数据目录>`（互斥）只读加载快照中的
  scope：`MemoryStore.scopes()` 解码目录名并读取条目，群名通过
  `memory.admin.read_archive_scope_names` 与 `memory.admin.scope_label` 解析，图谱与概览沿用
  `build_graph` / `overview_graph`，条目列表/详情/修订沿用现有预览接口。
- **只读写保护**：快照模式下所有写操作（`edit` / `archive` / `delete` / `restore` / `merge` /
  `review` / `link` / `scope` 启停）只在内存中模拟，响应带 `ok: true, readOnly: true, message`；
  不允许新增 scope；不调用任何 `MemoryStore` 写方法，不写入快照目录。
- `GET /api/preview/options`（别名 `/api/preview/presets`）返回可用模式 `3d`/`2d`、布局
  `force`/`community`、查询参数说明、预置 URL 列表与主数据集摘要；`GET /api/preview/health`
  返回 `modes`、`layouts` 以及 `mode`、`readOnly`、`mainScope`、`mainEntries`、`mainNodes` /
  `mainEdges` 与 `scopeList`。
- Mock API 覆盖与真实插件一致的 `/api/v1/plugins/extensions/memory_person/` 路径：
  `api/memory/graph`（catalog / 全量 / overview+limit）、`scopes`、`scope`、`entries`、`entry`、
  `revisions`、`memory/edit|archive|delete|restore|merge|review|link`；鉴权直接放行。

## 验收修订：移除时段分区 + 社区命名阈值 ≥5

- **移除时段分区布局**：前端布局下拉只保留 `force`（自由布局）/ `community`（社区分区），移除
  `layoutSelect` 的 `time` 选项、2D/3D 时段分区目标与渲染、时段分区签名参数、
  `/api/preview/options` 的 `time` 布局与预置 URL、`/api/preview/health` 的 `time` 能力与启动
  日志中的时段分区地址；保留右上角独立“时间线”视图（`timeline` tab 与 `timelinePanel`）。旧的
  `?layout=time` 或 localStorage 中已保存的 `time` 偏好安全回退到 `community`。
- **社区命名阈值**：`memory/graph.py` 的 `pick_label` 仅在组内出现次数 ≥
  `COMMUNITY_LABEL_MIN_COUNT`（5）的非热词标签中命名（次数最多优先，并列按字母序）；不足 5 次的
  标签不再用于命名，回退为类型分组名 `类型组{index}`（正式社区与 12 个以内的小档案兜底分桶一致）。
  未归档零散记忆点保持 `类型 · 未归档`；同名展示去重逻辑（追加 ` · {index}`）保持不变。

## 已知限制与浏览建议

- 未在真实微信数据或线上 AstrBot 宿主中运行浏览器自动化回归；视觉效果（标签密度、LOD 亮度、
  团簇球大小）建议在预览页按主观感受再微调。
- 预览服务的编辑/归档/删除只改内存数据，重启服务后合成数据会恢复；未实现可选的 `?demo=before`
  对比模式。
- 聚类折叠只在“星系”视图生效，避免影响时间线/健康审核/聚焦视图的既有语义。
- 概览与完整图谱载荷在完整模式下可能达到约 10MB（数千节点 / 数万边），生产环境建议默认使用
  概览，只有用户明确点击“加载完整图谱”时才拉取全量。
- 2D 渲染为纯 Canvas 2D：全量大图时依赖动画帧收敛模拟并在模拟阶段重绘边，帧率可能偏低；超大
  规模数据仍建议默认概览。
- 2D 模式下页面仍会由 `galaxy.html` 的静态 `<script>` 标签加载 vendored three / 3d-force-graph
  脚本文件，但不会创建 WebGL renderer、场景或 Canvas 上下文；如需进一步减少首屏脚本体积，可在
  后续改为按需动态加载脚本。

---

## 0.7.0 星系页交互优化与 2D 连续时间带

改动范围仅 `plugins/memory_person/views/memory/` 前端资源、对应静态测试与文档；未改后端。

### 1. L3「参与者」chip 定位人物档案

- 解析参与者末尾括号中的强标识（`wxid_` 前缀或 `@chatroom` / `@openim` / `@app` 后缀），
  兼容全角/半角括号与昵称内已有括号。
- 匹配顺序：L2 `keys`（及 `aliases` 中的强 key）→ `person` 档案的 `name` 精确匹配 →
  `aliases` 精确匹配；昵称比较做 NFKC / 空白归一化。
- 匹配到的 chip 渲染为可点按钮，点击定位并打开该 L2 抽屉；概览未包含目标且仍可能有折叠节点时
  先 `loadFullGraph({ auto: true })`，再等待重绘后重新匹配；聚类折叠由 `selectNode` 内的
  `expandClusterOfNode` 展开；类型筛选、近期过滤、时间线时间过滤隐藏目标时临时放开并提示；
  聚焦视图下同样打开抽屉。
- 找不到档案时渲染置灰不可点条目（概览且可能被折叠时为虚线 `pending` 按钮，点击加载完整图谱
  后再判定），带 `title` 说明；未使用 `window.alert/confirm/prompt`。

### 2. 顶部筛选/工具条默认折叠

- `.top-actions` 新增 `#toolsToggleBtn` 折叠按钮（`aria-expanded` + `aria-controls` + title），
  默认收起 `.subbar` 与 `#overviewBar`，保留 topbar 的视图 tab、搜索、2D/3D、刷新、主题等。
- 折叠状态存入 `localStorage`（`TOOLS_KEY`，沿用 `readStore/writeStore` 的 `wxbot-galaxy-*`
  惯例）；收起时按钮显示概览/完整图谱徽标（`#toolsBadge`），加载中显示 `…`。
- topbar 新增 `#focusExitTopBtn`：折叠且处于聚焦/子图状态时显示，保证收起后仍能退出聚焦。
- 切换折叠状态调用 `syncChromeHeight()`，抽屉/队列的 `--chrome-top` 同步上移；窄屏下
  top-actions 自动换行、搜索独占一行，避免横向溢出。

### 3. 2D 拾取与连续时间带

- **2D 拾取**：
  - `pickRadius2D` 自适应命中半径（L3 最小 11px / 时间线 15px，L2 12/16px，hover +2px，
    触摸/笔 +5px）；`snapRadius2D` 最近节点吸附（非时间线 27px、时间线 34px）。
  - 直接命中外做最近节点吸附；`handle2DClick` 在最近节点明显更近
    （`second.dist > nearest.dist * 1.35`、`nearest <= 3px` 或仅一个候选）时直接选中，
    否则弹出候选菜单且最近项置顶。
  - 可见标签矩形参与 canvas 命中（保持 `#labels { pointer-events: none }`），命中结果标记
    `viaLabel`，hover 同样生效。
  - 点击判定优先使用 pointerdown 的本地坐标，失败时回退 pointerup；拖动阈值鼠标 5px、
    触摸/笔 9px。
  - 时间线 2D 的 `clearSelection` 不再重置相机，点空白只清选中/关闭抽屉与提示、保留相机；
    3D 时间线相机行为不变。
  - 时间线标签降密度（预算上限 24，L3 最小表观字号 3.0 且缩放 `< 0.5` 时不标普通 L3）；
    `nodeScreenRadius2D` 为时间线 L3 提供最小 2.2px 屏幕半径，绘制与拾取使用同一半径。
- **2D 聚焦参考圆环（0.6.1 合入）**：`updateFocusGuide` 在 2D 下通过 `worldToScreen2D(0, 0)`
  定位参考圆环和圆心并随 `cam.scale` 更新尺寸，`update2DFrame` 重绘时同步，覆盖拖动、缩放与
  相机动画；2D 聚焦布局与参考圆环共用 `FOCUS_RING_RADII_2D(92/196)`。
- **时间线连续时间带布局**：
  - `setup2DTimelineLayout` 按天分桶后把各天连续铺在同一条 x 时间带上（无矩形背景、无块间
    空白）；每天宽度按 `DAY_BASE + sqrt(count) * DAY_K` 自适应并设上限，再按 `BAND_ASPECT`
    （7:1）做整体 `widthFactor` 归一化：稠密日期获得更多空间、稀疏日期保持窄带，日期很多时
    一起收窄，避免大块孤岛、大片空白或细长条带。
  - 同一天的点按时间与 id 排序后均分到当天的时间槽，并叠加确定性 x 抖动
    （`hash(node.id + "|2tx")`），同一时间戳不再挤成一条竖线；y 方向在固定高度时间带内用
    黄金比例低差异序列（`GOLDEN`）加按天相位均匀散布，避免条带/空洞。
  - 用空间哈希网格做轻量碰撞松弛（`collide`，4 轮 L3 + 3 轮合并），把重叠点推开并夹紧在
    各自日期切片与时间带内；L2 档案放在子 L3 质心附近并做确定性径向偏移，再与 L3/其他 L2
    一起参与碰撞避让；无子点的 L2 按日期落入对应切片。L1 类型节点与 L0 root 仍位于时间带
    上方一行/顶部。
  - 绘制改为连续日期轴：一条基线 + 每天中心刻度，标签按屏幕间距（`minGap`）自适应抽稀、
    宽度足够时显示完整日期否则 `MM-DD`；无矩形块填充/描边。时间滑杆/播放只过滤显示，
    不重排坐标；初始相机按全部节点包围盒自适应缩放并居中，可继续平移缩放。
  - 3D 视图布局与交互行为不变；`linkVisibleFor` / `isBaseBlocked` / `timelineVisibility`
    语义未改。
---

# 预览写操作持久化（草稿覆盖层）

针对「未做项与剩余风险」中“预览服务的编辑/归档/删除只改内存数据，重启服务后合成数据会恢复”的问题：

- **隔离存储**：新增 `memory/preview_overlay.py` 的 `PreviewOverlayStore`，把预览写操作（`edit` / `archive` / `delete` / `merge` / `review` / `link` / `scope` 启停 / 合成模式新增会话）记录为独立的 JSON 覆盖层 `preview_overlay.json`，只写自己的目录，从不调用 `MemoryStore` 写方法，也不写入快照目录或正式记忆库。覆盖层带 `version`、`updatedAt`、`source`（合成 / 快照路径），跨来源（不同数据源）自动忽略，避免互相污染。
- **原子写 + 损坏降级**：沿用插件 `state.py` 风格，先写同目录临时文件再 `os.replace`；文件缺失返回空态，JSON 损坏 / 结构非法时 `logging.warning` 告警并回退空态，不抛异常、不影响服务启动。
- **TTL 清理**：每条记录带 `updated_at`，默认 7 天（`DEFAULT_OVERLAY_TTL_SECONDS = 604800`）过期，在加载和每次保存时清理；`--overlay-ttl-hours`（`<=0` 不过期）或 `PreviewOverlayStore(ttl_seconds=...)` 可配置。
- **默认行为**：`tools/preview_galaxy.py` 默认开启持久化。`--state-dir` 指定目录，或环境变量 `MEMORY_PERSON_PREVIEW_STATE`；未指定时：快照 / 数据目录模式下放到 `<插件数据目录>/preview_state`（落在正式库内时退到 `store_root` 同级），合成模式放到 `~/.astrbot/memory_person_preview`。`--no-persist` 退回纯内存模式。`PreviewState` / `create_server` 的 API 仅在显式传入 `state_dir` 时启用持久化，保持既有测试与只读语义不变。
- **可观测**：`/api/preview/health` 与 `/api/preview/options` 增加 `overlay` 摘要（路径、版本、条目数、TTL、是否损坏），启动日志打印覆盖层路径。
- **测试**：新增 `tests/test_preview_persist.py`（7 项）：写入后重载仍在、scope 开关/新建会话持久化、损坏文件降级、TTL 清理、来源不匹配忽略、与正式记忆库/快照隔离（快照目录指纹与磁盘 markdown 不变）、默认不落盘。`plugins/memory_person/tests` 全量 **203 passed**（原 196 + 新增 7）。
