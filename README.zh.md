中文 | [English](README.md)

# tdai-wiki-domain-kit

把 **TDAI Knowledge (`llm_wiki`)** 打造成「多 AI 共享、原生自动注入与外部 MCP 统一读写」知识记忆系统的一套能力代码：统一写入网关、轻量 SQLite 语义/别名防重侧车、Merge Hint 编译防重、安全合域收口（N→1）、逻辑专题目录视图、域内/跨域去重 GC、只读体检、Inbox 重试闭环、带快照/QA/回滚的 LLM 编译事务。

> 这是**能力**仓库：只包含通用代码、文档、示例配置与自动化测试——**不包含任何真实数据、wiki 内容、个人 ID、主机名或密钥**。所有运行参数通过环境变量 / `.env` 注入（已被 `.gitignore` 严格忽略）。

## 核心架构演进（解决「物理域越拆越多、合域极难、双轨写入重复」）

```mermaid
flowchart TD
    A1["TDAI 原生接入模型"] -->|"TDAI Core 自动抽 L1"| L1["pipeline/domain_router.py (过滤 + 标准化)"]
    A2["外部 AI (Antigravity / Codex / Claude)"] -->|"MCP wiki_write()"| GW
    L1 --> GW["mcp/gateway.py 统一写入网关"]
    GW --> IDX["mcp/semantic_index.py 侧车索引 (精确标题/别名 + FTS5 + 可选增量向量)"]
    IDX -->|"同域召回 → 注入 Merge Hint / 跨域 → 告警"| XW["mcp/xworker.py 事务编译 (锁 + 快照 + ingest + QA + 回滚)"]
    XW --> TDAI["TDAI Knowledge (冻结 5~8 个粗粒度物理大域)"]
    TDAI -->|"agent-fixed-asset 自动注入 (零改动)"| A1
    TDAI -->|"MCP wiki_search(hybrid) / wiki_read / wiki_views"| A2
    TDAI -->|"pipeline/wiki_views.py 按 topic 渲染分组 index.md"| UI["人类友好二级目录"]
```

1. **物理域冻结 + 逻辑专题视图**：物理 `wiki_id` 收敛为少数互斥大域（`TDAI_FREEZE_DOMAINS=1` 默认禁止自动裂变新库），人类浏览用的细分目录降级为页面 frontmatter `topic` 标签 + `wiki_views.py` 动态渲染的分组 `index.md` —— 以后拆/合目录只改标签，零迁库、零断链。
2. **原生 L1 与外部 MCP 走同一条写入网关**：`pipeline/domain_router.py` 与 `mcp/server.py` 共享同一套 `mcp/router.py` + `mcp/gateway.py` + `mcp/xchain.py` 事务编译，彻底消除双轨判域不一致与裸 `ingest` 无回滚的问题。
3. **写前侧车召回 + Merge Hint 引导小模型去重**：轻量 SQLite 侧车（`mcp/semantic_index.py`，纯标准库，千页仅 ~2MB 内存）在写入 raw 前召回精确标题、别名与语义相似页，向 raw 源头注入 Merge Hint，让底层混元 4-Flash 等编译器优先合并更新既有长青页，并把合并后的旧标题沉淀进 `aliases`。
4. **补齐安全合域与 Inbox 闭环**：新增 `pipeline/wiki_merge.py`（碰撞正文/别名合并、路径消歧、防 `locked` 冻死、全量翻页防绑定截断、旧库冷备不删）与 `mcp/inbox_ops.py` / `wiki_inbox_resolve`（重跑路由、显式指派、归档）。

## 能力清单（文件 → 能力）

