import json
import sys
from datetime import UTC, date, datetime
from subprocess import CompletedProcess
from types import SimpleNamespace

import pytest

from tools import check_dependency_audit as audit


def report(*items, code=0):
    return CompletedProcess([], code, json.dumps({"dependencies": items, "fixes": []}), "")


def dependency(name="pillow", version="13.0.0", vulns=()):
    return {"name": name, "version": version, "vulns": list(vulns)}


@pytest.fixture
def lockfile(tmp_path):
    path = tmp_path / "uv.lock"
    path.write_text(
        'version = 1\n[[package]]\nname = "optimus-cost-agent"\n'
        'version = "0.1.0"\nsource = {editable = "."}\n'
        '[[package]]\nname = "pillow"\nversion = "13.0.0"\n'
        'source = {registry = "https://pypi.org/simple"}\n'
        '[[package]]\nname = "pillow"\nversion = "13.1.0"\n'
        "resolution-markers = [\"sys_platform == 'win32'\"]\n"
        'source = {registry = "https://pypi.org/simple"}\n'
        '[[package]]\nname = "colorama"\nversion = "0.4.6"\n'
        'source = {registry = "https://pypi.org/simple"}\n',
        encoding="utf-8",
    )
    return path


def test_lock_accounts_for_each_marker_specific_version(lockfile):
    pins = audit.read_lock(lockfile)
    assert pins == {("pillow", "13.0.0"), ("pillow", "13.1.0"), ("colorama", "0.4.6")}
    assert audit.pin_batches(pins) == [
        {("colorama", "0.4.6"), ("pillow", "13.0.0")},
        {("pillow", "13.1.0")},
    ]


@pytest.mark.parametrize(
    ("original", "replacement", "reason"),
    [
        ("pypi.org", "mirror.example", "source"),
        ('name = "optimus-cost-agent"', 'name = "other-project"', "source"),
        ('editable = "."', 'virtual = "."', "source"),
        ('editable = "."', 'editable = "other"', "source"),
        ('editable = "."', 'directory = "."', "source"),
        ('editable = "."', 'git = "https://example.org/project"', "source"),
        ('editable = "."', 'url = "https://example.org/project.whl"', "source"),
        ('source = {editable = "."}', "", "source"),
        ("version = 1", "version = 2", "format"),
    ],
)
def test_lock_rejects_unsupported_source_or_format(lockfile, original, replacement, reason):
    data = lockfile.read_text(encoding="utf-8").replace(original, replacement)
    lockfile.write_text(data, encoding="utf-8")
    with pytest.raises(audit.AuditError, match=reason):
        audit.read_lock(lockfile)


def test_lock_rejects_empty_public_inventory(lockfile):
    header, _, after_root = lockfile.read_text(encoding="utf-8").partition("[[package]]")
    local, _, _ = after_root.partition("[[package]]")
    lockfile.write_text(header + "[[package]]" + local, encoding="utf-8")
    with pytest.raises(audit.AuditError, match="empty public dependency inventory"):
        audit.read_lock(lockfile)


@pytest.mark.parametrize(
    "result",
    [
        report(),
        report({"name": "pillow", "skip_reason": "not on PyPI"}),
        report(dependency(), dependency()),
        report(dependency(), dependency("extra")),
        report(dependency("pillow", "13.1.0")),
        report(dependency(), code=1),
        report(dependency(vulns=[{"id": "PYSEC-2026-1"}]), code=0),
        report(dependency(vulns=[{"id": "garbage\ntext"}]), code=1),
        report({"name": "pillow", "version": "13.0.0"}),
        CompletedProcess([], 2, "", "upstream error"),
    ],
)
def test_incomplete_or_inconsistent_audit_fails_closed(result):
    with pytest.raises(audit.AuditError):
        audit.audit_result(result, {("pillow", "13.0.0")})


def test_invalid_feed_exit_produces_bounded_audit_error():
    response = CompletedProcess([], audit.INVALID_PYPI_RESPONSE, "", "private upstream data")
    with pytest.raises(audit.AuditError, match="could not verify PyPI release advisory data"):
        audit.audit_result(response, {("pillow", "13.0.0")})


