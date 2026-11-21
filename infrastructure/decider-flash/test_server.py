import json
import threading
from http.server import ThreadingHTTPServer
from urllib.request import Request, urlopen

import pytest
from server import make_handler, to_request, to_systemone


class FakeDecider:
    def __init__(self):
        self.requests = []

    def decide(self, request):
        self.requests.append(request)
        return {"answers": {key: {"noul": 0.91} for key in request["questions"]}}


@pytest.fixture
def served():
    decider = FakeDecider()
    server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(decider, "flash"))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_address[1]}", decider
    server.shutdown()


def _post(base, payload):
    request = Request(f"{base}/v1/systemone", data=json.dumps(payload).encode(),
                      headers={"Content-Type": "application/json"}, method="POST")
    with urlopen(request, timeout=5) as response:
        return json.loads(response.read())


def test_systemone_round_trip_matches_the_planner_contract(served):
    base, decider = served
    body = _post(base, {
        "model": "flash", "state": {"request": "Show telemetry"}, "keep_alive": -1,
        "questions": {"get_telemetry": {"type": "noul", "instructions": "Telemetry?"}},
    })
    assert body["answers"] == {"get_telemetry": {"type": "noul", "noul": 0.91}}
    assert decider.requests[0]["state"] == '{"request": "Show telemetry"}'


@pytest.mark.parametrize(
    "payload",
    [{}, {"state": "x", "questions": {"a": {"type": "choice", "instructions": "?"}}}],
)
def test_unsupported_requests_are_rejected(payload):
    with pytest.raises(ValueError):
        to_request(payload)


def test_answers_out_of_range_are_rejected():
    with pytest.raises(ValueError):
        to_systemone({"answers": {"a": {"noul": 1.4}}}, ["a"])


def test_object_style_answers_are_read():
    class Answer:
        noul = 0.25

    class Result:
        answers = {"a": Answer()}

    assert to_systemone(Result(), ["a"]) == {"answers": {"a": {"type": "noul", "noul": 0.25}}}
