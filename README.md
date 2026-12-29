[中文](README.zh.md) | English

# tdai-wiki-domain-kit

Capability code for running **TDAI Knowledge (`llm_wiki`)** as a **unified multi-AI memory & wiki system** compatible with both TDAI-native automatic injection (`agent-fixed-asset` + L1) and external MCP clients: unified write gateway, lightweight SQLite semantic/alias sidecar, Merge Hint anti-duplication, safe N→1 domain consolidation, virtual topic views, inbox resolution, dedupe GC, read-only audit, and transactional LLM compilation with snapshot / QA / rollback.

> **Capability-only repository**: code, docs, example configs, and unit tests only — **zero real data, wiki content, personal IDs, private hosts, or credentials**. All deployment parameters come from environment variables or a gitignored `.env`.

## Architecture Overview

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

### Key Upgrades
1. **Freeze physical domains + virtual topic views**: Keep 5–8 stable coarse-grained TDAI `llm_wiki` spaces (`TDAI_FREEZE_DOMAINS=1` disables automatic physical wiki proliferation by default). Fine-grained human organization moves into frontmatter `topic` metadata rendered by `pipeline/wiki_views.py` and exposed via MCP `wiki_views` — split or merge categories by editing tags with zero wiki migration or broken wikilinks.
2. **Single Unified Write Gateway**: Both TDAI-native L1 ingestion (`pipeline/domain_router.py`) and external MCP writes (`mcp/server.py`) share the exact same `mcp/router.py` + `mcp/gateway.py` + `mcp/xchain.py` transactional compile pipeline.
3. **Sidecar Semantic Recall + Merge Hint Injection**: `mcp/semantic_index.py` (pure Python stdlib SQLite + FTS5 + optional Matryoshka-truncated L2 embeddings cached by content hash; ~2MB RAM per 1,000 pages) recalls existing canonical pages before writing raw files and prepends explicit Merge Hints so small compiler models (such as Hunyuan 4-Flash) update existing pages instead of spawning near-duplicate pages.
4. **Safe N→1 Domain Merge & Inbox Resolution**: `pipeline/wiki_merge.py` safely merges domains (collision paragraph/alias/source merge, filename disambiguation, optional `--unlock-migrated`, paginated `agent-fixed-asset` binding migration, read-only cold retention of retired wikis); `mcp/inbox_ops.py` + `wiki_inbox_resolve` close the inbox retry/assign/discard loop.

## Quick Start & Tests

```bash
git clone https://github.com/xiaoxi-kobo/tdai-wiki-domain-kit.git && cd tdai-wiki-domain-kit
cp config.example.env .env
cp docs/domain-map.example.json domain_map.json

# Run full automated test suite + secret leak scanner (stdlib only, Python 3.9+)
python3 -m unittest discover -s tests -v

python3 mcp/semantic_index.py rebuild
python3 pipeline/domain_router.py --dry-run
python3 pipeline/wiki_merge.py --plan docs/merge-plan.example.json --dry-run
python3 pipeline/wiki_views.py --all --dry-run
python3 pipeline/wiki_gc.py --dry-run --semantic
python3 pipeline/wiki_curator.py

pip install -r requirements.txt
python3 mcp/server.py
```

## License

[MITNC-1.0](LICENSE) (MIT + NO CLAUDE).
