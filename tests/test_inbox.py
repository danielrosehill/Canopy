import io
import json
import threading
import uuid
from datetime import datetime, timezone

import httpx
import pytest
from starlette.testclient import TestClient

from canopy import inbox

TOKEN = "a-long-enough-test-token"


class FakeItems:
    """The same methods as inbox.Items, in memory."""

    def __init__(self):
        self.rows = {}

    def add(self, item):
        row = {"id": uuid.uuid4(), "created_at": datetime.now(timezone.utc), "transcript": None, "link_title": None,
               "error": None, "done_at": None, **{k: item.get(k) for k in ("title", "body", "url", "source")},
               "files": item.get("files", []), "direction": item.get("direction", "in"),
               "status": item.get("status", "new")}
        self.rows[str(row["id"])] = row
        return dict(row)

    def get(self, item_id):
        row = self.rows.get(str(item_id))
        return dict(row) if row else None

    def list(self, direction="in", include_done=False, limit=50):
        rows = [r for r in self.rows.values() if r["direction"] == direction and (include_done or r["status"] != "done")]
        return [dict(r) for r in sorted(rows, key=lambda r: r["created_at"], reverse=True)[:limit]]

    def claim(self):
        for r in sorted(self.rows.values(), key=lambda r: r["created_at"]):
            if r["status"] == "new":
                r["status"] = "processing"
                return dict(r)
        return None

    def update(self, item_id, **fields):
        self.rows[str(item_id)].update(fields)

    def reset_stuck(self):
        pass


class FakeStorage:
    def __init__(self):
        self.objects, self.buckets = {}, []

    def ensure_bucket(self, spec):
        self.buckets.append(spec["name"])

    def put(self, bucket, key, stream, size, content_type=None):
        data = stream.read()
        assert len(data) == size
        self.objects[(bucket, key)] = (data, content_type)

    def get(self, bucket, key):
        return self.objects[(bucket, key)][0]

    def url(self, bucket, key, audience="remote", expires=3600):
        return f"http://{audience}/{bucket}/{key}?e={expires}"


@pytest.fixture
def box():
    return inbox.Inbox(FakeItems(), FakeStorage(), asr=[], http=httpx.Client(transport=httpx.MockTransport(
        lambda r: httpx.Response(404))))


@pytest.fixture
def web(box):
    client = TestClient(inbox.build_web(box, TOKEN), base_url="https://inbox.test")
    return client


def signed_in(client):
    r = client.post("/login", data={"token": TOKEN}, follow_redirects=False)
    assert r.status_code == 303
    return client


H = {"X-Canopy-Inbox": "1"}


# configuration and parsing

def test_asr_endpoints_keep_their_order_and_models(monkeypatch):
    monkeypatch.setenv("INBOX_ASR_MODEL", "whisper-1")
    eps = inbox.asr_endpoints("http://custom:8870/v1#mine, http://whisper:8000/v1/ ,")
    assert eps == [{"url": "http://custom:8870/v1", "model": "mine"}, {"url": "http://whisper:8000/v1", "model": "whisper-1"}]
    assert inbox.asr_endpoints("") == []


@pytest.mark.parametrize("page, want", [
    ("<html><title>  A  &amp; B </title></html>", "A & B"),
    ('<meta property="og:title" content="Better"><title>Worse</title>', "Better"),
    ("<p>no title</p>", None),
])
def test_link_title(page, want):
    assert inbox.link_title(page) == want


def test_a_link_inside_shared_text_is_found(box):
    item = box.add(title="Look", body="see https://example.org/page). thanks")
    assert item["url"] == "https://example.org/page" and item["status"] == "new"


def test_an_empty_share_is_refused(box):
    with pytest.raises(ValueError):
        box.add(title="  ", body="")


# processing

def test_audio_is_transcribed_by_the_first_endpoint_that_answers(box):
    calls = []

    def handler(request):
        calls.append(str(request.url))
        if "first" in str(request.url):
            return httpx.Response(503)
        assert b"name=\"model\"" in request.content and b"small" in request.content
        return httpx.Response(200, json={"text": " hello there "})
    box.asr = [{"url": "http://first/v1", "model": "a"}, {"url": "http://second/v1", "model": "small"}]
    box.http = httpx.Client(transport=httpx.MockTransport(handler))
    f = box.store_file(io.BytesIO(b"RIFFfake"), 8, "note.m4a", "audio/mp4")
    item = box.add(files=[f])
    box.process(box.items.claim())
    done = box.items.get(item["id"])
    assert done["transcript"] == "hello there" and done["status"] == "ready" and not done["error"]
    assert calls == ["http://first/v1/audio/transcriptions", "http://second/v1/audio/transcriptions"]
    assert box.storage.buckets == ["inbox"]


