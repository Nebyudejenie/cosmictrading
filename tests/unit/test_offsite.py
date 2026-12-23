"""S141e2 without a database: gold's closed hours (the off-site copy's window), the B2 adapter's
tries and stop, Telegram's retry times, and the watchdog address fixes of the S141e review."""

from __future__ import annotations

import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest

from cosmic.notify import watchdog as adapter
from cosmic.notify.telegram import runner
from cosmic.ops import b2, offsite
from tests.b2fake import ACCOUNT_TOKEN, KEY, KEY_ID, SECRET_MESSAGE, UPLOAD_TOKEN, FakeB2


@pytest.mark.parametrize(
    ("at", "until", "may_start"),
    [
        # winter (EST): the daily break is 22:00-23:00 UTC
        (datetime(2026, 12, 23, 21, 59, tzinfo=UTC), None, False),
        (
            datetime(2026, 12, 23, 22, 0, tzinfo=UTC),
            datetime(2026, 12, 23, 23, 0, tzinfo=UTC),
            True,
        ),
        (
            datetime(2026, 12, 23, 22, 40, tzinfo=UTC),
            datetime(2026, 12, 23, 23, 0, tzinfo=UTC),
            True,
        ),
        (
            datetime(2026, 12, 23, 22, 41, tzinfo=UTC),
            datetime(2026, 12, 23, 23, 0, tzinfo=UTC),
            False,
        ),
        (datetime(2026, 12, 23, 23, 0, tzinfo=UTC), None, False),
        # the weekend: Friday 22:00 to Sunday 23:00 UTC
        (datetime(2026, 12, 26, 9, 0, tzinfo=UTC), datetime(2026, 12, 27, 23, 0, tzinfo=UTC), True),
        (
            datetime(2026, 12, 27, 22, 45, tzinfo=UTC),
            datetime(2026, 12, 27, 23, 0, tzinfo=UTC),
            False,
        ),
        # summer (EDT): the break is 21:00-22:00 UTC
        (datetime(2026, 7, 15, 21, 5, tzinfo=UTC), datetime(2026, 7, 15, 22, 0, tzinfo=UTC), True),
        (datetime(2026, 7, 15, 22, 5, tzinfo=UTC), None, False),
    ],
)
def test_a_copy_starts_only_in_golds_break_with_twenty_minutes_left(
    at: datetime, until: datetime | None, may_start: bool
) -> None:
    assert offsite.closed_until(at) == until
    assert offsite.gold_closed(at) is may_start


def _path(tmp_path: Path, size: int = 1000) -> Path:
    p = tmp_path / "cosmic-20261223T023000Z.dump.age"
    p.write_bytes(b"x" * size)
    return p


def _session(fake: FakeB2) -> b2.Session:
    with fake.client() as client:
        return b2.authorize(KEY_ID, KEY, client)


