"""S3 storage on SeaweedFS: the `storage` profile. See docs/design.md.

`prepare` makes the one key and writes the identity file SeaweedFS reads at start
(`storage-secrets/seaweedfs.json`), which is why `storage` starts after `api`. `ensure` does the rest
through the S3 API on first use: the buckets, their versioning and their expiry rules. Every step is
safe to repeat.

`agent-data/config/storage.json` is optional, and names the buckets. The first is the default:

    {"buckets": [{"name": "transient", "expire_days": 1}, {"name": "files", "versioned": true}]}

A bucket with `expire_days` is transient. Without it nothing is deleted. `versioned` keeps every
version of an object. A presigned URL works only for the hostname it was signed for, so `stage` signs
for its audience: `stack` for a service on the stack network, `remote` for anything else, through
CANOPY_STORAGE_PUBLIC_URL.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import threading
import uuid
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote, urlsplit

import httpx

from .control import CONFIG, ControlError, check_name, write_secret

SECRETS = Path(os.environ.get("CANOPY_STORAGE_SECRETS", "/storage-secrets"))
S3_URL = os.environ.get("CANOPY_STORAGE_URL", "http://storage:3900").rstrip("/")
PUBLIC_URL = os.environ.get("CANOPY_STORAGE_PUBLIC_URL", "http://127.0.0.1:3900").rstrip("/")
MAX_BYTES = int(os.environ.get("CANOPY_STAGE_MAX_MB", "256")) * 2**20
REGION = "us-east-1"   # SeaweedFS accepts any region; standard clients default to this one
KEY_NAME = "canopy-api"
IDENTITIES = "seaweedfs.json"   # read by SeaweedFS at start (-s3.config)
# SeaweedFS's image drops to user `seaweed` (uid 1000) before reading the identity file, so it is handed to that uid.
STORE_UID = int(os.environ.get("CANOPY_STORAGE_UID", "1000"))
USED = "used"   # written after the first bucket setup: the key alone exists from api's start
MAX_EXPIRES = 7 * 86400   # the longest SigV4 allows
DEFAULT_EXPIRES = 3600
# Expiry is enforced by the store in the background, so allow an object to outlive its rule a little.
EXPIRY_SLACK_DAYS = 2
DEFAULT_BUCKETS = [{"name": "transient", "expire_days": 1}]
VERSIONING_XML = "<VersioningConfiguration><Status>Enabled</Status></VersioningConfiguration>"


def iso_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def lifecycle_xml(days: int) -> str:
    return ("<LifecycleConfiguration><Rule><ID>expire</ID><Status>Enabled</Status>"
            f"<Filter><Prefix></Prefix></Filter><Expiration><Days>{days}</Days></Expiration>"
            "</Rule></LifecycleConfiguration>")


def lifecycle_days(xml: str) -> int | None:
    """The days of the first enabled expiry rule, however the store namespaces its reply."""
    for rule in ET.fromstring(xml).iter():
        if rule.tag.rsplit("}", 1)[-1] != "Rule":
            continue
        fields = {e.tag.rsplit("}", 1)[-1]: e.text for e in rule.iter()}
        if fields.get("Status") == "Enabled" and fields.get("Days"):
            return int(fields["Days"])
    return None


def safe_name(name: str) -> str:
    """The last part of a path, in characters that survive every client's URL handling."""
    base = re.sub(r"[^A-Za-z0-9._-]", "_", name.replace("\\", "/").rsplit("/", 1)[-1]).strip("._")
    return base[:120] or "file"


def presign(method: str, base: str, path: str, key: str, secret: str, expires: int,
            query: dict[str, str] | None = None, now: datetime | None = None) -> str:
    """SigV4 query signing, with `host` the only signed header and the payload unsigned."""
    stamp = (now or datetime.now(timezone.utc)).strftime("%Y%m%dT%H%M%SZ")
    scope = f"{stamp[:8]}/{REGION}/s3/aws4_request"
    params = {**(query or {}), "X-Amz-Algorithm": "AWS4-HMAC-SHA256", "X-Amz-Credential": f"{key}/{scope}",
              "X-Amz-Date": stamp, "X-Amz-Expires": str(expires), "X-Amz-SignedHeaders": "host"}
    encoded = "&".join(f"{quote(k, safe='-_.~')}={quote(v, safe='-_.~')}" for k, v in sorted(params.items()))
    path = quote(path, safe="/-_.~")
    canonical = "\n".join([method, path, encoded, f"host:{urlsplit(base).netloc}\n", "host", "UNSIGNED-PAYLOAD"])
    to_sign = "\n".join(["AWS4-HMAC-SHA256", stamp, scope, hashlib.sha256(canonical.encode()).hexdigest()])
    signing = f"AWS4{secret}".encode()
    for part in (stamp[:8], REGION, "s3", "aws4_request"):
        signing = hmac.new(signing, part.encode(), hashlib.sha256).digest()
    signature = hmac.new(signing, to_sign.encode(), hashlib.sha256).hexdigest()
    return f"{base}{path}?{encoded}&X-Amz-Signature={signature}"


