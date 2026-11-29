"""Memory: namespaced memories for agents, in the stack's Postgres with pgvector (docs/memory.md).

Readable first. `workspace.memories` holds the text and the vector made from it in one row, and every
write changes both in one transaction, so they cannot drift apart. Embedding happens before the
transaction; if it fails the text is saved with a NULL vector (`stored_unindexed`), keyword search
still finds it, and the `memory-embed` job embeds it later. Nothing else stores memories.

There is no model in here. The calling agent decides what is worth remembering and writes it as a
self-contained statement; this stores, deduplicates and retrieves.

    python -m canopy.memory serve                        the MCP server (component `memory`)
    python -m canopy.memory import FILE... [options]     load JSONL, keeping ids, times and vectors
    python -m canopy.memory export DIR [--embeddings]    Markdown and JSONL per namespace

Import options: --namespaces FILE (namespaces.json from an export), --replace (overwrite ids that
exist), --dry-run (check and count, write nothing), --embed-model NAME (for vectors given without one).
FILE may be `-` for standard input.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import uuid
from collections.abc import Callable, Iterable, Iterator
from datetime import datetime, timezone
from pathlib import Path

import numpy as np

from . import ranking

NS_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,39}")
DIM = 1024   # the column type, vector(1024)
# A new memory at or above this cosine against one in the same namespace is a restatement. Measured on
# bge-m3: paraphrases of one fact 0.90-0.97, different facts about one person 0.67-0.74, one fact in
# two languages about 0.79 (so a restatement in another language is not caught). 0.92 missed a 0.90.
DUP_THRESHOLD = float(os.environ.get("MEMORY_DUP_THRESHOLD", "0.88"))
RECALL_TEXT_CHARS = 600   # long imported chunks would otherwise fill the reply
CANDIDATES = 50           # per half of the hybrid search
RERANK_CANDIDATES = int(os.environ.get("MEMORY_RERANK_CANDIDATES", "30"))
RERANK_TIMEOUT = float(os.environ.get("MEMORY_RERANK_TIMEOUT_SEC", "3"))
RERANK_DOC_CHARS = 1500
# pgvector's HNSW default, hnsw.ef_search=40, drops true neighbours: on a store of about 14,000 memories
# a record ranked 8th by an exact scan was missing at 40 and found at 100. Set per transaction.
HNSW_EF_SEARCH = max(1, int(os.environ.get("MEMORY_HNSW_EF_SEARCH") or 200))
QUERY_EMBED_TIMEOUT = float(os.environ.get("MEMORY_EMBED_TIMEOUT_SEC", "8"))
EMBED_BATCH = 32
MAINTENANCE = ("describe_namespace", "delete_namespace", "merge_namespace", "find_duplicates")
EXPORT_DIR = Path(os.environ.get("CANOPY_MEMORY_EXPORT_DIR", "/memory-export"))
_WORD = re.compile(r"[^\W_]+")
COLUMNS = "id::text AS id, namespace, content, tags, source, created_at, updated_at"


def env_list(name: str) -> frozenset[str]:
    return frozenset(x.strip() for x in os.environ.get(name, "").split(",") if x.strip())


def enabled() -> bool:
    """Whether the `memory` component is on. compose passes COMPOSE_PROFILES to `api` as CANOPY_PROFILES."""
    return "memory" in env_list("CANOPY_PROFILES")


def norm_text(text: str) -> str:
    """What makes two texts the same memory: case and whitespace aside."""
    return " ".join(text.lower().split())


def iso(dt: datetime | None, exact: bool = False) -> str | None:
    if dt is None:
        return None
    dt = dt.astimezone(timezone.utc)
    return (dt.isoformat() if exact else dt.strftime("%Y-%m-%dT%H:%M:%S")).replace("+00:00", "") + "Z"


def unit(v) -> np.ndarray:
    a = np.asarray(v, dtype=np.float32)
    if a.shape != (DIM,):
        raise ValueError(f"a vector must have {DIM} dimensions, not {a.shape[0] if a.ndim else 0}")
    return a / (np.linalg.norm(a) or 1.0)


def as_array(v) -> np.ndarray:
    """A vector read from Postgres: pgvector gives a `Vector`, not a numpy array."""
    return np.asarray(v.to_numpy() if hasattr(v, "to_numpy") else v, dtype=np.float32)


def is_uuid(value: object) -> bool:
    try:
        uuid.UUID(str(value))
        return True
    except ValueError:
        return False


def fmt(r, score: float | None = None) -> dict:
    """One memory as the tools show it."""
    out = {"id": r["id"], "namespace": r["namespace"], "text": r["content"]}
    if r["tags"]:
        out["tags"] = list(r["tags"])
    if r["source"]:
        out["source"] = r["source"]
    out["created"] = iso(r["created_at"])
    if r["updated_at"] and iso(r["updated_at"]) != out["created"]:
        out["updated"] = iso(r["updated_at"])
    if score is not None:
        out["score"] = round(float(score), 3)
    return out


def clip(m: dict, chars: int = RECALL_TEXT_CHARS) -> dict:
    t = m["text"]
    if len(t) > chars:
        m["text"] = t[:chars - 1] + "…"
        m["truncated"] = len(t)
    return m


def collapse(rows: list[dict]) -> list[dict]:
    """Rows in rank order, one per distinct text. The first of a text stays where it ranked, and the
    other namespaces holding the same text go in its `also_in`."""
    first: dict[str, dict] = {}
    out = []
    for r in rows:
        key = norm_text(r["content"])
        if key in first:
            keep = first[key]
            if r["namespace"] != keep["namespace"] and r["namespace"] not in keep.setdefault("also_in", []):
                keep["also_in"].append(r["namespace"])
            continue
        first[key] = r = dict(r)
        out.append(r)
    return out


def tsquery(query: str) -> str:
    """Any of the query's words, for `to_tsquery('simple', ...)`. Bare letters and digits only, so nothing
    in a query reaches the tsquery syntax."""
    words = list(dict.fromkeys(w for w in _WORD.findall(query.lower()) if len(w) > 1))
    return " | ".join(words[:32])


def dumps(obj) -> str:
    """Compact JSON text: every result goes straight into the model's context."""
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