def test_an_upload_that_is_refused_for_a_while_takes_a_new_upload_address(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(b2, "PAUSE", 0.0)
    fake = FakeB2(fail_uploads=2)
    with fake.client() as client:
        stored = b2.upload(_session(fake), _path(tmp_path), "backups/s/f", client)
    assert stored.bytes == 1000
    assert fake.calls.count("b2_get_upload_url") == 3 and fake.calls.count("b2_upload_file") == 3


def test_an_upload_b2_refuses_for_good_is_not_tried_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(b2, "PAUSE", 0.0)
    fake = FakeB2()
    with fake.client() as client:
        session = _session(fake)
        wrong = b2.Session(**{**session.__dict__, "bucket_id": "another"})
        with pytest.raises(b2.B2Error) as refused:
            b2.upload(wrong, _path(tmp_path), "backups/s/f", client)
    assert str(refused.value) == "B2 answered 400 (bad_bucket_id)"
    assert fake.calls.count("b2_get_upload_url") == 1


def test_five_refused_upload_addresses_end_the_try_in_words_without_secrets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(b2, "PAUSE", 0.0)
    fake = FakeB2(fail_uploads=10)
    with fake.client() as client, pytest.raises(b2.B2Error) as refused:
        b2.upload(_session(fake), _path(tmp_path), "backups/s/f", client)
    words = str(refused.value)
    assert words == "B2 answered 503 (service_unavailable)"
    assert fake.calls.count("b2_upload_file") == b2.UPLOAD_TRIES
    for secret in (KEY, ACCOUNT_TOKEN, UPLOAD_TOKEN, SECRET_MESSAGE):
        assert secret not in words


def test_an_upload_past_its_stop_time_stops_before_sending(tmp_path: Path) -> None:
    fake = FakeB2()
    with fake.client() as client, pytest.raises(b2.B2Error, match="gold reopens"):
        b2.upload(
            _session(fake), _path(tmp_path), "backups/s/f", client, stop_at=time.monotonic() - 1
        )
    assert "b2_upload_file" not in fake.calls


def test_an_upload_sends_its_size_and_checksum_and_b2_must_agree(tmp_path: Path) -> None:
    fake = FakeB2()
    path = _path(tmp_path, 3 * b2.CHUNK + 5)  # several blocks
    with fake.client() as client:
        b2.upload(_session(fake), path, "backups/a b/f", client)
    [headers] = fake.upload_headers
    assert headers["content-length"] == str(3 * b2.CHUNK + 5)
    assert headers["x-bz-content-sha1"] == b2.sha1_of(path)
    assert headers["x-bz-file-name"] == "backups/a%20b/f"  # percent-encoded, as B2 asks
    assert "transfer-encoding" not in headers
    assert fake.files["backups/a b/f"] == path.read_bytes()


def test_a_stored_size_or_checksum_that_differs_is_a_failure(tmp_path: Path) -> None:
    def lies(request: httpx.Request) -> httpx.Response:
        if not request.url.host.startswith("pod-"):  # B2 as usual, but for the upload itself
            return FakeB2().handle(request)
        return httpx.Response(
            200, json={"contentLength": 1, "contentSha1": "0" * 40, "fileName": "f"}
        )

    fake = FakeB2()
    session = _session(fake)
    with (
        httpx.Client(transport=httpx.MockTransport(lies)) as client,
        pytest.raises(b2.B2Error, match="another size or checksum"),
    ):
        b2.upload(session, _path(tmp_path), "backups/s/f", client)


def test_the_stored_total_counts_every_version_and_a_read_back_hashes_what_b2_holds(
    tmp_path: Path,
) -> None:
    fake = FakeB2(extra_stored=7)
    path = _path(tmp_path)
    with fake.client() as client:
        session = _session(fake)
        b2.upload(session, path, "backups/s/f", client)
        assert b2.stored_bytes(session, "backups/", client) == 1007
        assert b2.download_sha256(session, "backups/s/f", client) == (b2.sha256_of(path), 1000)
        with pytest.raises(b2.B2Error, match="404"):
            b2.download_sha256(session, "backups/s/missing", client)


def test_b2_out_of_reach_is_said_and_may_be_tried_again() -> None:
    def down(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("no route")

    with (
        httpx.Client(transport=httpx.MockTransport(down)) as client,
        pytest.raises(b2.B2Error) as unreachable,
    ):
        b2.authorize(KEY_ID, KEY, client)
    assert unreachable.value.retry and "could not be reached (ConnectError)" in str(
        unreachable.value
    )


@pytest.mark.parametrize(
    ("attempts", "ago", "due"),
    [
        (0, None, True),
        (1, timedelta(seconds=29), False),
        (1, timedelta(seconds=30), True),
        (2, timedelta(seconds=59), False),
        (3, timedelta(minutes=2), True),
        (4, timedelta(minutes=3, seconds=59), False),
        (5, timedelta(minutes=5), True),
        (9, timedelta(minutes=5), True),
    ],
)
def test_a_failed_telegram_message_waits_longer_after_each_try(
    attempts: int, ago: timedelta | None, due: bool
) -> None:
    now = datetime(2026, 12, 23, 6, 30, tzinfo=UTC)
    assert runner.due(attempts, None if ago is None else now - ago, now) is due


@pytest.mark.parametrize(
    "address",
    [
        "https://hc-ping.com/0f4d3c4a-8a5e 4a51-9a8e-1b2c3d4e5f60",
        "https://hc-ping.com/0f4d3c4a-8a5e\t4a51-9a8e-1b2c3d4e5f60",
        "https://hc-ping.com/0f4d3c4a-8a5e\x004a51-9a8e-1b2c3d4e5f60",
        "https://hc-ping.com/0f4d3c4a-8a5e\u200b4a51-9a8e-1b2c3d4e5f60",
    ],
)
def test_a_watchdog_address_with_hidden_characters_inside_is_refused(address: str) -> None:
    """The S141e review (P3): such an address failed every ping without the alarm."""
    assert adapter.problem(address) is not None
    assert adapter.problem("  https://hc-ping.com/0f4d3c4a-8a5e-4a51-9a8e-1b2c3d4e5f60\n") is None


async def test_a_ping_to_an_address_httpx_cannot_read_is_said_not_raised(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(adapter, "problem", lambda _url: None)
    said = await adapter.ping("https://hc-ping.com/0f4d3c4a\x00-8a5e")
    assert said == "the watchdog's address is not a ping address"


# ---- the independent review of S141e2 -------------------------------------------------------


def test_a_record_log_with_odd_lines_never_fails_the_backups_report(tmp_path: Path) -> None:
    """One odd line in home-copies.jsonl or restore-drills.jsonl raised out of the worker's
    heartbeat, every pass: no job ran (robots included). Now an odd line is skipped."""
    from cosmic.ops.backups import HOME_LOG, LOG_TAIL, read_backups

    good = '{"stem":"cosmic-20261222T023000Z","copied_at":"2026-12-22T04:20:00+00:00","sets":3}\n'
    (tmp_path / HOME_LOG).write_bytes(
        good.encode()
        + b'{"stem":"cosmic-20261223T023000Z","copied_at":"2026-12-23T04:20:00+00:00","sets":Infinity}\n'
        + b'{"stem":"cosmic-20261223T023000Z","copied_at":"0001-01-01T00:00:00+14:00"}\n'
        + b"\xff\xfe not text\n"
        + b"[" * 50_000  # too deep for json: RecursionError, inside the tail that is read
        + b"\n"
    )
    (tmp_path / "restore-drills.jsonl").write_bytes(
        b'{"stem":"cosmic-20261222T023000Z","drilled_at":"2026-12-22T05:00:00+00:00",'
        b'"result":"PASS","checks":10}\n{"checks":Infinity,"stem":"x","drilled_at":"x"}\n\xff\n'
    )
    report = read_backups(tmp_path, datetime(2026, 12, 23, 6, 0, tzinfo=UTC))
    assert report.home is not None and report.home.stem == "cosmic-20261222T023000Z"
    assert report.drill is not None and report.drill.passed
    report.as_info()  # plain JSON
    (tmp_path / HOME_LOG).write_text(good * (3 * LOG_TAIL // len(good)))  # only the tail is read
    assert read_backups(tmp_path, datetime(2026, 12, 23, 6, 0, tzinfo=UTC)).home is not None


@pytest.mark.parametrize(
    "address",
    [
        "https://api005.backblazeb2.com\n",
        "https://evil.example/x.backblazeb2.com",
        "https://u@api005.backblazeb2.com",
        "https://api005.backblazeb2.com:8443",
        "http://api005.backblazeb2.com",
    ],
)
def test_only_backblazes_own_addresses_are_followed(address: str) -> None:
    fake = FakeB2(api_url=address)
    with fake.client() as client, pytest.raises(b2.B2Error, match="not Backblaze's"):
        b2.authorize(KEY_ID, KEY, client)


def test_a_session_never_shows_its_token() -> None:
    fake = FakeB2()
    session = _session(fake)
    assert ACCOUNT_TOKEN not in repr(session) and ACCOUNT_TOKEN not in str(session)


def test_odd_answers_and_unreadable_addresses_are_b2_errors(tmp_path: Path) -> None:
    def odd(request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.backblazeb2.com":
            return FakeB2().handle(request)
        return httpx.Response(500, json=["not", "an", "object"])

    session = _session(FakeB2())
    with (
        httpx.Client(transport=httpx.MockTransport(odd)) as client,
        pytest.raises(b2.B2Error, match=r"^B2 answered 500$"),
    ):
        b2.stored_bytes(session, "backups/", client)
    with fake_buckets("not a list") as client, pytest.raises(b2.B2Error, match="one bucket"):
        b2.authorize(KEY_ID, KEY, client)
    odd_token = b2.Session(**{**session.__dict__, "token": "t\u00f6ken"})  # not ASCII
    with FakeB2().client() as client, pytest.raises(b2.B2Error) as broke:
        b2.download_sha256(odd_token, "backups/s/f", client)
    assert str(broke.value) == "the download broke off (UnicodeEncodeError)"


def fake_buckets(value: object) -> httpx.Client:
    fake = FakeB2()
    fake.buckets = value  # type: ignore[assignment]
    return fake.client()


def test_an_upload_still_running_at_its_stop_time_breaks_off_in_the_middle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The stop checked between the file's blocks, inside the upload itself (the review)."""
    clock = iter([0.0, 0.0] + [100.0] * 10)  # the try starts in time, then the stop passes
    monkeypatch.setattr(b2, "_now", lambda: next(clock))
    fake = FakeB2()
    with fake.client() as client, pytest.raises(b2.B2Error, match="gold reopens"):
        b2.upload(_session(fake), _path(tmp_path, 3 * b2.CHUNK), "backups/s/f", client, stop_at=10)
    assert "b2_get_upload_url" in fake.calls and "backups/s/f" not in fake.files
