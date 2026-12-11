#!/usr/bin/env python3
"""Vigil — DSF SBC daemon for machine monitoring.

Connects to DSF, subscribes to the object model for real-time tracking,
registers HTTP endpoints for the DWC frontend, and persists data with
crash-safe atomic writes.
"""

import json
import logging
import os
import signal
import sys
import time
import traceback

# --------------------------------------------------------------------------------
# dsf-python compatibility patches.
#
# The plugin ships one daemon for two DSF generations (the DWC 3.6 package carries
# sbcDsfVersion 3.6, the 3.7 package 3.7), and dsf-python 3.7 is a substantial rewrite:
# hand-written properties became `model_prop` descriptors and `BaseConnection.connect`
# was renamed to `_connect`. Every patch below therefore states which generations it is
# for, targets whichever spelling the installed library actually has, and swallows any
# failure -- an unpatchable library must not stop the daemon from starting, since most
# of these guard against inputs that may never occur.
#
# Verified against dsf-python v3.6-dev and v3.7-dev (3.7.0-beta.1) on 2026-09-10.
# --------------------------------------------------------------------------------


def _patch_property_setter(cls, name, setter):
    """Replace the setter of a model property, keeping its getter.

    Works on both generations: 3.6 hand-writes these as `property` objects and 3.7
    generates them with `model_prop`, but both end up as a `property` on the class and
    both store the value in `_<name>`.
    """
    prop = getattr(cls, name, None)
    if not isinstance(prop, property):
        return False
    setattr(cls, name, prop.setter(setter))
    return True


# dsf-python 3.6 only: PluginManifest.__init__ creates _data as a plain dict, which the
# deserializer skips, so plugin.data is always empty. 3.7 declares it as a
# `model_prop('data', ModelDictionary, ...)` and needs no help; re-seeding _data there
# is a no-op of the same shape.
try:
    from dsf.object_model.plugins.plugin_manifest import PluginManifest as _PM
    from dsf.object_model.model_dictionary import ModelDictionary as _MD

    _original_pm_init = _PM.__init__

    def _patched_pm_init(self):
        _original_pm_init(self)
        self._data = _MD(False)

    _PM.__init__ = _patched_pm_init
except Exception:
    pass

# dsf-python 3.7 only: GCodeFileInfo.custom_info (like ObjectModel.globals and
# PluginManifest.data) is a non-nullable `model_prop` over a ModelDictionary, and the
# setter's helper `_set_model_prop` has no branch for None. DSF does send
# `"customInfo": null` in PATCH updates, which raises
# "GCodeFileInfo._custom_info must be of type ModelDictionary ... Got NoneType" and
# aborts update_from_json() for the whole patch. ModelDictionary.update_from_json(None)
# already means "clear", so route a None aimed at a dictionary (or collection) there.
# 3.6 hand-writes custom_info as a getter-only property the deserializer skips, and has
# no `_set_model_prop` to patch.
try:
    import dsf.object_model.utils as _om_utils
    from dsf.object_model.model_collection import ModelCollection as _ModelCollection
    from dsf.object_model.model_dictionary import ModelDictionary as _ModelDictionary

    _original_set_model_prop = _om_utils._set_model_prop

    def _patched_set_model_prop(instance, name, runtime_type, current_value, value):
        if value is None:
            if isinstance(current_value, _ModelDictionary):
                current_value.update_from_json(None)
                return
            if isinstance(current_value, _ModelCollection):
                current_value.update_from_json([])
                return
        return _original_set_model_prop(instance, name, runtime_type, current_value, value)

    # model_prop's setter looks `_set_model_prop` up in the utils module at call time
    _om_utils._set_model_prop = _patched_set_model_prop
except Exception:
    pass

