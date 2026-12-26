"""Tests for the Valen decision policy and lightweight HTTP framing."""

from __future__ import annotations

import http.client
import json
import threading
from typing import Any

import pytest
from ultimate_agents.realtime.decision_policy import (
    build_decision,
    build_model_request,
    build_questions,
    extract_click_target,
)
from ultimate_agents.realtime.decision_server import create_server


def _result(intent: str = "new_instruction", confidence: float = 0.88, bbox: Any = None) -> dict:
    answers: list[dict[str, Any]] = [
        {"name": "task_intent", "type": "choice", "choice": intent, "confidence": confidence}
    ]
    if bbox is not None:
        answers.append({"name": "target_bbox", "type": "bbox", **bbox})
    return {"model": "valen-cua-preview-v2", "answers": answers}


class TestClickTargetExtraction:
    def test_english_click_phrases(self) -> None:
        assert extract_click_target("Click on the Appearance button.") == "Appearance"
        assert extract_click_target("click Save") == "Save"
        assert extract_click_target("Please select the “Privacy” tab.") == "Privacy"
        assert extract_click_target("tap on 'Done'") == "Done"

    def test_chinese_click_phrases(self) -> None:
        assert extract_click_target("点击「外观」按钮。") == "外观"
        assert extract_click_target("请点击一下 Save 按钮") == "Save"
        assert extract_click_target("单击 确定") == "确定"
        assert extract_click_target("选择 Privacy 选项") == "Privacy"

    def test_non_click_and_keyboard_instructions_are_not_grounded(self) -> None:
        for instruction in (
            "Open the settings",
            "Press Enter",
            "Type hello world",
            "暂停",
            "把这两步换一下",
            "click",
            "点击",
            "   ",
        ):
            assert extract_click_target(instruction) is None, instruction


