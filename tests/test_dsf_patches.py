"""The dsf-python compatibility patches at the top of vigil-daemon.py.

The plugin ships one daemon for two DSF generations, and dsf-python 3.7 is a
substantial rewrite of 3.6: hand-written model properties became `model_prop`
descriptors and `BaseConnection.connect` was renamed to `_connect`. These tests stand
in for both library shapes so a rename cannot go unnoticed again — the connect patch in
particular failed silently on 3.7, leaving the recv(50) truncation it exists to fix.
"""

import copy
import importlib.util
import json
import os
import sys
import types
import typing
from enum import Enum
from unittest.mock import MagicMock

import pytest

DAEMON = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "dsf", "vigil-daemon.py")


class _BoardState(str, Enum):
    """dsf-python's enum, in both generations: no timedOut."""

    unknown = "unknown"
    flashing = "flashing"
    running = "running"


def _make_model_prop(name, enum_cls):
    """A property that rejects unknown enum values, as both generations do."""
    storage = "_" + name

    def getter(self):
        return getattr(self, storage, None)

    def setter(self, value):
        setattr(self, storage, enum_cls(value) if isinstance(value, str) else value)

    return property(getter, setter)


def _install_dsf(monkeypatch, connect_name):
    """Install a fake dsf package whose BaseConnection uses the given method name."""
    created = {}

    def module(name, **attrs):
        mod = types.ModuleType(name)
        mod.__path__ = []
        for key, value in attrs.items():
            setattr(mod, key, value)
        created[name] = mod
        return mod

    class Board:
        state = _make_model_prop("state", _BoardState)

    class NetworkInterfaceType(str, Enum):
        lan = "lan"
        wifi = "wifi"

    class NetworkInterface:
        type = _make_model_prop("type", NetworkInterfaceType)

    class AxisLetter(str, Enum):
        none = ""
        X = "X"

    class Axis:
        letter = _make_model_prop("letter", AxisLetter)

    class EndstopType(str, Enum):
        """Both generations: no motorStallEncoder (added to DSF 3.7), nor anything newer."""

        InputPin = "inputPin"
        Unknown = "unknown"

    class Endstop:
        type = _make_model_prop("type", EndstopType)

    class DriverMode(int, Enum):
        """An int-mixin enum, of which the object model has a handful."""

        constantOffTime = 0

    class HandledElsewhere(str, Enum):
        """An enum with its own _missing_ hook, which the patch must not override."""

        fallback = "fallback"

        @classmethod
        def _missing_(cls, value):
            return cls.fallback

    # The hook only touches enums the library itself defines
    for enum_cls in (EndstopType, DriverMode, HandledElsewhere):
        enum_cls.__module__ = "dsf.object_model.sensors.endstop"

    class BaseConnection:
        def __init__(self):
            self.timeout = 1
            self.input = ""
            self.id = None
            self.socket = None

    # The method the plugin has to find, under whichever name this generation uses
    setattr(BaseConnection, connect_name, lambda self, init_message, socket_file: None)

    class ServerInitMessage:
        PROTOCOL_VERSION = 12

        @classmethod
        def from_json(cls, data):
            instance = cls()
            instance.version = data["version"]
            instance.id = data["id"]
            return instance

        def is_compatible(self):
            return True

    class PluginManifest:
        def __init__(self):
            self._data = {}

    class ModelDictionary(dict):
        """3.7's dictionary: update_from_json(None) already means clear."""

        def __init__(self, null_deletes_keys=False):
            super().__init__()

        def update_from_json(self, data):
            if data is None:
                self.clear()
            else:
                self.update(data)
            return self

    class ModelCollection(list):
        def __init__(self, item_type=None):
            super().__init__()
            self.item_type = item_type

        def update_from_json(self, data):
            if not isinstance(data, list):
                raise Exception(f"Invalid JSON element type for model collection {type(data)}.")
            # 3.7 refuses None items unless the item type is Optional[...] (`_allow_none`)
            if self.item_type is not None and None in data and type(None) not in typing.get_args(self.item_type):
                raise TypeError(f"None is not allowed for collection of type {self.item_type}")
            self[:] = data
            return self

    if connect_name == "_connect":
        # 3.7 declares custom_info with model_prop, whose setter defers to the module-level
        # _set_model_prop -- which has no branch for None and raises TypeError.
        def _set_model_prop(instance, name, runtime_type, current_value, value):
            if isinstance(value, (dict, list)):
                current_value.update_from_json(value)
                return
            raise TypeError(f"{instance.__class__.__name__}.{name} must be of type {runtime_type}"
                            f" or a compatible JSON element to update from. Got {type(value).__name__}: {value}")

        utils = module("dsf.object_model.utils", _set_model_prop=_set_model_prop)

        def model_prop(name, model_type, default=None):
            storage = "_" + name
            runtime_type = typing.get_origin(model_type) or model_type

            def getter(self):
                value = getattr(self, storage, None)
                if value is None:
                    value = model_type(False) if default is None else copy.deepcopy(default)
                    setattr(self, storage, value)
                return value

            def setter(self, value):
                if isinstance(value, runtime_type):
                    setattr(self, storage, value)
                    return
                # Looked up on the module at call time, as the library does
                utils._set_model_prop(self, storage, model_type, getter(self), value)

            return property(getter, setter)

        def nullable_model_prop(name, model_type):
            storage = "_" + name

            def getter(self):
                return getattr(self, storage, None)

            def setter(self, value):
                setattr(self, storage, value)

            return property(getter, setter)

        utils.model_prop = model_prop
        utils.nullable_model_prop = nullable_model_prop

        class GCodeFileInfo:
            custom_info = model_prop("custom_info", ModelDictionary)
            # non-nullable as in 3.7.0.post1 (3.7.0b1 already has it nullable)
            file_name = model_prop("file_name", str, "")

        # The values DSF 3.7.1 made nullable, declared non-nullable as dsf-python 3.7 does
        class State:
            power_fail_script = model_prop("power_fail_script", str, "")

        class LedStrip:
            pass

        class KeepoutZoneCoordinates:
            pass

        class KeepoutZone:
            coords = model_prop("coords", ModelCollection[KeepoutZoneCoordinates],
                                ModelCollection(KeepoutZoneCoordinates))

        class ObjectModel:
            led_strips = model_prop("led_strips", ModelCollection[LedStrip], ModelCollection(LedStrip))

        module("dsf.object_model.led_strips")
        module("dsf.object_model.led_strips.led_strip", LedStrip=LedStrip)
        module("dsf.object_model.move.keepout_zone", KeepoutZone=KeepoutZone,
               KeepoutZoneCoordinates=KeepoutZoneCoordinates)
        object_model_extra = {"ObjectModel": ObjectModel}
    else:
        class GCodeFileInfo:
            """3.6: a getter-only property, which the deserializer skips."""

            def __init__(self):
                self._custom_info = {}

            @property
            def custom_info(self):
                return self._custom_info

        class State:
            """3.6: hand-written; the setter turns None into "None" and never raises."""

            def __init__(self):
                self._power_fail_script = ""

            @property
            def power_fail_script(self):
                return self._power_fail_script

            @power_fail_script.setter
            def power_fail_script(self, value):
                self._power_fail_script = str(value)

            unpatched_power_fail_script = power_fail_script

        object_model_extra = {}

    module("dsf")
    module("dsf.object_model", HttpEndpointType=Enum("HttpEndpointType", {"GET": "GET", "POST": "POST"}),
           MessageType=Enum("MessageType", {"Success": 0, "Warning": 1, "Error": 2}),
           LogLevel=Enum("LogLevel", {"Debug": "debug", "Info": "info", "Warn": "warn", "Off": "off"}),
           **object_model_extra)
    module("dsf.object_model.state")
    module("dsf.object_model.state.state", State=State)
    module("dsf.object_model.plugins")
    module("dsf.object_model.plugins.plugin_manifest", PluginManifest=PluginManifest)
    module("dsf.object_model.model_dictionary", ModelDictionary=ModelDictionary)
    module("dsf.object_model.model_collection", ModelCollection=ModelCollection)
    module("dsf.object_model.job")
    module("dsf.object_model.job.gcode_fileinfo", GCodeFileInfo=GCodeFileInfo)
    module("dsf.object_model.boards")
    module("dsf.object_model.boards.boards", Board=Board, BoardState=_BoardState)
    module("dsf.object_model.network")
    module("dsf.object_model.network.network_interface_type", NetworkInterfaceType=NetworkInterfaceType)
    module("dsf.object_model.network.network_interface", NetworkInterface=NetworkInterface,
           NetworkInterfaceType=NetworkInterfaceType)
    module("dsf.object_model.move")
    module("dsf.object_model.move.axis", Axis=Axis, AxisLetter=AxisLetter)
    module("dsf.object_model.sensors")
    module("dsf.object_model.sensors.endstop", Endstop=Endstop, EndstopType=EndstopType,
           DriverMode=DriverMode, HandledElsewhere=HandledElsewhere)
    module("dsf.connections", CommandConnection=MagicMock, SubscribeConnection=MagicMock,
           SubscriptionMode=MagicMock)
    module("dsf.connections.base_connection", BaseConnection=BaseConnection)
    module("dsf.connections.init_messages")
    module("dsf.connections.init_messages.server_init_message", ServerInitMessage=ServerInitMessage)
    module("dsf.connections.exceptions", IncompatibleVersionException=type("IVE", (Exception,), {}))
    module("dsf.http", HttpEndpointConnection=MagicMock,
           HttpResponseType=type("HttpResponseType", (), {"JSON": "JSON", "File": "File", "PlainText": "PlainText"}))

    for name, mod in created.items():
        monkeypatch.setitem(sys.modules, name, mod)

    spec = importlib.util.spec_from_file_location("vigil_daemon_patched", DAEMON)
    daemon = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(daemon)
    return daemon, BaseConnection, Board, NetworkInterface, Axis, GCodeFileInfo, Endstop


