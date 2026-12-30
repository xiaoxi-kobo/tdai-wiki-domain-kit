[中文](README.zh.md) | English

# tdai-wiki-domain-kit

The missing engineering layer for running **TDAI Knowledge (`llm_wiki`)** as a **multi-AI shared knowledge base**: a handful of stable coarse-grained domains + a unified write gateway + transactional compilation + a semantic sidecar for dedupe + safe domain merging and governance.

> **Capability-only repository**: code, docs, example configs, and unit tests only — **zero real data, wiki content, personal IDs, private hosts, or credentials**. All deployment parameters come from environment variables or a gitignored `.env`.

## Why this exists

Everything here grew out of a long-running TDAI memory deployment. Once `llm_wiki` stopped being a "just dump notes in it" wiki and became a shared knowledge base — several AIs writing every day, plus external MCP clients reading and writing — these problems showed up one after another:

1. **Physical domains multiply.** Every new topic spawned a new domain. In TDAI, one domain = one standalone wiki, dragging along meta/asset, knowledge rows, every agent's `agent-fixed-asset` binding and `index.db`. More domains meant thinner native injection, mounting cross-domain duplicates, and merges that got more expensive every time (it reached 19 domains in practice).
2. **Two routers, two write paths.** The L1 batch job (periodically persisting conversation memory) and online MCP writes each had their own router, prompt and thresholds — the same topic could land in different domains with no consistency guarantee.
3. **Compilation was a black box with no way back.** `ingest` runs on a small model whose output budget is often eaten by reasoning (`finishReason=length`, near-zero output); without a transaction, one failed run leaves a domain half-broken.
4. **Small models create pages instead of updating them.** Nothing told the compiler "these pages already exist and are close to what you're writing", so near-duplicate pages kept piling up.
5. **Merging domains was a minefield.** Same-title pages got overwritten, `/wiki/page/write` injects `locked: true` and freezes pages, agent-binding listings truncate at 20 items, and a deleted old wiki can't be rolled back.
6. **No visibility for operations.** No dedupe GC, no health check, and low-confidence items had no follow-up loop — everything relied on a human digging through pages.

## What it solves

| Pain | Capability | Where |
|---|---|---|
| Domain sprawl | **Frozen physical domains + virtual topic views** | `TDAI_FREEZE_DOMAINS=1` stops new wikis from spawning; human-friendly sub-categories move to page frontmatter `topic`, rendered into a grouped `index.md` by `pipeline/wiki_views.py` and exposed as MCP `wiki_views` — split/merge categories by editing a tag, no wiki migration, no broken links |
| Two write paths | **Unified write gateway** | Both L1 and MCP writes funnel into `mcp/gateway.py` → `mcp/router.py`: exact title/alias hit → sidecar semantic/lexical + cross-domain BM25 → LLM classification; idempotency keys, cross-domain duplicate warnings, Merge Hint injection |
| Unreliable compilation | **Transactional compilation** | `mcp/xchain.py` → `xcompile.py` / `xworker.py`: global lock → whole-domain snapshot → ingest → QA → rollback only on hard failures; `compile_pending.py` as the scheduled safety net |
| Duplicate pages | **Semantic sidecar + Merge Hints** | `mcp/semantic_index.py`: pure-stdlib SQLite + FTS5 + optional incremental embeddings (Matryoshka-truncated to 512 dims, ~2MB RAM per 1,000 pages). Before writing a raw file it prepends the 1–3 closest existing pages as a hint block, so the compiler updates them instead of creating new ones |
| Risky merges | **Safe N→1 domain merge** | `pipeline/wiki_merge.py`: collision paragraph/alias/source merge, filename disambiguation, `--unlock-migrated`, fully paginated binding migration (bind target first, then unbind the old wiki), retired wikis kept read-only instead of deleted |
| No loop for unsure items | **Inbox resolution** | Low-confidence writes land in `inbox/`; `mcp/inbox_ops.py` + MCP `wiki_inbox_resolve` support `retry` / `assign` / `discard` |
| No governance | **GC / health check / audit** | `wiki_gc.py` (merge same-name pages, old titles go into `aliases`; `--semantic` reports only), `wiki_curator.py` weekly health check, `wiki_audit.py` read-only full-collection audit |

## Architecture

