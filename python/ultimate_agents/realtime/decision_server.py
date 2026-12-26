"""Local HTTP decision service for Valen-CUA-Preview.

Run this service next to the Rust Gateway on a machine with an NVIDIA GPU.
It loads ``Valen-Team/Valen-CUA-Preview`` (or a local snapshot), answers
``POST /v1/decide`` with safe computer commands and exposes ``GET /health``.

The heavy ML packages are imported only by ``ValenDecisionEngine`` so the
policy and HTTP framing can be tested without torch or model weights.
"""

from __future__ import annotations

import argparse
import base64
import binascii
import io
import json
import logging
import os
import threading
import time
import uuid
from collections.abc import Mapping
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from .decision_policy import (
    DEFAULT_MIN_CLICK_CONFIDENCE,
    DEFAULT_MIN_INTENT_CONFIDENCE,
    build_decision,
    build_model_request,
)

LOGGER = logging.getLogger("ultimate_agents.realtime.decision")
DEFAULT_MODEL_ID = "Valen-Team/Valen-CUA-Preview"
# Reviewed snapshot tested for this integration (valen-cua-preview-v2).
DEFAULT_MODEL_REVISION = "44124ee8bf33e12fd371d4e1bb77e0a3680d48ff"
DEFAULT_MAX_BODY_BYTES = 32 * 1024 * 1024
DEFAULT_MAX_IMAGE_EDGE = 1024
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8088


class ModelLoadError(RuntimeError):
    """Raised when the decision model cannot be loaded."""