class Memories:
    """Every read and write. `allowed`, when not empty, is a restricted view: only those namespaces
    exist for it, and nothing outside them can be read or written. `embed` turns texts into vectors
    and raises when it cannot."""

    def __init__(self, db, embed: Callable[[list[str]], list], embed_model: str,
                 allowed: Iterable[str] = (), rerank: Callable[..., list[str]] | None = None,
                 dup_threshold: float = DUP_THRESHOLD):
        self.db, self.embed, self.embed_model = db, embed, embed_model
        self.allowed = frozenset(allowed)
        self.rerank = rerank if rerank is not None else self._hosted_rerank
        self.dup_threshold = dup_threshold

    # --- namespaces -------------------------------------------------------------------

    def namespaces(self) -> dict[str, str]:
        rows = self.db.execute("SELECT name, coalesce(description, '') AS d FROM workspace.namespaces ORDER BY name")
        return {r["name"]: r["d"] for r in rows if not self.allowed or r["name"] in self.allowed}

    def counts(self) -> dict[str, int]:
        return {r["namespace"]: r["n"] for r in self.db.execute(
            "SELECT namespace, count(*) AS n FROM workspace.memories GROUP BY namespace")}

    def check_ns(self, namespace: str) -> str | None:
        known = self.namespaces()
        if namespace not in known:
            return (f"Unknown namespace {namespace!r}. Existing: {', '.join(sorted(known))}. "
                    "Use create_namespace first if it is genuinely new.")
        return None

    def list_namespaces(self) -> dict:
        counts = self.counts()
        return {"namespaces": [{"name": n, "description": d, "count": counts.get(n, 0)}
                               for n, d in self.namespaces().items()]}

    def _put_namespace(self, name: str, description: str) -> None:
        self.db.execute("INSERT INTO workspace.namespaces (name, description) VALUES (%s, %s) "
                        "ON CONFLICT (name) DO UPDATE SET description = EXCLUDED.description", (name, description))

    def create_namespace(self, name: str, description: str) -> str:
        if self.allowed:
            return (f"This view is limited to {', '.join(sorted(self.allowed))}; "
                    "new namespaces are created in the full store.")
        if not NS_RE.fullmatch(name or ""):
            return f"Invalid name {name!r}: lowercase letters, digits and dashes, max 40 chars."
        if name in self.namespaces():
            return f"Namespace {name!r} already exists."
        self._put_namespace(name, (description or "").strip())
        return f"Created namespace {name!r}."

    def seed(self, spec: str) -> list[str]:
        """`name=description;name=description`: created when absent, never changed."""
        made = []
        for pair in filter(None, (s.strip() for s in spec.split(";"))):
            name, _, desc = pair.partition("=")
            name = name.strip()
            if NS_RE.fullmatch(name) and self.db.execute(
                    "INSERT INTO workspace.namespaces (name, description) VALUES (%s, %s) "
                    "ON CONFLICT (name) DO NOTHING RETURNING name", (name, desc.strip())).fetchone():
                made.append(name)
        return made

    # --- one memory -------------------------------------------------------------------

    def get(self, memory_id: str):
        if not is_uuid(memory_id):
            return None
        r = self.db.execute(f"SELECT {COLUMNS} FROM workspace.memories WHERE id = %s", (str(memory_id),)).fetchone()
        if r is None or (self.allowed and r["namespace"] not in self.allowed):
            return None
        return r

    def _hnsw(self) -> None:
        """Inside a transaction, before a vector query: a filter must not starve the result, and the
        search list must be wide enough to keep true neighbours (HNSW_EF_SEARCH)."""
        self.db.execute("SET LOCAL hnsw.iterative_scan = strict_order")
        self.db.execute(f"SET LOCAL hnsw.ef_search = {HNSW_EF_SEARCH:d}")

    def _vector(self, text: str) -> np.ndarray:
        return unit(self.embed([text])[0])

    def _same_text(self, namespace: str, text: str):
        return self.db.execute(
            f"SELECT {COLUMNS} FROM workspace.memories WHERE namespace = %s "
            "AND lower(btrim(regexp_replace(content, '\\s+', ' ', 'g'))) = %s ORDER BY created_at LIMIT 1",
            (namespace, norm_text(text))).fetchone()

    def _nearest(self, namespace: str, vec: np.ndarray):
        with self.db:
            self._hnsw()
            return self.db.execute(
                f"SELECT {COLUMNS}, 1 - (embedding <=> %s) AS score FROM workspace.memories "
                "WHERE namespace = %s AND embedding IS NOT NULL AND embed_model = %s "
                "ORDER BY embedding <=> %s LIMIT 1", (vec, namespace, self.embed_model, vec)).fetchone()

    def remember(self, text: str, namespace: str = "core", tags: list[str] | None = None, source: str = "",
                 allow_duplicate: bool = False) -> dict | str:
        text = (text or "").strip()
        if not text:
            return "text is required."
        if err := self.check_ns(namespace):
            return err
        hint = "Not stored. Use update_memory if the fact changed, or allow_duplicate=true."
        if not allow_duplicate and (same := self._same_text(namespace, text)):
            return {"result": "duplicate", "existing": fmt(same, 1.0), "hint": hint}
        try:
            vec = self._vector(text)
        except Exception as e:  # noqa: BLE001 - the text is saved anyway, and embedded later
            row = self._insert(namespace, text, tags, source, None)
            return {"result": "stored_unindexed", "memory": fmt(row),
                    "hint": f"Saved, but not found by meaning until the next memory-embed run "
                            f"({type(e).__name__}: {str(e)[:200]})."}
        if not allow_duplicate:
            near = self._nearest(namespace, vec)
            if near is not None and near["score"] >= self.dup_threshold:
                return {"result": "duplicate", "existing": fmt(near, near["score"]), "hint": hint}
        return {"result": "stored", "memory": fmt(self._insert(namespace, text, tags, source, vec))}

    def _insert(self, namespace: str, text: str, tags, source: str, vec):
        return self.db.execute(
            f"INSERT INTO workspace.memories (namespace, content, tags, source, embedding, embed_model) "
            f"VALUES (%s, %s, %s, %s, %s, %s) RETURNING {COLUMNS}",
            (namespace, text, list(tags or []), source or None, vec,
             self.embed_model if vec is not None else None)).fetchone()

    def update(self, memory_id: str, text: str = "", namespace: str = "", tags: list[str] | None = None,
               source: str = "") -> dict | str:
        r = self.get(memory_id)
        if r is None:
            return f"No memory {memory_id!r}."
        if namespace and (err := self.check_ns(namespace)):
            return err
        sets, args = ["updated_at = now()"], []
        if namespace:
            sets.append("namespace = %s"); args.append(namespace)
        if tags is not None:
            sets.append("tags = %s"); args.append(list(tags))
        if source:
            sets.append("source = %s"); args.append(source)
        text = (text or "").strip()
        out: dict = {"result": "updated"}
        if text and text != r["content"]:
            # The new text and its vector, or the new text and no vector: never the old vector.
            try:
                vec, model = self._vector(text), self.embed_model
            except Exception as e:  # noqa: BLE001
                vec, model = None, None
                out["hint"] = (f"Saved, but not found by meaning until the next memory-embed run "
                               f"({type(e).__name__}: {str(e)[:200]}).")
            sets += ["content = %s", "embedding = %s", "embed_model = %s"]
            args += [text, vec, model]
        row = self.db.execute(f"UPDATE workspace.memories SET {', '.join(sets)} WHERE id = %s RETURNING {COLUMNS}",
                              (*args, r["id"])).fetchone()
        return out | {"memory": fmt(row)}

    def forget(self, memory_id: str) -> dict | str:
        r = self.get(memory_id)
        if r is None:
            return f"No memory {memory_id!r}."
        self.db.execute("DELETE FROM workspace.memories WHERE id = %s", (r["id"],))
        return {"result": "deleted", "memory": fmt(r)}

    def list_memories(self, namespace: str, limit: int = 100, offset: int = 0) -> dict | str:
        if err := self.check_ns(namespace):
            return err
        limit, offset = max(1, min(int(limit), 500)), max(0, int(offset))
        rows = self.db.execute(f"SELECT {COLUMNS} FROM workspace.memories WHERE namespace = %s "
                               "ORDER BY created_at, id LIMIT %s OFFSET %s", (namespace, limit, offset))
        return {"namespace": namespace, "total": self.counts().get(namespace, 0), "offset": offset,
                "memories": [fmt(r) for r in rows]}

    # --- recall -----------------------------------------------------------------------

    def recall(self, query: str, namespaces: list[str] | None = None, limit: int = 6, min_score: float = 0.35,
               full: bool = False, rerank: bool = True) -> dict | str:
        """Hybrid: the vector top-N (at least `min_score`) and the full-text top-N, fused as the catalogue
        fuses them, one hit per distinct text, then reranked. Each hit's `score` is its cosine."""
        if self.allowed:
            if bad := sorted(set(namespaces or []) - self.allowed):
                return f"Not available here: {', '.join(bad)}. Namespaces: {', '.join(sorted(self.allowed))}."
            namespaces = namespaces or sorted(self.allowed)
        limit = max(1, min(int(limit), 50))
        where, args = ("namespace = ANY(%s)", [list(namespaces)]) if namespaces else ("TRUE", [])
        degraded = []
        vec = None
        try:
            vec = unit(self.embed([query])[0])
        except Exception as e:  # noqa: BLE001 - keyword search still answers
            degraded.append(f"semantic search unavailable, keyword only: {type(e).__name__}: {str(e)[:200]}")
        vector_ids: list[str] = []
        if vec is not None:
            with self.db:
                self._hnsw()
                hits = self.db.execute(
                    f"SELECT id::text AS id, 1 - (embedding <=> %s) AS score FROM workspace.memories "
                    f"WHERE {where} AND embedding IS NOT NULL AND embed_model = %s "
                    "ORDER BY embedding <=> %s LIMIT %s", [vec, *args, self.embed_model, vec, CANDIDATES])
            vector_ids = [h["id"] for h in hits if h["score"] >= min_score]
        keyword_ids, unembedded = [], set()
        if words := tsquery(query):
            for h in self.db.execute(
                    f"SELECT m.id::text AS id, (m.embedding IS NULL OR m.embed_model IS DISTINCT FROM %s) AS pending "
                    f"FROM workspace.memories m, to_tsquery('simple', %s) q WHERE m.tsv @@ q AND {where} "
                    "ORDER BY ts_rank_cd(m.tsv, q) DESC, m.created_at LIMIT %s",
                    [self.embed_model, words, *args, CANDIDATES]):
                keyword_ids.append(h["id"])
                if h["pending"]:
                    unembedded.add(h["id"])
        order = list(ranking.fuse(keyword_ids, vector_ids, unembedded=unembedded))
        rows = self._rows(order, vec)
        ranked = collapse([rows[i] for i in order if i in rows])
        out: dict = {"query": query}
        if rerank and ranking.RERANK_MODEL and len(ranked) > 1:
            head = ranked[:RERANK_CANDIDATES]
            scores: dict[str, float] = {}
            try:
                best = self.rerank(query, head, scores)
                by_id = {r["id"]: r for r in head}
                ranked = [by_id[i] for i in best] + ranked[len(head):]
                for r in ranked:
                    if r["id"] in scores:
                        r["rerank_score"] = round(scores[r["id"]], 3)
                out["reranked"] = ranking.RERANK_MODEL
            except Exception as e:  # noqa: BLE001 - the fused order stands
                degraded.append(f"rerank unavailable ({type(e).__name__}), fused order")
        if degraded:
            out["degraded"] = "; ".join(degraded)
        hits = []
        for r in ranked[:limit]:
            m = fmt(r, r["cosine"])
            for k in ("rerank_score", "also_in"):
                if k in r:
                    m[k] = r[k]
            hits.append(m if full else clip(m))
        return out | {"count": len(hits), "memories": hits}

    def _rows(self, ids: list[str], vec) -> dict[str, dict]:
        if not ids:
            return {}
        cosine = "CASE WHEN embedding IS NOT NULL AND embed_model = %s THEN 1 - (embedding <=> %s) END" \
            if vec is not None else "NULL::float8"
        args = [self.embed_model, vec] if vec is not None else []
        return {r["id"]: dict(r) for r in self.db.execute(
            f"SELECT {COLUMNS}, {cosine} AS cosine FROM workspace.memories WHERE id = ANY(%s::uuid[])",
            [*args, ids])}

    def _hosted_rerank(self, query: str, head: list[dict], scores: dict) -> list[str]:
        """The catalogue's rerank call, on the memories' text. OpenRouter is asked not to keep it."""
        extra = {"provider": {"data_collection": "deny"}} if "openrouter.ai" in ranking.RERANK_URL else None
        return ranking.rerank(query, [{"id": r["id"]} for r in head], timeout=RERANK_TIMEOUT, scores=scores,
                              documents=[r["content"][:RERANK_DOC_CHARS] for r in head], extra=extra)

    # --- maintenance --------------------------------------------------------------------

    def describe_namespace(self, name: str, description: str) -> dict | str:
        if err := self.check_ns(name):
            return err
        if not (description or "").strip():
            return "description is required."
        old = self.namespaces()[name]
        self._put_namespace(name, description.strip())
        return {"result": "described", "namespace": name, "old_description": old,
                "description": description.strip()}

    def delete_namespace(self, name: str) -> dict | str:
        if err := self.check_ns(name):
            return err
        if n := self.counts().get(name, 0):
            return f"Refused: namespace {name!r} still has {n} memories. Merge, move or forget them first."
        self.db.execute("DELETE FROM workspace.namespaces WHERE name = %s", (name,))
        return {"result": "deleted", "namespace": name}

    def merge_namespace(self, source: str, target: str, delete_source: bool = True,
                        description: str = "") -> dict | str:
        """Only the namespace changes: texts, ids, tags and vectors stay as they are."""
        if err := self.check_ns(source):
            return err
        if source == target:
            return "source and target are the same namespace."
        created = False
        if target not in self.namespaces():
            if not (description or "").strip():
                return (f"Refused: target {target!r} does not exist. Pass description=... to create it, "
                        "or pick an existing namespace.")
            if not NS_RE.fullmatch(target or ""):
                return f"Invalid target name {target!r}: lowercase letters, digits and dashes, max 40 chars."
            created = True
        with self.db:
            if created:
                self._put_namespace(target, description.strip())
            moved = len(self.db.execute("UPDATE workspace.memories SET namespace = %s, updated_at = now() "
                                        "WHERE namespace = %s RETURNING 1", (target, source)).fetchall())
            deleted = bool(delete_source)
            if deleted:
                self.db.execute("DELETE FROM workspace.namespaces WHERE name = %s", (source,))
        counts = self.counts()
        return {"result": "merged", "source": source, "target": target, "moved": moved,
                "source_remaining": counts.get(source, 0), "source_deleted": deleted,
                "target_created": created, "target_count": counts.get(target, 0)}

    def find_duplicates(self, namespace: str | None = None, threshold: float = 0.97, limit: int = 50,
                        only_cross_namespace: bool = False) -> dict | str:
        """Groups of near-identical memories: the same text (case and whitespace aside), or vectors at
        `threshold` or above. Read-only."""
        if namespace and (err := self.check_ns(namespace)):
            return err
        where, args = ("namespace = %s", [namespace]) if namespace else ("TRUE", [])
        rows = {r["id"]: r for r in self.db.execute(f"SELECT {COLUMNS} FROM workspace.memories WHERE {where}", args)}
        parent = {i: i for i in rows}
        edge: dict[tuple[str, str], float] = {}

        def find(x: str) -> str:
            while parent[x] != x:
                parent[x] = parent[parent[x]]
                x = parent[x]
            return x

        def link(a: str, b: str, score: float) -> None:
            key = (min(a, b), max(a, b))
            edge[key] = max(edge.get(key, 0.0), score)
            ra, rb = find(a), find(b)
            if ra != rb:
                parent[ra] = rb

        seen: dict[str, str] = {}
        for i, r in rows.items():
            t = norm_text(r["content"])
            if t in seen:
                link(i, seen[t], 1.0)
            else:
                seen[t] = i
        with self.db:
            self.db.execute("SET LOCAL hnsw.iterative_scan = strict_order")
            pairs = self.db.execute(
                "SELECT a.id::text AS a, n.id AS b, n.score FROM workspace.memories a CROSS JOIN LATERAL ("
                "  SELECT b.id::text AS id, 1 - (b.embedding <=> a.embedding) AS score FROM workspace.memories b"
                f"  WHERE b.id <> a.id AND b.embedding IS NOT NULL AND b.embed_model = a.embed_model AND {where.replace('namespace', 'b.namespace')}"
                "  ORDER BY b.embedding <=> a.embedding LIMIT 10) n "
                f"WHERE a.embedding IS NOT NULL AND {where.replace('namespace', 'a.namespace')} AND n.score >= %s",
                [*args, *args, threshold])
        for p in pairs:
            if p["a"] in rows and p["b"] in rows:
                link(p["a"], p["b"], float(p["score"]))
        groups: dict[str, list[str]] = {}
        for i in rows:
            groups.setdefault(find(i), []).append(i)
        out = []
        for members in groups.values():
            if len(members) < 2:
                continue
            mp = sorted((rows[m] for m in members), key=lambda r: (r["created_at"], r["id"]))
            nss = sorted({r["namespace"] for r in mp})
            if only_cross_namespace and len(nss) < 2:
                continue
            mset = set(members)
            scores = [s for (a, _), s in edge.items() if a in mset]
            out.append({"size": len(mp), "namespaces": nss, "max_score": round(max(scores), 4),
                        "min_score": round(min(scores), 4),
                        "all_exact_text": len({norm_text(r["content"]) for r in mp}) == 1,
                        "members": [{"id": r["id"], "namespace": r["namespace"], "created": iso(r["created_at"]),
                                     "chars": len(r["content"]), "preview": r["content"][:160]} for r in mp]})
        out.sort(key=lambda g: (-g["max_score"], -g["size"]))
        limit = max(1, int(limit))
        return {"scope": namespace or "all", "threshold": threshold, "scanned": len(rows),
                "groups_found": len(out), "returned": min(len(out), limit),
                "redundant_memories": sum(g["size"] - 1 for g in out), "groups": out[:limit]}

    # --- for operators: stats, embedding, export and import ------------------------------

    def stats(self) -> dict:
        r = self.db.execute(
            "SELECT count(*) AS memories, count(*) FILTER (WHERE embedding IS NULL) AS unindexed, "
            "count(*) FILTER (WHERE embedding IS NOT NULL AND embed_model IS DISTINCT FROM %s) AS other_model, "
            "min(created_at) AS oldest, max(greatest(created_at, updated_at)) AS newest FROM workspace.memories",
            (self.embed_model,)).fetchone()
        counts = self.counts()
        return {"memories": r["memories"], "unindexed": r["unindexed"], "other_model": r["other_model"],
                "embed_model": self.embed_model, "oldest": iso(r["oldest"]), "newest": iso(r["newest"]),
                "namespaces": {n: counts.get(n, 0) for n in self.namespaces()}}

    def pending(self, limit: int = 10_000) -> list:
        return self.db.execute(
            "SELECT id::text AS id, content FROM workspace.memories "
            "WHERE embedding IS NULL OR embed_model IS DISTINCT FROM %s ORDER BY created_at LIMIT %s",
            (self.embed_model, limit)).fetchall()

    def embed_pending(self, batch: int = EMBED_BATCH) -> str:
        """The `memory-embed` job. A vector is written only if the text is still the one it was made
        from, so an edit during the run is never given a stale vector."""
        rows = self.pending()
        done = 0
        for i in range(0, len(rows), batch):
            chunk = rows[i:i + batch]
            try:
                vecs = [unit(v) for v in self.embed([r["content"] for r in chunk])]
            except Exception as e:
                raise RuntimeError(f"embedded {done} of {len(rows)}, then: {type(e).__name__}: {e}") from None
            with self.db:
                for r, v in zip(chunk, vecs):
                    self.db.execute("UPDATE workspace.memories SET embedding = %s, embed_model = %s "
                                    "WHERE id = %s AND content = %s", (v, self.embed_model, r["id"], r["content"]))
            done += len(chunk)
        return json.dumps({"embedded": done, "model": self.embed_model})

    def records(self, namespace: str | None = None, embeddings: bool = False) -> Iterator[dict]:
        """Every memory as an import record, oldest first."""
        cols = f"{COLUMNS}, embed_model, extra" + (", embedding" if embeddings else "")
        where, args = ("WHERE namespace = %s", [namespace]) if namespace else ("", [])
        for r in self.db.execute(f"SELECT {cols} FROM workspace.memories {where} ORDER BY created_at, id", args):
            rec = {"id": r["id"], "namespace": r["namespace"], "text": r["content"], "tags": list(r["tags"] or []),
                   "source": r["source"] or "", "created": iso(r["created_at"], True),
                   "updated": iso(r["updated_at"], True)}
            rec |= {k: v for k, v in (r["extra"] or {}).items() if k not in RECORD_FIELDS}   # as it came in
            if embeddings and r["embedding"] is not None:
                rec["embedding"] = [float(str(x)) for x in as_array(r["embedding"])]
                rec["embed_model"] = r["embed_model"]
            yield rec

    def markdown(self, namespace: str, description: str) -> str:
        recs = list(self.records(namespace))
        out = [f"# {namespace}", ""]
        if description:
            out += [description, ""]
        out += [f"{len(recs)} memories, oldest first. Generated from the database: edits here are not read back.", ""]
        for r in recs:
            out += [f"## {r['created'][:19]}Z · `{r['id']}`", "", r["text"], ""]
            meta = ([f"tags: {', '.join(r['tags'])}"] if r["tags"] else []) + \
                   ([f"source: {r['source']}"] if r["source"] else [])
            if r["updated"] != r["created"]:
                meta.append(f"updated: {r['updated'][:19]}Z")
            if meta:
                out += [" · ".join(meta), ""]
        return "\n".join(out)

    def export(self, folder: Path, embeddings: bool = False) -> str:
        """The readable copy: `<namespace>.md` and `<namespace>.jsonl` each, and `namespaces.json`. Files
        are written only when they change, and those of a namespace that is gone are removed."""
        folder.mkdir(parents=True, exist_ok=True)
        names = self.namespaces()
        files = {"namespaces.json": json.dumps(names, ensure_ascii=False, indent=1, sort_keys=True) + "\n"}
        for name, desc in names.items():
            files[f"{name}.jsonl"] = "".join(json.dumps(r, ensure_ascii=False) + "\n"
                                             for r in self.records(name, embeddings))
            files[f"{name}.md"] = self.markdown(name, desc)
        changed = 0
        for fname, text in files.items():
            path = folder / fname
            if not path.is_file() or path.read_text() != text:
                tmp = path.with_name(path.name + ".tmp")
                tmp.write_text(text)
                os.replace(tmp, path)
                changed += 1
        removed = [p for p in folder.iterdir() if p.is_file() and p.suffix in (".md", ".jsonl")
                   and p.name not in files]
        for p in removed:
            p.unlink()
        return json.dumps({"namespaces": len(names), "memories": sum(self.counts().get(n, 0) for n in names),
                           "files_written": changed, "files_removed": len(removed), "folder": str(folder)})

    def import_records(self, records: Iterable[dict], namespaces: dict[str, str] | None = None,
                       replace: bool = False, dry_run: bool = False, embed_model: str | None = None) -> dict:
        """Load records as given: ids, times and vectors are kept, so nothing is embedded again. All or
        nothing: one bad record stops the import, which names it. A namespace a record needs is made
        with the description in `namespaces`, or none."""
        clean = [check_record(r, n) for n, r in enumerate(records, 1)]
        namespaces = dict(namespaces or {})
        for name in namespaces:
            if not NS_RE.fullmatch(name):
                raise ValueError(f"namespaces: invalid name {name!r}")
        needed = sorted({r["namespace"] for r in clean} | set(namespaces))
        existing = {r["name"] for r in self.db.execute("SELECT name FROM workspace.namespaces")}
        report = {"records": len(clean), "with_vectors": sum(r["embedding"] is not None for r in clean),
                  "namespaces_created": [n for n in needed if n not in existing], "inserted": 0,
                  "replaced": 0, "skipped": 0, "dry_run": dry_run}
        if dry_run:
            return report
        with self.db:
            for n in needed:
                self.db.execute("INSERT INTO workspace.namespaces (name, description) VALUES (%s, %s) "
                                "ON CONFLICT (name) DO NOTHING", (n, namespaces.get(n, "")))
            for r in clean:
                vec = r["embedding"]
                model = (r["embed_model"] or embed_model or self.embed_model) if vec is not None else None
                values = (r["id"], r["namespace"], r["text"], r["tags"], r["source"] or None,
                          r["created"], r["updated"] or r["created"], vec, model, json.dumps(r["extra"]))
                conflict = ("DO UPDATE SET namespace = EXCLUDED.namespace, content = EXCLUDED.content, "
                            "tags = EXCLUDED.tags, source = EXCLUDED.source, created_at = EXCLUDED.created_at, "
                            "updated_at = EXCLUDED.updated_at, embedding = EXCLUDED.embedding, "
                            "embed_model = EXCLUDED.embed_model, extra = EXCLUDED.extra") if replace else "DO NOTHING"
                row = self.db.execute(
                    "INSERT INTO workspace.memories (id, namespace, content, tags, source, created_at, updated_at, "
                    "embedding, embed_model, extra) VALUES (%s, %s, %s, %s, %s, %s::timestamptz, %s::timestamptz, "
                    f"%s, %s, %s::jsonb) ON CONFLICT (id) {conflict} RETURNING (xmax = 0) AS inserted",
                    values).fetchone()
                if row is None:
                    report["skipped"] += 1
                elif row["inserted"]:
                    report["inserted"] += 1
                else:
                    report["replaced"] += 1
        return report