# dsf-python 3.7 only: DSF 3.7.1 made four values nullable "as reported by RRF"
# (DuetSoftwareFramework 35d31a58f): state.powerFailScript (null without M911),
# job.file.fileName, the items of ledStrips and the items of move.keepout[].coords.
# dsf-python 3.7 declares them non-nullable, and the TypeError takes down the whole
# get_object_model(): on a CHX 350 with DSF 3.7.1 the daemon ended at its first model and
# DSF restarted it every few seconds (2026-12-11). Declare them as DuetAPI declares them now.
# 3.6 needs nothing: its hand-written setters and its ModelCollection take None
# (powerFailScript becomes "None"), and it has no model_prop, so the first import fails there.
# Verified 2026-12-11: dsf-python 3.7.0b1 refuses three of the values (fileName is nullable
# there), 3.7.0.post1 and v3.7-dev @ 9fbeb14 all four; v3.6-dev @ 23308a2 takes all four.
try:
    from typing import Optional as _Optional

    from dsf.object_model.utils import model_prop as _model_prop
    from dsf.object_model.utils import nullable_model_prop as _nullable_model_prop
    from dsf.object_model import ObjectModel as _ObjectModel
    from dsf.object_model.job.gcode_fileinfo import GCodeFileInfo as _GCodeFileInfo
    from dsf.object_model.led_strips.led_strip import LedStrip as _LedStrip
    from dsf.object_model.model_collection import ModelCollection as _NullableItemsCollection
    from dsf.object_model.move.keepout_zone import KeepoutZone as _KeepoutZone
    from dsf.object_model.move.keepout_zone import KeepoutZoneCoordinates as _KeepoutZoneCoordinates
    from dsf.object_model.state.state import State as _State

    _State.power_fail_script = _nullable_model_prop("power_fail_script", str)
    _GCodeFileInfo.file_name = _nullable_model_prop("file_name", str)
    # An Optional[...] item type is what lets a ModelCollection hold None
    _ObjectModel.led_strips = _model_prop(
        "led_strips",
        _NullableItemsCollection[_Optional[_LedStrip]],
        _NullableItemsCollection(_Optional[_LedStrip]),
    )
    _KeepoutZone.coords = _model_prop(
        "coords",
        _NullableItemsCollection[_Optional[_KeepoutZoneCoordinates]],
        _NullableItemsCollection(_Optional[_KeepoutZoneCoordinates]),
    )
except Exception:
    pass

# Both generations: the BoardState enum is missing values DSF reports (e.g. timedOut).
# Assigning one raises ValueError from the property setter, which takes down the whole
# get_object_model() call rather than just that board.
try:
    import dsf.object_model.boards.boards as _boards_mod
    from dsf.object_model.boards.boards import Board as _Board
    from enum import Enum

    class _PatchedBoardState(str, Enum):
        unknown = "unknown"
        flashing = "flashing"
        flashFailed = "flashFailed"
        resetting = "resetting"
        running = "running"
        timedOut = "timedOut"

    _boards_mod.BoardState = _PatchedBoardState

    def _safe_state_setter(self, value):
        try:
            if value is None or isinstance(value, _PatchedBoardState):
                self._state = value
            elif isinstance(value, str):
                self._state = _PatchedBoardState(value)
            else:
                raise TypeError(f"invalid type for Board.state: {type(value)}")
        except (ValueError, KeyError):
            self._state = _PatchedBoardState.unknown

    _patch_property_setter(_Board, "state", _safe_state_setter)
except Exception:
    pass

# dsf-python 3.6 only: NetworkInterfaceType is missing 'ethernet', which DSF 3.6.3-rc.1
# reports; the setter raises ValueError on unknown strings and crashes the whole
# get_object_model() call. 3.7 has the value, but the safe setter still guards against
# the next one nobody has seen yet.
try:
    import dsf.object_model.network.network_interface_type as _nit_mod
    import dsf.object_model.network.network_interface as _ni_mod
    from dsf.object_model.network.network_interface import NetworkInterface as _NetworkInterface
    from enum import Enum

    class _PatchedNetworkInterfaceType(str, Enum):
        lan = "lan"
        wifi = "wifi"
        ethernet = "ethernet"
        unknown = "unknown"

    _nit_mod.NetworkInterfaceType = _PatchedNetworkInterfaceType
    _ni_mod.NetworkInterfaceType = _PatchedNetworkInterfaceType

    def _safe_type_setter(self, value):
        try:
            if value is None or value == "":
                self._type = _PatchedNetworkInterfaceType.wifi
            elif isinstance(value, _PatchedNetworkInterfaceType):
                self._type = value
            elif isinstance(value, str):
                self._type = _PatchedNetworkInterfaceType(value)
            else:
                self._type = _PatchedNetworkInterfaceType.unknown
        except (ValueError, KeyError):
            self._type = _PatchedNetworkInterfaceType.unknown

    _patch_property_setter(_NetworkInterface, "type", _safe_type_setter)