def _decode_base64(value: Any, field: str) -> bytes:
    if not isinstance(value, str) or not value:
        raise ValueError(f"{field} must be a nonempty base64 string")
    try:
        return base64.b64decode(value, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ValueError(f"{field} is not valid base64") from exc


def decode_h264_last_frame(data: bytes) -> Any:
    """Decode an Annex-B H.264 GOP and return its last picture as RGB PIL image."""
    if not data:
        raise ValueError("H.264 frame payload is empty")
    try:
        import av
    except ImportError as exc:  # pragma: no cover - depends on runtime packages
        raise ModelLoadError("PyAV is required for H.264 frame decoding") from exc
    last_frame = None
    container = av.open(io.BytesIO(data), format="h264")
    try:
        for frame in container.decode(video=0):
            last_frame = frame
    except Exception as exc:
        raise ValueError("H.264 frame could not be decoded") from exc
    finally:
        container.close()
    if last_frame is None:
        raise ValueError("H.264 GOP contained no decodable picture")
    image = last_frame.to_image()
    if image.mode != "RGB":
        image = image.convert("RGB")
    return image


def decode_frame_image(frame: Mapping[str, Any]) -> tuple[Any, str]:
    """Decode ``image_base64`` or ``h264_annexb_base64`` into a PIL image."""
    if not isinstance(frame, Mapping):
        raise ValueError("frame must be an object")
    try:
        from PIL import Image
    except ImportError as exc:  # pragma: no cover - depends on runtime packages
        raise ModelLoadError("Pillow is required for image decoding") from exc

    if frame.get("image_base64"):
        raw = _decode_base64(frame.get("image_base64"), "frame.image_base64")
        try:
            image = Image.open(io.BytesIO(raw))
            image.load()
        except Exception as exc:
            raise ValueError("frame.image_base64 is not a decodable image") from exc
        return image.convert("RGB"), "image"
    if frame.get("h264_annexb_base64"):
        raw = _decode_base64(frame.get("h264_annexb_base64"), "frame.h264_annexb_base64")
        return decode_h264_last_frame(raw), "h264"
    raise ValueError("frame must include image_base64 or h264_annexb_base64")


def resize_for_model(image: Any, max_edge: int) -> Any:
    """Downscale a screenshot so grounding stays within realtime GPU budgets."""
    width, height = image.size
    longest = max(width, height)
    if max_edge <= 0 or longest <= max_edge:
        return image
    scale = max_edge / float(longest)
    size = (max(1, int(round(width * scale))), max(1, int(round(height * scale))))
    resampling = getattr(getattr(image, "Resampling", image), "LANCZOS", 1)
    try:
        return image.resize(size, resampling)
    except Exception:
        return image.resize(size)


def image_to_data_url(image: Any) -> str:
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    encoded = base64.b64encode(buffer.getvalue()).decode("ascii")
    return "data:image/png;base64," + encoded


class ValenDecisionEngine:
    """Lazy-loading Valen-CUA-Preview engine with one serialized inference slot.

    ``quantization='auto'`` selects 4-bit NF4 bitsandbytes quantization on
    GPUs with at most 10.5 GiB VRAM (for example the 8 GB RTX 4060 Laptop) and
    native bfloat16 otherwise. Only one request runs at a time because a local
    realtime session needs bounded latency, not batch throughput.
    """

    def __init__(
        self,
        model_source: str,
        *,
        revision: str | None = None,
        quantization: str = "auto",
        device: str | None = None,
        max_image_edge: int = DEFAULT_MAX_IMAGE_EDGE,
        min_click_confidence: float = DEFAULT_MIN_CLICK_CONFIDENCE,
        min_intent_confidence: float = DEFAULT_MIN_INTENT_CONFIDENCE,
        allow_download: bool = True,
        warmup: bool = True,
    ) -> None:
        self.model_source = model_source
        self.revision = revision
        self.quantization_requested = quantization
        self.device = device
        self.max_image_edge = int(max_image_edge)
        self.min_click_confidence = float(min_click_confidence)
        self.min_intent_confidence = float(min_intent_confidence)
        self.allow_download = bool(allow_download)
        self.warmup = bool(warmup)
        self.model: Any = None
        self.torch: Any = None
        self.loaded = False
        self.quantization = quantization
        self.resolved_device = "unloaded"
        self.resolved_source = model_source
        self.load_seconds = 0.0
        self.warmup_seconds = 0.0
        self.load_error: str | None = None
        self._infer_lock = threading.Lock()

    def _resolve_source(self) -> str:
        source = self.model_source
        if Path(source).is_dir():
            return str(Path(source).resolve())
        if not self.allow_download:
            raise ModelLoadError(f"model path does not exist and downloads are disabled: {source}")
        try:
            from huggingface_hub import snapshot_download
        except ImportError as exc:  # pragma: no cover
            raise ModelLoadError("huggingface_hub is required to download the model") from exc
        LOGGER.info("downloading model snapshot %s (%s)", source, self.revision or "main")
        return str(
            snapshot_download(
                repo_id=source,
                revision=self.revision,
                local_files_only=False,
            )
        )

    def _effective_quantization(self) -> str:
        requested = (self.quantization_requested or "auto").lower()
        if requested != "auto":
            return requested
        if self.torch is not None and self.torch.cuda.is_available():
            total_gib = self.torch.cuda.get_device_properties(0).total_memory / float(2**30)
            return "4bit" if total_gib <= 10.5 else "none"
        return "none"

    def load(self) -> None:
        started = time.perf_counter()
        try:
            import torch
            from transformers import AutoModel
        except ImportError as exc:  # pragma: no cover - depends on runtime packages
            raise ModelLoadError(f"torch/transformers import failed: {exc}") from exc
        self.torch = torch
        source = self._resolve_source()
        quantization = self._effective_quantization()
        if quantization in ("4bit", "8bit") and not torch.cuda.is_available():
            raise ModelLoadError("bitsandbytes quantization requires a CUDA GPU")
        torch.set_float32_matmul_precision("highest")
        if torch.cuda.is_available():
            torch.backends.cuda.matmul.allow_tf32 = False
            torch.backends.cudnn.allow_tf32 = False

        kwargs: dict[str, Any] = {
            "trust_remote_code": True,
            "local_files_only": Path(source).is_dir(),
            "attn_implementation": "sdpa",
        }
        try:
            if quantization == "4bit":
                from transformers import BitsAndBytesConfig

                bnb_config = BitsAndBytesConfig(
                    load_in_4bit=True,
                    bnb_4bit_quant_type="nf4",
                    bnb_4bit_compute_dtype=torch.bfloat16,
                    bnb_4bit_use_double_quant=True,
                )
                model = AutoModel.from_pretrained(
                    source,
                    quantization_config=bnb_config,
                    device_map={"": 0},
                    low_cpu_mem_usage=True,
                    dtype=torch.bfloat16,
                    **kwargs,
                )
                resolved_device = "cuda:0"
            elif quantization == "8bit":
                from transformers import BitsAndBytesConfig

                model = AutoModel.from_pretrained(
                    source,
                    quantization_config=BitsAndBytesConfig(load_in_8bit=True),
                    device_map={"": 0},
                    low_cpu_mem_usage=True,
                    dtype=torch.bfloat16,
                    **kwargs,
                )
                resolved_device = "cuda:0"
            else:
                dtype = torch.bfloat16 if torch.cuda.is_available() else torch.float32
                model = AutoModel.from_pretrained(source, dtype=dtype, **kwargs)
                resolved_device = self.device or ("cuda:0" if torch.cuda.is_available() else "cpu")
                model = model.to(resolved_device)
        except Exception as exc:
            self.load_error = f"{type(exc).__name__}: {exc}"
            raise ModelLoadError(f"failed to load decision model: {self.load_error}") from exc

        model.eval()
        self.model = model
        self.quantization = quantization
        self.resolved_device = resolved_device
        self.resolved_source = source
        self.loaded = True
        if self.warmup:
            self._warmup()
        self.load_seconds = time.perf_counter() - started

    def _warmup(self) -> None:
        """Run one synthetic image decision so the first user request is fast."""
        try:
            from PIL import Image, ImageDraw

            canvas = Image.new("RGB", (128, 96), "#f5f6f8")
            draw = ImageDraw.Draw(canvas)
            draw.rectangle([16, 32, 110, 64], fill="#2563eb")
            buffer = io.BytesIO()
            canvas.save(buffer, format="PNG")
            image_url = "data:image/png;base64," + base64.b64encode(buffer.getvalue()).decode(
                "ascii"
            )
            request = build_model_request("Click on the blue button", image_url)
            warmup_started = time.perf_counter()
            with self._infer_lock, self.torch.inference_mode():
                self.model.predict(request)
            self.warmup_seconds = time.perf_counter() - warmup_started
            LOGGER.info("decision model warmup finished in %.2fs", self.warmup_seconds)
        except Exception as exc:  # pragma: no cover - warmup must not block serving
            LOGGER.warning("decision model warmup skipped: %s: %s", type(exc).__name__, exc)

    def _gpu_stats(self) -> dict[str, float]:
        if self.torch is None or not self.torch.cuda.is_available():
            return {}
        gib = float(2**30)
        return {
            "vram_allocated_gib": round(self.torch.cuda.memory_allocated(0) / gib, 3),
            "vram_reserved_gib": round(self.torch.cuda.memory_reserved(0) / gib, 3),
            "vram_total_gib": round(self.torch.cuda.get_device_properties(0).total_memory / gib, 3),
        }

    def health(self) -> dict[str, Any]:
        model_name = getattr(self.model, "model_name", DEFAULT_MODEL_ID)
        gpu_name = None
        if self.torch is not None and self.torch.cuda.is_available():
            gpu_name = self.torch.cuda.get_device_name(0)
        payload: dict[str, Any] = {
            "loaded": self.loaded,
            "model": model_name,
            "source": self.resolved_source,
            "revision": self.revision,
            "device": self.resolved_device,
            "gpu": gpu_name,
            "quantization": self.quantization,
            "max_image_edge": self.max_image_edge,
            "min_click_confidence": self.min_click_confidence,
            "min_intent_confidence": self.min_intent_confidence,
            "load_seconds": round(self.load_seconds, 3),
            "warmup_seconds": round(self.warmup_seconds, 3),
            "load_error": self.load_error,
        }
        payload.update(self._gpu_stats())
        return payload

    def infer(self, body: Mapping[str, Any]) -> dict[str, Any]:
        if not self.loaded or self.model is None:
            raise RuntimeError("decision model is not loaded")
        if not isinstance(body, Mapping):
            raise ValueError("request body must be an object")
        instruction = body.get("instruction")
        if not isinstance(instruction, str) or not instruction.strip():
            raise ValueError("instruction must be a nonempty string")
        if len(instruction) > 8192:
            raise ValueError("instruction exceeds 8192 characters")
        frame = body.get("frame")
        if not isinstance(frame, Mapping):
            raise ValueError("frame must be an object")
        image, image_source = decode_frame_image(frame)
        original_size = image.size
        model_image = resize_for_model(image, self.max_image_edge)
        model_request = build_model_request(instruction, image_to_data_url(model_image))

        started = time.perf_counter()
        with self._infer_lock, self.torch.inference_mode():
            result = self.model.predict(model_request)
        latency_ms = round((time.perf_counter() - started) * 1000.0, 2)
        decision = build_decision(
            result,
            instruction,
            original_size,
            min_click_confidence=self.min_click_confidence,
            min_intent_confidence=self.min_intent_confidence,
        )
        model_name = result.get("model") if isinstance(result, Mapping) else None
        response: dict[str, Any] = {
            "decision_id": uuid.uuid4().hex,
            "model": model_name or getattr(self.model, "model_name", DEFAULT_MODEL_ID),
            "latency_ms": latency_ms,
            "image": {
                "source": image_source,
                "original_size": [original_size[0], original_size[1]],
                "model_size": [model_image.size[0], model_image.size[1]],
            },
            "usage": result.get("usage") if isinstance(result, Mapping) else None,
            "internal_usage": result.get("internal_usage") if isinstance(result, Mapping) else None,
        }
        response.update(decision)
        LOGGER.info(
            "decision action=%s intent=%s confidence=%.3f latency_ms=%.1f",
            decision["action"],
            decision["intent"],
            decision["confidence"],
            latency_ms,
        )
        return response


class DecisionHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self,
        server_address: tuple[str, int],
        handler: Any,
        engine: Any,
        max_body_bytes: int = DEFAULT_MAX_BODY_BYTES,
    ) -> None:
        self.engine = engine
        self.max_body_bytes = int(max_body_bytes)
        super().__init__(server_address, handler)