def test_audit_parses_clean_and_advisory_results():
    expected = {("pillow", "13.0.0")}
    assert not audit.audit_result(report(dependency()), expected)
    result = report(
        dependency(vulns=[{"id": "PYSEC-2026-1", "aliases": ["CVE-2026-1234"]}]),
        code=1,
    )
    assert audit.audit_result(result, expected) == {
        ("pillow", "13.0.0", "PYSEC-2026-1"),
    }


@pytest.fixture
def exception_record():
    return {
        "package": "pillow",
        "version": "13.0.0",
        "advisory": "PYSEC-2026-1",
        "owner": "vibhanshu-agarwal",
        "rationale": "A reviewed, bounded exception",
        "approval": "https://github.com/vibhanshu-agarwal/optimus-cost-agent/pull/700",
        "expires": "2026-12-01",
    }


def write_policy(path, *records):
    path.write_text(json.dumps({"exceptions": records}), encoding="utf-8")
    return path


def test_exact_pin_and_advisory_required(tmp_path, exception_record):
    today = date(2026, 11, 24)
    advisory = {("pillow", "13.0.0", "PYSEC-2026-1")}
    path = tmp_path / "exceptions.json"
    assert audit.read_exceptions(write_policy(path)) == {}
    reviewed = audit.read_exceptions(write_policy(path, exception_record))
    assert reviewed == {("pillow", "13.0.0", "PYSEC-2026-1"): date(2026, 12, 1)}
    active, stale = audit.partition_exceptions(reviewed, today)
    assert active == advisory
    assert not stale
    for field, value in [
        ("package", "colorama"),
        ("version", "13.1.0"),
        ("advisory", "PYSEC-2026-2"),
    ]:
        edited = exception_record | {field: value}
        exceptions = audit.read_exceptions(write_policy(path, edited))
        active, stale = audit.partition_exceptions(exceptions, today)
        assert advisory.isdisjoint(active)
        assert not stale


@pytest.mark.parametrize(
    ("field", "value", "reason"),
    [
        ("expires", "20261125", "invalid exception expiry date"),
        ("expires", "2026-02-30", "invalid exception expiry date"),
        ("expires", "1900-02-29", "invalid exception expiry date"),
        ("expires", " ", "incomplete exception record"),
        ("owner", 42, "incomplete exception record"),
        ("owner", "", "incomplete exception record"),
        ("owner", "bad owner", "invalid exception owner"),
        ("rationale", " ", "incomplete exception record"),
        ("approval", "https://example.org/700", "invalid exception approval reference"),
        ("approval", "https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/5#fragment", "invalid exception approval reference"),
        ("advisory", "PYSEC-2026-1\n::error::private", "invalid advisory ID"),
        ("package", "pillow / private", "invalid dependency pin"),
        ("version", "13.0.0\n::error::private", "invalid dependency pin"),
    ],
)
def test_exception_requires_current_review_metadata(exception_path, exception_record, monkeypatch, capsys, field, value, reason):
    freeze_audit_clock(monkeypatch, datetime(2026, 12, 2, tzinfo=UTC))
    write_policy(exception_path, exception_record | {field: value})
    monkeypatch.setattr(audit, "scan", lambda *_: pytest.fail("invalid policy reached the scan"))

    assert audit.main() == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == f"Dependency audit failed: {reason}\n"


def test_duplicate_exceptions_are_invalid(tmp_path, exception_record):
    normalized_duplicate = exception_record | {"package": "Pillow", "advisory": "pysec-2026-1"}
    path = write_policy(tmp_path / "exceptions.json", exception_record, normalized_duplicate)
    with pytest.raises(audit.AuditError, match="duplicate"):
        audit.read_exceptions(path)


@pytest.mark.parametrize("field", ["owner", "extra"])
def test_exception_requires_exact_fields(tmp_path, exception_record, field):
    if field == "owner":
        del exception_record[field]
    else:
        exception_record[field] = "unexpected"
    with pytest.raises(audit.AuditError, match="incomplete"):
        audit.read_exceptions(write_policy(tmp_path / "exceptions.json", exception_record))


