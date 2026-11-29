# Memory

Status (2026-11-29): built, unit and contract tested in CI (`tests/test_memory.py`,
`tests/contract/test_memory.py` on the real pgvector image). Not yet run on a live stack.

An opt-in MCP server that gives agents a namespaced memory: `remember` a self-contained statement, `recall`
it later by meaning or by keyword. It lives in the stack's own Postgres (`workspace.namespaces`,
`workspace.memories`) with pgvector. There is no other store, and no model inside it: the calling agent
decides what is worth keeping.

## Readable first

One row holds the text and the vector made from it, and every write changes both in one transaction, so
they cannot drift apart:

- `remember` embeds first, then inserts text and vector together. If embedding fails, the text is saved
  with a NULL vector and the reply is `stored_unindexed`. Keyword search finds it at once, and the
  `memory-embed` job embeds it later.
- `update_memory` with new text writes the new text with its new vector, or with none if embedding fails.
  It never leaves the old vector on new text.
- `memory-embed` writes a vector only if the row still holds the text the vector was made from.
- Rows with no vector are plain SQL: `SELECT id, namespace, content FROM workspace.memories WHERE embedding IS NULL`.

The readable copy is exported daily as Markdown and JSONL per namespace (below), and the `backup-data` job
takes both the export and the database dump.

## Turn it on

1. Add `memory` to `COMPOSE_PROFILES` (or `clients/canopy components add memory` once `add` is built), and
   keep an `EMBED_PROVIDER` set: memory embeds through the API like the catalogue does.
2. Register it on the gateway in `agent-data/config/servers.json`, and put it in a group:

   ```json
   {"name": "memory", "transport": "streamable_http", "url": "http://memory:3000/mcp",
    "description": "Namespaced memory: remember and recall"}
   ```

3. `clients/canopy up`, then `clients/canopy apply`. Create a first namespace with `create_namespace`, or
   seed some with `MEMORY_SEED_NAMESPACES="core=Basic facts that are always true;work=Projects and colleagues"`
   (created on start when absent, never changed).

The API learns the component is on from `COMPOSE_PROFILES`, which compose passes to it as `CANOPY_PROFILES`.
That turns on the operator routes and the default jobs. With a `jobs.json` of your own, add them yourself:
`{"name": "memory-embed", "every": "15m"}` and `{"name": "memory-export", "every": "1d"}`.

| Setting | Default | What it does |
| --- | --- | --- |
| `MEMORY_DUP_THRESHOLD` | `0.88` | Cosine at or above which `remember` treats a new text as a restatement of one in the same namespace |
| `MEMORY_ALLOWED_NAMESPACES` | empty | A restricted view (below) |
| `MEMORY_SEED_NAMESPACES` | empty | `name=description;name=description`, created on start |
| `RERANK_MODEL`, `RERANK_API_KEY` | empty | The catalogue's hosted reranker; empty means no rerank, and no memory text leaves the host for it |
| `MEMORY_RERANK_TIMEOUT_SEC` | `3` | Past this, `recall` keeps the fused order and says `degraded` |
| `MEMORY_HNSW_EF_SEARCH` | `200` | `SET LOCAL hnsw.ef_search` for `recall`'s vector half and the restatement check. pgvector's default of 40 drops true neighbours: on a store of about 14,000 memories, a record an exact scan ranked 8th was missing at 40 and found at 100. Higher is more exact and slower |

## Tools

Replies are compact JSON text, with no `structuredContent`.

| Tool | Does |
| --- | --- |
| `list_namespaces()` | Name, description and count of each |
| `create_namespace(name, description)` | Names match `[a-z0-9][a-z0-9-]{0,39}` |
| `remember(text, namespace="core", tags, source, allow_duplicate=false)` | Refuses an unknown namespace. The same text (case and whitespace aside), or a cosine of `MEMORY_DUP_THRESHOLD` or more in the same namespace, returns the existing memory as `duplicate` and stores nothing |
| `recall(query, namespaces=null, limit=6, min_score=0.35, full=false, rerank=true)` | Hybrid search, below |
| `list_memories(namespace, limit=100, offset=0)` | Oldest first, with `total` |
| `update_memory(memory_id, text, namespace, tags, source)` | Only the fields passed change; new text is embedded again in the same write |
| `forget(memory_id)` | Deletes one |
| `describe_namespace(name, description)` | Maintenance |
| `delete_namespace(name)` | Maintenance; refuses a namespace that still holds memories |
| `merge_namespace(source, target, delete_source=true, description="")` | Maintenance; moves rows, keeping ids, tags and vectors |
| `find_duplicates(namespace=null, threshold=0.97, limit=50, only_cross_namespace=false)` | Maintenance, read-only: groups of the same text or of vectors at `threshold` or above |