@pytest.fixture(params=["connect", "_connect"], ids=["dsf3.6", "dsf3.7"])
def dsf(request, monkeypatch):
    """Both library shapes: 3.6 names the method connect(), 3.7 _connect()."""
    daemon, base_connection, board, network_interface, axis, gcode_file_info, endstop = _install_dsf(
        monkeypatch, request.param
    )
    endstop_module = sys.modules["dsf.object_model.sensors.endstop"]
    return types.SimpleNamespace(
        daemon=daemon,
        connect_name=request.param,
        BaseConnection=base_connection,
        Board=board,
        NetworkInterface=network_interface,
        Axis=axis,
        GCodeFileInfo=gcode_file_info,
        Endstop=endstop,
        EndstopType=endstop_module.EndstopType,
        DriverMode=endstop_module.DriverMode,
        HandledElsewhere=endstop_module.HandledElsewhere,
        State=sys.modules["dsf.object_model.state.state"].State,
        ObjectModel=getattr(sys.modules["dsf.object_model"], "ObjectModel", None),
        KeepoutZone=getattr(sys.modules.get("dsf.object_model.move.keepout_zone"), "KeepoutZone", None),
    )


class _FakeSocket:
    """Answers a greeting far longer than the 50 bytes dsf-python reads."""

    def __init__(self, payload):
        self.payload = payload.encode()
        self.offset = 0

    def connect(self, _file):
        pass

    def settimeout(self, _timeout):
        pass

    def recv(self, size):
        chunk = self.payload[self.offset:self.offset + size]
        self.offset += len(chunk)
        return chunk


