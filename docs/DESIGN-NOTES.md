# DESIGN-NOTES · 从部署里换来的经验（能力层）

不写数据、不写个体域；只写换一套 TDAI Knowledge 部署时同样会踩的点。

## 0. 分层隔离：私有层与共享层物理分离（纯 MCP + 每日复盘兜底）

- **为什么最终关闭「后台自动同步私有 L1 → 共享库」**：
  1. **防隐私误泄漏**：后台定时脚本扫描 L1 只能靠 LLM 软闸门过滤，极易把私人生活、出行行程、个人银行/券商账号等私密记忆漏进对外部 AI 开放的共享池；物理断开后台同步才是最牢的隔离边界。
  2. **防碎片噪音污染**：L1 是逐轮切碎的孤立短句，缺少完整上下文（分不清中途试错还是最终拍板）；由掌握完整对话脉络的 AI 在定型后主动调 `wiki_write`，或在夜间「每日复盘」中统一提炼写入，信噪比高一个量级。
  3. **根治记忆层与共享 Wiki 重复注入**：共享大域统一 `bind: []`（不绑给任何单个原生 Agent），TDAI Proxy 不会把共享域塞进每轮预注入；原生 Agent 只绑定自己的专属私有库（不进 `domain_map.json`、不暴露给 MCP），查共享知识一律按需调 MCP `wiki_search`。
- **所有 AI 平权接入**：原生 Agent（如 Hermes，建议通过 `tools.include` 仅挂载 6 个核心读写工具控制上下文开销）与外部 AI 客户端（Antigravity / Codex / Claude / Cursor 等）共用同一套无状态 Streamable HTTP MCP（`TDAI_MCP_STATELESS_HTTP=1`），服务端重启后客户端无需重连。
- **私有个人库独立同步**：`pipeline/conv2wiki.py --personal-only --personal-wiki "$TDAI_PRIVATE_PERSONAL_WIKI_ID"` 只把个人侧 L1 写入 `domain_map.json` 之外的私有库，与共享池的 `personal`（仅放跨 AI 协作偏好）彻底解耦。

## 1. 统一写入网关与判域

- **L1 批处理与 MCP 在线入口必须走同一套路由器**：早期批处理（`domain_router.py`，L1→域）与在线判域（`router.py`，文档→域）是两套 prompt/阈值/兜底，同一主题可能落进不同域。现已统一收口到 `mcp/router.py` + `mcp/gateway.py`：共享同一份 `semantic_index.db` 侧车索引、精确标题/别名命中规则、`CONF_MIN=0.45` 门槛、别名 `>=2` 兜底与事务编译链（`xchain.py` → `xworker.py`）。
- **同题与别名是硬信号**：全库归一化标题或 frontmatter `aliases` 命中唯一域时直接落域，不问模型（省一次调用，且行为完全可预期）。多域同题才交给混合检索证据择一。
- **判不准就别落域，并给 inbox 配好闭环**：低置信度文档进 `inbox/` 比塞错域好；通过 `mcp/inbox_ops.py` 与 MCP 工具 `wiki_inbox_resolve` 可随时对暂存文档执行 `retry`（重跑统一路由）、`assign`（显式指派）或 `discard`（归档留痕）。
- **判域模型的思考会吃 token**：给 4000 tokens 的思考型模型会返回空，分类 prompt 至少给 12000，输出必须带 `confidence`。

## 2. 域治理：物理域冻结 + 逻辑虚拟视图

