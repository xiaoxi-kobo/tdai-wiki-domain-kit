[中文](README.zh.md) | English

# tdai-wiki-domain-kit

Capability code for running **TDAI Knowledge (llm_wiki)** as a **multi-domain knowledge base**: domain routing, auto domain creation, domain splitting, in-domain dedupe/GC, full-library audit, an MCP read/write service, and a transactional LLM compile pipeline with snapshot / QA / rollback.

> This is a **capability** repo: code only — no data, no wiki content, no real domain entries. It ran in a real deployment (mostly Python stdlib; the MCP side needs only `mcp` + `uvicorn`). Internal IDs / hosts / paths were replaced with env vars and placeholders when extracting it.
> It is not a one-click installer: you need a TDAI Knowledge (KS) service, a `domain_map.json` registry, and an OpenAI-compatible LLM endpoint.

## Who it is for

**Built for TDAI first.** This project talks directly to **TDAI (TencentDB-Agent-Memory)'s Knowledge / llm_wiki service** (KS):

- a `wiki_id` in `domain_map.json` is one TDAI Knowledge wiki — one domain = one isolated wiki;
- all reads/writes go through TDAI APIs: `/wiki/create|get|ingest|raw/*|page/*|search` (wrapped by `kb.py`), plus `/v3/meta/*` (agent binding) and `/v3/knowledge/*`;
- `mcp/` wraps TDAI's `raw → ingest → wiki page` loop into an MCP surface shared by multiple AIs;
- the compile transaction in `mcp/xworker.py` is built around TDAI's `ingest` state machine, `index.db` and the `knowledge.db` row (snapshot / QA / rollback + hub restart to refresh the cached index);
- `pipeline/domain_router.py` and `domain_autocreate.py` take TDAI L1 atomic memories as input.

**What stock TDAI does not have — exactly what this project adds:** a multi-domain registry, write-side routing (writers never pick a domain), auto create/merge of domains, domain split/migration, in-domain dedupe GC, read-only audit, a shared MCP write surface for many AIs, and a transactional compile pipeline with snapshot / QA / rollback.

**The generic parts port to any wiki / knowledge base.** The methods do not depend on TDAI — the target only needs four interfaces: *domain = isolated unit, raw input, compile-to-pages, enumerable pages*:

| Capability | Files | Coupling to TDAI |
|---|---|---|
| Write routing (same-title → BM25 → LLM → inbox) | `mcp/router.py` | replace the search call in `wlib.k()` and the page fields |
| Batch routing / candidate pool | `pipeline/domain_router.py` | swap in any note/memory source |
| Auto create/merge with hard guards | `pipeline/domain_autocreate.py` | replace create-wiki with the target's create API |
| Domain split (copy → read-back verify → delete source, re-entrant) | `pipeline/wiki_split.py` | page API must allow write / read-back / delete |
| In-domain dedupe GC / full audit | `pipeline/wiki_gc.py`, `wiki_audit.py` | page list + frontmatter conventions |
| Compile transaction (lock → snapshot → compile → QA → hard-fail rollback) | `mcp/xworker.py`, `xcompile.py` | replace the snapshot objects and the "trigger compile" API |

In short: **TDAI users can drop this in to add multi-domain governance; non-TDAI users can take the patterns and wire them to their own wiki.**

## Capability map (file → what it does)