```mermaid
flowchart TD
    A1["TDAI-Native Models"] -->|"TDAI Core L1 extraction"| L1["pipeline/domain_router.py (filter + normalize)"]
    A2["External AIs (Antigravity / Codex / Claude)"] -->|"MCP wiki_write()"| GW
    L1 --> GW["mcp/gateway.py Unified Write Gateway"]
    GW --> IDX["mcp/semantic_index.py Sidecar (exact title/aliases + FTS5 + optional incremental embeddings)"]
    IDX -->|"in-domain Merge Hint / cross-domain warning"| XW["mcp/xworker.py Compile Transaction (lock + snapshot + ingest + QA + rollback)"]
    XW --> TDAI["TDAI Knowledge (5-8 frozen coarse-grained llm_wiki domains)"]
    TDAI -->|"agent-fixed-asset auto-injection (zero changes)"| A1
    TDAI -->|"MCP wiki_search(hybrid) / wiki_read / wiki_views"| A2
    TDAI -->|"pipeline/wiki_views.py grouped index.md"| UI["Human-friendly topic directory"]
```

## What is in the box (file → capability)

| File | Capability | Input → Output |
|---|---|---|
| `mcp/semantic_index.py` | Full-collection semantic sidecar (pure-stdlib SQLite + FTS5 + aliases + optional incremental embeddings) | domain pages → `state/semantic_index.db` + candidate recall / duplicate scan / virtual views |
| `mcp/gateway.py` | Unified write gateway (shared by MCP and L1): idempotency, unified routing, Merge Hint injection, cross-domain duplicate warnings, overwrite backups | normalized document → `/wiki/raw/write` or `inbox/` |
| `mcp/router.py` | Unified domain routing: exact title/alias hit → sidecar semantic/lexical + cross-domain BM25 → LLM classification → alias `>=2` fallback | pending document → target domain + candidates |
| `mcp/inbox_ops.py` | Inbox loop: list, batch re-route, manual assign, archive/discard | `inbox/*.json` → raw write or archive |
| `mcp/server.py` | MCP read/write service: 14 `wiki_*` tools (hybrid `mode=hybrid` search, `wiki_views`, `wiki_inbox_resolve`) | AI client ↔ knowledge service & sidecar |
| `mcp/xworker.py` `xcompile.py` `xchain.py` `compile_pending.py` | Compile transaction + scheduled safety net: global lock → snapshot → ingest → QA → rollback only on hard failure → incremental sidecar refresh | pending domain → atomic commit or rollback |
| `pipeline/domain_router.py` | L1 ingestion adapter: filter `skip/howto` → `router.py` + `gateway.py` (≤4 items per chunk + Merge Hint) → trigger transactional compile | TDAI L1 atomic memories → raw files + compile |
| `pipeline/wiki_merge.py` | Safe domain merge (N→1): collision merge, path disambiguation, `topic` tagging, optional unlock, fully paginated binding migration, cold backup of old wikis | `merge_plan.json` → consolidated domain + grouped `index.md` |
| `pipeline/wiki_views.py` | Virtual topic views: render a two-level grouped `wiki/index.md` from frontmatter `topic` | single/all domains → grouped `index.md` |
| `pipeline/wiki_gc.py` | Dedupe GC: merge same-name pages and keep old titles in `aliases`; `--semantic` adds a cross-domain duplicate report | domain pages + sidecar → merge/report |
| `pipeline/wiki_curator.py` | Weekly health check: empty wikis, overlong summaries, binding drift, raw backlog, inbox backlog | domain registry → alerts (silent when healthy) |
| `pipeline/domain_autocreate.py` | Candidate-domain governance: frozen by default (`--merge-only`), only merges into existing domains or holds | `candidates.json` → merge or hold |
| `pipeline/wiki_split.py` `backfill_split.py` `conv2wiki.py` `wiki_audit.py` `kb.py` | Split migration / thin out oversized sources / L1→wiki personal sync / read-only audit / KS & Meta CLI | — |

## How to use it

### Prerequisites

- **Python 3.9+**. Core scripts are stdlib-only; only the MCP service needs `pip install -r requirements.txt` (`uvicorn` + `mcp` 1.x).
- A running **TDAI deployment**: Knowledge service (default `http://127.0.0.1:8424/v3`), core (`register` / meta asset / agent bindings), and a few `llm_wiki` domains already created.
- An **OpenAI-compatible LLM endpoint** (used by routing classification and ingest compilation).

### Install and configure