except Exception:
    pass

# Both generations: Axis.letter crashes on invalid values (e.g. '\x00' from
# uninitialized axes when the plugin loads before firmware has configured them).
try:
    from dsf.object_model.move.axis import Axis as _Axis, AxisLetter as _AxisLetter

    def _safe_letter_setter(self, value):
        try:
            if value is None:
                self._letter = _AxisLetter.none
            elif isinstance(value, _AxisLetter):
                self._letter = value
            elif isinstance(value, str):
                self._letter = _AxisLetter(value)
            else:
                self._letter = _AxisLetter.none
        except (ValueError, KeyError):
            self._letter = _AxisLetter.none

    _patch_property_setter(_Axis, "letter", _safe_letter_setter)
except Exception:
    pass

# Both generations: DSF grows its enums faster than dsf-python follows. BoardState.timedOut
# and NetworkInterfaceType.ethernet above were the first two; EndstopType.motorStallEncoder
# (added to DSF 3.7, reported from a DSF 3.7 printer on 2026-09-16, missing from both
# dsf-python branches) took the daemon down at the very first get_object_model(). Every
# model enum is a plain `Enum` whose lookup -- `EndstopType("motorStallEncoder")` -- raises
# ValueError, and that lookup is exactly what both generations' setters do (3.6 hand-written,
# 3.7 via `_set_model_prop`), so one unknown string in one sub-object aborts the whole
# object-model update. Instead of chasing each value, give every enum under dsf.object_model
# a `_missing_` hook that mints a pseudo-member carrying the raw value (the mechanism
# `enum.Flag` uses for composite values): the value survives unchanged, `str`/`int` mixin
# comparisons keep working, and each new value is warned about once (a DWC console warning,
# see the logging setup below) so it can be reported upstream.
#
# Values DSF is known to report already are registered as real named members instead
# (_KNOWN_ENUM_ADDITIONS), so they neither warn nor depend on the hook.
try:
    import importlib as _importlib
    import pkgutil as _pkgutil
    from enum import Enum as _Enum

    import dsf.object_model as _om_pkg

    _seen_unknown_enum_values = set()

    def _mint_pseudo_member(cls, value):
        if isinstance(value, bool) or not isinstance(value, (str, int, float)):
            return None  # let Enum raise its usual ValueError
        cache = getattr(cls, "_value2member_map_", None)
        if cache is not None and value in cache:
            return cache[value]
        member_type = getattr(cls, "_member_type_", object)
        member = object.__new__(cls) if member_type is object else member_type.__new__(cls, value)
        member._name_ = str(value)
        member._value_ = value
        if cache is not None:
            member = cache.setdefault(value, member)
        if (cls.__name__, value) not in _seen_unknown_enum_values:
            _seen_unknown_enum_values.add((cls.__name__, value))
            logging.getLogger("vigil").warning(
                "dsf-python's %s has no value %r; keeping it as-is", cls.__name__, value
            )
        return member

    def _is_dsf_enum(obj):
        return (
            isinstance(obj, type)
            and issubclass(obj, _Enum)
            and getattr(obj, "__module__", "").startswith("dsf.")
            and "_missing_" not in vars(obj)
        )

    # Import every object-model module so its enums exist, then hook whatever is loaded
    # (a module that fails to import just keeps its own enums unhooked).
    for _info in _pkgutil.walk_packages(getattr(_om_pkg, "__path__", []), _om_pkg.__name__ + "."):
        try:
            _importlib.import_module(_info.name)
        except Exception:
            pass
    _dsf_enums = {}
    for _mod_name, _mod in list(sys.modules.items()):
        if not _mod_name.startswith("dsf.object_model") or _mod is None:
            continue
        for _obj in list(vars(_mod).values()):
            if _is_dsf_enum(_obj):
                _obj._missing_ = classmethod(_mint_pseudo_member)
                _dsf_enums[_obj.__name__] = _obj

    # Both generations: values DSF reports today that neither dsf-python branch has yet,
    # added as real members under their DuetAPI names. Drop an entry once upstream
    # dsf-python carries it (the registration is skipped when the name already exists).
    #   EndstopType.MotorStallEncoder -- "encoder position error stops all the drives when
    #   triggered", DuetSoftwareFramework v3.7-dev @ 46886f5; dsf-python v3.6-dev @ 23308a2
    #   and v3.7-dev @ b1af5bb both lack it (checked 2026-09-16).
    _KNOWN_ENUM_ADDITIONS = {
        "EndstopType": (("MotorStallEncoder", "motorStallEncoder"),),
    }

    def _add_enum_member(cls, name, value):
        if name in cls.__members__:
            return
        cache = getattr(cls, "_value2member_map_", None)
        member = cache.get(value) if cache is not None else None
        if member is None:
            member_type = getattr(cls, "_member_type_", object)
            member = object.__new__(cls) if member_type is object else member_type.__new__(cls, value)
            member._value_ = value
        member._name_ = name
        # The class attribute first: EnumType.__setattr__ refuses names already in _member_map_
        setattr(cls, name, member)
        cls._member_map_[name] = member
        cls._member_names_.append(name)
        if cache is not None:
            cache[value] = member

    for _enum_name, _additions in _KNOWN_ENUM_ADDITIONS.items():
        if _enum_name in _dsf_enums:
            for _member_name, _member_value in _additions:
                _add_enum_member(_dsf_enums[_enum_name], _member_name, _member_value)
