[中文](README.zh.md) | English

# tdai-wiki-domain-kit

The engineering layer for turning **TDAI (TencentDB-Agent-Memory) Knowledge (`llm_wiki`)** — and any portable LLM-compiled wiki / iWiki — into a clean **multi-AI shared knowledge base**: **physical private/shared isolation + frozen coarse-grained domains + unified MCP write gateway + transactional compilation + semantic sidecar deduplication + safe domain merging & governance**.

> **Capability-only repository**: contains only reusable engineering code, sanitized example configs, design notes, and unit tests — **zero live data, wiki content, real tenant/user/agent/wiki IDs, private hostnames, or credentials**. All deployment parameters come from environment variables or a gitignored `.env`.

---

## Why This Exists

Running an LLM-compiled wiki as a shared memory layer across multiple AIs (native TDAI agents + external IDE/CLI/chat clients) exposes 7 recurring failure modes:

1. **Mixing private memory with shared knowledge leaks privacy and causes double-injection.** Dumping private life, travel plans, or personal financial accounts into a domain exposed via MCP leaks private data to every connected AI; auto-syncing private L1 into shared domains and binding those shared domains back onto agents causes duplicate injection alongside TDAI L1 recall.
2. **Blind background L1-to-shared scripts produce low signal-to-noise.** Fragmented single-sentence L1 memories lack full conversation context (they cannot distinguish temporary trial-and-error from finalized decisions).
3. **Physical domains sprawl.** In TDAI, `1 domain = 1 standalone wiki` (touching meta/asset, knowledge records, `agent-fixed-asset` bindings, and `index.db`). Spawning a new wiki for every topic multiplies cross-domain duplicates and makes consolidation costly.
4. **Split routers and inconsistent write paths.** Without a single gateway and router, different clients route the same subject into different domains with no idempotency or cross-domain duplicate check.
5. **Compilation is a black box with no rollback.** Small compiler models frequently exhaust output budgets on reasoning (`finishReason=length`, near-zero output). Without locks, snapshots, and rollback, one failed run leaves a domain half-corrupted.
6. **Small models prefer creating new pages over updating evergreen ones.** Without telling the compiler which closely related pages already exist, near-duplicate pages accumulate steadily.
7. **Merging and operating domains is a minefield.** Same-title overwrites, `locked: true` freezing pages after `/wiki/page/write`, 20-item pagination truncation on `agent-fixed-asset/list`, and missing GC/health-check/inbox loops make manual maintenance unsustainable.

---

## What It Does (Architecture & Capabilities)

### 1. Recommended Architecture: Isolated Private Layer + MCP-Only Shared Layer (+ Nightly Review Fallback)

```mermaid
flowchart TD
    subgraph PRIV["Private Layer (Physically Isolated · Not in domain_map · Invisible to MCP)"]
        NA["Native Agent (e.g. Hermes)"] <-->|"L0-L3 memory + private wiki binding"| CORE["TDAI Core + Agent Private Wiki"]
        CORE -->|"conv2wiki --personal-only --personal-wiki"| CORE
    end

    subgraph SHARED["Shared Layer (5-8 Frozen Abstract Domains · All bind: [] · MCP-Only Access)"]
        NA -->|"MCP 6 core tools (on-demand read/write + nightly review fallback)"| MCP
        EXT["External AIs (Antigravity / Codex / Claude / Cursor)"] -->|"Streamable HTTP MCP (stateless)"| MCP
        MCP["mcp/server.py + mcp/gateway.py Unified Gateway"] --> IDX["mcp/semantic_index.py Sidecar (exact title/aliases + FTS5 + incremental embeddings)"]
        IDX -->|"in-domain Merge Hint / cross-domain warning"| XW["mcp/xworker.py Compile Tx (lock + snapshot + ingest + QA + rollback)"]
        XW --> KS["TDAI Knowledge Shared Domain Pool (bind: [])"]
        KS -->|"pipeline/wiki_views.py grouped index.md by topic"| UI["Human-Friendly Topic Directory"]
    end
```

| Principle | What It Solves |
|---|---|
| **Physical private/shared isolation** | Private life, trips, relationships, diaries, and personal financial accounts stay strictly inside the native agent's own private wiki (outside `domain_map.json`, invisible to MCP). If a shared `personal` domain is kept, it stores only cross-AI collaboration preferences and workflow rules. |
| **All shared domains use `bind: []`** | Eliminates duplicate pre-injection between TDAI Proxy and L1 recall. Native and external AIs are first-class peers that retrieve shared knowledge on demand via MCP `wiki_search`. |
| **Disable blind L1→shared sync; use active MCP writes + nightly review fallback** | The AI doing the work holds full context and submits clean finalized summaries via `wiki_write` (raw-only, returns immediately; compiled asynchronously by `compile_pending.py` + `xworker.py`). A nightly review agent scans the day's sessions, deduplicates via `wiki_search`, and writes any missed team-worthy facts under strict privacy redlines — high quality with zero manual approval. |
| **Frozen physical domains + virtual `topic` views** | `TDAI_FREEZE_DOMAINS=1` stops new wikis from spawning. Human-friendly categories live in frontmatter `topic`, rendered into grouped `index.md` by `wiki_views.py` and exposed via MCP `wiki_views` — reorganize categories by editing tags with zero migration and zero broken links. |
| **Semantic sidecar + Merge Hints + transactional compilation** | Before writing raw sources, the gateway recalls the 1–3 closest existing pages as a Merge Hint header so the compiler updates evergreen pages; compilation runs under a global lock with full-domain snapshots, QA checks, and automatic rollback on hard failure. |