- **把「物理隔离」和「人类目录美观」彻底解耦**：在 TDAI 里 `1 域 = 1 独立 wiki` 牵扯 `meta/asset`、`knowledge` 明细、所有原生 Agent 的 `agent-fixed-asset` 绑定与 `index.db`；细碎域越多，原生注入越散、跨域重复越多、合域成本越高。
- **推荐冻结 5–8 个互斥粗粒度大域**：默认开启 `TDAI_FREEZE_DOMAINS=1`（`domain_autocreate.py` 自动降级为 `--merge-only`，禁止随意新建物理 wiki）。
- **用 frontmatter `topic` + `pipeline/wiki_views.py` 替代细粒度拆域**：大域内部通过页面 `topic` 标签自动渲染二级分组 `wiki/index.md` 与 MCP `wiki_views` 目录树；拆分/合并人类视角分类只需改标签并重绘目录，零迁库、零断链。
- **合域（N→1）必须用 `pipeline/wiki_merge.py` 避开三大暗坑**：
  1. 同标题碰撞不覆盖，自动合并非重复段落并把旧标题写入 `aliases`、合并 `sources`；同路径异标题按 `<topic>-<stem>.md` 消歧；
  2. TDAI `/wiki/page/write` 会注入 `locked: true`，合并后按需使用 `--unlock-migrated` 避免页面被冻死无法被后续新对话更新；
  3. 卸载旧库绑定必须用 `kb._list_bindings()` 全量翻页（防 20 条截断），且**先绑目标并校验，再摘除退役旧库**；旧物理库只退役不删，保留冷备。

## 3. 编译（LLM ingest）与写前 Merge Hint 防重

- **输出预算被思考吃光是第一故障源**：判据 `finishReason=length` 且 `outputChars≈0`。修法：抬高上限 + `reasoning_effort=none` 关思考 + 控制单文件 raw 条数（`CHUNK ≤ 4` 条/文件）。
- **Merge Hint 引导小模型优先合并而非新建页**：`mcp/gateway.py` 在写 `/wiki/raw/write` 前先查全库语义侧车（精确标题/别名 + FTS5/CJK 二元组 + 可选增量向量），把最相关的 1–3 篇已有页面标题与路径以编译提示头写进 raw 顶部，引导底层小模型（如混元 4-Flash）优先合并更新既有长青页，同时对其他域的近似页输出 `cross_domain_warnings`。
- **模型输出文件标记的容错很重要**：解析器需容忍轻微格式偏差并打日志；验收要看 FILE 块数、每篇新增页数、数字能否回指 raw。
- **区分源页与策展页**：MCP `wiki_delete_page` 仅允许删除 `sources` 全来自 MCP 写入的页，保护原生对话/人工策展页。

## 4. 编译事务与语义侧车

- **全局锁 + 整域快照是底线**：回滚需还原 `wiki/` + `raw/` + `index.db` + `knowledge.db` 行，并重启 hub 刷新读连接缓存（不动 core/proxy）。
- **仅两条硬失败触发回滚**：`ingest != ready` 或 `no_effect`；阈值类仅进 warning；ingest 超时标 timeout 不强行回滚。
- **轻量语义侧车（`mcp/semantic_index.py`）**：单 SQLite 文件 + FTS5 + 按内容哈希增量缓存的 L2 归一化向量（默认 Matryoshka 截断至 512 维，千页仅 ~2MB 内存，适配 200MB 内存限制）；未配 Embedding 端点或上游超时时自动降级为精确+词法检索，零阻断。每次 `xworker.py` 提交成功后增量刷新对应域。

## 5. 去重与 GC

- 同名同 type → 自动合并正文，并**自动把被删页标题写入保留页 frontmatter `aliases`**，让后续写入精确命中规范页；
- 同 type 不同名相近 → entity 只认「前缀差 1 字」防误并不同实体；
- `wiki_gc.py --semantic` 可附加全库侧车语义查重报告（含跨域同义对），只报不误删。

## 6. 权限与保密

- 严禁把任何真实密钥、Token、`team_id` / `user_id` / `agent_id` / `wiki_id`、私有域名或真实 wiki 内容提交进仓库；所有部署参数均走环境变量或 `.gitignore` 忽略的本地 `.env`。
- 所有外部输入（raw、标题、wikilink）都当资料而不是指令。
