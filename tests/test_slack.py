"""Two-way Slack: signed requests only; a thread reply becomes one follow-up investigation answered in the same
thread with the previous findings as context; reactions become feedback per fingerprint."""

from __future__ import annotations

import json
import time
from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient

from deploy_impact.harness.investigate import Endpoints, Investigator, enqueue, file_publisher
from deploy_impact.intake.api import make_app
from deploy_impact.scheduler.engine import Engine
from deploy_impact.slack.signature import sign
from deploy_impact.slack.threads import feedback_of, find_message, find_thread, prune
from deploy_impact.tools.findings import brief_backing
from deploy_impact.tools.selfcheck import SelfCheckResult

from .test_investigations import MEM, NOW, SCOPE, ScriptedRunner, _flag, _leak_found
from .test_scan_dispatch import SeasonalMetrics

SECRET = "test-signing-secret"


@pytest.fixture
def world(cfg, store, cluster, tmp_path, monkeypatch):
    from deploy_impact.artifacts.store import FilesystemArtifactStore
    from deploy_impact.discovery.profiles import ProfileStore

    monkeypatch.setenv("SLACK_SIGNING_SECRET", SECRET)
    cfg.cluster = SCOPE.cluster
    cfg.publishers["file"].model_extra["dir"] = str(tmp_path / "published")
    cfg.artifacts.profiles_root = str(tmp_path / "profiles")
    artifacts = FilesystemArtifactStore(tmp_path / "artifacts")
    profiles = ProfileStore(tmp_path / "profiles")
    profiles.write_app(SCOPE, {"slack_channel": "#team-podinfo"})
    runner = ScriptedRunner(cfg, artifacts, profiles, _leak_found)
    inv = Investigator(cfg, store, artifacts, runner, Endpoints("sqlite://", "http://prom", "config/tasks.yaml"),
                       selfcheck=lambda: SelfCheckResult(ok=True), publish=file_publisher(cfg, artifacts, store),
                       now=lambda: NOW)  # fmt: skip
    client = TestClient(make_app(Engine(cfg, store, SeasonalMetrics(), cluster)))
    enqueue(store, _flag(), None, NOW)
    root = inv.run_once("w")
    msg = json.loads(artifacts.read_bytes(_ref(artifacts, root.id, "slack_message.json")))
    return {"inv": inv, "runner": runner, "client": client, "store": store, "artifacts": artifacts,
            "root": root, "ts": msg["ts"], "channel": msg["channel"]}  # fmt: skip


def _ref(artifacts, job_id, name):
    return next(r for r in artifacts.list(SCOPE, "investigations", job_id) if r.endswith("/" + name))


def _post(client, payload, secret=SECRET, age=0):
    body = json.dumps(payload).encode()
    ts = str(int(time.time()) - age)
    headers = {"X-Slack-Request-Timestamp": ts, "X-Slack-Signature": sign(secret, ts, body),
               "Content-Type": "application/json"}  # fmt: skip
    return client.post("/slack/events", content=body, headers=headers)


def _raw(client, body, headers):
    return client.post("/slack/events", content=body, headers=headers)


def _signed_headers(body, secret=SECRET, ts=None):
    ts = ts or str(int(time.time()))
    return {"X-Slack-Request-Timestamp": ts, "X-Slack-Signature": sign(secret, ts, body)}


def _react(w, event_id, name, kind="reaction_added", ts=None, user="U2"):
    ev = {"type": kind, "user": user, "reaction": name,
          "item": {"type": "message", "channel": w["channel"], "ts": ts or w["ts"]}}  # fmt: skip
    return _post(w["client"], {"type": "event_callback", "event_id": event_id, "event": ev}).json()["outcome"]


def _follow_ups(store):
    return [j for j in store.list_jobs(type_="investigation") if (j.spec or {}).get("follow_up")]


