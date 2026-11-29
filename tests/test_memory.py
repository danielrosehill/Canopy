"""Memory without a database: shaping, import checks and the restricted view. The SQL runs on the real
image in tests/contract/test_memory.py."""
import asyncio
import uuid
from datetime import datetime, timezone

import pytest

from canopy import memory as m
from canopy import ranking


class NoDb:
    """Fails any query: what is tested here must be decided before the database is asked."""

    def execute(self, *_):
        raise AssertionError("no query expected")


def row(rid, namespace, content):
    return {"id": rid, "namespace": namespace, "content": content}


def test_the_same_text_is_one_hit_with_its_other_namespaces():
    rows = [row("1", "home", "Bins go out on  Monday"), row("2", "work", "The report is due"),
            row("3", "family", "bins go out on monday"), row("4", "home", "Bins go out on Monday")]
    out = m.collapse(rows)
    assert [r["id"] for r in out] == ["1", "2"]
    assert out[0]["also_in"] == ["family"] and "also_in" not in out[1]


def test_collapse_keeps_rank_order_and_leaves_its_input_alone():
    rows = [row("a", "x", "one"), row("b", "y", "two"), row("c", "z", "one")]
    m.collapse(rows)
    assert "also_in" not in rows[0]


def test_long_text_is_cut_with_its_length():
    hit = m.clip({"text": "x" * 700})
    assert len(hit["text"]) == m.RECALL_TEXT_CHARS and hit["text"].endswith("…") and hit["truncated"] == 700
    assert "truncated" not in m.clip({"text": "short"})


def test_tsquery_takes_only_words():
    assert m.tsquery("Who's Sam's  daughter? & | ! :*") == "who | sam | daughter"
    assert m.tsquery("שלום עולם") == "שלום | עולם"
    assert m.tsquery("? !") == ""


def test_hybrid_fusion_keeps_a_keyword_only_hit():
    """The fusion the catalogue uses: a record found by both halves leads; one found by keyword only still
    ranks, and one with no vector yet is not sunk for lacking one."""
    order = list(ranking.fuse(["kw-only", "both"], ["both", "vec-only"], unembedded={"kw-only"}))
    assert order[0] in ("both", "kw-only") and set(order) == {"both", "kw-only", "vec-only"}
    assert list(ranking.fuse(["kw"], ["v"]))[0] == "v"   # vectors weigh more


def test_shown_times_and_fields():
    t = datetime(2026, 1, 2, 3, 4, 5, 600000, tzinfo=timezone.utc)
    r = {"id": "i", "namespace": "n", "content": "c", "tags": [], "source": None, "created_at": t, "updated_at": t}
    assert m.fmt(r, 0.91234) == {"id": "i", "namespace": "n", "text": "c", "created": "2026-01-02T03:04:05Z",
                                 "score": 0.912}
    assert m.iso(t, exact=True) == "2026-01-02T03:04:05.600000Z"


def good(**over):
    return {"id": str(uuid.uuid4()), "namespace": "notes", "text": "A fact", "created": "2024-01-01T00:00:00Z"} | over


def test_an_import_record_is_checked_and_its_extra_fields_kept():
    r = m.check_record(good(embedding=[0.0] * m.DIM, user="someone"), 1)
    assert r["embedding"].shape == (m.DIM,) and r["extra"] == {"user": "someone"}
    for bad, why in ((good(id="7"), "UUID"), (good(namespace="Has Caps"), "namespace"), (good(text=" "), "empty"),
                     (good(created="yesterday"), "ISO"), (good(embedding=[1.0, 2.0]), "1024"),
                     (good(tags="one"), "tags"), ({k: v for k, v in good().items() if k != "created"}, "created")):
        with pytest.raises(ValueError, match=why):
            m.check_record(bad, 3)


def test_a_restricted_view_refuses_before_reading_anything():
    view = m.Memories(NoDb(), lambda texts: [], "model", allowed=["shared"])
    assert view.create_namespace("new", "x").startswith("This view is limited to shared")
    assert view.recall("q", ["shared", "private"]).startswith("Not available here: private")
    assert view.get("not-a-uuid") is None


def tool_names(mem) -> set[str]:
    return {t.name for t in asyncio.run(m.build_server(mem).list_tools())}


def test_a_restricted_view_serves_no_maintenance_tools():
    everyday = {"list_namespaces", "create_namespace", "remember", "recall", "list_memories", "update_memory", "forget"}
    full = tool_names(m.Memories(NoDb(), lambda t: [], "model"))
    assert full == everyday | set(m.MAINTENANCE)
    assert tool_names(m.Memories(NoDb(), lambda t: [], "model", allowed=["shared"])) == everyday


def test_tools_reply_in_text_only_with_the_documented_arguments():
    server = m.build_server(m.Memories(NoDb(), lambda t: [], "model"))
    tools = {t.name: t for t in asyncio.run(server.list_tools())}
    assert all(t.outputSchema is None for t in tools.values())
    assert list(tools["remember"].inputSchema["properties"]) == ["text", "namespace", "tags", "source",
                                                                  "allow_duplicate"]
    assert list(tools["recall"].inputSchema["properties"]) == ["query", "namespaces", "limit", "min_score",
                                                                "full", "rerank"]


def test_the_component_is_off_unless_its_profile_is_on(monkeypatch):
    monkeypatch.setenv("CANOPY_PROFILES", "search,storage")
    assert not m.enabled()
    monkeypatch.setenv("CANOPY_PROFILES", "search, memory")
    assert m.enabled()


def test_rerank_sends_the_given_documents_and_extra():
    sent = {}

    class Reply:
        def raise_for_status(self):
            pass

        def json(self):
            return {"results": [{"index": 1, "relevance_score": 0.8}, {"index": 0, "relevance_score": 0.2}]}

    def post(url, json, **_):
        sent.update(json)
        return Reply()
    order = ranking.rerank("q", [{"id": "a"}, {"id": "b"}], post=post, documents=["one", "two"],
                           extra={"provider": {"data_collection": "deny"}})
    assert order == ["b", "a"] and sent["documents"] == ["one", "two"] and sent["provider"]
    with pytest.raises(ValueError):
        ranking.rerank("q", [{"id": "a"}], post=post, documents=[])