class TestDecisionPolicy:
    def test_questions_include_grounding_only_for_click_instructions(self) -> None:
        click_questions = build_questions("Click on Appearance")
        assert [question["name"] for question in click_questions] == [
            "task_intent",
            "target_bbox",
        ]
        target = click_questions[1]
        assert target["type"] == "bbox"
        assert target["image"] == 0
        assert "Appearance" in target["instructions"]

        simple_questions = build_questions("Open the settings")
        assert [question["name"] for question in simple_questions] == ["task_intent"]

    def test_model_request_places_instruction_and_image_in_one_user_message(self) -> None:
        request = build_model_request(
            "Click on Save", "data:image/png;base64,AAAA"
        )
        content = request["input"][0]["content"]
        assert request["input"][0]["role"] == "user"
        assert content[0] == {"type": "input_text", "text": "Click on Save"}
        assert content[1]["image_url"] == "data:image/png;base64,AAAA"
        assert {"type": "input_image", "image_url": "data:image/png;base64,AAAA"} == content[1]
        assert request["questions"][1]["name"] == "target_bbox"

    def test_high_confidence_click_emits_move_and_click_in_original_pixels(self) -> None:
        result = _result(
            bbox={"bbox": [0.40, 0.20, 0.60, 0.30], "point": [0.50, 0.25], "confidence": 0.77}
        )
        decision = build_decision(result, "Click on Appearance", (200, 100))
        assert decision["action"] == "click"
        assert decision["intent"] == "new_instruction"
        assert decision["confidence"] == 0.88
        assert decision["pixel"] == {"x": 100, "y": 25}
        assert decision["commands"] == [
            {"type": "computer.move", "x": {"absolute": 100}, "y": {"absolute": 25}},
            {"type": "computer.click", "button": "left"},
        ]
        assert decision["target"]["bbox"] == [0.4, 0.2, 0.6, 0.3]

    def test_original_size_and_one_pixel_edge_are_handled(self) -> None:
        result = _result(
            bbox={"bbox": [0.0, 0.0, 0.01, 0.01], "point": [0.0, 1.0], "confidence": 0.9}
        )
        decision = build_decision(result, "点击 左上角", (1, 1))
        assert decision["pixel"] == {"x": 0, "y": 0}
        decision = build_decision(result, "点击 左上角", (1000, 600))
        assert decision["pixel"] == {"x": 0, "y": 599}

    @pytest.mark.parametrize(
        ("result", "instruction", "reason"),
        [
            (
                _result(
                    bbox={
                        "bbox": [0.4, 0.2, 0.6, 0.3],
                        "point": [0.5, 0.25],
                        "confidence": 0.10,
                    }
                ),
                "Click on Appearance",
                "low_grounding_confidence",
            ),
            (
                _result(
                    intent="background",
                    bbox={
                        "bbox": [0.4, 0.2, 0.6, 0.3],
                        "point": [0.5, 0.25],
                        "confidence": 0.99,
                    },
                ),
                "Click on Appearance",
                "intent_not_actionable",
            ),
            (
                _result(
                    confidence=0.05,
                    bbox={
                        "bbox": [0.4, 0.2, 0.6, 0.3],
                        "point": [0.5, 0.25],
                        "confidence": 0.99,
                    },
                ),
                "Click on Appearance",
                "low_intent_confidence",
            ),
        ],
    )
    def test_low_confidence_non_actionable_and_non_click_fall_back_to_label(
        self, result: dict, instruction: str, reason: str
    ) -> None:
        decision = build_decision(result, instruction, (800, 600))
        assert decision["action"] == "label"
        assert decision["commands"][0]["type"] == "computer.label"
        assert decision["commands"][0]["text"].startswith("Decision:")
        assert "click not issued" in decision["commands"][0]["text"]
        assert decision["pixel"] is None
        if reason == "low_grounding_confidence":
            assert decision["fallback_reason"] == reason
            assert "low target confidence" in decision["commands"][0]["text"]
        elif reason == "intent_not_actionable":
            assert decision["fallback_reason"] == reason
            assert "background" in decision["commands"][0]["text"]
        else:
            assert decision["fallback_reason"] == reason
            assert "low intent confidence" in decision["commands"][0]["text"]

    def test_non_click_instruction_produces_display_only_label(self) -> None:
        result = _result(intent="new_instruction", confidence=0.91)
        decision = build_decision(result, "把窗口切换一下", (1280, 720))
        assert decision["action"] == "label"
        assert decision["fallback_reason"] == "not_a_click_instruction"
        assert decision["target_query"] is None
        assert decision["commands"] == [
            {"type": "computer.label", "text": "Decision: new instruction (91%)"}
        ]

    def test_click_requires_grounding_answer_and_valid_boxes(self) -> None:
        with pytest.raises(ValueError, match="target_bbox"):
            build_decision(_result(), "Click Save", (800, 600))
        for bad in (
            [0.6, 0.2, 0.4, 0.3],
            [-0.1, 0.0, 0.5, 0.5],
            [0.0, 0.0, 1.1, 1.0],
            [0.0, 0.0, 1.0],
            [True, 0.0, 1.0, 1.0],
        ):
            result = _result(bbox={"bbox": bad, "point": [0.5, 0.5], "confidence": 0.9})
            with pytest.raises(ValueError):
                build_decision(result, "Click Save", (800, 600))
        result = _result(bbox={"bbox": [0.2, 0.2, 0.4, 0.4], "confidence": 0.9})
        decision = build_decision(result, "Click Save", (100, 100))
        assert decision["target"]["point"] == [0.3, 0.3]
        with pytest.raises(ValueError, match="task_intent"):
            build_decision({"answers": []}, "Click Save", (100, 100))
        with pytest.raises(ValueError, match="unknown intent"):
            build_decision(_result(intent="hallucinated"), "Open", (100, 100))
        with pytest.raises(ValueError, match="original_size"):
            build_decision(_result(), "Open", (0, 100))

    def test_answers_mapping_format_is_supported(self) -> None:
        result = {
            "answers": {
                "task_intent": {"choice": "correction", "confidence": 0.7},
                "target_bbox": {
                    "bbox": [0.1, 0.1, 0.2, 0.2],
                    "point": [0.15, 0.15],
                    "confidence": 0.6,
                },
            }
        }
        decision = build_decision(result, "click OK", (100, 200))
        assert decision["action"] == "click"
        assert decision["intent"] == "correction"


