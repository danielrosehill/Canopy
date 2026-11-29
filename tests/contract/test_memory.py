"""Memory on the real database (pgvector image, the shipped migrations), with a fake embedder.

Vectors are made by hand, so a cosine is exactly what a test says it is: `near(base, c)` is a unit vector
at cosine `c` from `base`."""
from __future__ import annotations

import json
import uuid

import numpy as np
import pytest

from canopy import memory as m
from canopy import ranking
from canopy import store

MODEL = "test-model"


def axis(k: int) -> np.ndarray:
    v = np.zeros(m.DIM, dtype=np.float32)
    v[k] = 1.0
    return v


def near(base: int, cosine: float, other: int) -> np.ndarray:
    return cosine * axis(base) + np.sqrt(1 - cosine ** 2) * axis(other)


class Embedder:
    """Texts the test named get their vector; any other text a random one, near-orthogonal to the rest."""

    def __init__(self):
        self.vectors: dict[str, np.ndarray] = {}
        self.down = False

    def __call__(self, texts):
        if self.down:
            raise RuntimeError("provider down")
        out = []
        for t in texts:
            if t not in self.vectors:
                rng = np.random.default_rng(abs(hash(t)) % 2**32)
                self.vectors[t] = rng.standard_normal(m.DIM).astype(np.float32)
            out.append(self.vectors[t])
        return out


@pytest.fixture(scope="module")
def db():
    store.migrate()
    return store.Db()


@pytest.fixture
def emb():
    return Embedder()


@pytest.fixture
def mem(db, emb):
    return m.Memories(db, emb, MODEL)


def ns(mem: m.Memories, description: str = "") -> str:
    name = f"t-{uuid.uuid4().hex[:10]}"
    assert mem.create_namespace(name, description).startswith("Created")
    return name


def test_the_schema_is_readable_first(db):
    cols = {r["column_name"]: r["data_type"] for r in db.execute(
        "SELECT column_name, data_type FROM information_schema.columns "
        "WHERE table_schema = 'workspace' AND table_name = 'memories'")}
    assert cols["id"] == "uuid" and cols["content"] == "text" and cols["tags"] == "ARRAY"
    assert {"source", "extra", "tsv", "embedding", "embed_model"} <= set(cols)
    indexes = {r["indexdef"] for r in db.execute("SELECT indexdef FROM pg_indexes WHERE tablename = 'memories'")}
    assert any("hnsw" in i and "vector_cosine_ops" in i for i in indexes)
    assert any("gin" in i and "tsv" in i for i in indexes)


def test_a_restatement_at_the_threshold_is_not_stored(mem, emb):
    space = ns(mem)
    emb.vectors["Sam's daughter is Alex"] = axis(0)
    emb.vectors["Alex is Sam's daughter"] = near(0, 0.90, 1)
    emb.vectors["Sam lives near the coast"] = near(0, 0.80, 2)
    first = mem.remember("Sam's daughter is Alex", space)
    assert first["result"] == "stored"
    again = mem.remember("Alex is Sam's daughter", space)
    assert again["result"] == "duplicate" and again["existing"]["id"] == first["memory"]["id"]
    assert again["existing"]["score"] == pytest.approx(0.90, abs=1e-3)
    assert mem.remember("Sam lives near the coast", space)["result"] == "stored"
    assert mem.remember("Alex is Sam's daughter", space, allow_duplicate=True)["result"] == "stored"
    assert mem.list_memories(space)["total"] == 3


def test_a_restatement_in_another_namespace_is_stored(mem, emb):
    a, b = ns(mem), ns(mem)
    emb.vectors["The car is blue"] = axis(3)
    assert mem.remember("The car is blue", a)["result"] == "stored"
    assert mem.remember("The car is blue", b)["result"] == "stored"


def test_an_unknown_namespace_is_refused(mem):
    assert mem.remember("x", "no-such-namespace").startswith("Unknown namespace")


