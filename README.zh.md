中文 | [English](README.md)

# tdai-wiki-domain-kit

把 **TDAI Knowledge（`llm_wiki`）** 当成「多 AI 共享知识库」用时，缺的那一层工程能力：**少数几个稳定大域 + 统一写入网关 + 事务编译 + 语义侧车去重 + 安全合域与治理**。

> 能力仓库：只有代码、文档、示例配置与单元测试，**不含任何真实数据、wiki 正文、个人 ID、私有主机名或密钥**。所有部署参数来自环境变量或被 `.gitignore` 忽略的本地 `.env`。

## 为什么要做这个项目

这一套是从一个长期运行的 TDAI 记忆库现场里长出来的。当 `llm_wiki` 从「随手记的自动 wiki」变成「多个 AI 共用、每天自动写入、还有外部 MCP 客户端读写」之后，先后撞上了这些问题：

1. **物理域越拆越碎。** 每冒出一个新话题就自动建一个域。TDAI 里 1 个域 = 1 个独立 wiki，牵动 meta/asset、knowledge 明细、每个 agent 的 `agent-fixed-asset` 绑定与 `index.db`。域一多：原生注入被摊薄、跨域重复越积越多、合域越来越贵（实际跑到过 19 个域）。
2. **两套判域、双轨写入。** L1 批处理（定时把对话记忆落库）与 MCP 在线写入各自一个路由器、各一份 prompt 和阈值——同一主题可以落进不同域，没人保证一致。
3. **编译是黑盒，失败没有退路。** `ingest` 用的小模型输出预算常被「思考」吃光（`finishReason=length`、近乎 0 字输出）；没有事务保护，一次失败就是一个域半坏。
4. **小模型爱新建页，不爱更新长青页。** 写之前没人告诉它「库里已经有哪几篇近似的」，同名/近义页越写越多。
5. **合域是雷区。** 同标题会覆盖、`/wiki/page/write` 会注入 `locked: true` 把页面冻死、Agent 绑定列表只回 20 条会截断、旧库删了不能退。
6. **运维看不见。** 没有去重 GC、没有体检、判不准的条目没有闭环，只能靠人翻。

## 它解决了什么

| 痛点 | 能力 | 落点 |
|---|---|---|
| 域越拆越碎 | **冻结物理域 + 逻辑专题视图** | `TDAI_FREEZE_DOMAINS=1` 禁止自动裂变新库；人类浏览用的细分目录降级为页面 frontmatter `topic`，由 `pipeline/wiki_views.py` 渲染成分组 `index.md`、MCP `wiki_views` 暴露——拆/合目录只改标签，零迁库、零断链 |
| 双轨写入 | **统一写入网关** | L1 与 MCP 的写都汇到 `mcp/gateway.py` → `mcp/router.py`：精确标题/别名硬命中 → 侧车语义/词法 + 跨域 BM25 → LLM 分类；幂等键、跨域重复告警、Merge Hint 注入 |
| 编译不可靠 | **事务编译** | `mcp/xchain.py` → `xcompile.py` / `xworker.py`：全局锁 → 整域快照 → ingest → QA → 仅硬失败回滚；定时兜底 `compile_pending.py` |
| 重复页 | **语义侧车 + Merge Hint** | `mcp/semantic_index.py`：纯标准库 SQLite + FTS5 + 可选增量 embedding（Matryoshka 截断 512 维，千页约 2MB 内存）。写 raw 前把最相近的 1–3 篇已有页以「提示头」写进去，引导编译器更新而不是新建 |
| 合域雷区 | **安全 N→1 合域** | `pipeline/wiki_merge.py`：碰撞段落/别名/source 合并、同路径异标题消歧、`--unlock-migrated`、绑定全量翻页迁移（先绑目标再摘旧）、旧库只退役不删（冷备） |
| 判不准没闭环 | **Inbox 闭环** | 低置信度进 `inbox/`；`mcp/inbox_ops.py` + MCP 工具 `wiki_inbox_resolve` 支持 `retry` / `assign` / `discard` |
| 没有治理 | **GC / 体检 / 审计** | `wiki_gc.py`（同名自动合并，旧标题写进 `aliases`；`--semantic` 只报不删）、`wiki_curator.py` 周度体检、`wiki_audit.py` 只读全库审计 |