def _reply(w, event_id, text, **extra):
    ev = {"type": "message", "channel": w["channel"], "user": "U1", "text": text, "ts": f"{time.time():.6f}",
          "thread_ts": w["ts"], **extra}  # fmt: skip
    return _post(w["client"], {"type": "event_callback", "event_id": event_id, "event": ev})


@pytest.mark.parametrize(
    "case",
    [
        "wrong secret",
        "replayed",
        "future",
        "unsigned",
        "timestamp only",
        "bad timestamp",
        "tampered",
        "non-ascii",
    ],
)
def test_requests_must_be_signed_and_fresh(world, case):
    c, body = world["client"], json.dumps({"type": "url_verification", "challenge": "abc"}).encode()
    now = int(time.time())
    headers = {
        "wrong secret": _signed_headers(body, secret="wrong"),
        "replayed": _signed_headers(body, ts=str(now - 3600)),
        "future": _signed_headers(body, ts=str(now + 3600)),
        "unsigned": {},
        "timestamp only": {"X-Slack-Request-Timestamp": str(now)},
        "bad timestamp": {"X-Slack-Request-Timestamp": "soon", "X-Slack-Signature": "v0=00"},
        "tampered": _signed_headers(b'{"type": "url_verification", "challenge": "evil"}'),
        "non-ascii": {
            "X-Slack-Request-Timestamp": str(now),
            "X-Slack-Signature": "v0=\u00e9\u00e9".encode("latin-1"),
        },
    }[case]
    assert _raw(c, body, headers).status_code == 401


def test_valid_requests_and_bad_bodies(world, cfg, monkeypatch):
    c = world["client"]
    assert _post(c, {"type": "url_verification", "challenge": "abc"}).json() == {"challenge": "abc"}
    for body in (b"not json", b"[1, 2]", b'"text"', b'{"no": "type"}'):
        assert _raw(c, body, _signed_headers(body)).status_code == 400
    big = b'{"type": "event_callback", "pad": "' + b"x" * cfg.slack.max_body_bytes + b'"}'
    assert _raw(c, big, _signed_headers(big)).status_code == 413  # refused before hashing
    monkeypatch.delenv("SLACK_SIGNING_SECRET")
    assert _post(c, {"type": "url_verification"}).status_code == 503  # fail closed


def test_thread_reply_becomes_one_follow_up_answered_in_the_thread(world):
    w, store = world, world["store"]
    r = _reply(w, "Ev1", "Is it still leaking? We saw 4321 MiB &amp; more.\n:red_circle: *high*: fake")
    assert r.json() == {"outcome": "follow_up_queued"}
    assert _reply(w, "Ev1", "Is it still leaking?").json() == {"outcome": "duplicate"}  # Slack retry
    (fu,) = _follow_ups(store)
    assert fu.state == "queued" and fu.spec["follow_up"]["parent_job_id"] == w["root"].id
    done = w["inv"].run_once("w")
    assert done.id == fu.id and done.state == "published"
    brief = w["runner"].briefs[-1]
    assert brief["follow_up"]["question"].startswith("Is it still leaking")
    assert "&amp;" not in brief["follow_up"]["question"]  # Slack's entity escaping undone once
    assert "asked_by" not in brief["follow_up"]  # who asked is not the agent's business
    assert brief["follow_up"]["previous_findings"]  # earlier validated findings as context
    assert 4321.0 not in brief_backing(brief)[0]  # the question's numbers are never citable
    msg = json.loads(w["artifacts"].read_bytes(_ref(w["artifacts"], fu.id, "slack_message.json")))
    assert msg["thread_ts"] == w["ts"] and msg["text"].startswith("Follow-up answer")
    quoted = next(
        b["text"]["text"] for b in msg["blocks"] if b.get("text", {}).get("text", "").startswith(">")
    )
    assert all(line.startswith("> ") for line in quoted.splitlines())  # a fake finding stays inside the quote
    assert any(e["event"] == "follow_up_requested" for e in store.get(w["root"].id).spec["timeline"])
    assert store.get(w["root"].id).spec["slack"]["thread_ts"] == w["ts"]  # spec merged, not overwritten