@pytest.mark.parametrize(
    ("document", "reason"),
    [
        ('{"exceptions": [], "extra": true}', "invalid exception policy"),
        ('{"exceptions": [], "exceptions": []}', "duplicate JSON field"),
        ('{"exceptions": [{"owner": "one", "owner": "two"}]}', "duplicate JSON field"),
        ('{"exceptions": [', "could not read, parse or complete the audit"),
    ],
)
def test_exception_document_rejects_extra_or_duplicate_keys(exception_path, monkeypatch, capsys, document, reason):
    exception_path.write_text(document, encoding="utf-8")
    monkeypatch.setattr(audit, "scan", lambda *_: pytest.fail("invalid policy reached the scan"))

    assert audit.main() == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == f"Dependency audit failed: {reason}\n"


@pytest.fixture
def exception_path(lockfile, monkeypatch):
    monkeypatch.setattr(audit, "ROOT", lockfile.parent)
    directory = lockfile.parent / ".github"
    directory.mkdir()
    return directory / "dependency-audit-exceptions.json"


def freeze_audit_clock(monkeypatch, scan_start, decision=None):
    clock = iter((scan_start, scan_start if decision is None else decision))

    class FrozenTime:
        @staticmethod
        def now(tz):
            assert tz is UTC
            return next(clock)

    monkeypatch.setattr(audit, "datetime", FrozenTime)


@pytest.mark.parametrize(
    ("expires", "excepted", "expected_stderr"),
    [
        pytest.param(
            "2000-02-27",
            0,
            "Expired exception: pillow==13.0.0 PYSEC-2026-1\nUnexcepted advisory: pillow==13.0.0 PYSEC-2026-1\n",
            id="yesterday",
        ),
        pytest.param(
            "2000-02-28",
            0,
            "Expired exception: pillow==13.0.0 PYSEC-2026-1\nUnexcepted advisory: pillow==13.0.0 PYSEC-2026-1\n",
            id="today",
        ),
        pytest.param("2000-02-29", 1, "", id="tomorrow-leap-day"),
    ],
)
def test_cli_counts_only_exceptions_that_are_still_current(
    exception_path, exception_record, monkeypatch, capsys, expires, excepted, expected_stderr
):
    freeze_audit_clock(monkeypatch, datetime(2000, 2, 28, tzinfo=UTC))
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    write_policy(exception_path, exception_record | {"expires": expires})
    audited = []

    def scan(pins, _temp):
        audited.append(pins.copy())
        return {("pillow", "13.0.0", "PYSEC-2026-1")}

    monkeypatch.setattr(audit, "scan", scan)
    assert audit.main() == (0 if excepted else 1)
    assert audited == [{("colorama", "0.4.6"), ("pillow", "13.0.0"), ("pillow", "13.1.0")}]
    captured = capsys.readouterr()
    summary = f"Dependency audit: 3 pins audited, 1 advisories, {excepted} excepted\n"
    annotation = "::warning::Expired dependency-audit exceptions: 1. See the audit log and .github/dependency-audit-exceptions.json.\n"
    assert captured.out == (summary if excepted else summary + annotation)
    assert captured.err == expected_stderr


@pytest.mark.parametrize(
    ("scan_start", "decision"),
    [
        pytest.param(
            datetime(2000, 2, 28, 23, 59, 59, tzinfo=UTC),
            datetime(2000, 2, 29, tzinfo=UTC),
            id="expires-during-scan",
        ),
        pytest.param(
            datetime(2000, 2, 29, tzinfo=UTC),
            datetime(2000, 2, 28, 23, 59, 59, tzinfo=UTC),
            id="backward-clock",
        ),
    ],
)
def test_cli_uses_later_utc_date_for_expiry(exception_path, exception_record, monkeypatch, capsys, scan_start, decision):
    freeze_audit_clock(monkeypatch, scan_start, decision)
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    write_policy(exception_path, exception_record | {"expires": "2000-02-29"})
    monkeypatch.setattr(audit, "scan", lambda *_: {("pillow", "13.0.0", "PYSEC-2026-1")})

    assert audit.main() == 1
    captured = capsys.readouterr()
    assert captured.out == "Dependency audit: 3 pins audited, 1 advisories, 0 excepted\n"
    assert captured.err == ("Expired exception: pillow==13.0.0 PYSEC-2026-1\nUnexcepted advisory: pillow==13.0.0 PYSEC-2026-1\n")


