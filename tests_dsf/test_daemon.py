"""vigil-daemon.py and the tracker with the real dsf-python (see conftest.py)."""

import asyncio
import inspect
import json
import shutil
import socket
import tempfile
import threading

import pytest

from vigil_persistence import empty_state
from vigil_socket import read_json_object
from vigil_tracker import VigilTracker


# --- Connecting: the greeting patch must sit on the method the library calls ---------------------

@pytest.fixture
def fake_dcs():
    """A DCS stand-in on a Unix socket: sends a greeting longer than the 50 bytes dsf-python reads
    with recv(50) (JSON whitespace pads it), takes the client's init message, answers success."""
    from dsf.connections.init_messages.server_init_message import ServerInitMessage

    directory = tempfile.mkdtemp(prefix="vigil-", dir="/tmp")
    path = directory + "/dcs.sock"
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(path)
    server.listen(1)
    greeting = ('{"version":%d,%s"id":7}' % (ServerInitMessage.PROTOCOL_VERSION, " " * 64)).encode()
    assert len(greeting) > 50
    received = {}

    def serve():
        conn, _ = server.accept()
        with conn:
            conn.sendall(greeting)
            init, _ = read_json_object(conn.recv, 5)
            received["init"] = json.loads(init)
            conn.sendall(b'{"success":true}')
            conn.recv(1)  # until the client closes

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    yield path, received
    server.close()
    thread.join(5)
    shutil.rmtree(directory, ignore_errors=True)


@pytest.mark.parametrize("kind", ["command", "subscribe"])
def test_connect_reads_a_greeting_longer_than_50_bytes(daemon, fake_dcs, kind):
    # 3.6 calls BaseConnection.connect, 3.7 renamed it to _connect: unpatched, either one reads the
    # greeting with recv(50) and fails with "JSONDecodeError: Unterminated string"
    from dsf.connections import CommandConnection, SubscribeConnection, SubscriptionMode

    path, received = fake_dcs
    conn = CommandConnection() if kind == "command" else SubscribeConnection(SubscriptionMode.PATCH)
    conn.connect(path)
    try:
        assert conn.id == 7
        assert received["init"]["mode"] == ("Command" if kind == "command" else "Subscribe")
    finally:
        conn.close()


# --- The object model DSF 3.7.1 sends, through the patches and the tracker ------------------------

MODEL = {
    "boards": [
        {"canAddress": 0, "name": "Duet 3 MB6HC", "firmwareVersion": "3.7.1", "mcuTemp": {"current": 40.5},
         "vIn": {"current": 24.1}, "v12": {"current": 12.05}},
        {"canAddress": 20, "name": "Duet 3 Toolboard 1LC", "state": "running", "mcuTemp": {"current": 35.0},
         "vIn": {"current": 24.0}},
    ],
    "heat": {"heaters": [{"current": 60.0, "active": 60.0, "state": "active", "avgPwm": 0.97}]},
    # DSF 3.7.1 (35d31a58f) nulls: job.file.fileName, state.powerFailScript, ledStrips items,
    # move.keepout[].coords items
    "job": {"duration": None, "file": {"fileName": None}},
    "ledStrips": [None],
    "move": {"axes": [{"letter": "X", "machinePosition": 0.0, "homed": True},
                      {"letter": "\x00", "machinePosition": 0.0, "homed": False}],
             "keepout": [{"active": False, "coords": [None]}]},
    "network": {"interfaces": [{"type": "ethernet", "actualIP": "10.0.0.2"}]},
    "sbc": {"cpu": {"avgLoad": 0.2, "temperature": 48.0}, "memory": {"available": 500000000}},
    "sensors": {"endstops": [{"type": "motorStallEncoder"}]},
    "state": {"status": "idle", "upTime": 500, "powerFailScript": None},
}


def _value(member):
    return getattr(member, "value", member)


def test_object_model_and_tracker(daemon):
    from dsf.object_model import ObjectModel

    model = ObjectModel.from_json(json.loads(json.dumps(MODEL)))
    tracker = VigilTracker(empty_state())
    tracker.update(model)
    model.update_from_json({"boards": [{"v12": {"current": 11.9}}, {"state": "timedOut"}]})
    tracker.update(model)

    # Values the libraries lack or refuse (BoardState.timedOut, EndstopType.motorStallEncoder,
    # NetworkInterfaceType.ethernet on 3.6, the nulls on 3.7) did not drop the model
    assert _value(model.boards[1].state) == "timedOut"
    assert _value(model.sensors.endstops[0].type) == "motorStallEncoder"
    assert _value(model.network.interfaces[0].type) == "ethernet"
    assert _value(model.state.status) == "idle"

    # "v12" lands in v_12 (camel_to_snake splits digits off), and the tracker reads it there
    vitals = tracker.data["vitals"]
    assert (vitals["v12_min"], vitals["v12_max"]) == (pytest.approx(11.9), pytest.approx(12.05))
    assert (vitals["vin_min"], vitals["vin_max"]) == (pytest.approx(24.1), pytest.approx(24.1))