class DecisionRequestHandler(BaseHTTPRequestHandler):
    server_version = "UCRealtimeDecision/1.0"
    protocol_version = "HTTP/1.1"

    def _send_json(self, status: int, payload: Mapping[str, Any]) -> None:
        data = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _error(self, status: int, code: str, message: str) -> None:
        self._send_json(status, {"error": {"code": code, "message": message}})

    def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
        path = urlsplit(self.path).path
        if path == "/health":
            try:
                payload = self.server.engine.health()
            except Exception as exc:  # pragma: no cover - defensive
                LOGGER.exception("health check failed")
                self._error(HTTPStatus.INTERNAL_SERVER_ERROR, "health_failed", type(exc).__name__)
                return
            self._send_json(HTTPStatus.OK, {"status": "ok", **payload})
            return
        if path == "/v1/model":
            try:
                self._send_json(HTTPStatus.OK, self.server.engine.health())
            except Exception as exc:  # pragma: no cover
                LOGGER.exception("model status failed")
                self._error(HTTPStatus.INTERNAL_SERVER_ERROR, "status_failed", type(exc).__name__)
            return
        self._error(HTTPStatus.NOT_FOUND, "not_found", "unknown decision service route")

    def do_POST(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
        path = urlsplit(self.path).path
        if path != "/v1/decide":
            self._error(HTTPStatus.NOT_FOUND, "not_found", "unknown decision service route")
            return
        length_header = self.headers.get("Content-Length")
        if length_header is None:
            self._error(HTTPStatus.LENGTH_REQUIRED, "length_required", "Content-Length is required")
            return
        try:
            length = int(length_header)
        except ValueError:
            self._error(HTTPStatus.BAD_REQUEST, "invalid_length", "invalid Content-Length")
            return
        if length <= 0:
            self._error(HTTPStatus.BAD_REQUEST, "empty_body", "request body is required")
            return
        if length > self.server.max_body_bytes:
            self._error(
                HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                "payload_too_large",
                f"request body exceeds {self.server.max_body_bytes} bytes",
            )
            return
        raw = self.rfile.read(length)
        try:
            body = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            self._error(HTTPStatus.BAD_REQUEST, "invalid_json", "request body must be valid JSON")
            return
        if not isinstance(body, dict):
            self._error(
                HTTPStatus.BAD_REQUEST, "invalid_request", "request body must be a JSON object"
            )
            return
        try:
            response = self.server.engine.infer(body)
        except ValueError as exc:
            self._error(HTTPStatus.BAD_REQUEST, "invalid_request", str(exc)[:300])
            return
        except Exception as exc:
            LOGGER.exception("decision inference failed")
            self._error(HTTPStatus.INTERNAL_SERVER_ERROR, "inference_failed", type(exc).__name__)
            return
        self._send_json(HTTPStatus.OK, response)

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        LOGGER.debug("http %s - %s", self.address_string(), format % args)


def create_server(
    engine: Any,
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    *,
    max_body_bytes: int = DEFAULT_MAX_BODY_BYTES,
) -> DecisionHTTPServer:
    return DecisionHTTPServer((host, port), DecisionRequestHandler, engine, max_body_bytes)


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Valen-CUA-Preview HTTP decision service for the UltimateAgents Gateway"
    )
    parser.add_argument("--host", default=os.environ.get("UC_DECISION_HOST", DEFAULT_HOST))
    parser.add_argument(
        "--port", type=int, default=_env_int("UC_DECISION_PORT", DEFAULT_PORT)
    )
    parser.add_argument(
        "--model-path",
        default=os.environ.get("UC_DECISION_MODEL_PATH") or None,
        help="Local model directory or Hugging Face model id.",
    )
    parser.add_argument(
        "--model-id",
        default=os.environ.get("UC_DECISION_MODEL_ID", DEFAULT_MODEL_ID),
        help="Hugging Face model id used when --model-path is not a local directory.",
    )
    parser.add_argument(
        "--revision",
        default=os.environ.get("UC_DECISION_MODEL_REVISION", DEFAULT_MODEL_REVISION),
    )
    parser.add_argument(
        "--quantization",
        choices=("auto", "4bit", "8bit", "none"),
        default=os.environ.get("UC_DECISION_QUANTIZATION", "auto"),
    )
    parser.add_argument(
        "--device", default=os.environ.get("UC_DECISION_DEVICE") or None
    )
    parser.add_argument(
        "--max-image-edge",
        type=int,
        default=_env_int("UC_DECISION_MAX_IMAGE_EDGE", DEFAULT_MAX_IMAGE_EDGE),
    )
    parser.add_argument(
        "--min-click-confidence",
        type=float,
        default=_env_float("UC_DECISION_MIN_CLICK_CONFIDENCE", DEFAULT_MIN_CLICK_CONFIDENCE),
    )
    parser.add_argument(
        "--min-intent-confidence",
        type=float,
        default=_env_float("UC_DECISION_MIN_INTENT_CONFIDENCE", DEFAULT_MIN_INTENT_CONFIDENCE),
    )
    parser.add_argument(
        "--no-download",
        action="store_true",
        help="Fail instead of downloading the model snapshot from Hugging Face.",
    )
    parser.add_argument("--log-level", default=os.environ.get("UC_DECISION_LOG_LEVEL", "INFO"))
    return parser