@pytest.mark.parametrize(
    ("findings", "unexcepted"),
    [
        pytest.param(set(), "", id="advisory-absent"),
        pytest.param({("pillow", "13.1.0", "PYSEC-2026-1")}, "Unexcepted advisory: pillow==13.1.0 PYSEC-2026-1\n", id="different-version"),
        pytest.param(
            {("pillow", "13.0.0", "CVE-2026-1234")}, "Unexcepted advisory: pillow==13.0.0 CVE-2026-1234\n", id="different-primary-id"
        ),
    ],
)
def test_cli_reports_stale_key_independent_of_current_findings(exception_path, exception_record, monkeypatch, capsys, findings, unexcepted):
    freeze_audit_clock(monkeypatch, datetime(2000, 2, 29, tzinfo=UTC))
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    write_policy(exception_path, exception_record | {"expires": "2000-02-28"})
    monkeypatch.setattr(audit, "scan", lambda *_: findings)

    assert audit.main() == int(bool(unexcepted))
    captured = capsys.readouterr()
    assert captured.out == f"Dependency audit: 3 pins audited, {len(findings)} advisories, 0 excepted\n"
    assert captured.err == ("Expired exception: pillow==13.0.0 PYSEC-2026-1\n" + unexcepted)


@pytest.mark.parametrize("github_actions", [False, True], ids=["local", "actions"])
def test_cli_reports_only_sorted_stale_keys_and_fixed_annotation(exception_path, exception_record, monkeypatch, capsys, github_actions):
    freeze_audit_clock(monkeypatch, datetime(2000, 2, 29, tzinfo=UTC))
    if github_actions:
        monkeypatch.setenv("GITHUB_ACTIONS", "true")
    else:
        monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    stale = exception_record | {
        "package": "Pillow",
        "advisory": "pysec-2026-1",
        "expires": "2000-02-28",
        "rationale": "Private fixture metadata\n::error::unexpected annotation",
    }
    removed = stale | {"package": "Old_Package", "version": "v1.0"}
    active = exception_record | {"package": "colorama", "version": "0.4.6", "expires": "2000-03-01"}
    write_policy(exception_path, stale, removed, active)
    findings = {("pillow", "13.0.0", "PYSEC-2026-1"), ("pillow", "13.1.0", "PYSEC-2026-2"), ("colorama", "0.4.6", "PYSEC-2026-1")}
    monkeypatch.setattr(audit, "scan", lambda *_: findings)

    assert audit.main() == 1
    captured = capsys.readouterr()
    summary = "Dependency audit: 3 pins audited, 3 advisories, 1 excepted\n"
    annotation = "::warning::Expired dependency-audit exceptions: 2. See the audit log and .github/dependency-audit-exceptions.json.\n"
    assert captured.out == (summary + annotation if github_actions else summary)
    assert captured.err == (
        "Expired exception: old-package==1.0 PYSEC-2026-1\n"
        "Expired exception: pillow==13.0.0 PYSEC-2026-1\n"
        "Unexcepted advisory: pillow==13.0.0 PYSEC-2026-1\n"
        "Unexcepted advisory: pillow==13.1.0 PYSEC-2026-2\n"
    )