| 文件 | 能力 | 输入 → 输出 |
|---|---|---|
| `mcp/semantic_index.py` | **全库语义侧车索引**（纯标准库 SQLite + FTS5 + 别名 + 可选增量 Matryoshka 向量） | 各域页面 → `state/semantic_index.db` + 兼容 `topic_index.json` / 候选召回 / 跨域查重 / 虚拟视图 |
| `mcp/gateway.py` | **统一写入网关**（MCP 与 L1 共用）：幂等保护、调用统一路由、注入 Merge Hint、跨域重复告警、覆盖备份 | 标准化文档 → `/wiki/raw/write` 或 `inbox/` |
| `mcp/router.py` | **统一判域与候选路由**：精确标题/别名硬命中 → 侧车语义/词法 + 跨域 BM25 → LLM 分类 → 别名 `>=2` 兜底 | 待写文档 → 目标域 + 全库候选列表 |
| `mcp/inbox_ops.py` | **Inbox 闭环处理**：查看、批量重跑路由、人工指派域、归档丢弃 | `inbox/*.json` → 写入 raw 或归档 |
| `mcp/server.py` | **MCP 读写服务**：14 个 `wiki_*` 工具（新增混合检索 `mode=hybrid`、`wiki_views`、`wiki_inbox_resolve`） | AI 客户端 ↔ KS & 侧车 |
| `mcp/xworker.py` `xcompile.py` `xchain.py` `compile_pending.py` | **编译事务与定时兜底**：全局锁 → 快照 → ingest → QA → 仅硬失败回滚 → 增量刷新侧车索引 | 待编译域 → 原子提交或回滚 |
| `pipeline/domain_router.py` | **统一 L1 采集适配器**：过滤 `skip/howto` → 走 `mcp/router.py` + `mcp/gateway.py`（每片 ≤4 条 + Merge Hint）→ 触发 `xchain.py` 事务编译 | TDAI L1 原子记忆 → 各域 raw + 事务编译 |
| `pipeline/wiki_merge.py` | **安全合域工具（N→1）**：碰撞合并、路径消歧、打 `topic` 标签、可选去 `locked`、全量翻页迁移 Agent 绑定、旧库冷备 | `merge_plan.json` → 收口大域 + 分组 `index.md` |
| `pipeline/wiki_views.py` | **逻辑专题视图渲染**：按页面 frontmatter `topic` 生成二级分组 `wiki/index.md` | 单域/全库页面 → 分组 `index.md` |
| `pipeline/wiki_gc.py` | **去重 GC**：同名/近似页合并自动保留旧标题至 `aliases`；`--semantic` 附加全库跨域查重报告 | 域页面 + 侧车 → 合并/查重报告 |
| `pipeline/wiki_curator.py` | **周度体检**：空库、summary 超 250 字、全量翻页绑定漂移、raw 堆积、inbox 积压（环境变量驱动） | 域注册表 → 告警（健康静默） |
| `pipeline/domain_autocreate.py` | **候选域治理**：默认 `TDAI_FREEZE_DOMAINS=1` / `--merge-only` 禁止新建物理域 | `candidates.json` → 并入现有域或挂起 |
| `pipeline/wiki_split.py` `backfill_split.py` `wiki_audit.py` `kb.py` `conv2wiki.py` | 拆域迁移 / 大源切薄 / 只读全库审计 / KS 与 Meta CLI | — |

## 快速开始与测试

```bash
git clone https://github.com/xiaoxi-kobo/tdai-wiki-domain-kit.git && cd tdai-wiki-domain-kit
cp config.example.env .env
cp docs/domain-map.example.json domain_map.json

# 运行全套单元测试 + 敏感信息防泄漏扫描（零外部依赖，Python 3.9+）
python3 -m unittest discover -s tests -v

# 离线/在线常用操作
python3 pipeline/kb.py list
python3 mcp/semantic_index.py rebuild          # 重建 SQLite 侧车（配了 Embedding 自动增量向量化）
python3 pipeline/domain_router.py --dry-run    # 预演 L1 统一路由
python3 pipeline/wiki_merge.py --plan docs/merge-plan.example.json --dry-run
python3 pipeline/wiki_views.py --all --dry-run
python3 pipeline/wiki_gc.py --dry-run --semantic
python3 pipeline/wiki_curator.py

# 启动 MCP 服务（需 mcp + uvicorn，并在 ./token 写入 600 权限 Bearer token）
pip install -r requirements.txt
python3 mcp/server.py
```

## License

[MITNC-1.0](LICENSE)（MIT + NO CLAUDE）。
