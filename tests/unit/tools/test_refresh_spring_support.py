"""#862: the Spring support snapshot refresh and its 21-day check. Dates are injected; sources are a local stand-in."""

from __future__ import annotations

import hashlib
import json
from datetime import date, datetime, timedelta
from pathlib import Path

import pytest

from context_engine.dependency_evidence import UNDATED_ROW_DAYS, load_support
from tools import refresh_spring_support as refresh

OBSERVED = date(2026, 12, 6)
NOW = datetime.fromisoformat("2026-12-28T06:00:00+00:00")
BOOT_API = "https://api.spring.io/projects/spring-boot/generations"
CLOUD_API = "https://api.spring.io/projects/spring-cloud/generations"
PAGE = "https://docs.spring.io/spring-boot/4.1/system-requirements.html"
OLD_PAGE = "https://docs.spring.io/spring-boot/docs/2.7.x/reference/html/getting-started.html"


def _row(kind: str, subject: str, source: str, **extra: object) -> dict:
    scope = {"train": subject, "codename": None} if kind == "cloud_train" else {"boot": subject}
    return {
        "id": f"{kind.replace('_', '-')}-{subject}",
        "kind": kind,
        "scope": scope,
        **extra,
        "source": source,
        "observed_utc": "2026-12-06T04:05:14Z",
        "digest": "sha256:" + "0" * 64,
    }


def _snapshot() -> bytes:
    rows = [
        _row("boot_support", "4.1", BOOT_API, support_end="2027-07-31"),
        _row("boot_requirements", "2.7", OLD_PAGE, java_min=8, java_max=21, support_end=None),
        _row("boot_requirements", "4.1", PAGE, java_min=17, java_max=27, support_end=None),
        _row("cloud_train", "2025.1", CLOUD_API, boot_generations=["4.0", "4.1"], support_end="2027-07-31"),
    ]
    return refresh.render({"schema": "optimus.dependency.spring_support/1", "rows": rows})


def _api(*generations: dict) -> bytes:
    return json.dumps({"_embedded": {"generations": list(generations)}}).encode()


def _page(text: str) -> bytes:
    return f"<html><body><p>{text}</p></body></html>".encode()


def _sources() -> dict[str, bytes]:
    return {
        BOOT_API: _api({"name": "4.1.x", "ossSupportEndDate": "2027-07-31"}),
        CLOUD_API: _api({"name": "2025.1.x", "ossSupportEndDate": "2027-07-31", "linkedGenerations": {"spring-boot": ["4.0.x", "4.1.x"]}}),
        OLD_PAGE: _page("Spring Boot 2.7.18 requires <a href='x'>Java 8</a> and is compatible up to and including Java 21."),
        PAGE: _page("Spring Boot 4.1.3 requires at least Java 17 and is compatible with versions up to and including Java 27."),
    }


def _fetch(sources: dict[str, bytes]):
    def fetch(url: str) -> bytes:
        if url not in sources:
            raise refresh.RefreshError(f"{url}: HTTP 404")
        return sources[url]

    return fetch


# --- the age check ----------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(("age", "due"), [(20, False), (21, True), (30, True)])
def test_a_refresh_is_due_from_day_21(age: int, due: bool) -> None:
    rows = load_support(_snapshot())

    assert bool(refresh.due_rows(rows, OBSERVED + timedelta(days=age))) is due


def test_only_undated_rows_age_and_the_warning_comes_before_the_row_goes_stale() -> None:
    rows = load_support(_snapshot())
    due = refresh.due_rows(rows, OBSERVED + timedelta(days=UNDATED_ROW_DAYS))

    assert [row.id for row in due] == ["boot-requirements-2.7", "boot-requirements-4.1"]
    assert not any(row.stale(OBSERVED + timedelta(days=UNDATED_ROW_DAYS)) for row in due)


# --- the refresh ------------------------------------------------------------------------------------------------------


def test_unchanged_sources_are_re_observed_without_a_content_change() -> None:
    sources = _sources()

    data, changed = refresh.refreshed(_snapshot(), _fetch(sources), NOW)

    assert changed is False
    for row in json.loads(data)["rows"]:
        assert row["observed_utc"] == "2026-12-28T06:00:00Z"
        assert row["digest"] == "sha256:" + hashlib.sha256(sources[row["source"]]).hexdigest()


def test_the_order_of_boot_lines_is_not_a_change() -> None:
    sources = _sources()
    sources[CLOUD_API] = _api(
        {"name": "2025.1.x", "ossSupportEndDate": "2027-07-31", "linkedGenerations": {"spring-boot": ["4.1.x", "4.0.x"]}}
    )

    _, changed = refresh.refreshed(_snapshot(), _fetch(sources), NOW)

    assert changed is False


def test_changed_facts_are_rewritten_and_reported() -> None:
    sources = _sources()
    sources[BOOT_API] = _api({"name": "4.1.x", "ossSupportEndDate": "2027-09-30"})
    sources[PAGE] = _page("Spring Boot 4.1.4 requires at least Java 21 and is compatible with versions up to and including Java 28.")

    data, changed = refresh.refreshed(_snapshot(), _fetch(sources), NOW)

    rows = {row.id: row for row in load_support(data)}
    assert changed is True
    assert rows["boot-support-4.1"].support_end == date(2027, 9, 30)
    assert (rows["boot-requirements-4.1"].java_min, rows["boot-requirements-4.1"].java_max) == (21, 28)