except Exception:
    pass

# Both generations: the server init message is read with a fixed-size
# self.socket.recv(50). DSF sends a greeting longer than 50 bytes (e.g. one carrying a
# GUID id), so the JSON is truncated mid-string and json.loads raises
# "JSONDecodeError: Unterminated string". Read until a complete JSON object has arrived
# instead, keeping any trailing bytes for the next read.
#
# dsf-python 3.7 renamed this method from `connect` to `_connect` (CommandConnection and
# SubscribeConnection now call `super()._connect(...)`), so patch whichever names the
# installed class actually has -- writing only the 3.6 name would leave 3.7 running the
# unpatched recv(50).
try:
    import socket as _socket
    from dsf.connections.base_connection import BaseConnection as _BaseConnection
    from dsf.connections.init_messages.server_init_message import (
        ServerInitMessage as _ServerInitMessage,
    )
    from dsf.connections.exceptions import (
        IncompatibleVersionException as _IncompatibleVersionException,
    )

    from vigil_socket import read_json_object as _read_json_object

    def _patched_connect(self, init_message, socket_file):
        self.socket = _socket.socket(_socket.AF_UNIX, _socket.SOCK_STREAM)
        self.socket.connect(socket_file)
        self.socket.settimeout(self.timeout if self.timeout > 0 else None)

        json_string, leftover = _read_json_object(self.socket.recv, self.timeout)
        # Preserve any bytes received past the init message for later reads.
        self.input = leftover

        server_init_msg = _ServerInitMessage.from_json(json.loads(json_string))
        if not server_init_msg.is_compatible():
            raise _IncompatibleVersionException(
                f"Incompatible API version (need {server_init_msg.PROTOCOL_VERSION}, "
                f"got {server_init_msg.version})"
            )
        self.id = server_init_msg.id
        self.send(init_message)

        response = self.receive_response()
        if not getattr(response, "success", True):
            raise Exception(
                f"Could not set connection type {init_message.mode} "
                f"({response.error_type}: {response.error_message})"
            )

    for _name in ("connect", "_connect"):
        if hasattr(_BaseConnection, _name):
            setattr(_BaseConnection, _name, _patched_connect)