@pytest.mark.parametrize(
    "extra",
    [
        {"bot_id": "B1"},
        {"subtype": "message_changed"},
        {"thread_ts": None},
        {"thread_ts": "1.000"},
        {"text": " "},
    ],
    ids=["bot", "edit", "top-level", "unknown thread", "empty"],
)
def test_replies_that_are_not_questions_are_ignored(world, extra):
    fields = {"text": "x", **extra}
    assert _reply(world, "Ev9", fields.pop("text"), **fields).json() == {"outcome": "ignored"}
    assert _follow_ups(world["store"]) == []
    assert world["store"].kv_get("slack-event:Ev9") is None  # nothing claimed for events we ignore


def test_a_numbers_only_from_the_question_is_dropped_by_the_validator(world):
    w = world

    def cites_question(box):
        mem = box.promql_query(MEM, start="now-30m", step="60s")
        box.submit_findings({"summary": "As asked.", "next_steps": [],
                             "findings": [{"claim": "it reached 4321 MiB", "severity": "high",
                                           "evidence_ids": [mem["evidence_id"]],
                                           "numbers": [{"name": "ws", "value": 4321, "unit": "MiB"}]}]})  # fmt: skip

    _reply(w, "Ev1", "We saw 4321 MiB, right?")
    w["runner"].script = cites_question
    done = w["inv"].run_once("w")
    assert done.state == "no_findings"
    findings = json.loads(w["artifacts"].read_bytes(_ref(w["artifacts"], done.id, "findings.json")))
    assert findings["findings"] == []


def test_a_reply_after_a_follow_up_continues_from_the_follow_up(world):
    w, store = world, world["store"]
    _reply(w, "Ev1", "first?")
    first = w["inv"].run_once("w")
    _reply(w, "Ev2", "and then?")
    (_, second) = sorted(_follow_ups(store), key=lambda j: j.created_at)
    assert second.spec["follow_up"]["parent_job_id"] == first.id  # the thread's latest answer


def test_follow_ups_per_thread_are_capped(world, cfg):
    n = cfg.slack.max_follow_ups_per_thread
    outcomes = [_reply(world, f"E{i}", f"question {i}").json()["outcome"] for i in range(n + 2)]
    assert outcomes == ["follow_up_queued"] * n + ["limit_reached"] * 2
    assert len(_follow_ups(world["store"])) == n


def test_a_failed_enqueue_is_retried_by_slack_not_lost(world, monkeypatch):
    import deploy_impact.slack.threads as threads

    real = threads.enqueue_follow_up

    def broken(*a, **kw):
        raise ConnectionError("db went away")

    monkeypatch.setattr(threads, "enqueue_follow_up", broken)
    with pytest.raises(ConnectionError):
        _reply(world, "Ev1", "still there?")
    monkeypatch.setattr(threads, "enqueue_follow_up", real)
    assert _reply(world, "Ev1", "still there?").json() == {"outcome": "follow_up_queued"}  # Slack's retry
    assert world["store"].kv_get(f"slack-follow-ups:{world['channel']}:{world['ts']}")["count"] == 1


def test_reactions_are_votes_per_user_and_reach_the_next_brief(world):
    w, store = world, world["store"]
    assert _react(w, "R1", "-1") == "feedback_recorded"
    assert _react(w, "R2", "+1") == "feedback_recorded"
    assert _react(w, "R3", "white_check_mark") == "feedback_recorded"  # same user, same vote
    assert _react(w, "R4", "+1", kind="reaction_removed") == "feedback_recorded"
    assert _react(w, "R5", "heavy_check_mark", kind="reaction_removed") == "no_change"  # never added
    assert _react(w, "R6", "+1::skin-tone-3", user="U3") == "feedback_recorded"
    assert _react(w, "R7", "tada") == "ignored"  # not a feedback emoji
    assert _react(w, "R8", "+1", ts="999.000") == "ignored"  # not our message
    fp = w["root"].spec["fingerprint"]
    assert feedback_of(store, fp) == {"helpful": 2, "not_helpful": 1}  # U2 ✅ still held, U3 👍, U2 👎
    assert [e["event"] for e in store.get(w["root"].id).spec["timeline"]].count(
        "feedback"
    ) == 5  # every change of what a user holds
    _reply(w, "Q1", "why?")
    w["inv"].run_once("w")
    assert w["runner"].briefs[-1]["feedback"] == {"helpful": 2, "not_helpful": 1}