```bash
git clone https://github.com/xiaoxi-kobo/tdai-wiki-domain-kit.git && cd tdai-wiki-domain-kit
cp config.example.env .env          # every variable is documented inline
cp docs/domain-map.example.json domain_map.json   # replace with your domains
pip install -r requirements.txt     # optional if you only run the core scripts
```

Minimum required values: knowledge-service URL and `KNOWLEDGE_SERVICE_KEY`, core URL and key, `TDAI_TEAM_ID / TDAI_USER_ID / TDAI_AGENT_ID`, `MEMORY_LLM_BASE_URL / API_KEY`, `TDAI_DOMAIN_MAP`.

`domain_map.json` is the registry `slug → {wiki_id, name, summary, bind, aliases, max_pages}` (see `docs/domain-map.example.json`). Recommended flags:

- `TDAI_FREEZE_DOMAINS=1` — freeze the physical domains, no new wikis.
- `TDAI_AUTO_RENDER_VIEWS=1` — re-render the grouped `index.md` after each successful compile.

Embeddings are optional: set `MEMORY_EMBEDDING_*` to enable vector recall; otherwise it degrades to title/alias + FTS5 automatically.

### Run the tests first

```bash
python3 -m unittest discover -s tests -q
```

The suite is dependency-free and includes a **secret-leak scanner** (credential keys, real IDs, private hostnames and non-loopback IPs are forbidden in the repo).

### Main path A: L1 → domains (daily)

```bash
python3 pipeline/domain_router.py --dry-run    # dry run: filter + route, writes nothing
python3 pipeline/domain_router.py --apply      # write raw via the gateway → trigger transactional compile
```

Items the router isn't sure about never get forced into a domain — they land in `inbox/` for you.

### Main path B: external AIs over MCP

```bash
python3 -c "import secrets;print(secrets.token_urlsafe(32))" > token && chmod 600 token
python3 mcp/server.py          # Streamable HTTP, 127.0.0.1:8793/mcp by default
```

Point your MCP client at it as an HTTP server (the `Authorization: Bearer` token is the one you just generated):

```json
{
  "mcpServers": {
    "tdai-wiki": {
      "type": "http",
      "url": "http://127.0.0.1:8793/mcp",
      "headers": { "Authorization": "Bearer <your token>" }
    }
  }
}
```

Tools: `wiki_domains` `wiki_search` `wiki_views` `wiki_read` `wiki_list` `wiki_sources` `wiki_source_read` `wiki_write` `wiki_compile` `wiki_status` `wiki_inbox` `wiki_inbox_resolve` `wiki_delete_page` `wiki_delete_source`.
`wiki_write` goes through the unified gateway (Merge Hints → transactional compile) and is protected by the token.

### Governance commands (always `--dry-run` first)

```bash
python3 pipeline/wiki_views.py --all --apply                     # re-render grouped index for all domains
python3 pipeline/wiki_gc.py --dry-run --semantic                # same-name merge + semantic duplicate report
python3 pipeline/wiki_merge.py --plan docs/merge-plan.example.json --dry-run   # preview a domain merge
python3 pipeline/wiki_curator.py                                 # weekly health check (outputs only on problems)
python3 pipeline/wiki_audit.py --json audit.json                 # read-only full audit
python3 mcp/inbox_ops.py list                                    # pending inbox items
python3 mcp/semantic_index.py rebuild                            # rebuild the semantic sidecar
```

### Suggested schedule

```cron
10 8 * * *  python3 pipeline/domain_router.py --apply
0 22 * * 0  python3 pipeline/wiki_gc.py --apply
20 8 * * 1  python3 pipeline/wiki_curator.py
```

### Pitfalls worth knowing

- **`mcp` 2.x is incompatible**: 2.x renamed `FastMCP` to `MCPServer`; `mcp/server.py` targets 1.x, so install `mcp<2`.
- **Compiler output budget**: the most common `ingest` failure is the model burning its budget on reasoning and returning nothing. Keep raw files at ≤4 items (`CHUNK ≤ 4`); don't starve routing/filter prompts of max_tokens.
- **`locked: true`**: pages written through `/wiki/page/write` are locked; after merges/migrations use `--unlock-migrated` as needed, or later writes won't update them.
- **Routing threshold**: low-confidence → inbox beats a wrong domain; exact title/alias hits in `router.py` take priority over the LLM.

## License

[MITNC-1.0](LICENSE) (MIT + NO CLAUDE).
