"""Backblaze B2's native API, version 4 (S141e2, the owner's choice of 2026-12-22): the off-site
backup copy's adapter. The only outbound calls of this module go to Backblaze's own hosts: its
sign-in address below, then the API, upload and download addresses its answer names.

Blocking by design (``httpx.Client``): callers run it in a thread (``asyncio.to_thread``), so an
upload of hundreds of megabytes never holds the worker's event loop, where the robots decide.

Nothing secret leaves this module in words: errors carry B2's HTTP status and its short error
code, never its answer's body, the key, or a token. Official reference (read 2026-12-23):
https://www.backblaze.com/apidocs/b2-authorize-account and the pages it links."""

from __future__ import annotations

import hashlib
import re
import time
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx

AUTHORIZE = "https://api.backblazeb2.com/b2api/v4/b2_authorize_account"
TIMEOUT = httpx.Timeout(30.0, read=300.0, write=300.0)
CHUNK = 1 << 20
UPLOAD_TRIES = 5  # B2's guide: try five upload addresses before giving up
PAUSE = 1.0  # seconds before the second try, doubled for each next one
_CODE = re.compile(r"^[a-z_]{1,40}$")
# Its sign-in answer names api*/f*.backblazeb2.com; upload addresses are on pod-*.backblaze.com.
_HOST = re.compile(r"^https://[a-z0-9.-]+\.(?:backblazeb2|backblaze)\.com$")


class B2Error(Exception):
    """A failed B2 call, in words without any secret."""

    def __init__(self, words: str, *, retry: bool = False) -> None:
        super().__init__(words)
        self.retry = retry


@dataclass(frozen=True)
class Session:
    """A signed-in key: where to call, and what it may do. ``token`` is never logged or shown."""

    api_url: str
    download_url: str
    token: str = field(repr=False)  # never in a printout (the review)
    bucket_id: str
    bucket_name: str
    capabilities: tuple[str, ...]
    name_prefix: str | None


@dataclass(frozen=True)
class Stored:
    """One uploaded file, as B2 says it stored it."""

    name: str
    bytes: int
    retain_until: datetime | None  # its lock's end, when the key may read it


# Every way a call can break without an answer: httpx's own, an address it cannot read (not an
# HTTPError), a header value that is not ASCII. Said by type only: never the value (the review).
_BROKEN = (httpx.HTTPError, httpx.InvalidURL, UnicodeError)
GOLD_REOPENS = "gold reopens soon: the copy stops and waits for its next break"


def new_client() -> httpx.Client:
    """The client every call here takes (callers outside adapters never import httpx)."""
    return httpx.Client(timeout=TIMEOUT)


_now = time.monotonic  # the stop's clock (tests move it)


def _in_time(stop_at: float | None) -> None:
    """Uploads share the home line with the trading computer: never past ``stop_at``."""
    if stop_at is not None and _now() >= stop_at:
        raise B2Error(GOLD_REOPENS)


def _said(answer: httpx.Response) -> str:
    """B2's status and short code (``{"status", "code", "message"}``), never the message."""
    try:
        said = answer.json()
        code = said.get("code") if isinstance(said, dict) else None
    except ValueError:
        code = None
    code = code if isinstance(code, str) and _CODE.fullmatch(code) else None
    return f"B2 answered {answer.status_code}" + (f" ({code})" if code else "")


def _retryable(answer: httpx.Response) -> bool:
    return answer.status_code in (401, 408, 429) or answer.status_code >= 500


def sha1_of(path: Path) -> str:
    h = hashlib.sha1()  # noqa: S324 - B2's own integrity check, not a security use
    with path.open("rb") as f:
        while block := f.read(CHUNK):
            h.update(block)
    return h.hexdigest()


