中文 | [English](README.md)

# tdai-wiki-domain-kit

默认服务于 **TDAI（TencentDB-Agent-Memory）Knowledge（`llm_wiki`）**、同时可移植到任意「LLM 编译型 Wiki / iWiki」的多 AI 共享知识库工程套件：**私密与共享物理隔离 + 冻结粗粒度大域 + 统一 MCP 写入网关 + 事务编译 + 语义侧车去重 + 安全合域与治理**。

> **能力仓库声明**：本仓库只包含可复用的工程能力代码、脱敏配置示例、设计文档与单元测试，**不含任何真实数据、wiki 正文、个人/团队/Agent/Wiki 真实 ID、私有主机名或密钥**。所有部署参数通过环境变量或被 `.gitignore` 忽略的本地 `.env` 注入。

---

## 为什么要做这个项目

在多个 AI（原生接入 TDAI 的常驻 Agent + 外部 IDE/CLI/对话客户端）共用一套 LLM 编译型 Wiki 的长期运行实践中，先后踩出了 7 个绕不开的工程问题：

1. **私有记忆与共享知识库混用，既有隐私风险又有重复注入。** 把个人私生活、行程、账号和团队知识塞进同一个域，或用后台脚本盲扫私有 L1 自动往共享域灌数据，不仅容易把私密信息暴露给所有外部 MCP 客户端，还会让原生 Agent 同时被 TDAI L1 与共享 Wiki 重复注入同一批上下文。
2. **后台盲扫 L1 写共享库，信噪比低。** 拆碎的 L1 单句看不清「中途试错」与「最终拍板」，每天全量捞进共享库只会制造碎片噪音。
3. **物理域越拆越碎。** 在 TDAI 中 `1 域 = 1 独立 wiki`，牵动 meta/asset、knowledge 明细、`agent-fixed-asset` 绑定与 `index.db`；每冒一个新主题就建库，会导致跨域重复暴涨、维护与合域成本指数上升。
4. **多套写入与判域逻辑各自为政。** 缺少统一的写入入口与判域标准，同一主题会被不同客户端写进不同域，且没有幂等和跨域查重保护。
5. **底层编译是黑盒，失败没有退路。** 小模型编译（`ingest`）容易因输出预算耗尽或思考截断返回空结果；没有锁、快照和回滚，一次失败就会把整座域写半坏。
6. **小模型偏爱新建页，不爱更新长青页。** 写 raw 前不告知编译器「库里已有哪几篇相近页面」，同名与近义页只会越积越多。
7. **合域与运维是雷区。** 同标题覆盖、`/wiki/page/write` 注入 `locked: true` 冻死页面、`agent-fixed-asset/list` 默认 20 条分页截断、缺 GC/体检/Inbox 闭环，全靠人工翻库根本管不住。

---

## 有什么用（核心架构与能力）

### 1. 推荐架构：私有归私有，共享归共享（全员走 MCP + 每日复盘兜底）

```mermaid
flowchart TD
    subgraph PRIV["私有层（物理隔离 · 不进 domain_map · 不暴露给 MCP）"]
        NA["原生 Agent (如 Hermes)"] <-->|"L0-L3 自动记忆 + 专属私有库绑定"| CORE["TDAI Core + 专属私有 Wiki"]
        CORE -->|"conv2wiki --personal-only --personal-wiki"| CORE
    end

    subgraph SHARED["共享层（冻结 5~8 个抽象大域 · 全部 bind: [] · 纯 MCP 按需读写）"]
        NA -->|"MCP 6 核心工具 (按需读写 + 夜间复盘兜底)"| MCP
        EXT["外部 AI (Antigravity / Codex / Claude / Cursor)"] -->|"Streamable HTTP MCP (stateless)"| MCP
        MCP["mcp/server.py + mcp/gateway.py 统一网关"] --> IDX["mcp/semantic_index.py 语义侧车 (精确标题/别名 + FTS5 + 增量向量)"]
        IDX -->|"同域注入 Merge Hint / 跨域告警"| XW["mcp/xworker.py 事务编译 (锁 + 快照 + ingest + QA + 回滚)"]
        XW --> KS["TDAI Knowledge 共享大域池 (bind: [])"]
        KS -->|"pipeline/wiki_views.py 按 topic 渲染分组 index.md"| UI["人类友好逻辑二级目录"]
    end
```

