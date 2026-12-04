import json

import pytest

from cc_genai_hook.config import load_config
from cc_genai_hook.hook import handle_stop
from cc_genai_hook.state import StateStore


def _write_transcript(path):
    rows = [
        {
            "type": "user",
            "promptId": "p1",
            "uuid": "u1",
            "origin": {"kind": "human"},
            "promptSource": "typed",
            "timestamp": "2026-11-04T10:00:00Z",
            "sessionId": "s1",
            "version": "2.1.311",
            "cwd": "/tmp",
            "message": {"role": "user", "content": [{"type": "text", "text": "hi"}]},
        },
        {
            "type": "assistant",
            "uuid": "a1",
            "requestedModel": "claude-sonnet",
            "timestamp": "2026-11-04T10:00:01Z",
            "sessionId": "s1",
            "version": "2.1.311",
            "cwd": "/tmp",
            "message": {
                "id": "m1",
                "role": "assistant",
                "model": "claude-sonnet-4",
                "stop_reason": "end_turn",
                "usage": {"input_tokens": 10, "output_tokens": 5},
                "content": [{"type": "text", "text": "hello"}],
            },
        },
    ]
    path.write_text("\n".join(json.dumps(row) for row in rows) + "\n")


def test_handle_stop_dry_run_and_dedupe(tmp_path):
    transcript = tmp_path / "transcript.jsonl"
    _write_transcript(transcript)
    config_path = tmp_path / "genai-hook.json"
    config_path.write_text(
        json.dumps(
            {
                "exporter": {"endpoint": "http://127.0.0.1:4318"},
                "hook": {"dry_run": True},
                "state": {"dir": str(tmp_path / "state")},
            }
        )
    )
    cfg = load_config(str(config_path))
    payload = {"session_id": "s1", "transcript_path": str(transcript)}

    first = handle_stop(payload, "stop", cfg)
    assert first.flush_ok is True
    assert first.emitted == 1
    assert first.skipped == 0

    dry_run = tmp_path / "state" / "dry-run.jsonl"
    lines = [json.loads(line) for line in dry_run.read_text().splitlines() if line]
    assert [span["name"] for span in lines] == ["chat", "invoke_agent"]
    chat = next(span for span in lines if span["name"] == "chat")
    assert chat["attributes"]["gen_ai.operation.name"] == "chat"
    assert chat["attributes"]["gen_ai.conversation.id"] == "s1"
    assert chat["attributes"]["gen_ai.input.messages"]
    assert chat["parent_id"] == next(
        span for span in lines if span["name"] == "invoke_agent"
    )["context"]["span_id"]

    second = handle_stop(payload, "stop", cfg)
    assert second.emitted == 0
    assert second.skipped == 1
    assert len(dry_run.read_text().splitlines()) == len(lines)


def test_failed_emit_aborts_reserved_segment(tmp_path, monkeypatch):
    transcript = tmp_path / "transcript.jsonl"
    _write_transcript(transcript)
    config_path = tmp_path / "genai-hook.json"
    config_path.write_text(
        json.dumps(
            {
                "exporter": {"endpoint": "http://127.0.0.1:4318"},
                "hook": {"dry_run": True},
                "state": {"dir": str(tmp_path / "state")},
            }
        )
    )
    cfg = load_config(str(config_path))

    def boom(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr("cc_genai_hook.hook.emit_ordered_turn", boom)
    with pytest.raises(RuntimeError):
        handle_stop(
            {"session_id": "s1", "transcript_path": str(transcript)},
            "stop",
            cfg,
        )

    store = StateStore(str(tmp_path / "state"))
    try:
        assert store.counts() == (1, 0, 0)
    finally:
        store.close()


@pytest.mark.parametrize("tool_mode", ["ordered", "realtime"])
@pytest.mark.parametrize("content_mode", ["last_turn", "none"])
def test_exported_spans_keep_each_invocations_configured_attributes(
    tmp_path, monkeypatch, tool_mode, content_mode
):
    transcript = tmp_path / "transcript.jsonl"
    _write_transcript(transcript)
    config_path = tmp_path / "genai-hook.json"
    config_path.write_text(
        json.dumps(
            {
                "exporter": {"endpoint": "http://127.0.0.1:4318"},
                "hook": {"dry_run": True, "tool_mode": tool_mode},
                "content": {"mode": content_mode},
                "span": {
                    "attributes_from_env": {
                        "experiment.sample_id": "MY_SAMPLE",
                        "experiment.run_id": "custom_run",
                        "gen_ai.operation.name": "OVERRIDE_OPERATION",
                    }
                },
                "state": {"dir": str(tmp_path / "state")},
            }
        )
    )
    cfg = load_config(str(config_path))
    monkeypatch.setenv("UNRELATED_SECRET", "not-a-span-attribute")
    monkeypatch.setenv("OVERRIDE_OPERATION", "custom-operation")
    for index in range(2):
        monkeypatch.setenv("MY_SAMPLE", f"sample_{index}")
        monkeypatch.setenv("custom_run", f"run_{index}")
        result = handle_stop(
            {"session_id": f"session_{index}", "transcript_path": str(transcript)},
            "stop",
            cfg,
        )
        assert result.flush_ok and result.emitted == 1

    monkeypatch.delenv("MY_SAMPLE")
    monkeypatch.setenv("custom_run", "")
    result = handle_stop(
        {"session_id": "session_2", "transcript_path": str(transcript)}, "stop", cfg
    )
    assert result.flush_ok and result.emitted == 1

    spans = [json.loads(line) for line in (tmp_path / "state" / "dry-run.jsonl").read_text().splitlines()]
    roots = [span for span in spans if span["name"] == "invoke_agent"]
    assert len(roots) == 3
    for index, root in enumerate(roots):
        assert root["parent_id"] is None
        assert f"sample_{index}" not in root["attributes"].get("gen_ai.input.messages", "")
        assert f"run_{index}" not in root["attributes"].get("gen_ai.input.messages", "")
    trace_indices = {root["context"]["trace_id"]: i for i, root in enumerate(roots)}
    assert len(trace_indices) == 3
    assert any(span["name"] == "chat" for span in spans)
    for span in spans:
        index = trace_indices[span["context"]["trace_id"]]
        if index < 2:
            assert span["attributes"]["experiment.sample_id"] == f"sample_{index}"
            assert span["attributes"]["experiment.run_id"] == f"run_{index}"
        else:
            assert "experiment.sample_id" not in span["attributes"]
            assert "experiment.run_id" not in span["attributes"]
        assert span["attributes"]["gen_ai.operation.name"] == span["name"]
        assert "experiment.sample_id" not in span["resource"]["attributes"]
        assert "not-a-span-attribute" not in json.dumps(span)
        if content_mode == "none":
            assert "gen_ai.input.messages" not in span["attributes"]
            assert "gen_ai.output.messages" not in span["attributes"]


def test_prune_state_removes_expired_sessions(tmp_path):
    from cc_genai_hook.hook import prune_state

    config_path = tmp_path / "genai-hook.json"
    config_path.write_text(json.dumps({"state": {"dir": str(tmp_path / "state")}}))
    cfg = load_config(str(config_path))
    store = StateStore(cfg["state"]["dir"])
    try:
        store.ensure_session("old")
        store.ensure_session("new")
        with store._conn:
            store._conn.execute(
                "UPDATE sessions SET updated_at='2000-01-01T00:00:00+00:00' WHERE session_id='old'"
            )
    finally:
        store.close()

    prune_state(cfg)

    store = StateStore(cfg["state"]["dir"])
    try:
        assert store.counts()[0] == 1
    finally:
        store.close()
