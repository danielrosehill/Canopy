import json
from datetime import datetime, timezone

import httpx
import pytest
from starlette.testclient import TestClient

from canopy import api, storage
from canopy.control import Control, ControlError


def test_presign_matches_the_aws_documented_example():
    """The GET example from the SigV4 query-string documentation."""
    url = storage.presign("GET", "https://examplebucket.s3.amazonaws.com", "/test.txt", "AKIAIOSFODNN7EXAMPLE",
                          "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY", 86400,
                          now=datetime(2013, 5, 24, tzinfo=timezone.utc))
    assert url.endswith("X-Amz-Signature=aeeed9bbccd4d02ee5c0109b86d86835f995330da4c265957d157751f604d404")


@pytest.mark.parametrize("given, want", [
    ("/home/me/report.pdf", "report.pdf"), ("a b.txt", "a_b.txt"), ("..", "file"), ("C:\\x\\y.txt", "y.txt"),
    ("דוח.pdf", "pdf"),
])
def test_safe_name(given, want):
    assert storage.safe_name(given) == want


@pytest.fixture
def store(tmp_path):
    s = storage.Storage(secrets_dir=tmp_path / "s", config=tmp_path, s3_url="http://s3",
                        public_url="http://public:9000")
    s.prepare()
    s.ready = json.dumps(s.buckets_config(), sort_keys=True)
    (s.dir / "s3.json").write_text(json.dumps({"key": "k", "secret": "x"}))
    s.sent = []

    def handler(request):
        s.sent.append(request)
        return httpx.Response(200, text="")
    s.http = httpx.Client(transport=httpx.MockTransport(handler))
    return s


def root_env(s) -> dict:
    """What the storage container gets from sourcing versitygw.env."""
    lines = (s.dir / "versitygw.env").read_text().splitlines()
    return dict(line.removeprefix("export ").replace("'", "").split("=", 1) for line in lines)


def test_prepare_makes_a_key_and_gives_it_to_the_store(tmp_path):
    s = storage.Storage(secrets_dir=tmp_path / "s", config=tmp_path)
    s.prepare()
    key = json.loads((s.dir / "s3.json").read_text())
    assert root_env(s) == {"ROOT_ACCESS_KEY_ID": key["key"], "ROOT_SECRET_ACCESS_KEY": key["secret"]}
    for name in ("s3.json", "versitygw.env"):
        assert (s.dir / name).stat().st_mode & 0o077 == 0
    s.prepare()
    assert json.loads((s.dir / "s3.json").read_text()) == key


def test_prepare_keeps_a_key_from_before(tmp_path):
    """An install that ran an earlier store keeps its key: the store is given it."""
    (tmp_path / "s").mkdir()
    (tmp_path / "s" / "s3.json").write_text(json.dumps({"key": "GKold", "secret": "sec"}))
    s = storage.Storage(secrets_dir=tmp_path / "s", config=tmp_path)
    s.prepare()
    assert root_env(s)["ROOT_ACCESS_KEY_ID"] == "GKold"


def test_bucket_is_made_versioned(store):
    def handler(request):
        store.sent.append(request)
        if request.method == "HEAD":
            return httpx.Response(200 if request.url.path == "/old" else 404)
        return httpx.Response(200)
    store.http = httpx.Client(transport=httpx.MockTransport(handler))
    store._bucket({"name": "t", "versioned": True})
    def sub(r):
        q = dict(p.split("=", 1) for p in r.url.query.decode().split("&"))
        return "versioning" if "versioning" in q else ""
    calls = [(r.method, r.url.path, sub(r)) for r in store.sent]
    assert calls[:2] == [("HEAD", "/t", ""), ("PUT", "/t", "")]
    assert calls == [("HEAD", "/t", ""), ("PUT", "/t", ""), ("PUT", "/t", "versioning")]
    store.sent.clear()
    store._bucket({"name": "old"})   # already there: looked at, not made again
    assert [(r.method, r.url.path) for r in store.sent] == [("HEAD", "/old")]


def test_a_bucket_owned_by_someone_else_is_refused(store):
    store.http = httpx.Client(transport=httpx.MockTransport(
        lambda r: httpx.Response(404) if r.method == "HEAD"
        else httpx.Response(409, text="<Error><Code>BucketAlreadyExists</Code></Error>")))
    with pytest.raises(ControlError):
        store._bucket({"name": "taken"})


def test_buckets_counts_by_listing(store):
    page = ("<ListBucketResult xmlns='http://s3.amazonaws.com/doc/2006-03-01/'>"
            "<Contents><Key>a</Key><LastModified>2026-12-11T10:00:00.000Z</LastModified><Size>3</Size></Contents>"
            "<Contents><Key>b</Key><LastModified>2026-12-10T10:00:00.000Z</LastModified><Size>4</Size></Contents>"
            "</ListBucketResult>")
    store.http = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, text=page)))
    assert store.buckets() == [{"name": "transient", "expire_days": 1, "versioned": False, "objects": 2, "bytes": 7}]
    count, size, oldest = store._scan("transient")
    assert oldest.day == 10