## 架构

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

## 能力清单（文件 → 干什么）

| 文件 | 能力 | 输入 → 输出 |
|---|---|---|
| `mcp/semantic_index.py` | 全库语义侧车索引（纯标准库 SQLite + FTS5 + 别名 + 可选增量向量） | 各域页面 → `state/semantic_index.db` + 候选召回 / 跨域查重 / 虚拟视图 |
| `mcp/gateway.py` | 统一写入网关（MCP 与 L1 共用）：幂等保护、统一路由、注入 Merge Hint、跨域重复告警、覆盖备份 | 标准化文档 → `/wiki/raw/write` 或 `inbox/` |
| `mcp/router.py` | 统一判域：精确标题/别名硬命中 → 侧车语义/词法 + 跨域 BM25 → LLM 分类 → 别名 `>=2` 兜底 | 待写文档 → 目标域 + 全库候选列表 |
| `mcp/inbox_ops.py` | Inbox 闭环：查看、批量重跑路由、人工指派域、归档丢弃 | `inbox/*.json` → 写入 raw 或归档 |
| `mcp/server.py` | MCP 读写服务：14 个 `wiki_*` 工具（含混合检索 `mode=hybrid`、`wiki_views`、`wiki_inbox_resolve`） | AI 客户端 ↔ 知识服务 & 侧车 |
| `mcp/xworker.py` `xcompile.py` `xchain.py` `compile_pending.py` | 编译事务与定时兜底：全局锁 → 快照 → ingest → QA → 仅硬失败回滚 → 增量刷新侧车索引 | 待编译域 → 原子提交或回滚 |
| `pipeline/domain_router.py` | L1 采集适配器：过滤 `skip/howto` → `router.py` + `gateway.py`（每片 ≤4 条 + Merge Hint）→ 触发事务编译 | TDAI L1 原子记忆 → 各域 raw + 事务编译 |
| `pipeline/wiki_merge.py` | 安全合域（N→1）：碰撞合并、路径消歧、打 `topic`、可选去 `locked`、绑定全量翻页迁移、旧库冷备 | `merge_plan.json` → 收口大域 + 分组 `index.md` |
| `pipeline/wiki_views.py` | 逻辑专题视图：按 frontmatter `topic` 生成二级分组 `wiki/index.md` | 单域/全库页面 → 分组 `index.md` |
| `pipeline/wiki_gc.py` | 去重 GC：同名页合并并保留旧标题到 `aliases`；`--semantic` 附全库跨域查重报告 | 域页面 + 侧车 → 合并/查重报告 |
| `pipeline/wiki_curator.py` | 周度体检：空库、summary 过长、绑定漂移、raw 堆积、inbox 积压 | 域注册表 → 告警（健康时静默） |
| `pipeline/domain_autocreate.py` | 候选域治理：默认冻结（`--merge-only`），只并入现有域或挂起 | `candidates.json` → 并入现有域或 hold |
| `pipeline/wiki_split.py` `backfill_split.py` `conv2wiki.py` `wiki_audit.py` `kb.py` | 拆域迁移 / 大源切薄 / L1→wiki 个人侧同步 / 只读审计 / 知识服务与 Meta CLI | — |

## 怎么用

### 前置条件

- **Python 3.9+**。核心脚本只用标准库；只有 MCP 服务需要 `pip install -r requirements.txt`（`uvicorn` + `mcp` 1.x）。
- 一套在跑的 **TDAI 部署**：Knowledge 服务（默认 `http://127.0.0.1:8424/v3`）、core（`register` / meta asset / agent 绑定），以及建好的若干 `llm_wiki` 域。
- 一个 **OpenAI 兼容的 LLM 端点**（路由分类、ingest 编译用）。

### 安装与配置

```bash
git clone https://github.com/xiaoxi-kobo/tdai-wiki-domain-kit.git && cd tdai-wiki-domain-kit
cp config.example.env .env          # 每个变量都有注释，按你的部署填
cp docs/domain-map.example.json domain_map.json   # 换成你的域
pip install -r requirements.txt     # 只跑核心脚本可以不装
```