**Recall.** The vector top 50 (cosine at least `min_score`) and the Postgres full-text top 50 (config
`simple`, any of the query's words, ranked by `ts_rank_cd`) are fused by `ranking.fuse`, the catalogue's
reciprocal rank fusion with vectors weighted 3:1. A row with no vector yet ranks on its keyword place
in both halves, as in the catalogue. Hits with the same text (lowercased, whitespace collapsed) become one,
with the other namespaces in `also_in`. The top 30 then go to the hosted reranker with their text. The
reply says `reranked` (the model) or `degraded` (why not: no query vector, or the reranker failed). Each
hit has `score`, its cosine with the query, when it has a vector, and `rerank_score` when the reranker
scored it. Texts over 600 characters are cut, with `truncated` set to the full length, unless `full=true`.

## A restricted view

A second container from the same image and database, with `MEMORY_ALLOWED_NAMESPACES=<name>,<name>`, sees
and writes only those namespaces: everything else is absent from list, recall, read, update and forget,
`create_namespace` refuses, and the maintenance tools are not served (they act across namespaces). Add it
in your overlay's `compose.override.yaml` and register it as its own upstream, in that person's group only:

```yaml
services:
  memory-shared:
    image: danielrosehill/canopy:${CANOPY_TAG:-v1}
    profiles: [memory]
    command: ["python", "-m", "canopy.memory", "serve"]
    restart: unless-stopped
    networks: [canopy]
    environment:
      CANOPY_DATABASE_URL: postgres://canopy:${CANOPY_DB_PASSWORD:-canopy}@db:5432/canopy
      EMBED_PROVIDER: ${EMBED_PROVIDER:-}
      RERANK_MODEL: ${RERANK_MODEL:-}
      RERANK_API_KEY: ${RERANK_API_KEY:-}
      MEMORY_ALLOWED_NAMESPACES: shared,recipes
    volumes:
      - ${CANOPY_DATA:-${HOME}/canopy/data}/api:/api:ro
```

```json
{"name": "memory-shared", "transport": "streamable_http", "url": "http://memory-shared:3000/mcp"}
```

## Export

The `memory-export` job writes `$CANOPY_DATA/memory-export/`: `<namespace>.md` to read,
`<namespace>.jsonl` to import, and `namespaces.json` (`{"name": "description"}`). Files are written only when
they change, and a namespace that is gone loses its files. The JSONL has no vectors; for a move to another
store, take them too:

```
canopy compose exec -T memory python -m canopy.memory export /tmp/out --embeddings
curl -H "Authorization: Bearer $TOKEN" "http://127.0.0.1:8090/v1/memory/export?embeddings=true" > all.jsonl
```

Operators also have `GET /v1/memory/stats`, `/v1/memory/namespaces` and
`/v1/memory/namespaces/{name}/memories` (docs/api.md).

## Import

One JSON object per line. Ids, times and vectors are kept as given, so nothing is embedded again:

| Field | Required | Notes |
| --- | --- | --- |
| `id` | yes | A UUID; kept |
| `namespace` | yes | Made if missing, with its description from `--namespaces` |
| `text` | yes | |
| `created` | yes | ISO 8601 |
| `updated` | no | ISO 8601; defaults to `created` |
| `tags` | no | List of strings |
| `source` | no | |
| `embedding` | no | 1024 numbers. Without it the row is embedded by `memory-embed` |
| `embed_model` | no | The canonical model name (`system.model_map`). Defaults to `--embed-model`, else `EMBED_MODEL`. Recall uses only vectors from `EMBED_MODEL` |

Any other field is kept in the row's `extra` and exported back out. The import is all or nothing: one bad
record stops it, names its line, and writes nothing. An id that exists is skipped, or overwritten with
`--replace`. `--dry-run` checks and counts.

```
canopy compose exec -T memory python -m canopy.memory import - --dry-run < all.jsonl
canopy compose exec -T memory python -m canopy.memory import - < all.jsonl
```

`--namespaces FILE` reads `namespaces.json` from an export (a path inside the container). With the
`memory` component off, `canopy compose run --rm memory python -m canopy.memory import ...` does the same.
