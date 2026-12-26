"""Evidence payload redaction must survive nesting and key aliases."""

from __future__ import annotations

from ultimate_agents.knowledge.evidence import _bounded_payload


def _compact(value):
    if isinstance(value, dict):
        return {str(key): _compact(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_compact(item) for item in value]
    return value


def test_sensitive_keys_are_redacted_at_every_depth():
    secret = "TOP-SECRET-PROMPT-CONTENT"
    payload = {
        "w": {
            "x": {
                "y": {
                    "z": {"prompt": secret, "status": "ok"},
                }
            }
        }
    }
    rendered = _compact(_bounded_payload(payload))
    assert secret not in str(rendered)
    assert rendered["w"]["x"]["y"]["z"]["redacted"] is True
    assert "digest" in rendered["w"]["x"]["y"]["z"]


def test_prompt_and_diff_aliases_are_redacted():
    secret = "ALIAS-SECRET"
    bounded = _bounded_payload(
        {
            "prompt_text": secret,
            "systemPrompt": secret,
            "raw_diff": secret,
            "transcript_summary": secret,
            "status": "ok",
            "count": 2,
        }
    )
    rendered = str(_compact(bounded))
    assert secret not in rendered
    assert bounded["status"] == "ok"
    assert bounded["count"] == 2
    for key in ("prompt_text", "systemPrompt", "raw_diff", "transcript_summary"):
        assert bounded[key]["redacted"] is True


def test_oversize_payload_preview_never_exposes_redacted_values():
    secret = "OVERSIZE-SECRET"
    payload = {f"field_{index}": "x" * 400 for index in range(20)}
    payload["nested"] = {"input": {"system_prompt": secret}}
    bounded = _bounded_payload(payload)
    assert bounded["truncated"] is True
    assert secret not in str(bounded)