| File | Capability | Input → Output |
|---|---|---|
| `pipeline/domain_router.py` | **Batch routing of L1 memories** into `domain / skip / unsure / new:<slug>`; unseen topics go to a candidate pool | L1 atomic memories → per-domain `raw/sources/*.md` + `candidates.json` |
| `pipeline/domain_autocreate.py` | **Auto create / merge domain**: ≥3 candidates per slug, LLM decides `merge / create / hold`; hard slug/name guards; at most one create per run | candidates → new wiki (+register+bind) or merge into an existing domain |
| `pipeline/wiki_split.py` | **Domain split/migration**: create new wikis, copy pages → read-back verify → delete from source, refresh structure & summaries, rewrite registry; re-entrant | `split_plan.json` → multiple domain wikis |
| `pipeline/backfill_split.py` | Split oversized raw files by `##` and re-ingest (output-budget guard) | domain wiki → smaller raws |
| `pipeline/wiki_gc.py` | **In-domain dedupe/GC**: same-title pages, monthly "fact increment" sources, near-synonym pages (entity only by prefix+1 char) | one domain → merge/delete plan (dry-run supported) |
| `pipeline/wiki_audit.py` | **Full audit** (read-only): in/cross-domain duplicate titles, near titles/bodies, dangling links (other-domain vs missing), DB page_count reconciliation | data dir → report |
| `mcp/server.py` | **MCP service**: 12 `wiki_*` tools (cross-domain search, read, raw write, trigger compile, status, inbox, guarded delete) | AI client ↔ KS |
| `mcp/router.py` | **Online write routing**: global same-title match → cross-domain BM25 → LLM classify (confidence threshold) → multi-domain tie-break → alias fallback → inbox on unsure | document → domain slug / None |
| `mcp/xworker.py` | **Compile transaction**: global lock → snapshot (wiki/raw/index.db/DB row) → ingest → poll → QA → rollback only on hard failure → refresh topic index | domain slug → new pages or rollback |
| `mcp/xcompile.py` `xchain.py` `compile_pending.py` | launcher / cron multi-domain serial run / 30-min watchdog + adaptive `max_pages` | cron → background compile |
| `mcp/topic_index.py` | Global page-topic index (first signal for same-topic matching) | pages → `state/topic_index.json` |
| `mcp/wlib.py` | Shared layer: KS API, LLM calls, registry access, audit, tolerant JSON parsing | — |
| `pipeline/kb.py` `pipeline/conv2wiki.py` | KS CLI / L1 fetch + markdown generation (shared helpers) | — |

## Design points worth reviewing

1. **Writers never pick a domain** — server-side routing; when unsure, the document goes to `inbox/` rather than a wrong domain.
2. **Only the compiler edits pages** — every AI writes raw sources; pages are generated/merged by the LLM compile step.
3. **One compile = one transaction** — global `flock`, per-domain snapshot, QA (added/modified/removed, raw referenced, dangling-link rate, missing fields, stubs), rollback on hard failure (restore files + restart hub to refresh cached index).
4. **Rollback only on two hard failures** — `ingest != ready`, or `no_effect` (zero diff and raw unreferenced); everything else is warning-only to avoid false rollbacks.
5. **Conservative merge in-domain, none across domains** — GC auto-merges only deterministic cases; near-synonyms are reported.
6. **Domains are physically isolated** — one domain = one wiki; cross-domain same-title pages are not merged and wikilinks do not resolve across domains (a deliberate trade-off, and a place to redesign).

## Quick start (things to change)

```bash
git clone <this repo> && cd tdai-wiki-domain-kit
cp config.example.env .env        # KS url/key, team/user ids, LLM endpoint, registry path
cp docs/domain-map.example.json domain_map.json   # your own domains
python3 pipeline/kb.py list
python3 pipeline/wiki_audit.py --wiki-root "$TDAI_WIKI_DATA_ROOT" --domain-map domain_map.json --db "$TDAI_KNOWLEDGE_DB"
python3 pipeline/domain_router.py --dry-run
python3 pipeline/wiki_gc.py --dry-run
python3 mcp/server.py             # put a Bearer token in ./token, chmod 600
pip install -r requirements.txt   # mcp, uvicorn
```

**Dependencies / assumptions**

- KS API surface: `/wiki/{create,get,list,ingest,raw/*,page/*,search,update-meta}`, `/v3/meta/*`, `/v3/knowledge/*` (see `kb.py`).
- `pipeline/*` is stdlib-only; `mcp/*` needs `mcp` (FastMCP) and `uvicorn`.
- `wiki_audit.py` / `xworker.py` assume `sudo` access to read the docker volume and restart the hub container; paths/container are env-overridable.
- Real domain lists, page formats and `wiki/schema.md` write rules are deployment content and are not included.

## Explicitly not included

- Real domain entries, pages, raw sources, audit numbers (only `docs/domain-map.example.json`).
- Hub image patches (`LLM_MAX_TOKENS`, `reasoning_effort`, file-marker parsing, compile-time slug dedupe) — those live in deployment Dockerfile patch scripts, not here.
- Any token / key / internal host.

## License

[MITNC-1.0](LICENSE) (MIT + NO CLAUDE).