def sha256_of(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while block := f.read(CHUNK):
            h.update(block)
    return h.hexdigest()


def _host(value: Any) -> str:
    if not isinstance(value, str) or not _HOST.fullmatch(value.rstrip("/")):
        raise B2Error("B2's sign-in answer names an address that is not Backblaze's")
    return value.rstrip("/")


def authorize(key_id: str, key: str, client: httpx.Client) -> Session:
    """Sign in with the key (``b2_authorize_account``, HTTP Basic). A key for exactly one bucket
    only: its ``allowed.buckets`` names one bucket, with its name."""
    try:
        answer = client.get(AUTHORIZE, auth=(key_id, key), timeout=TIMEOUT)
    except _BROKEN as exc:
        raise B2Error(f"B2 could not be reached ({type(exc).__name__})", retry=True) from None
    if answer.status_code == 401:
        raise B2Error("B2 refused the key: check the key ID and the key (copied whole)")
    if answer.status_code != 200:
        raise B2Error(_said(answer), retry=_retryable(answer))
    try:
        data = answer.json()
        storage = data["apiInfo"]["storageApi"]
        allowed = storage["allowed"]
        buckets = allowed.get("buckets") or []
        capabilities = tuple(str(c) for c in allowed.get("capabilities") or [])
        token = str(data["authorizationToken"])
        api_url, download_url = _host(storage["apiUrl"]), _host(storage["downloadUrl"])
        prefix = allowed.get("namePrefix")
    except (ValueError, KeyError, TypeError, AttributeError):
        raise B2Error("B2's sign-in answer has another shape than its documentation") from None
    if (
        not isinstance(buckets, list)
        or len(buckets) != 1
        or not isinstance(buckets[0], dict)
        or not buckets[0].get("id")
        or not buckets[0].get("name")
    ):
        raise B2Error(
            "the key must be for one bucket only (Backblaze: Application Keys, "
            "'Allow access to Bucket(s)': your backup bucket)"
        )
    return Session(
        api_url=api_url,
        download_url=download_url,
        token=token,
        bucket_id=str(buckets[0]["id"]),
        bucket_name=str(buckets[0]["name"]),
        capabilities=capabilities,
        name_prefix=str(prefix) if prefix else None,
    )


def _post(session: Session, call: str, body: dict[str, Any], client: httpx.Client) -> Any:
    try:
        answer = client.post(
            f"{session.api_url}/b2api/v4/{call}",
            json=body,
            headers={"Authorization": session.token},
            timeout=TIMEOUT,
        )
    except _BROKEN as exc:
        raise B2Error(f"B2 could not be reached ({type(exc).__name__})", retry=True) from None
    if answer.status_code != 200:
        raise B2Error(_said(answer), retry=_retryable(answer))
    try:
        return answer.json()
    except ValueError:
        raise B2Error("B2's answer is not JSON") from None


def _read(path: Path, stop_at: float | None = None) -> Iterator[bytes]:
    with path.open("rb") as f:
        while block := f.read(CHUNK):
            _in_time(stop_at)  # raised out of the upload: it stops, nothing half-stored
            yield block


def _retention(stored: Any) -> datetime | None:
    try:
        held = stored["fileRetention"]
        if not held.get("isClientAuthorizedToRead"):
            return None
        until = (held.get("value") or {}).get("retainUntilTimestamp")
        return None if until is None else datetime.fromtimestamp(int(until) / 1000, UTC)
    except (KeyError, TypeError, ValueError, AttributeError, OverflowError, OSError):
        return None


def upload(
    session: Session,
    path: Path,
    name: str,
    client: httpx.Client,
    *,
    sha1: str | None = None,
    stop_at: float | None = None,
) -> Stored:
    """Upload one file as ``name`` (``b2_get_upload_url``, then ``b2_upload_file`` with the
    file's SHA1, which B2 checks). A refused or broken try takes a new upload address, up to
    ``UPLOAD_TRIES`` (B2's guide); B2 must report the same size and SHA1 back."""
    size = path.stat().st_size
    digest = sha1 or sha1_of(path)
    last = "B2 refused every upload address"
    for attempt in range(UPLOAD_TRIES):
        if attempt:
            time.sleep(PAUSE * 2 ** (attempt - 1))
        _in_time(stop_at)
        try:
            where = _post(session, "b2_get_upload_url", {"bucketId": session.bucket_id}, client)
            url, token = str(where["uploadUrl"]), str(where["authorizationToken"])
        except B2Error as exc:
            if not exc.retry:
                raise
            last = str(exc)
            continue
        except (KeyError, TypeError):
            raise B2Error("B2's upload address answer has another shape") from None
        if not url.startswith("https://") or not _HOST.fullmatch(url.split("/b2api/")[0]):
            raise B2Error("B2's upload address is not Backblaze's")
        try:
            answer = client.post(
                url,
                content=_read(path, stop_at),
                headers={
                    "Authorization": token,
                    "X-Bz-File-Name": quote(name, safe="/"),
                    "Content-Type": "application/octet-stream",
                    "Content-Length": str(size),
                    "X-Bz-Content-Sha1": digest,
                },
                timeout=TIMEOUT,
            )
        except _BROKEN as exc:
            last = f"the upload broke off ({type(exc).__name__})"
            continue
        if answer.status_code != 200:
            last = _said(answer)
            if _retryable(answer):
                continue
            raise B2Error(last)
        try:
            stored = answer.json()
            same = int(stored["contentLength"]) == size and stored["contentSha1"] == digest
        except (ValueError, KeyError, TypeError):
            raise B2Error("B2's upload answer has another shape") from None
        if not same:
            raise B2Error(f"B2 stored {name} with another size or checksum")
        return Stored(name, size, _retention(stored))
    raise B2Error(last)


def held(session: Session, prefix: str, client: httpx.Client) -> dict[str, tuple[int, str]]:
    """The files B2 already holds under ``prefix``: name -> (size, SHA1) of its newest upload
    (the review: a try after a failure never sends again what B2 already locked)."""
    out: dict[str, tuple[int, str]] = {}
    body: dict[str, Any] = {"bucketId": session.bucket_id, "prefix": prefix, "maxFileCount": 1000}
    page = _post(session, "b2_list_file_versions", body, client)
    try:
        for f in page["files"]:  # newest version of each name first
            if f.get("action") == "upload" and f["fileName"] not in out:
                out[str(f["fileName"])] = (int(f["contentLength"]), str(f.get("contentSha1")))
    except (KeyError, TypeError, ValueError, AttributeError):
        raise B2Error("B2's file list has another shape") from None
    return out


def stored_bytes(session: Session, prefix: str, client: httpx.Client) -> int:
    """Every stored version under ``prefix`` (``b2_list_file_versions``): what the bucket's
    space counts, hidden versions too, until B2's lifecycle deletes them."""
    total, start_name, start_id = 0, None, None
    for _ in range(100):  # 100 000 versions: far beyond a backup bucket
        body: dict[str, Any] = {
            "bucketId": session.bucket_id,
            "prefix": prefix,
            "maxFileCount": 1000,
        }
        if start_name is not None:
            body["startFileName"] = start_name
            if start_id is not None:
                body["startFileId"] = start_id
        page = _post(session, "b2_list_file_versions", body, client)
        try:
            total += sum(int(f.get("contentLength") or 0) for f in page["files"])
            start_name, start_id = page.get("nextFileName"), page.get("nextFileId")
        except (KeyError, TypeError, ValueError, AttributeError):
            raise B2Error("B2's file list has another shape") from None
        if start_name is None:
            return total
    raise B2Error("B2's file list did not end")


def download_sha256(
    session: Session, name: str, client: httpx.Client, *, stop_at: float | None = None
) -> tuple[str, int]:
    """Read one stored file back (``b2_download_file_by_name``): its SHA256 and size."""
    url = f"{session.download_url}/file/{quote(session.bucket_name)}/{quote(name, safe='/')}"
    h, size = hashlib.sha256(), 0
    try:
        with client.stream(
            "GET", url, headers={"Authorization": session.token}, timeout=TIMEOUT
        ) as answer:
            if answer.status_code != 200:
                answer.read()
                raise B2Error(_said(answer), retry=_retryable(answer))
            for block in answer.iter_bytes(CHUNK):
                _in_time(stop_at)
                h.update(block)
                size += len(block)
    except _BROKEN as exc:
        raise B2Error(f"the download broke off ({type(exc).__name__})", retry=True) from None
    return h.hexdigest(), size