def test_connect_patch_lands_on_the_method_the_library_actually_calls(dsf, monkeypatch):
    # The whole point: on 3.7 the method is _connect, and writing only `connect`
    # would leave the truncating recv(50) in place with no error to show for it.
    patched = getattr(dsf.BaseConnection, dsf.connect_name)
    assert patched.__name__ == "_patched_connect"


def test_connect_reads_a_greeting_longer_than_fifty_bytes(dsf, monkeypatch):
    greeting = json.dumps({"version": 12, "id": "8f14e45f-ceea-467a-9d2d-fcf2d0e9e4b1"})
    assert len(greeting) > 50, "greeting must exceed the recv(50) dsf-python uses"

    sock = _FakeSocket(greeting + '{"trailing": true}')
    monkeypatch.setattr(dsf.daemon._socket, "socket", lambda *a, **k: sock)

    connection = dsf.BaseConnection()
    connection.send = lambda _message: None
    connection.receive_response = lambda: types.SimpleNamespace(success=True)

    getattr(connection, dsf.connect_name)(types.SimpleNamespace(mode="Command"), "/tmp/dsf.sock")

    assert connection.id == "8f14e45f-ceea-467a-9d2d-fcf2d0e9e4b1"
    # Bytes past the init message belong to the next read, not the bin
    assert connection.input == '{"trailing": true}'