class _FakeEngine:
    def __init__(self, fail_with: Exception | None = None) -> None:
        self.fail_with = fail_with
        self.requests: list[dict] = []

    def health(self) -> dict:
        return {"loaded": True, "model": "valen-cua-preview-v2", "quantization": "4bit"}

    def infer(self, body: dict) -> dict:
        self.requests.append(body)
        if self.fail_with is not None:
            raise self.fail_with
        return {"action": "label", "intent": "background", "commands": []}


class _RunningServer:
    def __init__(self, engine: Any, max_body_bytes: int = 1024 * 1024) -> None:
        self.server = create_server(
            engine, "127.0.0.1", 0, max_body_bytes=max_body_bytes
        )
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self) -> _RunningServer:
        self.thread.start()
        return self

    def __exit__(self, *args: Any) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)

    def request(
        self, method: str, path: str, body: bytes | None = None, headers: dict | None = None
    ) -> tuple[int, dict]:
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            connection.request(method, path, body=body, headers=headers or {})
            response = connection.getresponse()
            raw = response.read()
            return response.status, json.loads(raw.decode("utf-8"))
        finally:
            connection.close()


class TestDecisionHttpService:
    def test_health_and_decide_routes_with_injected_engine(self) -> None:
        engine = _FakeEngine()
        with _RunningServer(engine) as running:
            status, body = running.request("GET", "/health")
            assert status == 200
            assert body["status"] == "ok"
            assert body["model"] == "valen-cua-preview-v2"

            payload = {"instruction": "Click Save", "frame": {"image_base64": "AAAA"}}
            status, body = running.request(
                "POST",
                "/v1/decide",
                body=json.dumps(payload).encode("utf-8"),
                headers={"Content-Type": "application/json"},
            )
            assert status == 200
            assert body["action"] == "label"
            assert engine.requests == [payload]

    def test_invalid_json_routes_engine_errors_and_oversize_bodies(self) -> None:
        with _RunningServer(_FakeEngine()) as running:
            status, body = running.request("GET", "/unknown")
            assert status == 404
            assert body["error"]["code"] == "not_found"

            status, body = running.request(
                "POST", "/v1/decide", body=b"{not-json", headers={"Content-Length": "9"}
            )
            assert status == 400
            assert body["error"]["code"] == "invalid_json"

            status, body = running.request("POST", "/v1/decide", body=b"[]")
            assert status == 400
            assert body["error"]["code"] == "invalid_request"

        with _RunningServer(_FakeEngine(ValueError("bad frame"))) as running:
            status, body = running.request(
                "POST",
                "/v1/decide",
                body=b'{"instruction":"click","frame":{}}',
                headers={"Content-Type": "application/json"},
            )
            assert status == 400
            assert body["error"] == {"code": "invalid_request", "message": "bad frame"}

        with _RunningServer(_FakeEngine(RuntimeError("secret details"))) as running:
            status, body = running.request(
                "POST",
                "/v1/decide",
                body=b'{"instruction":"click","frame":{}}',
                headers={"Content-Type": "application/json"},
            )
            assert status == 500
            assert body["error"]["code"] == "inference_failed"
            assert "secret details" not in json.dumps(body)

        with _RunningServer(_FakeEngine(), max_body_bytes=16) as running:
            status, body = running.request(
                "POST",
                "/v1/decide",
                body=b"x" * 64,
                headers={"Content-Type": "application/json"},
            )
            assert status == 413
            assert body["error"]["code"] == "payload_too_large"