RECORD_FIELDS = {"id", "namespace", "text", "tags", "source", "created", "updated", "embedding", "embed_model"}


def check_record(r: object, line: int) -> dict:
    """One import record, checked. Fields beyond RECORD_FIELDS are kept in `extra`."""
    def bad(why: str) -> ValueError:
        return ValueError(f"record {line}: {why}")
    if not isinstance(r, dict):
        raise bad("not a JSON object")
    if not is_uuid(r.get("id")):
        raise bad(f"`id` must be a UUID, not {r.get('id')!r}")
    if not isinstance(r.get("namespace"), str) or not NS_RE.fullmatch(r["namespace"]):
        raise bad(f"invalid `namespace` {r.get('namespace')!r}")
    if not isinstance(r.get("text"), str) or not r["text"].strip():
        raise bad("`text` is empty")
    tags = r.get("tags") or []
    if not isinstance(tags, list) or not all(isinstance(t, str) for t in tags):
        raise bad("`tags` must be a list of strings")
    for k in ("created", "updated"):
        if r.get(k) is not None:
            try:
                datetime.fromisoformat(str(r[k]).replace("Z", "+00:00"))
            except ValueError:
                raise bad(f"`{k}` is not an ISO 8601 time: {r[k]!r}") from None
    if not r.get("created"):
        raise bad("`created` is required")
    vec = r.get("embedding")
    if vec is not None:
        try:
            vec = np.asarray(vec, dtype=np.float32)
        except (TypeError, ValueError):
            raise bad("`embedding` must be a list of numbers") from None
        if vec.shape != (DIM,):
            raise bad(f"`embedding` must have {DIM} numbers")
    return {"id": str(uuid.UUID(str(r["id"]))), "namespace": r["namespace"], "text": r["text"].strip(), "tags": tags,
            "source": r.get("source") or "", "created": r["created"], "updated": r.get("updated"),
            "embedding": vec, "embed_model": r.get("embed_model"),
            "extra": {k: v for k, v in r.items() if k not in RECORD_FIELDS}}


