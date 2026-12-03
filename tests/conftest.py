import sys
import types
import datetime
import os

# Stub indigo module before any plugin imports


class Devices(dict):
    def __iter__(self):
        return iter(self.values())

    def __missing__(self, key):
        dev = Device(key)
        self[key] = dev
        return dev

    def subscribeToChanges(self):
        pass


class Variables(dict):
    def __iter__(self):
        return iter(self.values())

    def __missing__(self, key):
        var = Variable(key)
        self[key] = var
        return var

    def subscribeToChanges(self):
        pass


class Device:
    def __init__(self, id, name="", onState=False, brightness=0, sensorValue=None,
                 speedLevel=None, speedIndex=None, speedIndexCount=None,
                 heatSetpoint=None, coolSetpoint=None, hvacMode=None):
        self.id = id
        self.name = name or f"Dev-{id}"
        self.onState = onState
        self.onOffState = onState
        self.brightness = brightness
        self.sensorValue = sensorValue if sensorValue is not None else brightness
        self.speedLevel = speedLevel
        self.speedIndex = speedIndex
        self.speedIndexCount = speedIndexCount
        self.heatSetpoint = heatSetpoint
        self.coolSetpoint = coolSetpoint
        self.hvacMode = hvacMode
        self.states = {
            "onState": self.onState,
            "onOffState": self.onOffState,
            "brightness": self.brightness,
        }
        if sensorValue is not None:
            self.states["sensorValue"] = sensorValue
        if speedLevel is not None:
            self.states["speedLevel"] = speedLevel
        if speedIndex is not None:
            self.states["speedIndex"] = speedIndex
            self.states["speedIndex.ui"] = {0: "off", 1: "low", 2: "medium", 3: "high"}.get(speedIndex, str(speedIndex))
        if speedIndexCount is not None:
            self.states["speedIndexCount"] = speedIndexCount
        self.pluginId = ""
        self.deviceTypeId = ""
        self.pluginProps = {}
        self.lastChanged = datetime.datetime.now()

    def replaceOnServer(self):
        pass

    def replacePluginPropsOnServer(self, props):
        self.pluginProps = dict(props)

    def updateStatesOnServer(self, state_list):
        pass

    def updateStateOnServer(self, key, value):
        self.states[key] = value
        if key == "onOffState":
            self.onOffState = value
            self.onState = value


class Variable:
    def __init__(self, id, name="", value=None):
        self.id = id
        self.name = name or f"Var-{id}"
        self.value = value


indigo_stub = types.SimpleNamespace()
indigo_stub.devices = Devices()
indigo_stub.variables = Variables()
indigo_stub.kProtocol = types.SimpleNamespace(Plugin="Plugin")
indigo_stub.kDeviceAction = types.SimpleNamespace(
    TurnOn=1, TurnOff=2, Toggle=3, RequestStatus=4
)

# Track speed control calls for testing
_speed_control_calls = []


def _set_speed_level(dev_id, value=0):
    _speed_control_calls.append({"dev_id": dev_id, "value": value})
    if dev_id in indigo_stub.devices:
        dev = indigo_stub.devices[dev_id]
        # Simulate Indigo's quantization for SpeedControl devices
        if dev.speedIndexCount is not None and dev.speedIndexCount > 1:
            count = dev.speedIndexCount
            idx = round(value * (count - 1) / 100.0)
            idx = max(0, min(idx, count - 1))
            dev.speedIndex = idx
            dev.speedLevel = round(idx * 100.0 / (count - 1))
            dev.states["speedIndex"] = idx
            dev.states["speedIndex.ui"] = {0: "off", 1: "low", 2: "medium", 3: "high"}.get(idx, str(idx))
            dev.states["speedLevel"] = dev.speedLevel
        else:
            dev.speedLevel = value


indigo_stub.speedcontrol = types.SimpleNamespace(
    setSpeedLevel=_set_speed_level,
    setSpeedIndex=lambda dev_id, value=0: None,
)

indigo_stub.dimmer = types.SimpleNamespace(
    setBrightness=lambda dev_id, value=0: None,
)


