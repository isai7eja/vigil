import os
from datetime import UTC, datetime, timedelta

import pytest

from deploy_impact.artifacts.store import ArtifactError, FilesystemArtifactStore, RetentionDays
from deploy_impact.scope import Scope

S = Scope(cluster="kind-x", namespace="demo", app="podinfo")


def test_layout_and_roundtrip(tmp_path):
    st = FilesystemArtifactStore(tmp_path)
    ref = st.write_json(S, "reviews", "job-1", "analysis.json", {"a": 1})
    assert ref == "kind-x/demo/podinfo/reviews/job-1/analysis.json"
    assert st.read_bytes(ref) == b'{\n "a": 1\n}'
    cw = Scope(cluster="kind-x")
    assert (
        st.write_text(cw, "reports", "2026-12-31", "daily.md", "x")
        == "kind-x/_cluster/reports/2026-12-31/daily.md"
    )
    assert st.list(S, "reviews") == [ref]


@pytest.mark.parametrize("key,name", [("../other", "a"), ("job", "../../x"), ("/abs", "a"), ("job", "")])
def test_paths_cannot_escape_scope(tmp_path, key, name):
    with pytest.raises(ArtifactError):
        FilesystemArtifactStore(tmp_path).write_text(S, "reviews", key, name, "x")


@pytest.mark.parametrize(
    "bad", [{"cluster": "../x"}, {"cluster": "a", "namespace": "N_S"}, {"cluster": "a", "app": "x"}]
)
def test_invalid_scope_rejected(bad):
    with pytest.raises(ValueError):
        Scope(**bad)


def test_scope_contains():
    assert Scope(cluster="kind-x").contains(S)
    assert Scope(cluster="kind-x", namespace="demo").contains(S)
    assert not Scope(cluster="kind-x", namespace="other").contains(S)
    assert not S.contains(Scope(cluster="kind-x", namespace="demo", app="other"))


def test_retention_cleanup(tmp_path):
    st = FilesystemArtifactStore(tmp_path)
    old = st.write_text(S, "scans", "2026-01-01", "00.json", "{}")
    new = st.write_text(S, "scans", "2026-12-31", "00.json", "{}")
    rev = st.write_text(S, "reviews", "job-old", "verdict.md", "x")
    now = datetime(2026, 12, 31, tzinfo=UTC)
    ancient = (now - timedelta(days=100)).timestamp()
    for ref in (old, rev):
        os.utime((tmp_path / ref).parent, (ancient, ancient))
    assert st.cleanup(RetentionDays(), now=now) == 2
    assert st.list(S, "scans") == [new] and st.list(S, "reviews") == []