def test_board_state_accepts_values_dsf_python_omits(dsf):
    board = dsf.Board()
    # Neither generation's enum has timedOut, and the unpatched setter raises
    # ValueError for it — which takes down the whole get_object_model() call.
    board.state = "timedOut"
    assert board.state == "timedOut"

    board.state = "running"
    assert board.state == "running"


def test_a_genuinely_unknown_board_state_falls_back(dsf):
    board = dsf.Board()
    board.state = "on fire"
    assert board.state == "unknown"


def test_unknown_network_interface_type_falls_back(dsf):
    interface = dsf.NetworkInterface()
    interface.type = "ethernet"
    assert interface.type in ("ethernet", "unknown")

    interface.type = "carrier-pigeon"
    assert interface.type == "unknown"


def test_uninitialised_axis_letter_falls_back(dsf):
    axis = dsf.Axis()
    axis.letter = "\x00"
    assert axis.letter == ""

    axis.letter = "X"
    assert axis.letter == "X"


def test_an_enum_value_dsf_python_lacks_is_kept_instead_of_aborting_the_model(dsf, caplog):
    endstop = dsf.Endstop()
    # Unpatched, EndstopType("<anything dsf-python lacks>") raised ValueError and the
    # very first get_object_model() took the daemon down (motorStallEncoder did, on a
    # DSF 3.7 printer; that one is a real member now, see the next test).
    with caplog.at_level("WARNING", logger="vigil"):
        endstop.type = "motorStallTelepathy"
        endstop.type = "motorStallTelepathy"

    assert endstop.type == "motorStallTelepathy"
    assert isinstance(endstop.type, dsf.EndstopType)
    # The same pseudo-member comes back on every lookup, and it is reported once
    assert dsf.EndstopType("motorStallTelepathy") is endstop.type
    assert [r.getMessage() for r in caplog.records] == [
        "dsf-python's EndstopType has no value 'motorStallTelepathy'; keeping it as-is"
    ]
    # ... as a warning for the DWC console, not on stderr (which DSF shows as an error)
    assert dsf.daemon._deferred_warnings.pending == [
        "dsf-python's EndstopType has no value 'motorStallTelepathy'; keeping it as-is"
    ]

    endstop.type = "inputPin"
    assert endstop.type is dsf.EndstopType.InputPin


def test_motor_stall_encoder_is_a_real_member_and_does_not_warn(dsf, caplog):
    # DSF 3.7 reports it on every printer with an encoder-monitored axis, so it is added
    # under its DuetAPI name rather than minted anew on every start.
    member = dsf.EndstopType.MotorStallEncoder
    assert member.name == "MotorStallEncoder"
    assert member.value == "motorStallEncoder"
    assert member == "motorStallEncoder"
    assert dsf.EndstopType("motorStallEncoder") is member
    assert dsf.EndstopType.__members__["MotorStallEncoder"] is member
    assert member in list(dsf.EndstopType)

    endstop = dsf.Endstop()
    with caplog.at_level("WARNING", logger="vigil"):
        endstop.type = "motorStallEncoder"
    assert endstop.type is member
    assert caplog.records == []
    assert dsf.daemon._deferred_warnings.pending == []

    # Existing members are untouched
    assert dsf.EndstopType("inputPin") is dsf.EndstopType.InputPin
    assert len(dsf.EndstopType) == 3


def test_registering_a_member_the_library_already_has_is_a_no_op(dsf):
    before = dict(dsf.EndstopType.__members__)
    dsf.daemon._add_enum_member(dsf.EndstopType, "InputPin", "somethingElse")
    assert dict(dsf.EndstopType.__members__) == before
    assert dsf.EndstopType.InputPin.value == "inputPin"


def test_the_enum_hook_covers_int_enums_and_still_rejects_garbage(dsf):
    assert dsf.DriverMode(7) == 7
    assert isinstance(dsf.DriverMode(7), dsf.DriverMode)

    with pytest.raises(ValueError):
        dsf.EndstopType(None)
    with pytest.raises(ValueError):
        dsf.EndstopType(["not", "a", "value"])


def test_the_enum_hook_leaves_an_existing_missing_hook_alone(dsf):
    assert dsf.HandledElsewhere("anything") is dsf.HandledElsewhere.fallback