@pytest.mark.parametrize(
    ("expiry", "duplicate_expiry"),
    [
        pytest.param("2000-02-29", "2000-03-01", id="stale-then-active"),
        pytest.param("2000-03-01", "2000-02-29", id="active-then-stale"),
        pytest.param("2000-02-27", "2000-02-29", id="stale-then-stale"),
    ],
)
def test_cli_rejects_normalized_duplicates_before_scan(exception_path, exception_record, monkeypatch, capsys, expiry, duplicate_expiry):
    freeze_audit_clock(monkeypatch, datetime(2000, 2, 29, tzinfo=UTC))
    first = exception_record | {"package": "Sample_Package", "advisory": "PYSEC-2026-1", "expires": expiry}
    duplicate = first | {"package": "sample-package", "advisory": "pysec-2026-1", "expires": duplicate_expiry}
    write_policy(exception_path, first, duplicate)
    monkeypatch.setattr(audit, "scan", lambda *_: pytest.fail("duplicate policy reached the scan"))

    assert audit.main() == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == "Dependency audit failed: duplicate advisory exception\n"


@pytest.mark.parametrize(
    ("result", "message"),
    [
        pytest.param(
            CompletedProcess([], audit.INVALID_PYPI_RESPONSE, "", "private upstream data"),
            "could not verify PyPI release advisory data",
            id="unavailable",
        ),
        pytest.param(report(dependency()), "auditor returned 1 of 2 expected pins", id="missing-pin"),
        pytest.param(
            CompletedProcess([], 0, "private malformed report", ""),
            "could not read, parse or complete the audit",
            id="malformed",
        ),
    ],
)
def test_cli_keeps_scan_failure_visible_with_stale_exception(exception_path, exception_record, monkeypatch, capsys, result, message):
    freeze_audit_clock(monkeypatch, datetime(2000, 2, 29, tzinfo=UTC))
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    write_policy(exception_path, exception_record | {"expires": "2000-02-28"})
    monkeypatch.setattr(audit.subprocess, "run", lambda *_, **__: result)

    assert audit.main() == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == f"Dependency audit failed: {message}\n"


def test_cli_audits_all_batches_and_keeps_vendor_output_private(exception_path, monkeypatch, capsys):
    exception_path.write_text('{"exceptions": []}', encoding="utf-8")
    calls = []

    def fake_auditor(command, **kwargs):
        assert command[1:4] == ["-P", str(audit.Path(audit.__file__).resolve()), "--pypi-audit-child"]
        assert {"--strict", "--no-deps", "--disable-pip"} <= set(command)
        assert kwargs["capture_output"]
        pins = audit.Path(command[-1]).read_text(encoding="utf-8").splitlines()
        calls.append(pins)
        if len(calls) == 1:
            return report(dependency(), dependency("colorama", "0.4.6"))
        response = report(dependency(version="13.1.0", vulns=[{"id": "PYSEC-2026-1"}]), code=1)
        response.stderr = "raw upstream message"
        return response

    monkeypatch.setattr(audit.subprocess, "run", fake_auditor)
    assert audit.main() == 1
    assert calls == [["colorama==0.4.6", "pillow==13.0.0"], ["pillow==13.1.0"]]
    captured = capsys.readouterr()
    assert captured.out == "Dependency audit: 3 pins audited, 1 advisories, 0 excepted\n"
    assert captured.err == "Unexcepted advisory: pillow==13.1.0 PYSEC-2026-1\n"


@pytest.mark.parametrize("has_unexcepted", [False, True])
def test_cli_applies_only_the_reviewed_exception(exception_path, exception_record, monkeypatch, capsys, has_unexcepted):
    freeze_audit_clock(monkeypatch, datetime(2000, 1, 1, tzinfo=UTC))
    write_policy(exception_path, exception_record | {"expires": "2000-01-02"})
    findings = {("pillow", "13.0.0", "PYSEC-2026-1")}
    if has_unexcepted:
        findings.add(("pillow", "13.1.0", "PYSEC-2026-1"))
    monkeypatch.setattr(audit, "scan", lambda *_: findings)

    assert audit.main() == int(has_unexcepted)
    captured = capsys.readouterr()
    assert captured.out == f"Dependency audit: 3 pins audited, {len(findings)} advisories, 1 excepted\n"
    assert captured.err == ("Unexcepted advisory: pillow==13.1.0 PYSEC-2026-1\n" if has_unexcepted else "")