### 2. Capability Matrix

| Module / File | Capability | Typical Use |
|---|---|---|
| `mcp/server.py` | Stateless Streamable HTTP MCP server (`TDAI_MCP_STATELESS_HTTP=1`) exposing 14 `wiki_*` tools; clients survive server restarts | Unified read/write endpoint for all AIs |
| `mcp/gateway.py` + `mcp/router.py` | Unified write gateway & router: exact title/alias hit → hybrid semantic/FTS5/BM25 recall → LLM classification; idempotency, Merge Hint injection, cross-domain warnings, overwrite backups | Writers submit content + summary without worrying about domain placement |
| `mcp/semantic_index.py` | Stdlib-only SQLite + FTS5 + aliases + optional incremental embeddings (Matryoshka-truncated to 512 dims, ~2MB RAM per 1,000 pages; degrades gracefully without embeddings) | Hybrid search `mode=hybrid`, pre-write dedupe, virtual views |
| `mcp/xworker.py` `xcompile.py` `xchain.py` `compile_pending.py` | Transactional compile engine + scheduled catch-up: global lock → snapshot → ingest → QA → rollback only on hard failure → incremental sidecar & view refresh | Safe asynchronous compilation of uploaded raw files |
| `mcp/inbox_ops.py` | Low-confidence inbox loop (CLI + MCP `wiki_inbox_resolve`): `retry` / `assign` / `discard` | Never force unsure items into the wrong domain |
| `pipeline/conv2wiki.py` | Private L1 → agent private wiki sync (`--personal-only --personal-wiki` physical isolation + reverse-pagination cursor fix) | Closed-loop personal memory persistence |
| `pipeline/wiki_views.py` | Renders two-level grouped `wiki/index.md` from frontmatter `topic` | Clean human-browsable directory inside frozen domains |
| `pipeline/wiki_merge.py` | Safe N→1 domain merge: collision merge, path disambiguation, `topic` tagging, `--unlock-migrated`, paginated binding migration, cold backup of retired wikis | Consolidate fragmented legacy domains |
| `pipeline/wiki_gc.py` `wiki_curator.py` `wiki_audit.py` | Same-title merge (preserving old titles in `aliases`) + semantic duplicate report / weekly health check / read-only full consistency audit | Unattended long-term governance |
| `pipeline/kb.py` | Stdlib-only TDAI Knowledge + Meta CLI (create, idempotent `register`, fully paginated binding updates, push, ingest, search) | Scripting & ops foundation |
| `pipeline/domain_router.py` `domain_autocreate.py` `wiki_split.py` | Optional batch L1→shared router (disabled by default in MCP-only mode) / frozen-mode candidate merging / domain splitting | Batch backfill or structural refactoring |

---

## How to Use It

### 1. Prerequisites & Setup

- **Python 3.9+** (`pipeline/` core scripts are stdlib-only; `mcp/server.py` needs `pip install -r requirements.txt`, i.e. `uvicorn` + `mcp<2`).
- A running **TDAI (TencentDB-Agent-Memory)** deployment (Knowledge default `:8424/v3`, Core default `:8420`) or compatible LLM wiki backend.
- An **OpenAI-compatible LLM endpoint** (for routing and compilation); embedding endpoint is optional.

```bash
git clone https://github.com/xiaoxi-kobo/tdai-wiki-domain-kit.git && cd tdai-wiki-domain-kit
cp config.example.env .env                        # fill in your local endpoints/keys (gitignored)
cp docs/domain-map.example.json domain_map.json   # list shared domains only; bind: [] recommended
pip install -r requirements.txt                   # optional if you only run pipeline scripts
```

Recommended `.env` flags:

```env
TDAI_FREEZE_DOMAINS=1                    # freeze physical domains, prevent auto-spawning wikis
TDAI_AUTO_RENDER_VIEWS=1                 # auto re-render grouped topic index after compile
TDAI_MCP_STATELESS_HTTP=1                # stateless Streamable HTTP so clients survive restarts
TDAI_PRIVATE_PERSONAL_WIKI_ID=wiki-xxxx  # agent's private personal wiki (kept outside domain_map.json)
```

### 2. Run Unit Tests (Including Secret-Leak Audit)

```bash
python3 -m unittest discover -s tests -v
```