| 设计原则 | 解决什么问题 |
|---|---|
| **物理隔离私有层与共享层** | 私人生活、行程、感情、日记、个人金融账号只留原生 Agent 专属私有库（不写进 `domain_map.json`）；共享池的 `personal` 域（若保留）仅收录跨 AI 通用的协作偏好与工程纪律。 |
| **共享大域统一 `bind: []`** | 彻底消除 TDAI Proxy 预注入与 L1 记忆层的重复注入；原生与外部 AI 一视同仁，需要查共享事实时按需调 MCP `wiki_search`。 |
| **停用后台盲扫 L1→共享，改为「主动写 + 夜间复盘兜底」** | 干活的 AI 握有完整上下文，定型后顺手调 `wiki_write`（只写 raw，秒返不卡对话，由 `compile_pending.py` 后台异步事务编译）；夜间复盘 Agent 扫全天会话查漏补缺，高质量且零人工审核。 |
| **冻结物理域 + 逻辑 `topic` 虚拟视图** | `TDAI_FREEZE_DOMAINS=1` 禁止自动裂变新库；细分目录降级为 frontmatter `topic`，由 `wiki_views.py` 渲染二级分组 `index.md` 并通过 MCP `wiki_views` 暴露，改目录只改标签、零迁库零断链。 |
| **语义侧车 + Merge Hint + 事务编译** | 写前检索最相近的 1–3 篇既有页作为 Merge Hint 注入 raw 顶部，引导编译器更新长青页；全局锁 + 整域快照 + QA + 硬失败自动回滚。 |

### 2. 能力模块一览

| 模块 / 文件 | 能力 | 典型场景 |
|---|---|---|
| `mcp/server.py` | 无状态 Streamable HTTP MCP 服务（`TDAI_MCP_STATELESS_HTTP=1`），提供 14 个 `wiki_*` 工具，服务重启不断连 | 所有内外 AI 统一读写入口 |
| `mcp/gateway.py` + `mcp/router.py` | 统一写入网关与判域器：精确标题/别名硬命中 → 语义/FTS5/BM25 混合召回 → LLM 判域；幂等保护、Merge Hint 注入、跨域重复告警、覆盖备份 | 写入方「只交内容与摘要，不操心放哪」 |
| `mcp/semantic_index.py` | 纯标准库 SQLite + FTS5 + 别名 + 可选增量向量（Matryoshka 截断 512 维，千页仅 ~2MB 内存；未配向量自动降级词法） | 混合检索 `mode=hybrid`、写前查重、虚拟视图 |
| `mcp/xworker.py` `xcompile.py` `xchain.py` `compile_pending.py` | 事务编译引擎 + 定时兜底编译：全局锁 → 快照 → ingest → QA → 仅硬失败回滚 → 增量刷新侧车与分组目录 | 异步安全编译待处理 raw 源 |
| `mcp/inbox_ops.py` | 低置信度暂存闭环（CLI + MCP `wiki_inbox_resolve`）：`retry` / `assign` / `discard` | 判不准的文档不硬塞，有闭环处理 |
| `pipeline/conv2wiki.py` | 个人侧 L1 → 专属私有 Wiki 增量沉淀（`--personal-only --personal-wiki` 物理隔离，含倒序翻页游标修复） | 原生 Agent 私人记忆闭环 |
| `pipeline/wiki_views.py` | 按 frontmatter `topic` 自动生成二级分组 `wiki/index.md` | 冻结大域下的可读目录树 |
| `pipeline/wiki_merge.py` | 安全 N→1 合域：碰撞合并、路径消歧、打 `topic`、`--unlock-migrated`、分页安全迁绑、旧库只退役不删 | 收口早期碎片域 |
| `pipeline/wiki_gc.py` `wiki_curator.py` `wiki_audit.py` | 同名页自动合并（旧标题进 `aliases`）+ 语义查重报告 / 周度健康体检 / 只读全库审计 | 长期无人值守治理 |
| `pipeline/kb.py` | 纯标准库 TDAI Knowledge + Meta CLI（建库、幂等 `register`、全量翻页防截断绑定、推源、编译、检索） | 脚本与运维底座 |
| `pipeline/domain_router.py` `domain_autocreate.py` `wiki_split.py` | 可选的 L1 批量路由（默认推荐关闭，按需启用）/ 冻结态候选域合并 / 拆域迁移 | 批量导入或历史重构 |

