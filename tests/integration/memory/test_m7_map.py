"""Plan 12.23 CP1: the free comparison end to end, through a real Gateway, the released dedicated Redis and the real embedding model.

Selected with `-m requires_plan12_index_redis`. Two small made-up projects stand in for the pinned ones, so this shows that the run works and
that both arms are given the same pack from the same index; what the map is worth is the recorded run's to say.
"""

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path

import pytest

from tests.integration.context.conftest import RELEASE_FLAG
from tests.unit.tools.test_plan12_memory_m7_evaluate import FILES
from tests.unit.tools.test_plan12_memory_m7_map import _committed, _git, _put
from tests.unit.tools.test_plan12_memory_m7_map_free import CART, USES_CART, _question
from tools.plan12_memory import m7_map, m7_map_free
from tools.plan12_memory.m7_map_keys import SCHEMA
from tools.plan12_memory.m7_probe import digest

pytestmark = [pytest.mark.requires_plan12_index_redis]


def test_the_practice_comparison_runs_on_the_real_index(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    if os.environ.get(RELEASE_FLAG) != "p1223" or shutil.which("docker") is None:
        pytest.skip(f"UNRUN: {RELEASE_FLAG} is not p1223; no Docker command or client ran")
    recorded = json.loads((m7_map.REPOSITORY / m7_map.MANIFEST).read_text(encoding="utf-8"))
    sources, keys = {}, []
    for number, repo in enumerate(m7_map_free.REPOSITORIES):
        project = tmp_path / f"source-{repo}"
        for path, text in FILES.items():
            _put(project, path, text)
        _committed(project)
        sources[repo] = {"repository": str(project), "revision": "git:" + _git(project, "rev-parse", "HEAD"), "paths": [], "since": None}
        held = tmp_path / f"practice-{repo}.json"
        held.write_text(
            json.dumps({"schema": SCHEMA, "snapshot": "0", "cases": [_question(number, USES_CART, target=CART)]}), encoding="utf-8"
        )
        keys.append({"repo": repo, "path": str(held), "sha256": digest(held)})
    told = {
        "schema": recorded["schema"],
        "stack": {**recorded["stack"], "artifact_cache": str(m7_map.REPOSITORY / recorded["stack"]["artifact_cache"])},
        "work_dir": str(tmp_path / "work"),
        "free": str(tmp_path / "free.json"),
        "keys": {"practice": keys},
        "sources": sources,
    }
    (tmp_path / "manifest.json").write_text(json.dumps(told), encoding="utf-8")
    monkeypatch.setattr(m7_map_free, "WANTED", {"practice": 1})
    monkeypatch.setattr(m7_map_free, "uncommitted", lambda _repository: "")
    assert m7_map.main(["compare", "--practice", "--manifest", str(tmp_path / "manifest.json")]) == 0
    [attempt] = json.loads((tmp_path / "free.json").read_text(encoding="utf-8"))["attempts"]
    assert attempt["state"] == "complete" and attempt["outside_connections"] == []
    assert attempt["service"]["container"].startswith("p1223-") and attempt["service"]["maxmemory_mb"] == recorded["stack"]["maxmemory_mb"]
    for row in attempt["result"]["rows"]:
        assert row["pack"]["same in both"] and row["wrong rows"] == []
        assert row["map"]["tools"][-1] == "RELATED" and row["map"]["shown"] == [True]