except Exception:
    pass

from dsf.connections import CommandConnection, SubscribeConnection, SubscriptionMode
from dsf.object_model import HttpEndpointType, LogLevel, MessageType
from dsf.http import HttpEndpointConnection, HttpResponseType


# [both] dsf-python 3.7.0.post1 (PyPI and git tag 3.7.0.post1, 2026-10-08; what the unpinned
# sbcPythonDependencies install anywhere but the CHX 350 image) renamed the enum members
# (MessageType.Warning -> WARNING, HttpResponseType.PlainText -> PLAIN_TEXT) and kept the old names
# as aliases that warn on access: dsf.utils.DeprecatedWarning, a UserWarning, which Python prints on
# stderr and DSF shows as "Error: [Vigil]: ..." in the console. 3.7.0b1 and v3.6-dev have only the
# old names. So take the new name from __members__ (which never warns), else the old one. Verified
# against dsf-python v3.6-dev @ 23308a2, 3.7.0b1 and 3.7.0.post1 on 2026-12-11.
def _enum_member(enum_cls, new_name, old_name):
    members = getattr(enum_cls, "__members__", {})
    return members[new_name] if new_name in members else getattr(enum_cls, old_name)

from vigil_tracker import VigilTracker
from vigil_persistence import load_data, ensure_data_dir, SAVE_INTERVAL_S
from vigil_api import ENDPOINTS, json_response, error_response

PLUGIN_ID = "Vigil"
API_NAMESPACE = "Vigil"


# Both generations: DSF redirects the daemon's stdout to "success" and its stderr to
# "error" console messages (sbcOutputRedirected), and those are the only two kinds it can
# make of them -- a warning written to stderr shows up in DWC as "Error: [Vigil]: ...".
# So only errors go to stderr. Warnings wait here until the command connection is up and
# then reach the console through write_message() as what they are; the main loop hands
# them over right after every object-model update, where most of them arise (the enum
# hook above). Anything DSF refuses falls back to stderr rather than getting lost.
class _StderrHandler(logging.StreamHandler):
    """Writes to whatever sys.stderr is at the time (as logging.lastResort does)."""

    def __init__(self):
        logging.Handler.__init__(self)

    @property
    def stream(self):
        return sys.stderr


class _DeferredWarnings(logging.Handler):
    def __init__(self):
        super().__init__(logging.WARNING)
        self.pending = []

    def emit(self, record):
        if record.levelno < logging.ERROR:
            self.pending.append(self.format(record))

    def send_to(self, cmd):
        while self.pending:
            text = self.pending[0]
            try:
                cmd.write_message(_enum_member(MessageType, "WARNING", "Warning"), "[%s]: %s" % (PLUGIN_ID, text),
                                  True, _enum_member(LogLevel, "WARN", "Warn"))
            except Exception:
                sys.stderr.write(text + "\n")
                sys.stderr.flush()
            del self.pending[0]


logger = logging.getLogger("vigil")
logger.setLevel(logging.WARNING)
for _handler in list(logger.handlers):
    if getattr(_handler, "_vigil_owned", False):
        logger.removeHandler(_handler)
_stderr_handler = _StderrHandler()
_stderr_handler.setLevel(logging.ERROR)
_deferred_warnings = _DeferredWarnings()
for _handler in (_stderr_handler, _deferred_warnings):
    _handler.setFormatter(logging.Formatter("%(message)s"))
    _handler._vigil_owned = True
    logger.addHandler(_handler)

# DSF may launch the plugin before duetcontrolserver accepts connections
# (e.g. on boot or right after a plugin upgrade). Retry instead of exiting,
# which would leave the plugin stopped ("partially started" in DWC).
CONNECT_ATTEMPTS = 15
CONNECT_RETRY_DELAY_S = 2.0