def test_a_voice_note_with_nowhere_to_transcribe_fails_and_says_why(box):
    f = box.store_file(io.BytesIO(b"x"), 1, "clip.ogg", "audio/ogg")
    item = box.add(files=[f])
    box.process(box.items.claim())
    done = box.items.get(item["id"])
    assert done["status"] == "failed" and "INBOX_ASR_URLS" in done["error"]


def test_a_link_gets_its_title(box):
    box.http = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(
        200, headers={"content-type": "text/html; charset=utf-8"}, text="<title>The Page</title>")))
    item = box.add(url="https://example.org/x")
    box.process(box.items.claim())
    assert box.items.get(item["id"])["link_title"] == "The Page"


def test_a_file_over_the_limit_is_refused(box, monkeypatch):
    monkeypatch.setattr(inbox, "MAX_BYTES", 3)
    with pytest.raises(ValueError):
        box.store_file(io.BytesIO(b"1234"), 4, "big.bin", None)


def test_the_worker_stops_and_survives_a_bad_item(box):
    box.add(body="text only")

    def boom(item):
        raise RuntimeError("broken")
    box.process = boom
    stop = threading.Event()
    t = threading.Thread(target=box.work, args=(stop, 0.01))
    t.start()
    for _ in range(200):
        if box.items.list()[0]["status"] == "failed":
            break
        threading.Event().wait(0.01)
    stop.set()
    t.join(2)
    assert not t.is_alive() and box.items.list()[0]["error"] == "broken"


# the web app

def test_pages_need_sign_in(web):
    assert web.get("/", follow_redirects=False).headers["location"] == "/login"
    assert web.get("/api/items", headers=H).status_code == 401
    assert web.post("/login", data={"token": "wrong"}).status_code == 401
    assert web.get("/manifest.webmanifest").json()["share_target"]["action"] == "/share"
    assert web.get("/sw.js").status_code == 200


def test_the_cookie_is_strict_and_http_only(web):
    r = web.post("/login", data={"token": TOKEN}, follow_redirects=False)
    cookie = r.headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=strict" in cookie and "secure" in cookie
    assert TOKEN not in r.headers["set-cookie"]


def test_a_write_without_the_header_is_refused(web):
    signed_in(web)
    r = web.post("/api/items", data={"text": "hi"})
    assert r.status_code == 403


def test_share_text_and_files_then_list_and_mark_done(web, box):
    signed_in(web)
    r = web.post("/api/items", headers=H, data={"title": "t", "text": "a note", "source": "share"},
                 files=[("files", ("photo.jpg", b"\xff\xd8jpeg", "image/jpeg"))])
    assert r.status_code == 201, r.text
    item = r.json()
    assert item["files"][0]["name"] == "photo.jpg" and "url" not in item["files"][0]
    (data, ctype), = box.storage.objects.values()
    assert data == b"\xff\xd8jpeg" and ctype == "image/jpeg"
    listed = web.get("/api/items", headers=H).json()
    assert listed[0]["files"][0]["url"].startswith("http://remote/inbox/")
    assert web.post(f"/api/items/{item['id']}/done", headers=H).json() == {"ok": True}
    assert web.get("/api/items", headers=H).json() == []


def test_the_share_fallback_sends_the_page_back(web):
    r = web.post("/share", data={"text": "x"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/?share=retry"


# the MCP tools

def tools(box):
    mcp = inbox.build_mcp(box)
    return {t.name: t for t in mcp._tool_manager.list_tools()}


def call(tool, **kw):
    import anyio
    return json.loads(anyio.run(lambda: tool.fn(**kw)))


def test_mcp_list_get_done_and_send(box):
    t = tools(box)
    assert set(t) == {"inbox_list", "inbox_get", "inbox_done", "inbox_send"}
    f = box.store_file(io.BytesIO(b"pdf"), 3, "doc.pdf", "application/pdf")
    item = box.add(body="x" * 400, files=[f])
    listed = call(t["inbox_list"])
    assert listed[0]["body"].endswith("…") and "url" not in listed[0]["files"][0]
    got = call(t["inbox_get"], item_id=str(item["id"]), audience="stack", link_minutes=5)
    assert got["files"][0]["url"] == f"http://stack/inbox/{f['key']}?e=300" and len(got["body"]) == 400
    assert call(t["inbox_done"], item_id=str(item["id"]))["ok"]
    assert call(t["inbox_list"]) == []
    sent = call(t["inbox_send"], title="Draft", text="Read this")
    out = box.items.get(sent["id"])
    assert out["direction"] == "out" and out["status"] == "ready"
    assert call(t["inbox_get"], item_id=str(uuid.uuid4()))["error"].startswith("no item")
