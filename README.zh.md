中文 | [English](README.md)

# tdai-wiki-domain-kit

把 **TDAI Knowledge (llm_wiki)** 跑成「多域知识库」的一套能力代码：判域路由、自动建域、拆域迁移、域内去重 GC、全库体检、MCP 读写服务、带快照/QA/回滚的 LLM 编译事务。

> 这是**能力**仓库：只有代码，没有数据、没有 wiki 内容、没有域名清单里的真实条目。全部在真实部署里跑过（Python 标准库为主，MCP 侧仅依赖 `mcp` + `uvicorn`），从部署里抽出来时把内部 ID / 主机 / 路径换成了环境变量与占位符。
> 不是一键安装包：需要你自己有一个 TDAI Knowledge（KS）服务、一个域注册表 `domain_map.json` 和一个 OpenAI 兼容的 LLM 端点。

## 这是给谁用的

**默认是为 TDAI 写的。** 本项目直接对接 **TDAI（TencentDB-Agent-Memory）的 Knowledge / llm_wiki 服务**（下称 KS）：

- `domain_map.json` 里的 `wiki_id` 就是 TDAI Knowledge 的一个 wiki，一个域 = 一个独立 wiki；
- 所有读写都走 TDAI 的 API：`kb.py` 封装的 `/wiki/create|get|ingest|raw/*|page/*|search`，以及 `/v3/meta/*`（agent 绑定）、`/v3/knowledge/*`；
- `mcp/` 把 TDAI 的 `raw → ingest → wiki 页面` 流程包成多 AI 可用的 MCP 读写面；
- `mcp/xworker.py` 的编译事务围绕 TDAI 的 `ingest` 状态机、`index.db`、`knowledge.db` 行来设计（快照/QA/回滚 + 重启 hub 刷索引缓存）；
- `pipeline/domain_router.py`、`domain_autocreate.py` 从 TDAI 的 L1 原子记忆取原料。

**TDAI 原版没有的部分，正是这个项目加在它上面的：** 多域注册表、域路由（写入方不判域）、自动建域/并入、拆域迁移、域内去重 GC、只读体检、多 AI 共用的 MCP 写入口、带快照/QA/回滚的编译事务。

**通用部分可以搬到任何 wiki / 知识库。** 方法本身与 TDAI 无关，只要对方 wiki 能提供「域 = 隔离单元、raw 输入、编译产页、页面可枚举」这四个接口：

| 能力 | 文件 | 与 TDAI 的耦合 |
|---|---|---|
| 判域路由（同题 → BM25 → LLM → inbox） | `mcp/router.py` | 只需替换 `wlib.k()` 的检索调用与页面字段 |
| 批量判域 / 候选池 | `pipeline/domain_router.py` | 输入换成任意笔记/记忆源即可 |
| 自动建域 / 并入裁决与硬护栏 | `pipeline/domain_autocreate.py` | 建库动作换成对方 wiki 的 create |
| 拆域流程（复制 → 回读校验 → 删源，可重入） | `pipeline/wiki_split.py` | 页面 API 需可写可删可读回 |
| 域内去重 GC / 全库体检 | `pipeline/wiki_gc.py`、`wiki_audit.py` | 页面列表 + frontmatter 约定 |
| 编译事务（锁 → 快照 → 编译 → QA → 硬失败回滚） | `mcp/xworker.py`、`xcompile.py` | 需替换快照对象与「触发编译」API |

也就是说：**买 TDAI 的人可以直接拿它补多域治理；不用 TDAI 的人可以只拿这几个模式，接到自己的 wiki 上。**

## 能力清单（文件 → 能力）

