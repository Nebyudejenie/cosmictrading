"""A fake Backblaze B2 (native API v4) for the off-site copy's tests (S141e2): an in-process
``httpx.MockTransport`` that answers the calls ``cosmic.ops.b2`` makes, as B2's documentation
describes them, and keeps what was uploaded."""

from __future__ import annotations

import base64
import hashlib
import json
import time
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import unquote

import httpx

KEY_ID = "0051a2b3c4d5e6f00000000a7"
KEY = "K005ExampleApplicationKey12345"
BUCKET = "ct-backup-123456"
BUCKET_ID = "e73ede9c9c8412db49f60715"
API = "https://api005.backblazeb2.com"
DOWNLOAD = "https://f005.backblazeb2.com"
UPLOAD = "https://pod-050-1000-01.backblaze.com/b2api/v4/b2_upload_file?cvt=c050_v0001000_t0001"
ACCOUNT_TOKEN = "4_005account-token-never-shown"
UPLOAD_TOKEN = "4_005upload-token-never-shown"
READ_AND_WRITE = (
    "listBuckets",
    "readBuckets",
    "listFiles",
    "readFiles",
    "shareFiles",
    "writeFiles",
    "deleteFiles",
    "readBucketRetentions",
    "readFileRetentions",
    "writeFileRetentions",
    "readFileLegalHolds",
)
SECRET_MESSAGE = "details only for the logs at B2"


def _answer(status: int, code: str) -> httpx.Response:
    return httpx.Response(status, json={"status": status, "code": code, "message": SECRET_MESSAGE})


@dataclass
class FakeB2:
    capabilities: tuple[str, ...] = READ_AND_WRITE
    buckets: list[dict[str, Any]] = field(
        default_factory=lambda: [{"id": BUCKET_ID, "name": BUCKET}]
    )
    prefix: str | None = None
    api_url: str = API
    fail_uploads: int = 0  # the next uploads answered 503
    refused: set[str] = field(default_factory=set)  # names whose uploads are answered 503
    extra_stored: int = 0  # older versions the list reports besides what was uploaded here
    tampered: set[str] = field(default_factory=set)  # names read back with one byte changed
    files: dict[str, bytes] = field(default_factory=dict)
    versions: list[tuple[str, int, str]] = field(default_factory=list)  # name, size, SHA1
    upload_headers: list[httpx.Headers] = field(default_factory=list)
    calls: list[str] = field(default_factory=list)

    def client(self) -> httpx.Client:
        return httpx.Client(transport=httpx.MockTransport(self.handle))

    def handle(self, request: httpx.Request) -> httpx.Response:
        url = request.url
        if url.host == "api.backblazeb2.com" and url.path == "/b2api/v4/b2_authorize_account":
            self.calls.append("authorize")
            want = "Basic " + base64.b64encode(f"{KEY_ID}:{KEY}".encode()).decode()
            if request.headers.get("authorization") != want:
                return _answer(401, "unauthorized")
            return httpx.Response(
                200,
                json={
                    "accountId": "1a2b3c4d5e6f",
                    "authorizationToken": ACCOUNT_TOKEN,
                    "applicationKeyExpirationTimestamp": None,
                    "apiInfo": {
                        "storageApi": {
                            "absoluteMinimumPartSize": 5000000,
                            "apiUrl": self.api_url,
                            "downloadUrl": DOWNLOAD,
                            "recommendedPartSize": 100000000,
                            "s3ApiUrl": "https://s3.eu-central-003.backblazeb2.com",
                            "allowed": {
                                "buckets": self.buckets,
                                "capabilities": list(self.capabilities),
                                "namePrefix": self.prefix,
                            },
                        },
                        "groupsApi": {"capabilities": [], "groupsApiUrl": None},
                    },
                },
            )
        if f"https://{url.host}" == API:
            if request.headers.get("authorization") != ACCOUNT_TOKEN:
                return _answer(401, "bad_auth_token")
            call = url.path.rsplit("/", 1)[-1]
            self.calls.append(call)
            body = json.loads(request.content or b"{}")
            if body.get("bucketId") != BUCKET_ID:
                return _answer(400, "bad_bucket_id")
            if call == "b2_get_upload_url":
                return httpx.Response(
                    200,
                    json={
                        "bucketId": BUCKET_ID,
                        "uploadUrl": UPLOAD,
                        "authorizationToken": UPLOAD_TOKEN,
                    },
                )
            if call == "b2_list_file_versions":
                prefix = body.get("prefix") or ""
                ordered = sorted(  # by name, then newest first, as B2 lists them
                    enumerate(self.versions), key=lambda iv: (iv[1][0], -iv[0])
                )
                files = [
                    {
                        "fileName": n,
                        "contentLength": size,
                        "contentSha1": sha1,
                        "action": "upload",
                    }
                    for _, (n, size, sha1) in ordered
                    if n.startswith(prefix)
                ]
                if self.extra_stored:
                    files.append({"fileName": f"{prefix}old", "contentLength": self.extra_stored})
                return httpx.Response(
                    200, json={"files": files, "nextFileName": None, "nextFileId": None}
                )
            return _answer(400, "bad_request")
        if str(url).startswith(UPLOAD.split("?")[0]):
            self.calls.append("b2_upload_file")
            self.upload_headers.append(request.headers)
            if request.headers.get("authorization") != UPLOAD_TOKEN:
                return _answer(401, "bad_auth_token")
            if self.fail_uploads or unquote(request.headers["x-bz-file-name"]) in self.refused:
                self.fail_uploads = max(0, self.fail_uploads - 1)
                return _answer(503, "service_unavailable")
            data = request.content
            if int(request.headers["content-length"]) != len(data):
                return _answer(400, "bad_request")
            digest = hashlib.sha1(data).hexdigest()  # noqa: S324 - as B2 checks it
            if request.headers.get("x-bz-content-sha1") != digest:
                return _answer(400, "bad_request")
            name = unquote(request.headers["x-bz-file-name"])
            self.files[name] = data
            self.versions.append((name, len(data), digest))
            now_ms = int(time.time() * 1000)
            retention: dict[str, Any] = {"isClientAuthorizedToRead": False, "value": None}
            if "readFileRetentions" in self.capabilities:
                retention = {
                    "isClientAuthorizedToRead": True,
                    "value": {
                        "mode": "compliance",
                        "retainUntilTimestamp": now_ms + 14 * 86_400_000,
                    },
                }
            return httpx.Response(
                200,
                json={
                    "action": "upload",
                    "bucketId": BUCKET_ID,
                    "contentLength": len(data),
                    "contentSha1": digest,
                    "fileId": f"4_z{len(self.versions)}",
                    "fileName": name,
                    "fileRetention": retention,
                    "uploadTimestamp": now_ms,
                },
            )
        if f"https://{url.host}" == DOWNLOAD:
            self.calls.append("download")
            if request.headers.get("authorization") != ACCOUNT_TOKEN:
                return _answer(401, "bad_auth_token")
            path = unquote(url.path)
            name = path.removeprefix(f"/file/{BUCKET}/")
            if name not in self.files:
                return _answer(404, "not_found")
            data = self.files[name]
            if name in self.tampered:
                data = data[:-1] + bytes([data[-1] ^ 1])
            return httpx.Response(200, content=data)
        return httpx.Response(599, json={"code": "unknown_host"})