@pytest.mark.parametrize("decoder_recursion", [False, True], ids=["invalid-json", "decoder-recursion"])
def test_cli_rejects_unreadable_auditor_output(exception_path, monkeypatch, capsys, decoder_recursion):
    exception_path.write_text('{"exceptions": []}', encoding="utf-8")
    malformed = "private malformed response"
    if decoder_recursion:

        def loads(raw, **kwargs):
            if raw == malformed:
                raise RecursionError("private decoder exception")
            return json.loads(raw, **kwargs)

        monkeypatch.setattr(audit, "json", SimpleNamespace(loads=loads))
    monkeypatch.setattr(
        audit.subprocess,
        "run",
        lambda *_, **__: CompletedProcess([], 0, malformed, ""),
    )
    assert audit.main() == 1
    assert capsys.readouterr().err == ("Dependency audit failed: could not read, parse or complete the audit\n")


@pytest.mark.parametrize(
    ("release", "status", "accepted"),
    [
        pytest.param({"info": {"name": "Pillow", "version": "13.0.0"}, "vulnerabilities": []}, 200, True, id="clean"),
        pytest.param({"info": {"name": "Pillow", "version": "13.0"}, "vulnerabilities": []}, 200, True, id="equivalent-version"),
        pytest.param(
            '{"info":{"name":"Pillow","version":"13.0.0"},"vulnerabilities":[],"vulnerabilities":[]}', 200, False, id="duplicate-field"
        ),
        pytest.param(None, 404, False, id="upstream-skip"),
        pytest.param(None, 500, False, id="upstream-error"),
        pytest.param(
            {
                "info": {"name": "Pillow", "version": "13.0.0"},
                "vulnerabilities": [{"id": "PYSEC-2026-1", "aliases": [], "fixed_in": [], "withdrawn": None}],
            },
            200,
            True,
            id="has-advisory",
        ),
        pytest.param({"info": {"name": "Pillow", "version": "13.0.0"}}, 200, False, id="missing-advisories"),
        pytest.param({"info": {"name": "Pillow", "version": "13.0.0"}, "vulnerabilities": None}, 200, False, id="null-advisories"),
        pytest.param({"info": {"name": "Pillow", "version": "13.0.0"}, "vulnerabilities": {}}, 200, False, id="invalid-array"),
        pytest.param({"info": {"name": "Pillow", "version": "13.0.0"}, "vulnerabilities": [None]}, 200, False, id="invalid-entry"),
        pytest.param({"info": {"name": "Other", "version": "13.0.0"}, "vulnerabilities": []}, 200, False, id="wrong-name"),
        pytest.param({"info": {"name": "Pillow", "version": "13.1.0"}, "vulnerabilities": []}, 200, False, id="wrong-version"),
        pytest.param({"vulnerabilities": []}, 200, False, id="missing-release"),
        pytest.param({"info": {"name": "Pillow", "version": "13.0.0"}, "vulnerabilities": []}, 206, False, id="partial-response"),
    ],
)
def test_auditor_checks_the_pypi_response_it_consumes(tmp_path, monkeypatch, release, status, accepted):
    requirements = tmp_path / "pins.txt"
    requirements.write_text("pillow==13.0.0\n", encoding="utf-8")
    monkeypatch.setattr(sys, "argv", ["audit", "-r", str(requirements)])
    url = "https://pypi.org/pypi/pillow/13.0.0/json"
    raw = release if isinstance(release, str) else json.dumps(release)
    response = SimpleNamespace(status_code=status, json=lambda **kwargs: json.loads(raw, **kwargs))
    received = []

    class Service:
        def __init__(self, *, cache_dir, timeout):
            assert (cache_dir, timeout) == ("stub-cache", 15)
            self.session = SimpleNamespace(get=request)

    def request(**kwargs):
        assert kwargs == {"url": url, "timeout": 15}
        received.append(response)
        return response

    def consume():
        service = cli.PyPIService(cache_dir="stub-cache", timeout=15)
        assert service.session.get(url=url, timeout=15) is response

    cli = SimpleNamespace(PyPIService=Service, audit=consume)
    monkeypatch.setitem(sys.modules, "pip_audit", SimpleNamespace(_cli=cli))
    assert audit._run_pip_audit() == (0 if accepted else audit.INVALID_PYPI_RESPONSE)
    assert received == [response]
    assert cli.PyPIService is Service