| 文件 | 能力 | 输入 → 输出 |
|---|---|---|
| `pipeline/domain_router.py` | **L1 记忆批处理判域**：逐条判 `域 / skip / unsure / new:<slug>`，判不出的新主题进候选池 | L1 原子记忆 → 各域 `raw/sources/*.md` + `candidates.json` |
| `pipeline/domain_autocreate.py` | **自动建域 / 并入**：同候选 slug ≥3 条才让 LLM 判 `merge / create / hold`；硬校验 slug 与重名；每轮最多建 1 个 | `candidates.json` → 新 wiki（+register+绑定）或并入现有域 |
| `pipeline/wiki_split.py` | **拆域迁移**：按 plan 建新库、逐页复制→回读校验→从源库删、刷新结构与摘要、重写注册表；可重入 | `split_plan.json` → 多个域库 |
| `pipeline/backfill_split.py` | 把超大 raw 按 `##` 小节切薄重跑（输出预算保护） | 域 wiki → 多个小 raw |
| `pipeline/wiki_gc.py` | **域内去重 GC**：同名页、按月归档的「事实增量」source、近似同义页（entity 只认前缀差 1 字） | 单域页面 → 合并/删页计划（可 dry-run） |
| `pipeline/wiki_audit.py` | **全库体检**（只读）：域内/跨域同名、近似标题/正文、断链（别域存在 vs 真缺）、DB 对账 | 数据目录 → 报告 |
| `mcp/server.py` | **MCP 读写服务**：12 个 `wiki_*` 工具（跨域检索、读页、写 raw、触发编译、查状态、inbox、受保护删除） | AI 客户端 ↔ KS |
| `mcp/router.py` | **在线写入判域**：全库同题 → 跨域 BM25 → LLM 分类（置信阈值）→ 多域同题择一 → 别名兜底 → unsure 进 inbox | 待写文档 → 域 slug / None |
| `mcp/xworker.py` | **编译事务**：全局锁 → 快照（wiki/raw/index.db/DB 行）→ ingest → 轮询 → QA → 仅硬失败回滚 → 刷新主题索引 | 域 slug → 新页面或回滚 |
| `mcp/xcompile.py` `xchain.py` `compile_pending.py` | 事务启动器 / cron 多域串行 / 每 30 分钟兜底 + `max_pages` 自适应抬高 | cron → 后台编译 |
| `mcp/topic_index.py` | 全库页面主题索引（同题判定的第一信号） | 各域页面 → `state/topic_index.json` |
| `mcp/wlib.py` | 共享底层：KS API、LLM 调用、注册表读取、审计、JSON 容错解析 | — |
| `pipeline/kb.py` `pipeline/conv2wiki.py` | KS CLI / L1 抓取与 md 生成（两个子模块复用） | — |

## 核心设计点（给评审看）

1. **写方不判域**：调用方只给内容 + 摘要，域由服务端判；判不准进 `inbox/`，不硬塞进错域。
2. **编译器独占正文**：所有 AI 只写 raw，页面由 LLM 编译生成/合并；不让外部 AI 直写页面（否则各写一块、每次新开重复页）。
3. **一次编译 = 一次事务**：全局 `flock`、整域快照、QA（新增/改写/删除、raw 是否被引用、断链率、缺字段、空壳页）、硬失败回滚（恢复文件 + 重启 hub 刷索引缓存）。
4. **回滚只认两条硬失败**：`ingest != ready` 或 `no_effect`（零变化且 raw 未被引用）；其余只记 warning，避免阈值误杀。
5. **域内保守合并、跨域不动**：GC 的自动合并只做确定性规则；接近但语义不同的页只报告。
6. **域是物理隔离的**：一个域 = 一个独立 wiki；跨域同名不合并、wikilink 不跨域解析（这是取舍，也是可以被重设计的地方）。

## 快速开始（要改的地方）

```bash
git clone <this repo> && cd tdai-wiki-domain-kit
cp config.example.env .env        # 填 KS 地址/key、team/user id、LLM 端点、注册表路径
cp docs/domain-map.example.json domain_map.json   # 改成你自己的域
export KNOWLEDGE_SERVICE_KEY=... MEMORY_LLM_API_KEY=...   # 或都放 .env
python3 pipeline/kb.py list       # 先确认 KS 通
python3 pipeline/wiki_audit.py --wiki-root "$TDAI_WIKI_DATA_ROOT" --domain-map domain_map.json --db "$TDAI_KNOWLEDGE_DB"
python3 pipeline/domain_router.py --dry-run
python3 pipeline/wiki_gc.py --dry-run
python3 mcp/server.py             # MCP 服务（须先把 Bearer token 写进 ./token，chmod 600）
pip install -r requirements.txt   # mcp, uvicorn
```

**依赖与假设**

- KS API 契约：`/wiki/{create,get,list,ingest,raw/*,page/*,search,update-meta}`、`/v3/meta/*`、`/v3/knowledge/*`（见 `kb.py`）。
- `pipeline/*` 只用 Python 标准库；`mcp/*` 需要 `mcp`（FastMCP）与 `uvicorn`。
- `wiki_audit.py` / `xworker.py` 假定你需要 `sudo` 读 docker 卷、重启 hub 容器（可用环境变量换路径/容器名；不用 docker 可改 `TDAI_WIKI_DATA_ROOT`/`TDAI_CONTAINER`）。
- 域名、页面格式、`wiki/schema.md` 的写入规则属于部署内容，不在本仓库。

## 明确未包含

- 域清单的真实内容、页面、raw、审计数字（仓库只有示例 `domain_map.example.json`）。
- hub 镜像侧补丁（`LLM_MAX_TOKENS`、`reasoning_effort`、文件标记解析、编译期 slug 去重）：它们在部署的 Dockerfile 补丁脚本里，不在本仓库；对应逻辑与坑见 `pipeline/` 注释与 `docs/DESIGN-NOTES.md`（待补）。
- 任何 token / key / 内网地址。

## License

[MITNC-1.0](LICENSE)（MIT + NO CLAUDE）。