def test_null_custom_info_clears_the_dictionary_instead_of_aborting_the_patch(dsf):
    if dsf.connect_name == "connect":
        # 3.6 never had the problem: custom_info is getter-only and the deserializer
        # skips it, so the patch must leave it alone.
        assert dsf.GCodeFileInfo.custom_info.fset is None
        return

    info = dsf.GCodeFileInfo()
    info.custom_info = {"slicer": "PrusaSlicer"}
    assert dict(info.custom_info) == {"slicer": "PrusaSlicer"}

    # DSF sends "customInfo": null in PATCH updates. Unpatched, 3.7 raised
    # "GCodeFileInfo._custom_info must be of type ModelDictionary ... Got NoneType"
    # here, and the daemon dropped the whole object-model patch.
    info.custom_info = None
    assert dict(info.custom_info) == {}


def test_a_genuinely_wrong_custom_info_value_still_raises(dsf):
    if dsf.connect_name == "connect":
        pytest.skip("3.6 has no custom_info setter")

    info = dsf.GCodeFileInfo()
    with pytest.raises(TypeError):
        info.custom_info = 42


def test_dsf_371_null_scalars_are_kept_instead_of_aborting_the_model(dsf):
    if dsf.connect_name == "connect":
        # 3.6 needs nothing: its hand-written setter takes None, so the patch must leave
        # the property alone.
        assert dsf.State.power_fail_script is dsf.State.unpatched_power_fail_script
        return

    # DSF 3.7.1 reports "powerFailScript": null without M911 (DuetSoftwareFramework
    # 35d31a58f). Unpatched, 3.7 raised "State._power_fail_script must be of type
    # <class 'str'> ... Got NoneType", and the daemon died at its first object model.
    state = dsf.State()
    state.power_fail_script = "M913 X0 Y0"
    state.power_fail_script = None
    assert state.power_fail_script is None
    state.power_fail_script = "M913 X0 Y0"
    assert state.power_fail_script == "M913 X0 Y0"

    info = dsf.GCodeFileInfo()
    info.file_name = "0:/gcodes/part.gcode"
    info.file_name = None
    assert info.file_name is None


def test_dsf_371_null_collection_items_are_kept_instead_of_aborting_the_model(dsf):
    if dsf.connect_name == "connect":
        pytest.skip("3.6's ModelCollection appends None items itself")

    # DSF 3.7.1 reports null items in ledStrips and move.keepout[].coords. Unpatched, 3.7
    # raised "None is not allowed for collection of type ...".
    model = dsf.ObjectModel()
    model.led_strips = [None, {"pin": "out1"}]
    assert list(model.led_strips) == [None, {"pin": "out1"}]

    zone = dsf.KeepoutZone()
    zone.coords = [None]
    assert list(zone.coords) == [None]


class _WarnsOnOldNames(type(Enum)):
    """Stands in for dsf-python 3.7.0.post1's DeprecatedAliasEnumType: the old names still work but warn."""

    def __getattribute__(cls, name):
        if name in ("Warning", "PlainText"):
            import warnings
            warnings.warn(f"{name} is deprecated", UserWarning, stacklevel=2)
        return super().__getattribute__(name)


def test_enum_member_takes_the_new_name_without_a_deprecation_warning(dsf):
    import warnings

    # dsf-python 3.7.0.post1: WARNING, with Warning as an alias that warns (a UserWarning on stderr is
    # an error line in DSF's console)
    class MessageType(int, Enum, metaclass=_WarnsOnOldNames):
        SUCCESS = 0
        WARNING = 1
        Warning = 1

    with warnings.catch_warnings():
        warnings.simplefilter("error")
        member = dsf.daemon._enum_member(MessageType, "WARNING", "Warning")
    assert member.name == "WARNING" and member.value == 1


def test_enum_member_falls_back_to_the_old_name(dsf):
    # 3.7.0b1 and 3.6: only the old names; the test stand-ins in conftest are not even enums
    class MessageType(int, Enum):
        Success = 0
        Warning = 1

    assert dsf.daemon._enum_member(MessageType, "WARNING", "Warning") is MessageType.Warning
    plain = type("HttpResponseType", (), {"PlainText": "PlainText"})
    assert dsf.daemon._enum_member(plain, "PLAIN_TEXT", "PlainText") == "PlainText"