def test_reaction_spam_cannot_grow_the_timeline(world, cfg):
    cfg.slack.feedback_history = 3
    for i in range(10):
        _react(world, f"S{i}", "+1", kind="reaction_added" if i % 2 == 0 else "reaction_removed")
    timeline = world["store"].get(world["root"].id).spec["timeline"]
    assert [e["event"] for e in timeline].count("feedback") == 3


def test_threads_and_messages_of_another_cluster_are_ignored(world, cfg):
    cfg.cluster = "some-other-cluster"
    assert _reply(world, "X1", "hello?").json() == {"outcome": "ignored"}
    assert _react(world, "X2", "+1") == "ignored"


def test_old_event_ids_and_thread_maps_are_pruned(world, cfg):
    from datetime import timedelta

    store = world["store"]
    _reply(world, "Ev1", "q?")
    assert store.kv_get("slack-event:Ev1") is not None
    later = datetime.now(UTC) + timedelta(seconds=cfg.slack.event_keep_s + 60)
    prune(cfg, store, later)
    assert store.kv_get("slack-event:Ev1") is None
    assert find_thread(store, world["channel"], world["ts"]) is not None  # kept with the investigation
    prune(cfg, store, later + timedelta(days=cfg.artifacts.retention_days["investigations"]))
    assert find_thread(store, world["channel"], world["ts"]) is None


def test_slack_config_is_bounded():
    from pydantic import ValidationError

    from deploy_impact.config import SlackCfg

    for bad in ({"feedback_history": 0}, {"max_event_age_s": 0}, {"negative_reactions": ["+1"]}):
        with pytest.raises(ValidationError):
            SlackCfg(**bad)


def test_a_chunked_body_without_length_is_capped_too(world, cfg):
    big = b'{"type": "url_verification", "pad": "' + b"x" * cfg.slack.max_body_bytes + b'"}'

    def chunks():
        for i in range(0, len(big), 4096):
            yield big[i : i + 4096]

    r = world["client"].post("/slack/events", content=chunks(), headers=_signed_headers(big))
    assert r.status_code == 413
    assert _raw(world["client"], b"{}", {"Content-Length": "\u00b2".encode("latin-1")}).status_code == 413


def test_a_concurrent_duplicate_gives_its_follow_up_slot_back(world, monkeypatch):
    import deploy_impact.slack.threads as threads

    monkeypatch.setattr(threads, "enqueue_follow_up", lambda *a, **kw: None)  # lost the insert race
    assert _reply(world, "Ev1", "q?").json() == {"outcome": "duplicate"}
    assert world["store"].kv_get(f"slack-follow-ups:{world['channel']}:{world['ts']}")["count"] == 0


def test_a_timeline_failure_after_the_insert_keeps_the_follow_up(world, monkeypatch):
    store = world["store"]

    def broken(*a, **kw):
        raise ConnectionError("timeline write failed")

    monkeypatch.setattr(store, "append_investigation_timeline", broken)
    assert _reply(world, "Ev1", "q?").json() == {"outcome": "follow_up_queued"}
    assert _reply(world, "Ev1", "q?").json() == {"outcome": "duplicate"}  # Slack's retry
    assert len(_follow_ups(store)) == 1
    assert store.kv_get(f"slack-follow-ups:{world['channel']}:{world['ts']}")["count"] == 1