def read_jsonl(paths: list[str]) -> Iterator[dict]:
    for p in paths:
        stream = sys.stdin if p == "-" else open(p, encoding="utf-8")
        try:
            for n, line in enumerate(stream, 1):
                if line.strip():
                    try:
                        yield json.loads(line)
                    except ValueError as e:
                        raise ValueError(f"{p}:{n}: not JSON: {e}") from None
        finally:
            if stream is not sys.stdin:
                stream.close()


# --- the MCP server -------------------------------------------------------------------------

def build_server(mem: Memories):
    """The memory tools. A restricted view serves the everyday tools only: the maintenance tools act
    across namespaces."""
    from mcp.server.fastmcp import FastMCP
    from mcp.server.transport_security import TransportSecuritySettings

    from . import gateway as gw

    security = TransportSecuritySettings(enable_dns_rebinding_protection=False, allowed_hosts=["*"],
                                         allowed_origins=["*"])
    mcp = FastMCP(os.environ.get("MEMORY_MCP_NAME", "memory"), transport_security=security)

    def dumps_or(result) -> str:
        return result if isinstance(result, str) else dumps(result)

    def tool(fn):
        if not (mem.allowed and fn.__name__ in MAINTENANCE):
            mcp.tool()(gw.offload(fn))
        return fn

    @tool
    def list_namespaces() -> str:
        """List the memory namespaces with descriptions and memory counts.

        Namespaces separate areas of life or work; read the descriptions to choose one. A namespace
        described as holding the basics is worth loading with list_memories at the start of a
        conversation."""
        return dumps_or(mem.list_namespaces())

    @tool
    def create_namespace(name: str, description: str) -> str:
        """Create a new namespace (lowercase letters, digits, dashes). Describe what belongs in it.

        Only create one when no existing namespace fits: check list_namespaces first."""
        return dumps_or(mem.create_namespace(name, description))

    @tool
    def remember(text: str, namespace: str = "core", tags: list[str] | None = None, source: str = "",
                 allow_duplicate: bool = False) -> str:
        """Store a memory. Write it as one self-contained statement that makes sense with no surrounding
        conversation: "Sam's daughter is Alex", not "her name is Alex".

        Use when the user shares a durable fact, preference, relationship, decision or ongoing situation
        worth knowing in a future session. Choose the namespace by topic (see list_namespaces). If a memory
        in the namespace already says the same thing, nothing is stored and that memory is returned: call
        update_memory on it if the fact changed.

        source: where it came from, e.g. "user said 2026-10-15"."""
        return dumps_or(mem.remember(text, namespace, tags, source, allow_duplicate))

    @tool
    def recall(query: str, namespaces: list[str] | None = None, limit: int = 6, min_score: float = 0.35,
               full: bool = False, rerank: bool = True) -> str:
        """Search the memories by meaning and by keyword. Returns the closest matches as JSON.

        Ask in natural language ("who is in Sam's family", "what does she prefer for X"). namespaces=None
        searches all of them. Use before asking the user something they may already have told a previous
        session, and whenever personal context would change the answer.
        Texts over 600 chars are cut (`truncated` = full length); full=true returns them whole. The same
        text in several namespaces is one hit, with the others in `also_in`. Results are reranked when the
        server has a reranker (`reranked` in the reply); rerank=false keeps the fused order. `score` is the
        cosine of the query and the memory, and min_score applies to the semantic half."""
        return dumps_or(mem.recall(query, namespaces, limit, min_score, full, rerank))

    @tool
    def list_memories(namespace: str, limit: int = 100, offset: int = 0) -> str:
        """List memories in one namespace, oldest first, with the namespace's total."""
        return dumps_or(mem.list_memories(namespace, limit, offset))

    @tool
    def update_memory(memory_id: str, text: str = "", namespace: str = "", tags: list[str] | None = None,
                      source: str = "") -> str:
        """Correct or move a memory. Only the fields you pass change; changing the text embeds it again."""
        return dumps_or(mem.update(memory_id, text, namespace, tags, source))

    @tool
    def forget(memory_id: str) -> str:
        """Permanently delete a memory that is wrong or that the user asked to be forgotten."""
        return dumps_or(mem.forget(memory_id))

    @tool
    def describe_namespace(name: str, description: str) -> str:
        """Set or replace the description of an existing namespace. The description is what agents read
        in list_namespaces to decide where a memory belongs, so say what goes in it."""
        return dumps_or(mem.describe_namespace(name, description))

    @tool
    def delete_namespace(name: str) -> str:
        """Delete an EMPTY namespace. Refuses while it holds memories: move them with merge_namespace or
        update_memory, or forget them, first."""
        return dumps_or(mem.delete_namespace(name))

    @tool
    def merge_namespace(source: str, target: str, delete_source: bool = True, description: str = "") -> str:
        """Move every memory from `source` into `target`, then (by default) delete the emptied `source`.

        Only the namespace changes; texts, ids, tags and vectors are kept. A `target` that does not exist
        is created only when `description` is given. Near-duplicates in the target are not removed: run
        find_duplicates after."""
        return dumps_or(mem.merge_namespace(source, target, delete_source, description))

    @tool
    def find_duplicates(namespace: str | None = None, threshold: float = 0.97, limit: int = 50,
                        only_cross_namespace: bool = False) -> str:
        """Find groups of near-identical memories, for cleanup. Read-only.

        Two memories are grouped when their texts are identical (case and whitespace aside) or their
        vectors score >= `threshold` (cosine). 0.97+ is near-verbatim; paraphrases score about 0.90-0.97,
        so lower thresholds catch restatements that may differ in detail: read before forgetting.
        namespace=None scans the whole store; only_cross_namespace=true keeps groups spanning 2+
        namespaces. Members are listed oldest first, so the usual cleanup keeps the first."""
        return dumps_or(mem.find_duplicates(namespace, threshold, limit, only_cross_namespace))

    # Text content only: a structured copy of the same result costs extra tokens in clients.
    for t in mcp._tool_manager.list_tools():
        t.fn_metadata.output_schema = None
    return mcp