@pytest.mark.parametrize(
    ("url", "body"),
    [
        (BOOT_API, None),  # the fetch itself fails
        (BOOT_API, b"<html>maintenance</html>"),
        (BOOT_API, b"{}"),
        (BOOT_API, _api({"name": "4.2.x", "ossSupportEndDate": "2027-12-31"})),  # the row's generation is gone
        (BOOT_API, _api({"name": "4.1.x", "ossSupportEndDate": None})),
        (BOOT_API, _api({"name": "4.1.x", "ossSupportEndDate": "soon"})),
        (CLOUD_API, _api({"name": "2025.1.x", "ossSupportEndDate": "2027-07-31", "linkedGenerations": {}})),
        (CLOUD_API, _api({"name": "2025.1.x", "ossSupportEndDate": "2027-07-31", "linkedGenerations": {"spring-boot": []}})),
        (
            CLOUD_API,
            _api({"name": "2025.1.x", "ossSupportEndDate": "2027-07-31", "linkedGenerations": {"spring-boot": {"4.0.x": 0}}}),
        ),
        (
            BOOT_API,
            _api({"name": "4.1.x", "ossSupportEndDate": "2027-07-31"}, {"name": "4.1.x", "ossSupportEndDate": "2027-09-30"}),
        ),
        (PAGE, _page("Requirements have moved.")),
        (PAGE, b"<p><!-- Spring Boot 4.1.3 requires Java 17 and is compatible up to and including Java 27"),  # truncated
        # a statement only in a script or a comment is not the page's statement
        (PAGE, _page("<script>'Spring Boot 4.1.3 requires Java 17 and is compatible up to and including Java 27'</script>")),
        (PAGE, _page("<!-- Spring Boot 4.1.3 requires Java 17 and is compatible up to and including Java 27 -->")),
        # an unversioned "current" page that moved to the next line must not feed this row
        (PAGE, _page("Spring Boot 4.2.0 requires at least Java 17 and is compatible up to and including Java 27.")),
    ],
)
def test_any_fetch_or_shape_error_writes_nothing(tmp_path: Path, url: str, body: bytes | None) -> None:
    snapshot = tmp_path / "spring_support.json"
    snapshot.write_bytes(_snapshot())
    sources = _sources()
    if body is None:
        del sources[url]
    else:
        sources[url] = body

    assert refresh.main(["--snapshot", str(snapshot)], fetch=_fetch(sources), now=NOW) == 2
    assert snapshot.read_bytes() == _snapshot()
    assert list(tmp_path.iterdir()) == [snapshot]


@pytest.mark.parametrize("source", ["http://api.spring.io/x", "https://api.spring.io.evil.test/x", "file:///etc/passwd"])
def test_only_https_spring_hosts_are_fetched(source: str) -> None:
    with pytest.raises(refresh.RefreshError, match="not an https spring.io source"):
        refresh.fetch(source)


@pytest.mark.parametrize(
    ("age", "end", "wanted"),
    [(20, "2027-07-31", "false"), (21, "2027-07-31", "true"), (20, "2027-09-30", "true")],
)
def test_the_command_rewrites_and_asks_for_a_pr_only_when_due_or_changed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, age: int, end: str, wanted: str
) -> None:
    outputs = tmp_path / "outputs"
    monkeypatch.setenv("GITHUB_OUTPUT", str(outputs))
    snapshot = tmp_path / "spring_support.json"
    snapshot.write_bytes(_snapshot())
    sources = _sources()
    sources[BOOT_API] = _api({"name": "4.1.x", "ossSupportEndDate": end})
    now = NOW - timedelta(days=22 - age)

    assert refresh.main(["--snapshot", str(snapshot)], fetch=_fetch(sources), now=now) == 0
    assert {row.observed.date() for row in load_support(snapshot.read_bytes())} == {now.date()}
    assert outputs.read_text(encoding="utf-8") == f"refresh={wanted}\n"


def test_the_check_only_run_warns_in_the_job_summary_and_never_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    snapshot = tmp_path / "spring_support.json"
    snapshot.write_bytes(_snapshot())
    argv = ["--check-age", "--snapshot", str(snapshot)]

    assert refresh.main(argv, now=NOW - timedelta(days=2)) == 0
    assert not summary.exists()
    assert refresh.main(argv, now=NOW + timedelta(days=100)) == 0
    assert "2027-01-05" in summary.read_text(encoding="utf-8")
    assert "::warning::" in capsys.readouterr().out
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(tmp_path))  # unwritable: still only a warning
    assert refresh.main(argv, now=NOW + timedelta(days=100)) == 0
    snapshot.write_bytes(b"not json")  # a broken snapshot is other tests' failure, never this warning's
    assert refresh.main(argv, now=NOW) == 0


def test_the_packaged_snapshot_is_in_the_tool_s_own_layout() -> None:
    """A refresh PR then shows only the values that moved."""
    data = refresh.SNAPSHOT.read_bytes()

    assert refresh.render(json.loads(data)) == data