Zero external dependencies. Includes `tests/test_no_secrets.py`, which fails if any real keys, tenant/user/agent/wiki IDs, hardcoded home paths, or non-loopback IPs appear in the repository.

### 3. Start the Shared MCP Server & Connect All AIs

```bash
# Generate a Bearer token and start Streamable HTTP MCP (default 127.0.0.1:8793/mcp)
python3 -c "import secrets;print(secrets.token_urlsafe(32))" > token && chmod 600 token
python3 mcp/semantic_index.py rebuild
python3 mcp/server.py
```

#### 3a. External AI Clients (Antigravity / Codex / Claude / Cursor / etc.)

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

#### 3b. Native Long-Running Agents (e.g. Hermes: expose only 6 core tools to keep prompt overhead lean)

Store the token in the agent's `.env` (e.g. `MCP_TDAI_WIKI_API_KEY`), reference it via `${VAR}` in config, and whitelist the 6 essential tools:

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

> Anti-duplication rule for native agents with TDAI L1 memory: **"Treat L1 as ground truth for recent/live changes; query shared MCP `wiki_search` only for structured specs, architecture, or full parameters — skip querying the wiki when L1 already answers the question."**

### 4. Wire Nightly Review Fallback & Private Memory Sync

1. **Shared-wiki fallback (prevents missed writes)**: add a final step to your nightly review prompt asking the review agent to scan the day's sessions for **finalized, long-term team facts/rules/decisions**, check for duplicates via `wiki_search`, and submit 1–3 concise objective Markdown documents via `wiki_write` — with an explicit privacy redline forbidding personal life, trips, relationships, diaries, financial accounts, or credentials.
2. **Closed-loop private memory sync (optional, strictly private wiki only)**:

```bash
# Dry-run & apply private L1 -> private wiki (physically isolated from domain_map.json)
python3 pipeline/conv2wiki.py --personal-only --personal-wiki "$TDAI_PRIVATE_PERSONAL_WIKI_ID" --dry-run
python3 pipeline/conv2wiki.py --apply --personal-only --personal-wiki "$TDAI_PRIVATE_PERSONAL_WIKI_ID"
```

### 5. Common Operations & Governance Commands

```bash
python3 mcp/compile_pending.py                                                  # compile pending MCP raw sources transactionally
python3 mcp/semantic_index.py rebuild                                           # rebuild semantic sidecar index
python3 pipeline/wiki_views.py --all --apply                                    # re-render grouped topic views for all domains
python3 pipeline/wiki_gc.py --dry-run --semantic                                # preview same-name merge + semantic duplicate report
python3 pipeline/wiki_merge.py --plan docs/merge-plan.example.json --dry-run    # preview safe N->1 domain merge
python3 pipeline/wiki_curator.py                                                # weekly health check (silent when healthy)
python3 pipeline/wiki_audit.py --json audit.json                                # read-only consistency audit
python3 mcp/inbox_ops.py list                                                   # inspect unsure inbox items
```

### 6. Recommended Cron Schedule

```cron
# Every 30 min: transactionally compile raw sources uploaded via MCP wiki_write
*/30 * * * *  python3 mcp/compile_pending.py

# Nightly (optional): native agent private L1 -> isolated private wiki (never shared domains)
40 23 * * *   python3 pipeline/conv2wiki.py --apply --personal-only --personal-wiki "$TDAI_PRIVATE_PERSONAL_WIKI_ID"

# Weekly (Sun): intra-domain same-title merge + semantic duplicate report
0 22 * * 0    python3 pipeline/wiki_gc.py --apply --aggressive --quiet

# Weekly (Mon): health check (empty wikis, summary length, binding drift, raw/inbox backlog)
20 8 * * 1    python3 pipeline/wiki_curator.py
```

> If your workflow still requires unattended batch L1→shared routing, `pipeline/domain_router.py --apply` remains available, though the **MCP-only + nightly review fallback** architecture above is strongly recommended for multi-AI deployments.

### 7. Pitfalls Worth Knowing

- **`mcp` 2.x is incompatible**: 2.x renamed `FastMCP` to `MCPServer`; `mcp/server.py` targets 1.x — pin `mcp<2`.
- **Compiler output budget**: empty `ingest` output usually means the model spent its token budget on reasoning; keep `CHUNK ≤ 4` and disable reasoning or raise `max_tokens`.
- **`locked: true`**: `/wiki/page/write` marks written pages as locked; run `--unlock-migrated` after merges/migrations so later compiles can still update them.
- **Avoid raw regeneration after page deletion**: when purging misplaced pages from a domain, inspect and archive/remove any corresponding `raw` source files (after backing up) so future full ingests do not recreate them.

---

## Companion Repository

- [tdai-wiki-pipeline](https://github.com/xiaoxi-kobo/tdai-wiki-pipeline): lightweight stdlib-only subset focused on the TDAI Knowledge CLI (`kb.py`) and single-agent private L1 → private wiki persistence (`conv2wiki.py`).

## License

[MITNC-1.0](LICENSE) (MIT + NO CLAUDE).