def from_env(db=None) -> Memories:
    """The service's own Memories: embeddings through the API, the view from MEMORY_ALLOWED_NAMESPACES."""
    from . import index as ix
    from . import store

    def embed(texts: list[str]) -> list:
        return ix.embed(texts, timeout=QUERY_EMBED_TIMEOUT if len(texts) == 1 else 120)

    return Memories(db or store.Db(), embed, ix.EMBED_MODEL, allowed=env_list("MEMORY_ALLOWED_NAMESPACES"))


def main(argv: list[str]) -> int:
    from . import store
    p = argparse.ArgumentParser(prog="python -m canopy.memory", description=__doc__.split("\n\n")[0])
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("serve")
    imp = sub.add_parser("import")
    imp.add_argument("files", nargs="+")
    imp.add_argument("--namespaces")
    imp.add_argument("--replace", action="store_true")
    imp.add_argument("--dry-run", action="store_true")
    imp.add_argument("--embed-model")
    exp = sub.add_parser("export")
    exp.add_argument("folder", type=Path)
    exp.add_argument("--embeddings", action="store_true")
    args = p.parse_args(argv)
    store.migrate()
    mem = from_env()
    if args.cmd == "serve":
        if made := mem.seed(os.environ.get("MEMORY_SEED_NAMESPACES", "")):
            print(f"memory: created namespaces {', '.join(made)}", flush=True)
        mcp = build_server(mem)
        mcp.settings.host = os.environ.get("MCP_HTTP_HOST", "0.0.0.0")
        mcp.settings.port = int(os.environ.get("MCP_HTTP_PORT", "3000"))
        mcp.run(transport="streamable-http")
    elif args.cmd == "import":
        names = json.loads(Path(args.namespaces).read_text()) if args.namespaces else {}
        if isinstance(names, list):   # [{"name": ..., "description": ...}]
            names = {n["name"]: n.get("description") or "" for n in names}
        try:
            print(json.dumps(mem.import_records(read_jsonl(args.files), names, args.replace, args.dry_run,
                                                args.embed_model)))
        except ValueError as e:
            print(f"import refused, nothing written: {e}", file=sys.stderr)
            return 1
    else:
        print(mem.export(args.folder, args.embeddings))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