def test_stage_signs_for_the_audience_and_uploads_inside(store):
    out = store.stage(b"hi", "/x/a.txt", audience="remote")
    assert out["url"].startswith("http://public:9000/transient/") and out["key"].endswith("/a.txt")
    assert store.sent[0].url.host == "s3" and store.sent[0].content == b"hi"
    assert store.stage(b"hi", "a", audience="stack")["url"].startswith("http://s3/transient/")


@pytest.mark.parametrize("kw, status", [
    ({"audience": "mars"}, 400), ({"bucket": "nope"}, 404), ({"expires": 86401}, 400), ({"expires": 0}, 400),
])
def test_stage_refuses(store, kw, status):
    with pytest.raises(ControlError) as e:
        store.stage(b"", "a", **kw)
    assert e.value.status == status and not store.sent


def test_storage_json_names_the_buckets(store):
    store._bucket = lambda spec: None
    (store.config / "storage.json").write_text(json.dumps({"buckets": [{"name": "keep"}]}))
    assert store.stage(b"", "a", expires=storage.MAX_EXPIRES)["bucket"] == "keep"


def test_expiry_job_skips_an_unused_store(tmp_path):
    s = storage.Storage(secrets_dir=tmp_path)
    s.prepare()   # api makes the key at start, before any use
    assert s.expiry_job() == "storage has not been used"


def test_first_bucket_setup_marks_the_store_used(store):
    store.ready = None
    store._bucket = lambda spec: None
    assert not store.used()
    store.ensure()
    assert store.used()


def test_check_off_is_fine_but_a_lost_store_is_not(store):
    def refused(_):
        raise httpx.ConnectError("no")
    store.http = httpx.Client(transport=httpx.MockTransport(refused))
    assert store.check() == {"ok": True, "state": "off"}   # a key exists from the start; never used is fine
    (store.dir / "used").write_text("x")
    assert store.check()["ok"] is False


class Stub(Control):
    def __init__(self):
        self.mode = "development"


AUTH = {"Authorization": "Bearer t"}


def test_stage_route(store):
    client = TestClient(api.create_app(Stub(), "t", storage=store), raise_server_exceptions=False)
    r = client.post("/v1/storage/stage?name=a.txt&expires=60", content=b"hi", headers=AUTH)
    assert r.status_code == 201 and r.json()["bytes"] == 2
    assert client.post("/v1/storage/stage", content=b"hi", headers=AUTH).status_code == 400
    assert client.post("/v1/storage/stage?name=a&expires=x", content=b"", headers=AUTH).status_code == 400
    assert client.post("/v1/storage/stage?name=a", content=b"hi").status_code == 401


def test_stage_route_enforces_the_size_limit(store, monkeypatch):
    monkeypatch.setattr(api, "MAX_BYTES", 1)
    client = TestClient(api.create_app(Stub(), "t", storage=store), raise_server_exceptions=False)
    assert client.post("/v1/storage/stage?name=a", content=b"hi", headers=AUTH).status_code == 413


def test_storage_off_says_so():
    client = TestClient(api.create_app(Stub(), "t"), raise_server_exceptions=False)
    assert client.get("/v1/storage/buckets", headers=AUTH).status_code == 503


def test_a_failed_upload_gives_no_url(store):
    """A 404 on the PUT used to pass as success, and the reply held a URL to nothing."""
    store.http = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(404, text="NoSuchBucket")))
    with pytest.raises(storage.ControlError) as e:
        store.stage(b"hi", "a.txt")
    assert e.value.status == 502 and store.ready is None


def test_a_bucket_added_while_running_is_made_before_use(store):
    made = []
    store._bucket = lambda spec: made.append(spec["name"])
    (store.config / "storage.json").write_text(json.dumps({"buckets": [{"name": "transient", "expire_days": 1},
                                                                       {"name": "keep"}]}))
    store.stage(b"hi", "a.txt", bucket="keep")
    assert made == ["transient", "keep"]
    store.stage(b"hi", "a.txt", bucket="keep")
    assert made == ["transient", "keep"]


def test_a_bucket_cannot_both_expire_and_keep_versions(store):
    (store.config / "storage.json").write_text(json.dumps({"buckets": [{"name": "x", "expire_days": 1, "versioned": True}]}))
    with pytest.raises(ControlError) as e:
        store.buckets_config()
    assert e.value.status == 400


def listing(*objects) -> str:
    rows = "".join(f"<Contents><Key>{k}</Key><Size>{n}</Size><LastModified>{t}</LastModified></Contents>"
                   for k, n, t in objects)
    return f'<ListBucketResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">{rows}</ListBucketResult>'


def test_expiry_job_deletes_only_what_is_past_its_days(store):
    (store.dir / "used").write_text("x")
    def handler(request):
        store.sent.append(request)
        if request.method == "GET":
            return httpx.Response(200, text=listing(("old/a b.txt", 3, "2026-12-01T00:00:00.000Z"),
                                                    ("new/b.txt", 4, "2026-12-10T12:00:00.000Z")))
        return httpx.Response(204)
    store.http = httpx.Client(transport=httpx.MockTransport(handler))
    out = store.expiry_job(datetime(2026, 12, 11, tzinfo=timezone.utc))
    assert out == "transient: deleted 1 older than 1 days"
    deletes = [r.url.raw_path.decode().split("?")[0] for r in store.sent if r.method == "DELETE"]
    assert deletes == ["/transient/old/a%20b.txt"]