def test_embedding_down_still_saves_the_text_and_the_job_embeds_it(mem, emb, db):
    space = ns(mem)
    emb.down = True
    saved = mem.remember("The boiler was serviced in March", space, tags=["home"], source="user said")
    assert saved["result"] == "stored_unindexed"
    row = db.execute("SELECT embedding, embed_model, content FROM workspace.memories WHERE id = %s",
                     (saved["memory"]["id"],)).fetchone()
    assert row["embedding"] is None and row["embed_model"] is None and row["content"].startswith("The boiler")
    # Still found by keyword, with the embedder down, and the reply says why it is keyword only.
    found = mem.recall("boiler serviced", [space])
    assert [h["id"] for h in found["memories"]] == [saved["memory"]["id"]]
    assert "keyword only" in found["degraded"] and "score" not in found["memories"][0]
    # Saved exactly once: an identical text is a duplicate even with no vector to compare.
    assert mem.remember("the boiler  was serviced in march", space)["result"] == "duplicate"
    emb.down = False
    assert json.loads(mem.embed_pending())["embedded"] >= 1
    row = db.execute("SELECT embedding IS NOT NULL AS has, embed_model FROM workspace.memories WHERE id = %s",
                     (saved["memory"]["id"],)).fetchone()
    assert row["has"] and row["embed_model"] == MODEL


def test_recall_fuses_vectors_and_keywords_and_collapses_the_same_text(mem, emb):
    a, b = ns(mem), ns(mem)
    emb.vectors["where are the spare keys"] = axis(10)
    emb.vectors["Spare keys are in the blue drawer"] = near(10, 0.8, 11)       # found by meaning
    emb.vectors["The locksmith is called Kestrel Locks"] = near(10, 0.1, 12)   # found by keyword only
    by_meaning = {mem.remember("Spare keys are in the blue drawer", a)["memory"]["id"],
                  mem.remember("Spare keys are in the blue drawer", b)["memory"]["id"]}
    by_word = mem.remember("The locksmith is called Kestrel Locks", a)["memory"]["id"]
    mem.remember("Something unrelated about gardening", a)
    out = mem.recall("where are the spare keys", [a, b], min_score=0.35)
    top = out["memories"][0]
    assert top["id"] in by_meaning and {top["namespace"], *top["also_in"]} == {a, b}
    assert top["score"] == pytest.approx(0.8, abs=1e-3)
    assert len([h for h in out["memories"] if h["text"].startswith("Spare keys")]) == 1
    # The keyword half: below min_score by meaning, but it shares words with the query.
    assert by_word in [h["id"] for h in out["memories"]]
    word = mem.recall("Kestrel", [a])
    assert [h["id"] for h in word["memories"]][:1] == [by_word]


def test_recall_reranks_and_keeps_the_cosine(mem, emb, monkeypatch):
    space = ns(mem)
    emb.vectors["fruit"] = axis(20)
    emb.vectors["Apples are red"] = near(20, 0.9, 21)
    emb.vectors["Pears are green"] = near(20, 0.7, 22)
    mem.remember("Apples are red", space)
    pear = mem.remember("Pears are green", space)["memory"]["id"]
    monkeypatch.setattr(ranking, "RERANK_MODEL", "a-reranker")

    def reverse(query, head, scores):
        scores.update({r["id"]: float(i) for i, r in enumerate(head)})
        return [r["id"] for r in reversed(head)]
    mem.rerank = reverse
    out = mem.recall("fruit", [space])
    assert out["reranked"] == "a-reranker" and out["memories"][0]["id"] == pear
    assert out["memories"][0]["score"] == pytest.approx(0.7, abs=1e-3) and "rerank_score" in out["memories"][0]

    def broken(*_):
        raise TimeoutError("slow")
    mem.rerank = broken
    out = mem.recall("fruit", [space])
    assert "rerank unavailable" in out["degraded"] and out["memories"][0]["text"] == "Apples are red"
    assert "reranked" not in mem.recall("fruit", [space], rerank=False)


def test_long_texts_are_cut_unless_full(mem):
    space = ns(mem)
    text = "Notes on the allotment: " + "word " * 200
    mem.remember(text, space)
    hit = mem.recall("allotment", [space])["memories"][0]
    assert hit["truncated"] == len(text.strip()) and len(hit["text"]) == m.RECALL_TEXT_CHARS
    assert "truncated" not in mem.recall("allotment", [space], full=True)["memories"][0]


def test_update_writes_the_text_and_its_vector_together(mem, emb, db):
    space, other = ns(mem), ns(mem)
    mid = mem.remember("The meeting is on Tuesday", space)["memory"]["id"]
    emb.vectors["The meeting is on Thursday"] = axis(30)
    out = mem.update(mid, text="The meeting is on Thursday", namespace=other, tags=["work"])
    assert out["memory"]["namespace"] == other and out["memory"]["tags"] == ["work"]
    row = db.execute("SELECT content, embedding FROM workspace.memories WHERE id = %s", (mid,)).fetchone()
    assert row["content"] == "The meeting is on Thursday" and float(m.as_array(row["embedding"])[30]) == pytest.approx(1)
    emb.down = True
    out = mem.update(mid, text="The meeting is on Friday")
    assert "hint" in out
    row = db.execute("SELECT content, embedding FROM workspace.memories WHERE id = %s", (mid,)).fetchone()
    assert row["content"] == "The meeting is on Friday" and row["embedding"] is None   # never the old vector
    assert mem.forget(mid)["result"] == "deleted" and mem.get(mid) is None