# --- Calls into dsf-python: real signatures, enum members that do not warn -------------------------

class _Checked:
    """Records the calls made on it; each must bind to the real dsf-python method's signature."""

    def __init__(self, real_cls, returns=None):
        self._real_cls = real_cls
        self._returns = returns or {}
        self.calls = []

    def __getattr__(self, name):
        signature = inspect.signature(getattr(self._real_cls, name))

        def call(*args, **kwargs):
            signature.bind(self, *args, **kwargs)
            self.calls.append((name, args))
            return self._returns.get(name)

        return call


def test_warnings_reach_dsf_as_warning_messages(daemon):
    from dsf.connections import CommandConnection
    from dsf.object_model import LogLevel, MessageType

    cmd = _Checked(CommandConnection)
    handler = next(h for h in daemon.logger.handlers if isinstance(h, daemon._DeferredWarnings))
    # Only this warning: the model test may have queued the enum hook's (3.6.0 and 3.7.0b1 lack
    # AxisLetter '\x00')
    queued, handler.pending = handler.pending, ["test warning"]
    try:
        handler.send_to(cmd)
        # An old enum name would raise here (conftest) and send_to would fall back to stderr instead
        assert handler.pending == []
    finally:
        handler.pending = queued
    (name, (message_type, text, output, level)), = cmd.calls
    assert name == "write_message" and text == "[Vigil]: test warning" and output is True
    assert isinstance(message_type, MessageType) and message_type.value == 1
    assert isinstance(level, LogLevel) and level.value == "warn"


def test_endpoints_and_plugin_data(daemon):
    from dsf.connections import CommandConnection
    from dsf.http import HttpEndpointUnixSocket
    from dsf.object_model import HttpEndpointType

    endpoint = _Checked(HttpEndpointUnixSocket)
    cmd = _Checked(CommandConnection, {"add_http_endpoint": endpoint})
    tracker = VigilTracker(empty_state())

    registered = daemon.register_endpoints(cmd, tracker)
    daemon.update_plugin_data(cmd, tracker)

    assert len(registered) == len(daemon.ENDPOINTS)
    added = {(t.value, path) for name, (t, namespace, path) in cmd.calls if name == "add_http_endpoint"}
    assert added == set(daemon.ENDPOINTS)
    assert all(isinstance(t, HttpEndpointType) for name, (t, *_) in cmd.calls if name == "add_http_endpoint")
    assert [name for name, _ in endpoint.calls] == ["set_endpoint_handler"] * len(daemon.ENDPOINTS)
    assert any(name == "set_plugin_data" for name, _ in cmd.calls)


@pytest.mark.parametrize("response,expected", [
    ({"body": "{}"}, "json"),
    ({"responseType": "file", "body": "/opt/dsf/sd/sys/vigil/export.json"}, "file"),
    ({"contentType": "text/csv", "body": "a,b"}, "plainText"),
])
def test_http_responses(daemon, response, expected):
    from dsf.http import HttpEndpointConnection, HttpResponseType, ReceivedHttpRequest

    for method in ("read_request", "send_response"):
        assert inspect.iscoroutinefunction(getattr(HttpEndpointConnection, method)), method
    send_response = inspect.signature(HttpEndpointConnection.send_response)
    # The keys DSF 3.6 sends; dsf-python 3.6 refuses the ones 3.7 adds (CLAUDE.md §5)
    request = ReceivedHttpRequest.from_json(
        {"sessionId": 5, "queries": {}, "headers": {}, "contentType": "", "body": ""})
    sent = []

    class Conn:
        async def read_request(self):
            return request

        async def send_response(self, *args):
            send_response.bind(self, *args)
            sent.append(args)

    handler = daemon._make_async_handler(None, lambda tracker, body, queries: response)
    asyncio.run(handler(Conn()))

    # An old enum name would raise here (conftest) and the handler would answer 500
    (status, body, response_type), = sent
    assert status == 200 and body == response["body"]
    assert isinstance(response_type, HttpResponseType) and response_type.value == expected