class Storage:
    def __init__(self, secrets_dir: Path = SECRETS, config: Path = CONFIG,
                 s3_url: str = S3_URL, public_url: str = PUBLIC_URL):
        self.dir, self.config = secrets_dir, config
        self.s3_url, self.public_url = s3_url, public_url
        self.http = httpx.Client(timeout=60)
        self.lock = threading.Lock()
        self.ready: str | None = None   # the bucket config `ensure` last set up

    def prepare(self) -> None:
        """Before `storage` starts: the key, and the identity file that gives it to SeaweedFS.

        An existing key is kept, so a restart (or an install that ran Garage before) keeps its URLs' key.
        """
        c = self._credentials()
        if not c:
            c = {"key": "CANOPY" + secrets.token_hex(7).upper(), "secret": secrets.token_urlsafe(30)}
            write_secret(self.dir / "s3.json", json.dumps(c))
        identities = {"identities": [{"name": KEY_NAME, "credentials": [{"accessKey": c["key"], "secretKey": c["secret"]}],
                                      "actions": ["Admin", "Read", "Write", "List", "Tagging"]}]}
        text = json.dumps(identities, indent=2)
        path = self.dir / IDENTITIES
        if not path.is_file() or path.read_text() != text:
            write_secret(path, text)
        # The store must also get into the folder: traverse only (0711), so it still cannot list it.
        self.dir.chmod(0o711)
        try:
            os.chown(path, STORE_UID, STORE_UID)
        except PermissionError:   # not root (tests, a rootless run): the store must then run as this user
            pass

    def buckets_config(self) -> list[dict]:
        path = self.config / "storage.json"
        buckets = json.loads(path.read_text())["buckets"] if path.is_file() else DEFAULT_BUCKETS
        for b in buckets:
            check_name(b["name"])
        return buckets

    def used(self) -> bool:
        return (self.dir / USED).is_file()

    def _credentials(self) -> dict | None:
        path = self.dir / "s3.json"
        return json.loads(path.read_text()) if path.is_file() else None

    def _s3(self, method: str, path: str, query: dict[str, str] | None = None, missing_ok: bool = False,
            ok: tuple[int, ...] = (), **kw) -> httpx.Response:
        c = self._credentials()
        url = presign(method, self.s3_url, path, c["key"], c["secret"], 300, query)
        try:
            r = self.http.request(method, url, **kw)
        except httpx.TransportError as e:
            raise ControlError(503, f"storage is not answering: {e}") from None
        if (r.status_code == 404 and missing_ok) or r.status_code in ok:
            return r
        if r.status_code >= 300:
            if r.status_code == 404:
                self.ready = None   # something ensure made has gone, so make it again next time
            raise ControlError(502, f"storage {method} {path}: {r.status_code} {r.text[:200]}")
        return r

    def _bucket(self, spec: dict) -> None:
        name = spec["name"]
        # Look first: a key scoped to one bucket (on a store you bring yourself) may not create buckets.
        if self._s3("HEAD", f"/{name}", missing_ok=True).status_code == 404:
            r = self._s3("PUT", f"/{name}", ok=(409,))   # 409: made meanwhile, and ours
            if r.status_code == 409 and "BucketAlreadyOwnedByYou" not in r.text:
                raise ControlError(502, f"storage: bucket {name} exists and is not ours")
        if spec.get("versioned"):
            self._s3("PUT", f"/{name}", {"versioning": ""}, content=VERSIONING_XML)
        days = spec.get("expire_days")
        if days:
            self._s3("PUT", f"/{name}", {"lifecycle": ""}, content=lifecycle_xml(days))
            if self._rule(name) != days:
                raise ControlError(502, f"storage: the expiry rule on {name} did not read back")

    def _rule(self, bucket: str) -> int | None:
        r = self._s3("GET", f"/{bucket}", {"lifecycle": ""}, missing_ok=True)   # no rule is a 404
        return lifecycle_days(r.text) if r.status_code == 200 else None

    def ensure(self) -> None:
        """Runs again when `storage.json` changes, so a new bucket needs no restart."""
        with self.lock:
            specs = self.buckets_config()
            wanted = json.dumps(specs, sort_keys=True)
            if self.ready != wanted:
                if not self._credentials():
                    raise ControlError(503, "storage has no key yet: restart api, then storage")
                for spec in specs:
                    self._bucket(spec)
                if not self.used():
                    write_secret(self.dir / USED, iso_now())
                self.ready = wanted

    def stage(self, data: bytes, name: str, bucket: str | None = None, audience: str = "remote",
              expires: int = DEFAULT_EXPIRES, content_type: str | None = None) -> dict:
        specs = {b["name"]: b for b in self.buckets_config()}
        bucket = bucket or next(iter(specs))
        if bucket not in specs:
            raise ControlError(404, f"no such bucket: {bucket}")
        bases = {"stack": self.s3_url, "remote": self.public_url}
        if audience not in bases:
            raise ControlError(400, f"audience must be one of {sorted(bases)}")
        days = specs[bucket].get("expire_days")
        limit = min(MAX_EXPIRES, days * 86400) if days else MAX_EXPIRES
        if not 1 <= expires <= limit:
            raise ControlError(400, f"expires must be 1 to {limit} seconds on {bucket}")
        self.ensure()
        key = f"{uuid.uuid4().hex[:12]}/{safe_name(name)}"
        path = f"/{bucket}/{key}"
        self._s3("PUT", path, content=data,
                 headers={"Content-Type": content_type} if content_type else None)
        c = self._credentials()
        until = datetime.now(timezone.utc) + timedelta(seconds=expires)
        return {"url": presign("GET", bases[audience], path, c["key"], c["secret"], expires),
                "bucket": bucket, "key": key, "bytes": len(data), "audience": audience,
                "expires_at": until.strftime("%Y-%m-%dT%H:%M:%SZ")}

    # --- for other components (the inbox): their own buckets, streamed uploads, signed links -------------

    def ensure_bucket(self, spec: dict) -> None:
        """A bucket a component owns, made outside storage.json. Safe to repeat."""
        check_name(spec["name"])
        if not self._credentials():
            raise ControlError(503, "storage has no key yet: restart api, then storage")
        with self.lock:
            self._bucket(spec)

    def put(self, bucket: str, key: str, stream, size: int, content_type: str | None = None) -> None:
        """Upload `size` bytes from a file object or iterator without holding them in memory."""
        headers = {"Content-Length": str(size)}
        if content_type:
            headers["Content-Type"] = content_type
        if hasattr(stream, "read"):
            f = stream
            stream = iter(lambda: f.read(1 << 20), b"")
        self._s3("PUT", f"/{bucket}/{key}", content=stream, headers=headers)

    def get(self, bucket: str, key: str) -> bytes:
        return self._s3("GET", f"/{bucket}/{key}").content

    def url(self, bucket: str, key: str, audience: str = "remote", expires: int = DEFAULT_EXPIRES) -> str:
        bases = {"stack": self.s3_url, "remote": self.public_url}
        if audience not in bases:
            raise ControlError(400, f"audience must be one of {sorted(bases)}")
        c = self._credentials()
        return presign("GET", bases[audience], f"/{bucket}/{key}", c["key"], c["secret"],
                       max(1, min(expires, MAX_EXPIRES)))

    def buckets(self) -> list[dict]:
        self.ensure()
        out = []
        for spec in self.buckets_config():
            count, size, _ = self._scan(spec["name"])
            out.append({"name": spec["name"], "expire_days": spec.get("expire_days"),
                        "versioned": bool(spec.get("versioned")), "objects": count, "bytes": size})
        return out

    def _scan(self, bucket: str) -> tuple[int, int, datetime | None]:
        """Count, total bytes and the oldest current object, by listing (the S3 API has no totals)."""
        count, size, oldest, token = 0, 0, None, None
        while True:
            query = {"list-type": "2", **({"continuation-token": token} if token else {})}
            root = ET.fromstring(self._s3("GET", f"/{bucket}", query).text)
            for item in root.iter():
                if item.tag.rsplit("}", 1)[-1] != "Contents":
                    continue
                fields = {e.tag.rsplit("}", 1)[-1]: e.text for e in item}
                count += 1
                size += int(fields.get("Size") or 0)
                when = datetime.fromisoformat(fields["LastModified"].replace("Z", "+00:00"))
                oldest = when if oldest is None or when < oldest else oldest
            token = next((e.text for e in root.iter() if e.tag.rsplit("}", 1)[-1] == "NextContinuationToken"), None)
            if not token:
                return count, size, oldest

    def expiry_job(self, now: datetime | None = None) -> str:
        """The store accepts a rule and reports nothing about running it, so look at what is left."""
        if not self.used():
            return "storage has not been used"
        self.ensure()
        now, lines, late = now or datetime.now(timezone.utc), [], []
        for spec in self.buckets_config():
            days = spec.get("expire_days")
            if not days:
                continue
            name = spec["name"]
            if self._rule(name) != days:
                late.append(f"{name}: the expiry rule is missing or changed")
                continue
            count, _, oldest = self._scan(name)
            age = (now - oldest).total_seconds() / 86400 if oldest else 0
            lines.append(f"{name}: {count} objects, oldest {age:.1f} days, rule {days}")
            if age > days + EXPIRY_SLACK_DAYS:
                late.append(f"{name}: an object is {age:.1f} days old, past its {days} day rule")
        if late:
            raise ControlError(500, "; ".join(late))
        return "; ".join(lines) or "no transient buckets"

    def actions(self) -> dict:
        return {"storage-expiry": self.expiry_job}

    def check(self) -> dict:
        """For /v1/status. Off is fine, but a store that was in use and went away is not."""
        try:
            self.http.get(f"{self.s3_url}/healthz", timeout=3)
        except httpx.TransportError as e:
            if self.used():
                return {"ok": False, "error": f"storage is not answering: {e}"[:300]}
            return {"ok": True, "state": "off"}
        return {"ok": True, "state": "running" if self.used() else "not used yet"}