@pytest.mark.parametrize(
    ("requested", "process_exit", "expected_exit"),
    [
        pytest.param((), None, 3, id="factory-bypassed"),
        pytest.param(("pillow",), 0, 3, id="partial-clean-report"),
        pytest.param(("pillow",), 1, 3, id="partial-findings-report"),
        pytest.param(("pillow", "colorama"), 1, 1, id="complete-findings-report"),
        pytest.param(("pillow", "colorama"), 0, 0, id="complete-clean-report"),
    ],
)
def test_auditor_proves_every_pin_was_validated(tmp_path, monkeypatch, requested, process_exit, expected_exit):
    pins = {"pillow": "13.0.0", "colorama": "0.4.6"}
    requirements = tmp_path / "pins.txt"
    requirements.write_text("".join(f"{name}=={version}\n" for name, version in pins.items()), encoding="utf-8")
    monkeypatch.setattr(sys, "argv", ["audit", "-r", str(requirements)])

    def request(*, url, timeout):
        name = url.split("/")[4]
        payload = {"info": {"name": name, "version": pins[name]}, "vulnerabilities": []}
        return SimpleNamespace(status_code=200, json=lambda **_: payload)

    def service(**_):
        return SimpleNamespace(session=SimpleNamespace(get=request))

    def consume():
        if requested:
            scanner = cli.PyPIService(cache_dir=None, timeout=15)
            for name in requested:
                scanner.session.get(url=f"https://pypi.org/pypi/{name}/{pins[name]}/json", timeout=15)
        if process_exit is not None:
            raise SystemExit(process_exit)

    cli = SimpleNamespace(PyPIService=service, audit=consume)
    monkeypatch.setitem(sys.modules, "pip_audit", SimpleNamespace(_cli=cli))
    assert audit._run_pip_audit() == expected_exit
    assert cli.PyPIService is service


@pytest.mark.parametrize("withdrawn", [None, "2026-11-24T10:00:00Z"], ids=["active", "withdrawn"])
def test_pypi_accepts_a_valid_advisory(withdrawn):
    release = {
        "info": {"name": "pillow", "version": "13.0.0"},
        "vulnerabilities": [{"id": "PYSEC-2026-1", "aliases": ["GHSA-aaaa-bbbb-cccc"], "fixed_in": ["13.1.0rc1"], "withdrawn": withdrawn}],
    }
    assert audit._validate_pypi_release("https://pypi.org/pypi/pillow/13.0.0/json", release) == ("pillow", "13.0.0")


@pytest.mark.parametrize(
    ("field", "value"),
    [
        pytest.param("withdrawn", False, id="invalid-withdrawal-type"),
        pytest.param("withdrawn", "2026-11-24T10:00:00", id="withdrawal-without-timezone"),
        pytest.param("withdrawn", "2026-02-30T10:00:00Z", id="invalid-withdrawal-date"),
        pytest.param("id", "invalid id", id="invalid-id"),
        pytest.param("id", None, id="missing-id"),
        pytest.param("aliases", "CVE-2026-1", id="aliases-not-a-list"),
        pytest.param("aliases", [42], id="invalid-alias-type"),
        pytest.param("aliases", ["invalid alias"], id="invalid-alias-id"),
        pytest.param("fixed_in", {"13.1": "bad"}, id="fixes-not-a-list"),
        pytest.param("fixed_in", [3], id="invalid-fix-type"),
        pytest.param("fixed_in", ["not-a-version"], id="invalid-fix-version"),
    ],
)
def test_pypi_rejects_malformed_advisory_metadata(field, value):
    advisory = {"id": "PYSEC-2026-1", "aliases": [], "fixed_in": [], "withdrawn": None}
    advisory[field] = value
    release = {"info": {"name": "pillow", "version": "13.0.0"}, "vulnerabilities": [advisory]}
    with pytest.raises(audit.AuditError):
        audit._validate_pypi_release("https://pypi.org/pypi/pillow/13.0.0/json", release)