def test_maintenance(mem, emb):
    a, b = ns(mem), ns(mem)
    emb.vectors["Tea, no sugar"] = axis(40)
    emb.vectors["Tea with no sugar"] = near(40, 0.99, 41)
    mem.remember("Tea, no sugar", a)
    mem.remember("Tea with no sugar", a, allow_duplicate=True)
    mem.remember("Tea, no sugar", b)
    dups = mem.find_duplicates(threshold=0.97, only_cross_namespace=True)
    assert any(set(g["namespaces"]) == {a, b} and g["size"] == 3 for g in dups["groups"])
    assert mem.delete_namespace(a).startswith("Refused")
    merged = mem.merge_namespace(a, b)
    assert merged["moved"] == 2 and merged["source_deleted"] and merged["target_count"] == 3
    assert mem.describe_namespace(b, "Drinks")["description"] == "Drinks"


def test_a_restricted_view_sees_only_its_namespaces(db, emb, mem):
    shared, private = ns(mem), ns(mem)
    secret = mem.remember("A private note", private)["memory"]["id"]
    view = m.Memories(db, emb, MODEL, allowed=[shared])
    assert set(view.namespaces()) == {shared}
    assert view.get(secret) is None and view.forget(secret).startswith("No memory")
    assert view.remember("x", private).startswith("Unknown namespace")
    assert view.recall("note", [private]).startswith("Not available here")
    assert all(h["namespace"] == shared for h in view.recall("A private note")["memories"])


def test_import_keeps_ids_times_and_vectors(mem, db):
    space = f"t-{uuid.uuid4().hex[:10]}"
    vec = (near(50, 0.6, 51)).tolist()
    rid = str(uuid.uuid4())
    records = [{"id": rid, "namespace": space, "text": "Imported fact", "tags": ["old"], "source": "migration",
                "created": "2024-01-02T03:04:05Z", "updated": "2024-02-03T04:05:06Z", "embedding": vec,
                "embed_model": MODEL, "user": "kept-in-extra"},
               {"id": str(uuid.uuid4()), "namespace": space, "text": "No vector yet", "created": "2024-01-03T00:00:00Z"}]
    assert mem.import_records(records, {space: "Imported"}, dry_run=True)["inserted"] == 0
    report = mem.import_records(records, {space: "Imported"})
    assert report["inserted"] == 2 and report["with_vectors"] == 1 and report["namespaces_created"] == [space]
    assert mem.import_records(records)["skipped"] == 2
    row = db.execute("SELECT * FROM workspace.memories WHERE id = %s", (rid,)).fetchone()
    assert np.allclose(m.as_array(row["embedding"]), vec) and row["embed_model"] == MODEL
    assert row["extra"] == {"user": "kept-in-extra"} and row["source"] == "migration"
    out = list(mem.records(space, embeddings=True))
    assert out[0]["id"] == rid and out[0]["created"] == "2024-01-02T03:04:05Z"
    assert out[0]["updated"] == "2024-02-03T04:05:06Z" and np.allclose(out[0]["embedding"], vec)
    assert "embedding" not in out[1] and mem.namespaces()[space] == "Imported"
    # Exported with vectors and loaded again over the top: nothing changes.
    assert mem.import_records(out, replace=True)["replaced"] == 2
    with pytest.raises(ValueError, match="record 1"):
        mem.import_records([{"id": "not-a-uuid", "namespace": space, "text": "x", "created": "2024-01-01"}])


def test_export_writes_markdown_and_jsonl_per_namespace(mem, tmp_path):
    space = ns(mem, "Things to keep")
    mem.remember("Bins go out on Monday", space, tags=["home"])
    mem.export(tmp_path)
    assert "Bins go out on Monday" in (tmp_path / f"{space}.md").read_text()
    lines = (tmp_path / f"{space}.jsonl").read_text().splitlines()
    assert json.loads(lines[0])["tags"] == ["home"]
    assert json.loads((tmp_path / "namespaces.json").read_text())[space] == "Things to keep"
    assert json.loads(mem.export(tmp_path))["files_written"] == 0