---

## 怎么用

### 1. 前置条件与安装

- **Python 3.9+**（核心 `pipeline/` 脚本零第三方依赖；运行 `mcp/server.py` 需 `pip install -r requirements.txt`，依赖 `uvicorn` + `mcp<2`）。
- 一套运行中的 **TDAI（TencentDB-Agent-Memory）**（Knowledge 默认 `:8424/v3`，Core 默认 `:8420`），或兼容的 LLM Wiki 后端。
- 一个 **OpenAI 兼容 LLM 端点**（路由/编译用）；Embedding 端点可选。

```bash
git clone https://github.com/xiaoxi-kobo/tdai-wiki-domain-kit.git && cd tdai-wiki-domain-kit
cp config.example.env .env                        # 按注释填入本地端点与 key（已在 .gitignore）
cp docs/domain-map.example.json domain_map.json   # 仅登记共享大域，推荐全部 bind: []
pip install -r requirements.txt                   # 仅用 pipeline 脚本可跳过
```

推荐在 `.env` 中开启：

```env
TDAI_FREEZE_DOMAINS=1               # 冻结物理域，禁止自动裂变新库
TDAI_AUTO_RENDER_VIEWS=1            # 编译成功后自动重绘 topic 分组目录
TDAI_MCP_STATELESS_HTTP=1           # 无状态 HTTP，MCP 重启后客户端不断连
TDAI_PRIVATE_PERSONAL_WIKI_ID=wiki-xxxx  # 原生 Agent 专属私有库（不放进 domain_map.json）
```

### 2. 先跑单元测试（含脱敏自检）

```bash
python3 -m unittest discover -s tests -v
```

测试零外部依赖，包含 `tests/test_no_secrets.py` 敏感信息审计（禁止真实密钥、真实 ID、硬编码用户目录、非本地 IP 进入仓库）。

### 3. 启动共享库 MCP 服务并接入所有 AI

```bash
# 生成 Bearer Token 并启动 Streamable HTTP MCP（默认 127.0.0.1:8793/mcp）
python3 -c "import secrets;print(secrets.token_urlsafe(32))" > token && chmod 600 token
python3 mcp/semantic_index.py rebuild
python3 mcp/server.py
```

#### 3a. 外部 AI 客户端（Antigravity / Codex / Claude / Cursor 等）

```json
{
  "mcpServers": {
    "tdai-wiki": {
      "type": "http",
      "url": "http://127.0.0.1:8793/mcp",
      "headers": { "Authorization": "Bearer <your-token>" }
    }
  }
}
```

#### 3b. 原生常驻 Agent（以 Hermes 为例：精简挂载 6 个核心工具，降低上下文开销）

把 Token 存入 Agent 的 `.env`（如 `MCP_TDAI_WIKI_API_KEY`），配置文件只引用环境变量，并通过 `tools.include` 只暴露高频读写工具：

```yaml
mcp_servers:
  tdai-wiki:
    url: http://127.0.0.1:8793/mcp
    headers:
      Authorization: Bearer ${MCP_TDAI_WIKI_API_KEY}
    tools:
      include:
        - wiki_domains
        - wiki_search
        - wiki_read
        - wiki_views
        - wiki_write
        - wiki_list
```

> 协作防重复提示词建议：对同时拥有 TDAI L1 记忆的原生 Agent，约定「**近况/实时变更以 L1 为准，体系化规范/完整配置再调 `wiki_search`；L1 已给出明确答案时勿重复拉 Wiki**」。