def _create_device(*a, **k):
    # Real Indigo refuses a second device with the same name
    if any(d.name == k.get("name") for d in indigo_stub.devices.values()):
        raise ValueError("NameNotUniqueError")
    new_id = max(indigo_stub.devices.keys(), default=0) + 1
    dev = Device(
        new_id,
        name=k.get("name", ""),
        onState=True,
        brightness=0,
    )
    dev.pluginId = "com.vtmikel.autofan"
    dev.deviceTypeId = k.get("deviceTypeId", "")
    dev.pluginProps = k.get("props", {})
    indigo_stub.devices[new_id] = dev
    return dev


indigo_stub.device = types.SimpleNamespace(
    create=_create_device,
    turnOn=lambda dev_id, **_: setattr(indigo_stub.devices[dev_id], "onState", True),
    turnOff=lambda dev_id, **_: setattr(indigo_stub.devices[dev_id], "onState", False),
    delete=lambda dev_id: indigo_stub.devices.pop(dev_id, None),
)

indigo_stub.variable = types.SimpleNamespace(
    create=lambda *a, **k: indigo_stub.variables.setdefault(
        max(indigo_stub.variables.keys(), default=0) + 1,
        Variable(
            max(indigo_stub.variables.keys(), default=0) + 1,
            name=(a[0] if a else ""),
            value=(a[1] if len(a) > 1 else None),
        ),
    )
)

class PluginStub:
    """Stub for an Indigo plugin returned by server.getPlugin()."""

    def __init__(self, plugin_id, enabled=True):
        self.plugin_id = plugin_id
        self._enabled = enabled
        self.executed_actions = []

    def isEnabled(self):
        return self._enabled

    def executeAction(self, action_id, deviceId=None, props=None):
        self.executed_actions.append({
            "action_id": action_id,
            "deviceId": deviceId,
            "props": props or {},
        })


_plugin_registry = {}


def _get_plugin(plugin_id):
    if plugin_id not in _plugin_registry:
        _plugin_registry[plugin_id] = PluginStub(plugin_id)
    return _plugin_registry[plugin_id]


indigo_stub.server = types.SimpleNamespace(
    log=lambda msg, **kwargs: None,
    getReflectorURL=lambda: None,
    getPlugin=_get_plugin,
)

indigo_stub.Device = Device
indigo_stub.DimmerDevice = Device
indigo_stub.RelayDevice = Device
indigo_stub.SpeedControlDevice = Device
indigo_stub.ThermostatDevice = Device
indigo_stub.SensorDevice = Device
indigo_stub.Variable = Variable


class IndigoDict(dict):
    pass


indigo_stub.Dict = IndigoDict

# Install stub before any imports
sys.modules["indigo"] = indigo_stub

import pytest

# Make plugin code importable
sys.path.insert(
    0,
    os.path.abspath(
        os.path.join(
            os.path.dirname(__file__),
            os.pardir,
            "Auto Fan.indigoPlugin",
            "Contents",
            "Server Plugin",
        )
    ),
)


@pytest.fixture(autouse=True)
def fake_indigo():
    """Reset the stub indigo module before each test."""
    indigo_stub.devices.clear()
    indigo_stub.variables.clear()
    _speed_control_calls.clear()
    _plugin_registry.clear()
    yield indigo_stub


@pytest.fixture
def speed_control_calls():
    """Access to the log of speed control calls made during the test."""
    return _speed_control_calls


@pytest.fixture
def plugin_registry():
    """Access to the mock plugin registry for BAF plugin tests."""
    return _plugin_registry


class FakeClock:
    """Pin or advance the plugin's notion of "now" (auto_fan.clock.now)."""

    def __init__(self, start):
        self.current = start

    def now(self):
        return self.current

    def set(self, when):
        self.current = when

    def advance(self, seconds=0, minutes=0, hours=0):
        self.current = self.current + datetime.timedelta(
            seconds=seconds, minutes=minutes, hours=hours
        )
        return self.current


@pytest.fixture
def fake_clock(monkeypatch):
    """Freeze auto_fan.clock.now() at 2026-10-03 21:00 local; tests move it."""
    from auto_fan import clock as clock_module

    fc = FakeClock(datetime.datetime(2026, 10, 3, 21, 0, 0))
    monkeypatch.setattr(clock_module, "now", fc.now)
    return fc