# Global tracker for signal handler access
_tracker = None
_shutdown = False


def _signal_handler(signum, frame):
    """Handle SIGTERM/SIGINT: save data and exit."""
    global _shutdown
    _shutdown = True
    logger.debug("Signal %d received, shutting down...", signum)


def connect_with_retry(connection, description, attempts=CONNECT_ATTEMPTS,
                       delay=CONNECT_RETRY_DELAY_S):
    """Connect to DCS, retrying while the socket is not available yet.

    Returns True once connected, False if shutdown was requested while waiting.
    Raises the last error if all attempts fail.
    """
    last_error = None
    for attempt in range(1, attempts + 1):
        if _shutdown:
            return False
        try:
            connection.connect()
            if attempt > 1:
                logger.warning("%s connected after %d attempts", description, attempt)
            return True
        except Exception as exc:
            last_error = exc
            logger.warning(
                "%s connection attempt %d/%d failed: %s",
                description, attempt, attempts, exc,
            )
            if attempt < attempts:
                time.sleep(delay)

    raise RuntimeError(
        f"{description} connection failed after {attempts} attempts: {last_error}"
    )


def set_plugin_data(cmd, key, value):
    """Set a key in the plugin's Object Model data."""
    try:
        cmd.set_plugin_data(PLUGIN_ID, key, json.dumps(value) if not isinstance(value, str) else value)
    except Exception as e:
        logger.debug("Failed to set plugin data %s: %s", key, e)


def update_plugin_data(cmd, tracker):
    """Push summary data to the DSF Object Model for frontend visibility."""
    summary = tracker.get_plugin_data_summary()
    for key, value in summary.items():
        set_plugin_data(cmd, key, str(value) if not isinstance(value, str) else value)


# --- HTTP endpoint handler factory ---

def _has_session(request):
    """Whether DSF matched the request to a logged-in session.

    [both] DuetWebServer does not authorize plugin endpoints: CustomEndpointMiddleware
    forwards every request, anonymous or not, and only reports the session the
    ``X-Session-Key`` header resolves to, ``-1`` when the header is missing or the key
    unknown/expired. DSF registers sessions with IDs > 0 only. Enforcing it is up to the
    plugin. Every session DSF issues is read-write (``/machine/connect``, ``rr_connect``
    and the no-password ticket all pass ``readWrite: true``), so GET and POST need the
    same check. Verified DSF v3.6-dev @ 1205984, v3.7-dev @ 9001d77 (``SessionStorage``,
    ``CustomEndpointMiddleware``) and dsf-python v3.6-dev @ 23308a2, v3.7-dev @ b1af5bb
    (``ReceivedHttpRequest.session_id``), 2026-09-27.
    """
    session_id = getattr(request, "session_id", -1)
    return isinstance(session_id, int) and session_id > 0


def _make_async_handler(tracker, handler_func):
    """Create an async HTTP handler for a dsf-python endpoint."""
    async def _handler(http_conn):
        request = await http_conn.read_request()
        if not _has_session(request):
            await http_conn.send_response(
                401,
                json.dumps({"error": "Not logged in: X-Session-Key missing or expired"}),
                HttpResponseType.JSON,
            )
            return
        try:
            queries = getattr(request, "queries", {}) or {}
            body = getattr(request, "body", "") or ""
            response = handler_func(tracker, body, queries)

            content_type = response.get("contentType", "application/json")
            resp_type_str = response.get("responseType", "")

            if resp_type_str == "file":
                resp_type = _enum_member(HttpResponseType, "FILE", "File")
            elif content_type == "application/json":
                resp_type = HttpResponseType.JSON
            else:
                resp_type = _enum_member(HttpResponseType, "PLAIN_TEXT", "PlainText")

            await http_conn.send_response(
                response.get("status", 200),
                response.get("body", ""),
                resp_type,
            )
        except Exception:
            logger.error("Handler error: %s", traceback.format_exc())
            await http_conn.send_response(
                500,
                json.dumps({"error": "Internal server error"}),
                HttpResponseType.JSON,
            )
    return _handler