### 4. 配置「每日复盘 MCP 兜底」与个人私有沉淀

1. **共享库兜底（避免 AI 平时忘写）**：在你的夜间每日复盘 Prompt 中增加一步——回顾当天全部会话，筛选**已定型、对跨 AI 协作长期有用**的事实/规范/决策，先调 `wiki_search` 查重，再整合成 1–3 篇客观文档调用 `wiki_write`（附明确隐私红线：严禁写入个人私生活、行程、情感、日记、金融账号与密钥）。
2. **私人记忆闭环（可选，仅写专属私有库）**：

```bash
# 预演个人 L1 → 专属私有库（与共享 domain_map.json 完全隔离）
python3 pipeline/conv2wiki.py --personal-only --personal-wiki "$TDAI_PRIVATE_PERSONAL_WIKI_ID" --dry-run
python3 pipeline/conv2wiki.py --apply --personal-only --personal-wiki "$TDAI_PRIVATE_PERSONAL_WIKI_ID"
```

### 5. 常用运维与治理命令

```bash
python3 mcp/compile_pending.py                                                  # 触发待编译域事务编译
python3 mcp/semantic_index.py rebuild                                           # 全量重建语义侧车
python3 pipeline/wiki_views.py --all --apply                                    # 重绘全部共享域分组目录
python3 pipeline/wiki_gc.py --dry-run --semantic                                # 同名页合并预演 + 语义查重报告
python3 pipeline/wiki_merge.py --plan docs/merge-plan.example.json --dry-run    # 安全合域预演
python3 pipeline/wiki_curator.py                                                # 周度健康体检（健康时静默）
python3 pipeline/wiki_audit.py --json audit.json                                # 只读全库一致性审计
python3 mcp/inbox_ops.py list                                                   # 查看暂存 inbox
```

### 6. 推荐定时任务

```cron
# 每 30 分钟：把各 AI 通过 MCP wiki_write 提交的待编译 raw 源跑事务编译
*/30 * * * *  python3 mcp/compile_pending.py

# 每晚（可选）：原生 Agent 私人 L1 → 专属私有库（绝不写入共享域）
40 23 * * *   python3 pipeline/conv2wiki.py --apply --personal-only --personal-wiki "$TDAI_PRIVATE_PERSONAL_WIKI_ID"

# 每周日：同域重名去重 + 语义查重报告
0 22 * * 0    python3 pipeline/wiki_gc.py --apply --aggressive --quiet

# 每周一：全库周体检（空库 / 摘要 / 绑定漂移 / raw 与 inbox 积压）
20 8 * * 1    python3 pipeline/wiki_curator.py
```

> 若你的场景确需无人值守将 L1 批量路由到共享域，仍可手动启用 `pipeline/domain_router.py --apply`，但在多 AI 共享场景下更推荐上面的「纯 MCP + 每日复盘兜底」模式。

### 7. 常见避坑

- **`mcp` 2.x 不兼容**：2.x 将 `FastMCP` 重命名为 `MCPServer`，`mcp/server.py` 基于 1.x，请安装 `mcp<2`。
- **编译器输出预算**：`ingest` 空输出最常见原因是小模型把 token 花在思考上；单文件控制在 `CHUNK ≤ 4`，编译端关闭思考或拉高 `max_tokens`。
- **`locked: true`**：经 `/wiki/page/write` 写入的页面会被加锁；合域/迁移后务必执行 `--unlock-migrated`，否则后续编译无法更新该页。
- **删页防反弹**：若要彻底清理某域里的错误页面，需同步检查并清理对应的 `raw` 源文件（先备份），避免下次全量编译再生。

---

## 相关仓库

- [tdai-wiki-pipeline](https://github.com/xiaoxi-kobo/tdai-wiki-pipeline)：轻量纯标准库子集，专注 TDAI Knowledge CLI（`kb.py`）与单个 Agent 的私人 L1 → 专属私有 Wiki 沉淀（`conv2wiki.py`）。

## License

[MITNC-1.0](LICENSE)（MIT + NO CLAUDE）。
