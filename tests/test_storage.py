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


def test_lifecycle_round_trip():
    assert storage.lifecycle_days(storage.lifecycle_xml(3)) == 3
    assert storage.lifecycle_days("<LifecycleConfiguration/>") is None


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


def test_prepare_makes_a_key_and_gives_it_to_seaweedfs(tmp_path):
    s = storage.Storage(secrets_dir=tmp_path / "s", config=tmp_path)
    s.prepare()
    key = json.loads((s.dir / "s3.json").read_text())
    ident = json.loads((s.dir / "seaweedfs.json").read_text())["identities"][0]
    assert ident["credentials"] == [{"accessKey": key["key"], "secretKey": key["secret"]}]
    assert "Admin" in ident["actions"]
    for name in ("s3.json", "seaweedfs.json"):
        assert (s.dir / name).stat().st_mode & 0o077 == 0
    assert s.dir.stat().st_mode & 0o777 == 0o711   # the store can reach its file, nobody can list the folder
    s.prepare()
    assert json.loads((s.dir / "s3.json").read_text()) == key


def test_prepare_keeps_a_key_from_before(tmp_path):
    """An install that ran Garage keeps its key: the identity file is written from it."""
    (tmp_path / "s").mkdir()
    (tmp_path / "s" / "s3.json").write_text(json.dumps({"key": "GKold", "secret": "sec"}))
    s = storage.Storage(secrets_dir=tmp_path / "s", config=tmp_path)
    s.prepare()
    ident = json.loads((s.dir / "seaweedfs.json").read_text())["identities"][0]
    assert ident["credentials"][0]["accessKey"] == "GKold"


def test_bucket_is_made_versioned_and_expiring(store):
    def handler(request):
        store.sent.append(request)
        if request.method == "GET" and "lifecycle" in request.url.query.decode():
            return httpx.Response(200, text=storage.lifecycle_xml(1))
        if request.method == "HEAD":
            return httpx.Response(200 if request.url.path == "/old" else 404)
        return httpx.Response(200)
    store.http = httpx.Client(transport=httpx.MockTransport(handler))
    store._bucket({"name": "t", "expire_days": 1, "versioned": True})
    def sub(r):
        q = dict(p.split("=", 1) for p in r.url.query.decode().split("&"))
        return next((k for k in ("versioning", "lifecycle") if k in q), "")
    calls = [(r.method, r.url.path, sub(r)) for r in store.sent]
    assert calls[:2] == [("HEAD", "/t", ""), ("PUT", "/t", "")]
    assert ("PUT", "/t", "versioning") in calls and ("PUT", "/t", "lifecycle") in calls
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


def test_a_bucket_with_no_expiry_rule_still_reads_as_none(store):
    store.http = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(404, text="none")))
    assert store._rule("transient") is None
