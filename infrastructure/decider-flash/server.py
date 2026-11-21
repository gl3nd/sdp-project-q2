"""Serve Decider Flash behind the same ``/v1/systemone`` contract as Ollama.

Decider Flash ships as a Python package (``pplx_decider``) on PyTorch and CUDA,
with no HTTP server of its own. This wrapper exposes the one call the AI
service's ``DecisionPlanner`` makes, so Kev and Flash are benchmarked through a
single adapter:

    ROUTING_PROVIDER=decision ROUTING_URL=http://decider-flash:8095
    ROUTING_MODEL=pplx-decider-flash-v1.3

Requirements: Python 3.12+, a CUDA GPU with room for about 8.5 GiB of BF16
weights, the ``pplx_decider`` package and an HF token with access to the
gated checkpoint (``HF_TOKEN``). The weights do not fit the 6 GiB workstation.

Only ``noul`` questions are used by the planner. Answers are returned as
``{"answers": {id: {"type": "noul", "noul": p}}}`` with ``p`` the probability
of true, matching Ollama's documented response. The translation from the
package's result is isolated in :func:`to_systemone` because its result shape
is the part to confirm on first run against the real package.
"""

from __future__ import annotations

import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Lock
from typing import Any, Protocol

MAX_BODY = 64 * 1024
MAX_QUESTIONS = 128


class Decider(Protocol):
    def decide(self, request: dict) -> Any: ...


def load_decider() -> Decider:  # pragma: no cover - needs the GPU and weights
    from pplx_decider import Decider as PplxDecider

    checkpoint = os.environ.get("DECIDER_CHECKPOINT", "perplexity-ai/pplx-decider-flash-v1.3")
    return PplxDecider.from_pretrained(
        checkpoint, device="cuda", fast=os.environ.get("DECIDER_FAST") == "1"
    )


def to_request(payload: dict) -> dict:
    """Validate a systemone request and build the package's request."""
    if not isinstance(payload, dict):
        raise ValueError("The request must be a JSON object.")
    state, questions = payload.get("state"), payload.get("questions")
    if state is None or not isinstance(questions, dict) or not questions:
        raise ValueError("state and questions are required.")
    if len(questions) > MAX_QUESTIONS:
        raise ValueError(f"At most {MAX_QUESTIONS} questions are accepted.")
    built = {}
    for key, question in questions.items():
        if not isinstance(question, dict) or question.get("type") != "noul":
            raise ValueError("Only noul questions are supported.")
        if not isinstance(question.get("instructions"), str):
            raise ValueError("Each question needs instructions.")
        built[str(key)] = {
            "type": "noul",
            "instructions": question["instructions"],
            **({"criteria": question["criteria"]} if "criteria" in question else {}),
        }
    # Text state only: the planner sends JSON, which the package reads as text.
    text = state if isinstance(state, str) else json.dumps(state, ensure_ascii=False)
    return {"state": text, "questions": built}


def to_systemone(result: Any, question_ids: list[str]) -> dict:
    """Map the package's answers to Ollama's systemone response shape."""
    answers = result.get("answers", result) if isinstance(result, dict) else getattr(
        result, "answers", None
    )
    if answers is None:
        raise ValueError("The decider returned no answers.")
    out = {}
    for key in question_ids:
        answer = answers[key] if isinstance(answers, dict) else getattr(answers, key)
        value = answer.get("noul", answer.get("probability")) if isinstance(answer, dict) else (
            getattr(answer, "noul", None) if getattr(answer, "noul", None) is not None
            else getattr(answer, "probability", answer)
        )
        probability = float(value)
        if not 0.0 <= probability <= 1.0:
            raise ValueError("A decision probability is outside [0, 1].")
        out[key] = {"type": "noul", "noul": round(probability, 4)}
    return {"answers": out}


def make_handler(decider: Decider, model: str):
    # One request at a time: BF16 results can shift with batch composition,
    # and bit-stable answers matter more here than throughput.
    lock = Lock()

    class Handler(BaseHTTPRequestHandler):
        def _send(self, status: int, body: dict) -> None:
            data = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self) -> None:  # noqa: N802 - http.server naming
            if self.path == "/health":
                self._send(200, {"status": "ok", "model": model})
            else:
                self._send(404, {"error": "not found"})

        def do_POST(self) -> None:  # noqa: N802 - http.server naming
            if self.path != "/v1/systemone":
                self._send(404, {"error": "not found"})
                return
            length = int(self.headers.get("Content-Length") or 0)
            if length > MAX_BODY:
                self._send(413, {"error": "request too large"})
                return
            try:
                payload = json.loads(self.rfile.read(length) or b"null")
                request = to_request(payload)
            except ValueError as exc:
                self._send(400, {"error": str(exc)})
                return
            try:
                with lock:
                    result = decider.decide(request)
                body = to_systemone(result, list(request["questions"]))
            except Exception as exc:  # the planner reports any failure as unavailable
                self._send(500, {"error": f"decision failed: {type(exc).__name__}"})
                return
            self._send(200, {"model": model, **body})

        def log_message(self, *_):
            return

    return Handler


def main() -> None:  # pragma: no cover - needs the GPU and weights
    model = os.environ.get("DECIDER_MODEL_NAME", "pplx-decider-flash-v1.3")
    port = int(os.environ.get("PORT", "8095"))
    server = ThreadingHTTPServer(("0.0.0.0", port), make_handler(load_decider(), model))
    server.serve_forever()


if __name__ == "__main__":
    main()
