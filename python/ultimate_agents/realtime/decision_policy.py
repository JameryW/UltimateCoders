"""Pure decision policy for the Valen-CUA-Preview realtime model service.

This module has no heavy ML dependencies so the action policy can be unit
tested on any machine. The HTTP server feeds model answers into
``build_decision`` and turns the returned high-level commands into the
Skydive-shaped ``computer.commands`` stream through the Rust gateway.

Safety rule: a click is emitted only when the instruction is an explicit
click/tap/select phrase, the model classifies it as an actionable instruction
and the grounding head returns a target above the configured threshold. Every
other instruction produces a display-only ``computer.label`` command.
"""

from __future__ import annotations

import math
import re
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

INTENT_CHOICES: tuple[dict[str, str], ...] = (
    {
        "value": "new_instruction",
        "description": "A clear new instruction to perform on the current screen.",
    },
    {
        "value": "correction",
        "description": "A correction, replacement, or refinement of the previous instruction.",
    },
    {
        "value": "pause",
        "description": "A request to pause, wait, or hold before continuing.",
    },
    {
        "value": "stop",
        "description": "A request to stop or cancel the current task.",
    },
    {
        "value": "background",
        "description": "Speech or text not directed at the agent, or too incomplete to act on.",
    },
)
ALLOWED_INTENTS = frozenset(choice["value"] for choice in INTENT_CHOICES)
ACTIONABLE_INTENTS = frozenset(("new_instruction", "correction"))
DEFAULT_MIN_CLICK_CONFIDENCE = 0.25
DEFAULT_MIN_INTENT_CONFIDENCE = 0.15
MAX_TARGET_QUERY_CHARS = 200

_EN_CLICK_RE = re.compile(
    r"^(?:please\s+)?(?:click|tap|select|choose)\s+(?:on\s+)?(?:the\s+)?(.+?)"
    r"(?:\s+(?:button|link|tab|option|menu|item))?\s*[.!?。！]?$",
    re.IGNORECASE,
)
_ZH_CLICK_RE = re.compile(
    r"^(?:请)?(?:点击|单击|点按|点一下|选择)\s*(?:一下)?\s*(.+?)\s*"
    r"(?:按钮|选项|标签|菜单|链接)?\s*[。！!]?$"
)
_QUOTE_PAIRS = (
    ("“", "”"),
    ("‘", "’"),
    ("「", "」"),
    ("『", "』"),
    ('"', '"'),
    ("'", "'"),
    ("`", "`"),
    ("《", "》"),
    ("（", "）"),
    ("(", ")"),
    ("[", "]"),
)


def extract_click_target(instruction: str) -> str | None:
    """Return the target phrase for an explicit mouse-click instruction.

    Only click/tap/select style phrasing (English or Chinese) is accepted.
    Keyboard or open-ended instructions return ``None`` so the policy never
    guesses a click target from a task that needs a planner.
    """
    if not isinstance(instruction, str):
        return None
    text = " ".join(instruction.strip().split())
    if not text:
        return None
    match = _ZH_CLICK_RE.match(text) or _EN_CLICK_RE.match(text)
    if match is None:
        return None
    target = match.group(1).strip()
    changed = True
    while changed and len(target) >= 2:
        changed = False
        for opening, closing in _QUOTE_PAIRS:
            if target.startswith(opening) and target.endswith(closing):
                target = target[len(opening) : len(target) - len(closing)].strip()
                changed = True
                break
    target = target.strip(" \t\r\n，,。.;；:：!?！？")
    if not target or len(target) > MAX_TARGET_QUERY_CHARS:
        return None
    return target


def build_questions(instruction: str) -> list[dict[str, Any]]:
    """Build the shared-state Valen question list for one instruction."""
    questions: list[dict[str, Any]] = [
        {
            "name": "task_intent",
            "type": "choice",
            "instructions": (
                "The user is interacting with a desktop computer-use agent while this "
                "screen is visible. Classify the user's latest message for the agent. "
                "Choose the single best category."
            ),
            "choices": [dict(choice) for choice in INTENT_CHOICES],
        }
    ]
    target = extract_click_target(instruction)
    if target is not None:
        questions.append(
            {
                "name": "target_bbox",
                "type": "bbox",
                "image": 0,
                "instructions": (
                    "Locate the visible user-interface element the user wants to click: "
                    f"{target}. Return a tight bounding box around its text label or control."
                ),
            }
        )
    return questions