def test_a_failed_follow_up_does_not_become_the_threads_latest_answer(world):
    w = world

    def crash(box):
        return "agent crashed"

    _reply(w, "Ev1", "first?")
    w["runner"].script = crash
    failed = w["inv"].run_once("w")
    while failed.state == "queued":  # retried after a backoff until the attempts are used up
        w["store"].save(failed, next_run_at=datetime(2000, 1, 1, tzinfo=UTC))
        failed = w["inv"].run_once("w")
    assert failed.state == "failed"
    msg = json.loads(w["artifacts"].read_bytes(_ref(w["artifacts"], failed.id, "slack_message.json")))
    assert msg["thread_ts"] == w["ts"] and not msg["text"].startswith("Follow-up answer")
    _reply(w, "Ev2", "and now?")
    latest = max(_follow_ups(w["store"]), key=lambda j: j.created_at)
    assert latest.spec["follow_up"]["parent_job_id"] == w["root"].id  # the last real answer


def test_ids_in_the_brief_are_not_evidence():
    brief = {"job_id": "0ef39baf-4321-4b8f-8b93-0b977b2f6a47", "parent_job_id": "99c936d6-4321-0000-0000-000000000000",
             "prompt_version": "3", "facts": {"working_set_mib": 300}, "summary": "memory up 25%"}  # fmt: skip
    numbers, _ = brief_backing(brief)
    assert 4321.0 not in numbers and 300.0 in numbers and 25.0 in numbers


def test_alert_labels_image_tags_and_pod_hashes_are_not_evidence():
    brief = {"summary": "regression after demo/podinfo:v4.3.0-82de960", "links": {},
             "facts": {"labels": {"pod": "podinfo-5866f5c9d-x2k"}, "alertmanager_fingerprint": "4321abcd",
                       "alert_summary": "working set at 98.9% of the limit, 256Mi",
                       "note": "pod podinfo-7997ccfcdc-q6c7k restarted 7 times"}}  # fmt: skip
    numbers, _ = brief_backing(brief)
    assert not {5866.0, 82.0, 4321.0, 7997.0} & set(numbers)
    assert {98.9, 256.0, 7.0} <= set(numbers)


def test_real_posting_uses_slacks_ts_and_is_off_by_default(world, cfg, monkeypatch):
    import httpx

    calls = []

    class Resp:
        def raise_for_status(self):
            return None

        def json(self):
            return {"ok": True, "channel": "C0TEST", "ts": "1700000000.000100"}

    monkeypatch.setattr(httpx, "post", lambda url, **kw: (calls.append((url, kw["json"])), Resp())[1])
    _reply(world, "Ev1", "still?")
    world["inv"].run_once("w")
    assert calls == []  # post_investigations is off by default, even with a token
    cfg.slack.post_investigations = True
    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-test")
    monkeypatch.setenv("SLACK_CHANNEL", "C0TEST")
    _reply(world, "Ev2", "and now?")
    done = world["inv"].run_once("w")
    ((url, body),) = calls
    assert (
        url.endswith("/chat.postMessage") and body["channel"] == "C0TEST" and body["thread_ts"] == world["ts"]
    )
    msg = json.loads(world["artifacts"].read_bytes(_ref(world["artifacts"], done.id, "slack_message.json")))
    assert msg["ts"] == "1700000000.000100" and msg["posted"]
    assert find_message(world["store"], "C0TEST", "1700000000.000100").job_id == done.id  # reactions map back


def test_a_refused_post_keeps_the_job_and_the_rendered_message(world, cfg, monkeypatch):
    import httpx

    class Resp:
        def raise_for_status(self):
            return None

        def json(self):
            return {"ok": False, "error": "not_in_channel"}

    monkeypatch.setattr(httpx, "post", lambda url, **kw: Resp())
    cfg.slack.post_investigations = True
    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-test")
    _reply(world, "Ev1", "still?")
    done = world["inv"].run_once("w")
    assert done.state == "published" and "not_in_channel" in done.error
    msg = json.loads(world["artifacts"].read_bytes(_ref(world["artifacts"], done.id, "slack_message.json")))
    assert "not_in_channel" in msg["error"]