def main(argv: list | None = None) -> int:
    args = build_parser().parse_args(argv)
    logging.basicConfig(
        level=getattr(logging, str(args.log_level).upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    model_source = args.model_path or args.model_id
    engine = ValenDecisionEngine(
        model_source,
        revision=None if args.model_path else args.revision,
        quantization=args.quantization,
        device=args.device,
        max_image_edge=args.max_image_edge,
        min_click_confidence=args.min_click_confidence,
        min_intent_confidence=args.min_intent_confidence,
        allow_download=not args.no_download,
    )
    LOGGER.info("loading decision model from %s", model_source)
    try:
        engine.load()
    except ModelLoadError as exc:
        LOGGER.error("decision model load failed: %s", exc)
        return 2
    health = engine.health()
    LOGGER.info(
        "model ready: model=%s device=%s quantization=%s load_seconds=%.1f vram_gib=%s",
        health.get("model"),
        health.get("device"),
        health.get("quantization"),
        health.get("load_seconds", 0.0),
        health.get("vram_allocated_gib"),
    )
    server = create_server(engine, args.host, args.port)
    LOGGER.info("decision service listening on http://%s:%s", args.host, server.server_address[1])
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        LOGGER.info("shutting down decision service")
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":  # pragma: no cover - CLI entry point
    raise SystemExit(main())