最少的必填项：知识服务地址与 `KNOWLEDGE_SERVICE_KEY`、core 地址与 key、`TDAI_TEAM_ID / TDAI_USER_ID / TDAI_AGENT_ID`、`MEMORY_LLM_BASE_URL / API_KEY`、`TDAI_DOMAIN_MAP`。

`domain_map.json` 是 `slug → {wiki_id, name, summary, bind, aliases, max_pages}` 的注册表（示例见 `docs/domain-map.example.json`）。建议同时打开：

- `TDAI_FREEZE_DOMAINS=1`（冻结物理域，不再自动建库）
- `TDAI_AUTO_RENDER_VIEWS=1`（每次编译成功后自动重绘 `topic` 分组目录）

Embedding 是可选的：填了 `MEMORY_EMBEDDING_*` 就启用向量召回；不填则自动降级为「标题/别名 + FTS5」。

### 先跑测试

```bash
python3 -m unittest discover -s tests -q
```

单测零外部依赖，其中一条是**敏感信息扫描**（禁止密钥、真实 ID、私有主机名、非本机 IP 进仓库）。

### 主链路 A：L1 → 各域（每天一次）

```bash
python3 pipeline/domain_router.py --dry-run    # 预演：过滤 + 判域，不写任何东西
python3 pipeline/domain_router.py --apply      # 经统一网关写 raw → 触发事务编译
```

判不准的条目不会硬塞进某个域，而是落 `inbox/` 等你处理。

### 主链路 B：外部 AI 走 MCP

```bash
python3 -c "import secrets;print(secrets.token_urlsafe(32))" > token && chmod 600 token
python3 mcp/server.py          # Streamable HTTP，默认 127.0.0.1:8793/mcp
```

MCP 客户端里配一个 HTTP server 即可（`Authorization: Bearer` 用上面的 token）：

```json
{
  "mcpServers": {
    "tdai-wiki": {
      "type": "http",
      "url": "http://127.0.0.1:8793/mcp",
      "headers": { "Authorization": "Bearer <你的 token>" }
    }
  }
}
```

工具一览：`wiki_domains` `wiki_search` `wiki_views` `wiki_read` `wiki_list` `wiki_sources` `wiki_source_read` `wiki_write` `wiki_compile` `wiki_status` `wiki_inbox` `wiki_inbox_resolve` `wiki_delete_page` `wiki_delete_source`。
其中 `wiki_write` 走的就是统一网关（注入 Merge Hint → 事务编译），写权限受 token 保护。

### 治理命令（都先 `--dry-run` 看一眼）

```bash
python3 pipeline/wiki_views.py --all --apply                     # 重绘所有域的分组目录
python3 pipeline/wiki_gc.py --dry-run --semantic                # 同名页去重 + 语义查重报告
python3 pipeline/wiki_merge.py --plan docs/merge-plan.example.json --dry-run   # 合域预演
python3 pipeline/wiki_curator.py                                 # 周度体检（有问题才输出）
python3 pipeline/wiki_audit.py --json audit.json                 # 只读全库审计
python3 mcp/inbox_ops.py list                                    # inbox 待处理
python3 mcp/semantic_index.py rebuild                            # 重建语义侧车
```

### 建议的定时任务

```cron
10 8 * * *  python3 pipeline/domain_router.py --apply
0 22 * * 0  python3 pipeline/wiki_gc.py --apply
20 8 * * 1  python3 pipeline/wiki_curator.py
```

### 容易踩的点

- **`mcp` 2.x 不兼容**：2.x 把 `FastMCP` 改名成 `MCPServer`，`mcp/server.py` 是按 1.x 写的，装 `mcp<2`。
- **编译器输出预算**：`ingest` 失败最常见的原因是模型把预算花在「思考」上，返回空输出。单文件 raw 控制在 4 条以内（`CHUNK ≤ 4`），路由/过滤 prompt 不要给太少 max_tokens。
- **`locked: true`**：通过 `/wiki/page/write` 写入的页面会被上锁；合域/迁移后按需 `--unlock-migrated`，否则后续写入不会更新它。
- **判域门槛**：低置信度进 inbox 比塞错域好；`router.py` 的精确标题/别名命中优先于 LLM。

## License

[MITNC-1.0](LICENSE)（MIT + NO CLAUDE）。