def build_model_request(instruction: str, image_data_url: str) -> dict[str, Any]:
    """Build a public Valen ``predict`` request with one screenshot."""
    return {
        "input": [
            {
                "role": "user",
                "content": [
                    {"type": "input_text", "text": instruction},
                    {"type": "input_image", "image_url": image_data_url},
                ],
            }
        ],
        "questions": build_questions(instruction),
    }


def _answers_by_name(result: Mapping[str, Any]) -> dict[str, Mapping[str, Any]]:
    answers = result.get("answers")
    if isinstance(answers, Mapping):
        return {str(name): value for name, value in answers.items() if isinstance(value, Mapping)}
    if isinstance(answers, Sequence) and not isinstance(answers, (str, bytes)):
        mapped: dict[str, Mapping[str, Any]] = {}
        for entry in answers:
            if isinstance(entry, Mapping) and isinstance(entry.get("name"), str):
                mapped[entry["name"]] = entry
        return mapped
    raise ValueError("model response is missing answers")


def _finite_number(value: Any, field: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{field} must be a finite number")
    number = float(value)
    if not math.isfinite(number):
        raise ValueError(f"{field} must be a finite number")
    return number


def _confidence(value: Any, field: str) -> float:
    if value is None:
        return 0.0
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{field} must be a finite number")
    number = float(value)
    if not math.isfinite(number):
        raise ValueError(f"{field} must be a finite number")
    return min(1.0, max(0.0, number))


def _parse_choice(answer: Mapping[str, Any]) -> tuple[str, float]:
    choice = answer.get("choice")
    if not isinstance(choice, str) or choice not in ALLOWED_INTENTS:
        raise ValueError("model returned an unknown intent choice")
    return choice, _confidence(answer.get("confidence"), "intent confidence")


def _parse_bbox(answer: Mapping[str, Any]) -> dict[str, Any]:
    bbox_raw = answer.get("bbox")
    if not isinstance(bbox_raw, (list, tuple)) or len(bbox_raw) != 4:
        raise ValueError("model bbox must have four numbers")
    x1, y1, x2, y2 = (_finite_number(value, "bbox coordinate") for value in bbox_raw)
    if not (0.0 <= x1 < x2 <= 1.0 and 0.0 <= y1 < y2 <= 1.0):
        raise ValueError("model bbox must be normalized inside the image")
    point_raw = answer.get("point")
    if point_raw is None:
        point = ((x1 + x2) / 2.0, (y1 + y2) / 2.0)
    else:
        if not isinstance(point_raw, (list, tuple)) or len(point_raw) != 2:
            raise ValueError("model point must have two numbers")
        point = (
            _finite_number(point_raw[0], "point x"),
            _finite_number(point_raw[1], "point y"),
        )
        if not (0.0 <= point[0] <= 1.0 and 0.0 <= point[1] <= 1.0):
            raise ValueError("model point must be normalized inside the image")
    confidence = _confidence(answer.get("confidence"), "bbox confidence")
    return {
        "bbox": [round(value, 4) for value in (x1, y1, x2, y2)],
        "point": [round(point[0], 4), round(point[1], 4)],
        "confidence": round(confidence, 4),
    }


def _pixel_from_normalized(
    point: Sequence[float], original_size: tuple[int, int]
) -> tuple[int, int]:
    width, height = original_size
    x = int(round(float(point[0]) * max(width - 1, 0)))
    y = int(round(float(point[1]) * max(height - 1, 0)))
    return min(max(x, 0), max(width - 1, 0)), min(max(y, 0), max(height - 1, 0))


def build_decision(
    result: Mapping[str, Any],
    instruction: str,
    original_size: tuple[int, int],
    *,
    min_click_confidence: float = DEFAULT_MIN_CLICK_CONFIDENCE,
    min_intent_confidence: float = DEFAULT_MIN_INTENT_CONFIDENCE,
) -> dict[str, Any]:
    """Turn Valen answers into safe commands and inspectable metadata.

    ``original_size`` is the decoded frame size before any resizing done for
    model input; normalized model coordinates are converted against this
    original pixel grid so clicks land on the correct screen position.
    """
    width, height = original_size
    if (
        isinstance(width, bool)
        or isinstance(height, bool)
        or not isinstance(width, int)
        or not isinstance(height, int)
        or width <= 0
        or height <= 0
    ):
        raise ValueError("original_size must be positive integers")
    if (
        isinstance(min_click_confidence, bool)
        or not isinstance(min_click_confidence, (int, float))
        or not math.isfinite(float(min_click_confidence))
    ):
        raise ValueError("min_click_confidence must be finite")
    threshold = min(1.0, max(0.0, float(min_click_confidence)))
    intent_threshold = min(1.0, max(0.0, float(min_intent_confidence)))

    answers = _answers_by_name(result)
    intent_answer = answers.get("task_intent")
    if intent_answer is None:
        raise ValueError("model response is missing task_intent")
    intent, intent_confidence = _parse_choice(intent_answer)

    target_query = extract_click_target(instruction)
    target: dict[str, Any] | None = None
    if target_query is not None:
        if "target_bbox" not in answers:
            raise ValueError("model response is missing target_bbox for a click instruction")
        target = _parse_bbox(answers["target_bbox"])

    fallback_reason: str | None = None
    pixel: dict[str, int] | None = None
    if target_query is None:
        fallback_reason = "not_a_click_instruction"
    elif intent not in ACTIONABLE_INTENTS:
        fallback_reason = "intent_not_actionable"
    elif intent_confidence < intent_threshold:
        fallback_reason = "low_intent_confidence"
    elif target is None:
        fallback_reason = "no_grounding"
    elif target["confidence"] < threshold:
        fallback_reason = "low_grounding_confidence"

    if fallback_reason is None and target is not None:
        px, py = _pixel_from_normalized(target["point"], (width, height))
        pixel = {"x": px, "y": py}
        commands: list[dict[str, Any]] = [
            {
                "type": "computer.move",
                "x": {"absolute": px},
                "y": {"absolute": py},
            },
            {"type": "computer.click", "button": "left"},
        ]
        action = "click"
    else:
        commands = [{"type": "computer.label", "text": _fallback_label(
            intent, intent_confidence, target_query, target, fallback_reason
        )}]
        action = "label"

    return {
        "action": action,
        "intent": intent,
        "confidence": round(intent_confidence, 4),
        "intent_confidence": round(intent_confidence, 4),
        "intent_threshold": round(intent_threshold, 4),
        "target_query": target_query,
        "target": target,
        "pixel": pixel,
        "min_click_confidence": round(threshold, 4),
        "fallback_reason": fallback_reason,
        "commands": commands,
    }


def _fallback_label(
    intent: str,
    intent_confidence: float,
    target_query: str | None,
    target: Mapping[str, Any] | None,
    fallback_reason: str | None,
) -> str:
    readable = intent.replace("_", " ")
    if fallback_reason == "low_grounding_confidence" and target is not None:
        confidence = float(target["confidence"])
        return f"Decision: low target confidence ({confidence:.0%}); click not issued"
    if fallback_reason == "low_intent_confidence":
        return f"Decision: low intent confidence ({intent_confidence:.0%}); click not issued"
    if fallback_reason == "intent_not_actionable":
        return f"Decision: {readable} ({intent_confidence:.0%}); click not issued"
    if fallback_reason == "no_grounding":
        return "Decision: no target located; click not issued"
    if target_query is not None and fallback_reason:
        return f"Decision: {fallback_reason.replace('_', ' ')}; click not issued"
    return f"Decision: {readable} ({intent_confidence:.0%})"


def summarize_answers(result: Mapping[str, Any]) -> dict[str, Any]:
    """Small, log-safe summary of public Valen answers."""
    summary: dict[str, Any] = {}
    try:
        answers = _answers_by_name(result)
    except ValueError:
        return summary
    intent = answers.get("task_intent")
    if intent is not None:
        summary["intent"] = intent.get("choice")
        summary["intent_confidence"] = intent.get("confidence")
    target = answers.get("target_bbox")
    if target is not None:
        summary["bbox"] = target.get("bbox")
        summary["point"] = target.get("point")
        summary["bbox_confidence"] = target.get("confidence")
    return summary


def choice_values() -> Iterable[str]:
    return (choice["value"] for choice in INTENT_CHOICES)