def register_endpoints(cmd, tracker):
    """Register all HTTP endpoints with DSF."""
    registered = []
    for (method, path), handler_func in ENDPOINTS.items():
        http_type = HttpEndpointType.GET if method == "GET" else HttpEndpointType.POST
        try:
            endpoint = cmd.add_http_endpoint(http_type, API_NAMESPACE, path)
            endpoint.set_endpoint_handler(_make_async_handler(tracker, handler_func))
            registered.append(endpoint)
            logger.debug("Registered: %s /%s/%s", method, API_NAMESPACE, path)
        except Exception as exc:
            logger.error("Failed to register %s %s: %s", method, path, exc)
    return registered


def main():
    global _tracker, _shutdown

    # Signal handlers
    signal.signal(signal.SIGTERM, _signal_handler)
    signal.signal(signal.SIGINT, _signal_handler)

    # Ensure data directory exists
    ensure_data_dir()

    # Load persisted data (with recovery)
    data = load_data()
    tracker = VigilTracker(data)
    _tracker = tracker

    # CommandConnection for HTTP endpoints + plugin data
    cmd = CommandConnection()
    if not connect_with_retry(cmd, "CommandConnection"):
        return
    _deferred_warnings.send_to(cmd)

    endpoints = []
    sub = None

    try:
        # Register HTTP endpoints
        endpoints = register_endpoints(cmd, tracker)
        logger.debug("Registered %d HTTP endpoints", len(endpoints))

        # Push initial plugin data
        update_plugin_data(cmd, tracker)

        # SubscribeConnection for Object Model updates
        sub = SubscribeConnection(SubscriptionMode.PATCH)
        if not connect_with_retry(sub, "SubscribeConnection"):
            return

        # First call: receive the complete object model
        object_model = sub.get_object_model()
        tracker.update(object_model)
        _deferred_warnings.send_to(cmd)

        logger.debug("Vigil daemon started — tracking active")

        last_save = time.monotonic()

        while not _shutdown:
            try:
                # Receive incremental patch and apply to the in-memory model.
                # TimeoutError is expected when idle — the default 3s timeout
                # acts as a loop heartbeat for periodic saves and shutdown checks.
                patch = sub.get_object_model_patch()
                object_model.update_from_json(patch)
                tracker.update(object_model)
                _deferred_warnings.send_to(cmd)
            except TimeoutError:
                # No patch: still count a finished job whose outcome flags
                # never changed once its grace period is over.
                tracker.resolve_pending_job()
            except Exception as e:
                if _shutdown:
                    break
                logger.error("Subscribe error: %s", e)
                time.sleep(1)
                continue

            # Periodic save
            now = time.monotonic()
            if tracker.dirty and (now - last_save) >= SAVE_INTERVAL_S:
                try:
                    tracker.save()
                    update_plugin_data(cmd, tracker)
                    last_save = now
                except Exception as e:
                    logger.error("Save failed: %s", e)

    finally:
        # Shutdown: create final snapshot and save
        logger.debug("Saving final state...")
        try:
            tracker.resolve_pending_job(force=True)
            tracker.create_shutdown_snapshot()
            tracker.save()
        except Exception as e:
            logger.error("Final save failed: %s", e)

        # Cleanup
        _deferred_warnings.send_to(cmd)
        for ep in endpoints:
            try:
                ep.close()
            except Exception:
                pass
        if sub is not None:
            try:
                sub.close()
            except Exception:
                pass
        try:
            cmd.close()
        except Exception:
            pass

        logger.debug("Vigil daemon stopped")


if __name__ == "__main__":
    try:
        main()
    except SystemExit:
        raise
    except BaseException:
        # DSF only reports the exit code, so print the traceback to stderr
        # where it ends up in the DWC console and the plugin log.
        sys.stderr.write("Vigil daemon terminated with an unhandled exception:\n")
        traceback.print_exc(file=sys.stderr)
        sys.stderr.flush()
        sys.exit(1)
