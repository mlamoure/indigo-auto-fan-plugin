"""MCP provider: manifest, validator, config rules, the tool service and the
dispatcher envelope, plus the zone device links they depend on."""
import json
import os
import re
from datetime import datetime
from unittest.mock import patch

import pytest

from conftest import Device
from test_comfort import MB_FALL
from test_learning import _agent_with_file

BUNDLE = os.path.join(os.path.dirname(__file__), os.pardir, "Auto Fan.indigoPlugin", "Contents")
SCHEMA_PATH = os.path.join(BUNDLE, "Server Plugin", "config_web_editor", "config", "config_schema.json")
MANIFEST_PATH = os.path.join(BUNDLE, "Resources", "mcp-manifest.json")
SEASONS = ("spring", "summer", "fall", "winter")
FALL = patch("auto_fan.fan_zone.get_current_season", return_value="fall")

KNOWN_DEVICES = {100, 101, 200, 201, 300, 301, 400}
KNOWN_VARIABLES = {500}


def _dev(dev_id):
    return None if dev_id in KNOWN_DEVICES else f"no Indigo device with id {dev_id}"


def _var(var_id):
    return None if var_id in KNOWN_VARIABLES else f"no Indigo variable with id {var_id}"


def _fan(dev_id):
    return _dev(dev_id) or (None if dev_id in (100, 101) else f"device {dev_id} cannot drive a fan")


def _zone(name, fan=100, sensor=200, **extra):
    zone = {
        "name": name, "fan_dev_id": fan, "temp_sensor_dev_ids": [sensor], "presence_dev_ids": [],
        "night_window": {s: {"start_hour": 22, "end_hour": 8} for s in SEASONS},
        "seasonal_ideal_temp": {s: {"source": "static", "value": 72.0, "max_temp_enabled": False} for s in SEASONS},
        "seasonal_curves": {s: {"temperature_range": 3, "num_points": 7, "points": [dict(p) for p in MB_FALL]}
                            for s in SEASONS},
        "comfort_offset": {s: {"day": 0.0, "night": 0.0} for s in SEASONS},
        "modifiers": {"nighttime": {s: {"clamp_min_pct": 0, "clamp_max_pct": 100} for s in SEASONS}},
    }
    zone.update(extra)
    return zone


def _service(tmp_path, zones=None, plugin_config=None, agent=None):
    from config_web_editor.config_editor import WebConfigEditor
    from mcp_api.tool_service import ToolService
    conf = tmp_path / "auto_fan_conf.json"
    if zones is not None or not conf.exists():
        conf.write_text(json.dumps({"plugin_config": plugin_config or {"default_lock_duration": 60},
                                    "zones": zones if zones is not None else [_zone("Bedroom"), _zone("Office", 101, 201)]}))
    editor = WebConfigEditor(str(conf), SCHEMA_PATH, str(tmp_path / "backups"), str(tmp_path / "auto_backups"))
    editor.reload_config_callback = None
    return ToolService(editor, agent_provider=lambda: agent, dev_lookup=_dev, var_lookup=_var, fan_lookup=_fan)


def _saved(tmp_path):
    return json.loads((tmp_path / "auto_fan_conf.json").read_text())


def _error(fn, *a, **k):
    from mcp_api.tool_service import ToolError
    with pytest.raises(ToolError) as exc:
        fn(*a, **k)
    return exc.value


# ---------------------------------------------------------------------------

class TestManifest:
    def test_manifest_matches_dispatcher_and_bundle(self):
        from mcp_api.tool_dispatcher import READ_TOOLS, WRITE_TOOLS
        manifest = json.load(open(MANIFEST_PATH))
        assert manifest["manifest_version"] == 1
        info = open(os.path.join(BUNDLE, "Info.plist")).read()
        assert f"<string>{manifest['provider']['plugin_id']}</string>" in info
        tools = {t["name"]: t for t in manifest["tools"]}
        assert set(tools) == READ_TOOLS | WRITE_TOOLS
        for name, tool in tools.items():
            assert re.match(r"^[a-z][a-z0-9_]{0,40}$", name)
            assert tool["inputSchema"]["type"] == "object"
            assert tool["write"] is (name in WRITE_TOOLS), name
            assert 5 <= tool["timeout_seconds"] <= 120

    def test_handler_arguments_match_the_schemas(self):
        import inspect
        from mcp_api.tool_service import ToolService
        manifest = json.load(open(MANIFEST_PATH))
        for tool in manifest["tools"]:
            params = inspect.signature(getattr(ToolService, tool["name"])).parameters
            names = [p for p in params if p != "self"]
            assert set(tool["inputSchema"]["properties"]) == set(names), tool["name"]
            required = {p for p in names if params[p].default is inspect.Parameter.empty}
            assert set(tool["inputSchema"]["required"]) == required, tool["name"]

    def test_hidden_action_is_declared(self):
        actions = open(os.path.join(BUNDLE, "Server Plugin", "Actions.xml")).read()
        assert '<Action id="mcp_tool_invoke" uiPath="hidden">' in actions
        assert "<CallbackMethod>handle_mcp_tool_invoke</CallbackMethod>" in actions


class TestValidator:
    def test_ref_sections_are_validated(self):
        from mcp_api.validator import validate
        schema = json.load(open(SCHEMA_PATH))
        zone = _zone("Bedroom")
        zone["seasonal_curves"]["fall"]["points"][0]["speed"] = 140
        zone["seasonal_ideal_temp"]["winter"]["source"] = "guess"
        errors = validate({"plugin_config": {}, "zones": [zone]}, schema)
        paths = {e["path"] for e in errors}
        assert "zones[0].seasonal_curves.fall.points[0].speed" in paths
        assert "zones[0].seasonal_ideal_temp.winter.source" in paths

    def test_null_is_unset(self):
        from mcp_api.validator import validate
        schema = json.load(open(SCHEMA_PATH))
        assert validate({"plugin_config": {"weather_dev_id": None}, "zones": [_zone("B", thermostat_dev_id=None)]}, schema) == []

    def test_defaults_resolve_refs(self):
        from mcp_api.validator import schema_defaults
        schema = json.load(open(SCHEMA_PATH))
        d = schema_defaults(schema["properties"]["zones"]["items"], schema)
        assert d["seasonal_curves"]["fall"]["num_points"] == 7 and len(d["seasonal_curves"]["fall"]["points"]) == 7
        assert d["seasonal_ideal_temp"]["winter"] == {"source": "static", "value": 72, "max_temp_enabled": False}
        assert d["night_window"]["summer"] == {"start_hour": 22, "end_hour": 8}
        assert d["modifiers"]["nighttime"]["fall"] == {"clamp_min_pct": 0, "clamp_max_pct": 100}


class TestChecks:
    def _check(self, zones, plugin=None):
        from mcp_api.checks import check_config
        return {(e["path"], e["message"].split(" ")[0]) for e in
                check_config({"plugin_config": plugin or {}, "zones": zones}, _dev, _var, _fan)}

    def test_clean_config_passes(self):
        assert self._check([_zone("Bedroom"), _zone("Office", 101, 201)]) == set()

    def test_zone_rules(self):
        bad = _zone("Bedroom", temp_sensor_dev_ids=[])
        bad["comfort_offset"]["fall"]["night"] = -2.25
        bad["comfort_offset"]["fall"]["day"] = 4.0
        bad["seasonal_curves"]["fall"]["points"][1]["offset"] = -3.0       # not increasing
        bad["seasonal_curves"]["summer"]["points"][-1]["offset"] = 4.0     # outside ±3
        bad["seasonal_curves"]["winter"]["num_points"] = 5
        bad["modifiers"]["nighttime"]["fall"] = {"clamp_min_pct": 60, "clamp_max_pct": 30}
        bad["seasonal_ideal_temp"]["spring"] = {"source": "variable"}
        paths = {p for p, _ in self._check([bad, _zone("bedroom", fan=400)])}
        assert paths >= {
            "zones[0].temp_sensor_dev_ids", "zones[0].comfort_offset.fall.night", "zones[0].comfort_offset.fall.day",
            "zones[0].seasonal_curves.fall.points", "zones[0].seasonal_curves.summer.points",
            "zones[0].seasonal_curves.winter.num_points", "zones[0].modifiers.nighttime.fall",
            "zones[0].seasonal_ideal_temp.spring.var_id", "zones[1].name", "zones[1].fan_dev_id",
        }

    def test_unknown_devices_and_variables(self):
        zone = _zone("Bedroom", presence_dev_ids=[999], thermostat_dev_id=998)
        paths = {p for p, _ in self._check([zone], {"weather_dev_id": 997, "away_var_id": 996})}
        assert paths == {"zones[0].presence_dev_ids[0]", "zones[0].thermostat_dev_id",
                         "plugin_config.weather_dev_id", "plugin_config.away_var_id"}


# ---------------------------------------------------------------------------

class TestConfigReads:
    def test_get_config_and_zone_by_name(self, tmp_path):
        svc = _service(tmp_path)
        assert [z["name"] for z in svc.get_config()["zones"]] == ["Bedroom", "Office"]
        assert svc.get_zone("office")["zone"]["fan_dev_id"] == 101      # case-insensitive when unique
        err = _error(svc.get_zone, "Attic")
        assert err.error_type == "not_found" and err.details["zones"] == ["Bedroom", "Office"]

    def test_list_zones_without_running_agent(self, tmp_path):
        zones = _service(tmp_path).list_zones()["zones"]
        assert zones[1] == {"name": "Office", "zone_index": 1, "fan_dev_id": 101, "indigo_dev_id": None}

    def test_unreadable_config_is_an_error_not_an_empty_config(self, tmp_path):
        svc = _service(tmp_path)
        (tmp_path / "auto_fan_conf.json").write_text("{ truncated")
        err = _error(svc.update_zone, "Bedroom", {"lock_duration": 30})
        assert err.error_type == "internal"
        assert (tmp_path / "auto_fan_conf.json").read_text() == "{ truncated"


class TestUpdateZone:
    def test_deep_merge_saves_with_backup_and_reports_changes(self, tmp_path):
        svc = _service(tmp_path)
        out = svc.update_zone("Bedroom", {"lock_duration": 45, "modifiers": {"nighttime": {"fall": {"clamp_min_pct": 30}}}})
        assert out["saved"] and out["backup_file"].startswith("auto_backup_")
        zone = _saved(tmp_path)["zones"][0]
        assert zone["lock_duration"] == 45
        assert zone["modifiers"]["nighttime"]["fall"] == {"clamp_min_pct": 30, "clamp_max_pct": 100}
        assert zone["modifiers"]["nighttime"]["summer"] == {"clamp_min_pct": 0, "clamp_max_pct": 100}
        assert {c["path"] for c in out["changes"]} == {
            'zones["Bedroom"].lock_duration', 'zones["Bedroom"].modifiers.nighttime.fall.clamp_min_pct'}

    def test_dry_run_and_no_op_do_not_save(self, tmp_path):
        svc = _service(tmp_path)
        before = (tmp_path / "auto_fan_conf.json").read_text()
        out = svc.update_zone("Bedroom", {"lock_duration": 45}, dry_run=True)
        assert out["dry_run"] and not out["saved"] and out["changes"]
        out = svc.update_zone("Bedroom", {"fan_dev_id": 100})
        assert not out["saved"] and out["changes"] == []
        assert (tmp_path / "auto_fan_conf.json").read_text() == before
        assert not (tmp_path / "auto_backups").exists()

    def test_rename_and_managed_keys_refused(self, tmp_path):
        svc = _service(tmp_path)
        assert "Renaming" in _error(svc.update_zone, "Bedroom", {"name": "Main Bedroom"}).message
        err = _error(svc.update_zone, "Bedroom", {"enabled": False})
        assert err.details["refused_keys"] == ["enabled"] and "Indigo device" in err.message
        assert _error(svc.update_zone, "Bedroom", {"indigo_dev_id": 5}).error_type == "validation"
        svc.update_zone("Bedroom", {"name": "Bedroom", "lock_duration": 10})   # same name is fine

    def test_rule_errors_block_the_save(self, tmp_path):
        svc = _service(tmp_path)
        err = _error(svc.update_zone, "Bedroom", {"fan_dev_id": 999, "comfort_offset": {"fall": {"night": 5}}})
        paths = {e["path"] for e in err.details["errors"]}
        assert paths == {'zones["Bedroom"].fan_dev_id', 'zones["Bedroom"].comfort_offset.fall.night'}
        assert _saved(tmp_path)["zones"][0]["fan_dev_id"] == 100

    def test_an_old_quirk_elsewhere_does_not_block_an_edit(self, tmp_path):
        quirky = _zone("Office", 101, 201)
        quirky["seasonal_curves"]["fall"]["num_points"] = 5      # already wrong on disk
        svc = _service(tmp_path, zones=[_zone("Bedroom"), quirky])
        assert svc.update_zone("Bedroom", {"lock_duration": 20})["saved"]


class TestUpdateZoneSeason:
    def test_speeds_spread_over_the_range_for_several_seasons(self, tmp_path):
        svc = _service(tmp_path)
        out = svc.update_zone_season("Bedroom", ["fall", "winter"], fan_curve={"temperature_range": 2, "speeds": [0, 20, 40, 60, 80]})
        curve = _saved(tmp_path)["zones"][0]["seasonal_curves"]["winter"]
        assert curve == {"temperature_range": 2, "num_points": 5, "points": [
            {"offset": -2.0, "speed": 0}, {"offset": -1.0, "speed": 20}, {"offset": 0.0, "speed": 40},
            {"offset": 1.0, "speed": 60}, {"offset": 2.0, "speed": 80}]}
        assert out["zone_seasons"]["fall"]["fan_curve"] == curve
        assert _saved(tmp_path)["zones"][0]["seasonal_curves"]["summer"]["num_points"] == 7

    def test_range_alone_stretches_the_curve(self, tmp_path):
        svc = _service(tmp_path)
        svc.update_zone_season("Bedroom", ["fall"], fan_curve={"temperature_range": 2})
        points = _saved(tmp_path)["zones"][0]["seasonal_curves"]["fall"]["points"]
        assert [p["offset"] for p in points] == [-2.0, -1.33, -0.67, 0.0, 0.67, 1.33, 2.0]
        assert [p["speed"] for p in points] == [p["speed"] for p in MB_FALL]

    def test_limits_offsets_ideal_and_window(self, tmp_path):
        svc = _service(tmp_path)
        out = svc.update_zone_season("Office", ["fall"], night_speed_limits={"min_pct": 30, "max_pct": 60},
                                     comfort_offset={"night": -1.5}, ideal_temp={"value": 70.5},
                                     night_window={"start_hour": 21})
        fall = out["zone_seasons"]["fall"]
        assert fall["night_speed_limits"] == {"min_pct": 30, "max_pct": 60}
        assert fall["comfort_offset"] == {"day": 0.0, "night": -1.5}
        assert fall["ideal_temp"]["value"] == 70.5 and fall["ideal_temp"]["source"] == "static"
        assert fall["night_window"] == {"start_hour": 21, "end_hour": 8}

    def test_fills_a_missing_season_from_defaults(self, tmp_path):
        zone = _zone("Bedroom")
        del zone["seasonal_curves"]["spring"]
        zone["modifiers"] = None
        svc = _service(tmp_path, zones=[zone])
        svc.update_zone_season("Bedroom", ["spring"], fan_curve={"speeds": [0, 50, 100]},
                               night_speed_limits={"max_pct": 50})
        saved = _saved(tmp_path)["zones"][0]
        assert saved["seasonal_curves"]["spring"]["points"][0] == {"offset": -3.0, "speed": 0}
        assert saved["modifiers"]["nighttime"]["spring"] == {"clamp_min_pct": 0, "clamp_max_pct": 50}

    def test_bad_input(self, tmp_path):
        svc = _service(tmp_path)
        assert "unknown seasons" in _error(svc.update_zone_season, "Bedroom", ["rainy"], comfort_offset={"day": 1}).message
        assert "at least one" in _error(svc.update_zone_season, "Bedroom", ["fall"]).message
        assert "unknown keys" in _error(svc.update_zone_season, "Bedroom", ["fall"], night_speed_limits={"min": 10}).message
        assert "not both" in _error(svc.update_zone_season, "Bedroom", ["fall"], fan_curve={"points": [], "speeds": []}).message
        err = _error(svc.update_zone_season, "Bedroom", ["fall"],
                     fan_curve={"points": [{"offset": 1, "speed": 10}, {"offset": 0, "speed": 20}, {"offset": 2, "speed": 30}]})
        assert err.details["errors"][0]["path"] == 'zones["Bedroom"].seasonal_curves.fall.points'
        assert _error(svc.update_zone_season, "Bedroom", ["fall"], night_speed_limits={"min_pct": 70, "max_pct": 20}).error_type == "validation"


class TestCreateDeleteZone:
    def test_create_fills_defaults(self, tmp_path):
        svc = _service(tmp_path)
        out = svc.create_zone({"name": "Den", "fan_dev_id": 101, "temp_sensor_dev_ids": [201]})
        assert out["saved"] and 'zones["Den"]' in {c["path"] for c in out["changes"]}
        den = _saved(tmp_path)["zones"][2]
        assert den["seasonal_curves"]["summer"]["num_points"] == 7
        assert den["seasonal_ideal_temp"]["fall"]["value"] == 72
        assert den["night_window"]["winter"] == {"start_hour": 22, "end_hour": 8}
        assert "zone_index" not in den and "indigo_dev_id" not in den

    def test_create_refusals(self, tmp_path):
        svc = _service(tmp_path)
        assert _error(svc.create_zone, {"name": "office", "fan_dev_id": 101, "temp_sensor_dev_ids": [201]}).error_type == "conflict"
        assert "fan_dev_id" in _error(svc.create_zone, {"name": "Den", "temp_sensor_dev_ids": [201]}).message
        assert _error(svc.create_zone, {"name": "Den", "fan_dev_id": 101, "zone_index": 4}).error_type == "validation"
        err = _error(svc.create_zone, {"name": "Den", "fan_dev_id": 101})
        assert any("temp_sensor_dev_ids" in e["path"] + e["message"] for e in err.details["errors"])

    def test_delete_removes_zone_and_its_device(self, tmp_path, fake_indigo):
        dev = Device(7001, name="Auto Fan - Bedroom")
        dev.pluginId, dev.deviceTypeId = "com.vtmikel.autofan", "auto_fan_zone"
        fake_indigo.devices[7001] = dev
        other = Device(7002, name="Kitchen Light")
        fake_indigo.devices[7002] = other
        svc = _service(tmp_path, zones=[_zone("Bedroom", indigo_dev_id=7001), _zone("Office", 101, 201, indigo_dev_id=7002)])
        out = svc.delete_zone("Bedroom")
        assert out["saved"] and out["device_deleted"] and 7001 not in fake_indigo.devices
        assert [z["name"] for z in _saved(tmp_path)["zones"]] == ["Office"]
        svc.delete_zone("Office")                     # its "device" is not an Auto Fan zone device
        assert 7002 in fake_indigo.devices


class TestPluginConfigAndBackups:
    def test_plugin_config(self, tmp_path):
        svc = _service(tmp_path)
        out = svc.update_plugin_config({"daily_reset_hour": 9, "weather_dev_id": 400})
        assert out["saved"] and _saved(tmp_path)["plugin_config"]["daily_reset_hour"] == 9
        assert "unknown keys" in _error(svc.update_plugin_config, {"daily_reset": 9}).message
        assert _error(svc.update_plugin_config, {"daily_reset_hour": 25}).error_type == "validation"
        assert _error(svc.update_plugin_config, {"away_var_id": 12}).error_type == "validation"

    def test_backup_restore_cycle(self, tmp_path):
        svc = _service(tmp_path)
        manual = svc.create_backup()["backup_file"]
        assert manual.startswith("manual_backup_") and svc.list_backups()["manual"] == [manual]
        svc.update_zone("Bedroom", {"lock_duration": 15})
        out = svc.restore_backup("manual", manual)
        assert out["restored"] and out["previous_config_backup"].startswith("auto_backup_")
        assert "lock_duration" not in _saved(tmp_path)["zones"][0]
        assert _error(svc.restore_backup, "manual", "../auto_fan_conf.json").error_type == "validation"
        assert _error(svc.restore_backup, "auto", manual).error_type == "validation"
        assert _error(svc.restore_backup, "manual", "manual_backup_20990101000000.json").error_type == "not_found"


# ---------------------------------------------------------------------------

def _runtime(fake_indigo, tmp_path):
    agent, zone = _agent_with_file(fake_indigo, tmp_path)
    return _service(tmp_path, agent=agent), agent, zone


class TestRuntimeTools:
    def test_status_explains_the_speed(self, fake_indigo, tmp_path, fake_clock):
        svc, agent, zone = _runtime(fake_indigo, tmp_path)
        fake_clock.set(datetime(2026, 10, 3, 14, 0))
        with FALL:
            out = svc.get_zone_status("living room")
        status = out["zones"][0]
        assert status["name"] == "Living Room" and status["season"] == "fall"
        assert status["temperature"]["average"] == 72.1 and status["temperature"]["configured_ideal"] == 72.0
        assert status["calculation"]["curve_speed_pct"] == pytest.approx(35.2, abs=0.05)   # 34% + 0.1°F × 12%/°F
        assert status["night"] == {"is_night": False, "start_hour": 20, "end_hour": 8}
        assert status["lock"]["locked"] is False
        json.dumps(out)   # the envelope must serialize
        agent.shutdown()

    def test_status_without_agent(self, tmp_path):
        assert _error(_service(tmp_path).get_zone_status).error_type == "internal"

    def test_comfort_offset_set_and_clear(self, fake_indigo, tmp_path, fake_clock):
        svc, agent, zone = _runtime(fake_indigo, tmp_path)
        fake_clock.set(datetime(2026, 10, 3, 14, 0))
        with FALL:
            assert _error(svc.set_comfort_offset, "Living Room", -1.25).error_type == "validation"
            assert _error(svc.set_comfort_offset, "Living Room", 0).error_type == "validation"
            assert _error(svc.set_comfort_offset, "Living Room", -1.0, until="hours").error_type == "validation"
            out = svc.set_comfort_offset("Living Room", -1.5, until="hours", hours=2)
            assert out["temporary_offset"] == {"value": -1.5, "expires": "2026-10-03T16:00", "source": "MCP"}
            assert out["effective_ideal"] == 70.5
            out = svc.clear_comfort_offset("Living Room")
            assert out["cleared"] and out["temporary_offset"] is None
            assert svc.clear_comfort_offset("Living Room")["cleared"] is False
        agent.shutdown()

    def test_clear_lock(self, fake_indigo, tmp_path, fake_clock):
        svc, agent, zone = _runtime(fake_indigo, tmp_path)
        with FALL:
            agent.on_manual_change(zone, fake_indigo.devices[100])
            agent.flush_settling_changes()
            assert zone.locked
            assert _error(svc.clear_lock).error_type == "validation"
            assert _error(svc.clear_lock, "Living Room", True).error_type == "validation"
            out = svc.clear_lock("Living Room")
        assert out["released"] == ["Living Room"] and not zone.locked
        assert svc.clear_lock(all_zones=True)["released"] == []
        agent.shutdown()

    def test_override_summary(self, fake_indigo, tmp_path, fake_clock):
        svc, agent, zone = _runtime(fake_indigo, tmp_path)
        fake_clock.set(datetime(2026, 10, 3, 22, 0))
        with FALL:
            agent.override_log.record_override(zone, "Fan", False, plugin_step=1, plugin_pct=33, human_step=2,
                                               human_pct=67, implied_ideal=71.0, implied_offset=-1.0)
        out = svc.get_override_summary(days=7, zone_name="Living Room", recent_records=5)
        assert out["summary"][0]["overrides"] == 1 and len(out["recent_records"]) == 1
        assert _error(svc.get_override_summary, days=0).error_type == "validation"
        agent.shutdown()


class TestRecommendationTools:
    def _seed(self, agent, zone):
        base = {"zone": zone.name, "setting": "comfort_offset.fall.night", "status": "open",
                "bucket": {"season": "fall", "period": "night"}, "title": "Cooler fall nights", "text": "x",
                "evidence": {}, "setting_label": "Fall night comfort offset", "current": 0.0,
                "current_label": "+0.0°F", "proposed": -1.0, "proposed_label": "-1.0°F"}
        agent.recommender.store.save("recommendations", {"items": [
            dict(base, id="r1", created="2026-10-01T10:00:00"),
            dict(base, id="r0", created="2026-09-01T10:00:00", status="dismissed"),
        ]})

    def test_list_and_dismiss(self, fake_indigo, tmp_path, fake_clock):
        svc, agent, zone = _runtime(fake_indigo, tmp_path)
        self._seed(agent, zone)
        assert [r["id"] for r in svc.list_recommendations()["recommendations"]] == ["r1"]
        assert [r["id"] for r in svc.list_recommendations(status="all")["recommendations"]] == ["r1", "r0"]
        out = svc.decide_recommendation("r1", "dismiss")
        assert out["recommendation"]["status"] == "dismissed"
        assert _error(svc.decide_recommendation, "r1", "apply").error_type == "conflict"
        assert _error(svc.decide_recommendation, "nope", "apply").error_type == "not_found"
        agent.shutdown()

    def test_apply_writes_the_setting(self, fake_indigo, tmp_path, fake_clock):
        svc, agent, zone = _runtime(fake_indigo, tmp_path)
        agent.reload_config_callback = lambda: None
        self._seed(agent, zone)
        out = svc.decide_recommendation("r1", "apply")
        assert out["recommendation"]["status"] == "applied" and "Applied" in out["message"]
        assert _saved(tmp_path)["zones"][0]["comfort_offset"]["fall"]["night"] == -1.0
        agent.shutdown()


# ---------------------------------------------------------------------------

class TestDispatcher:
    def _dispatch(self, tmp_path, tool, args):
        from mcp_api.tool_dispatcher import ToolDispatcher
        return json.loads(ToolDispatcher(_service(tmp_path)).dispatch(tool, args))

    def test_envelopes(self, tmp_path):
        ok = self._dispatch(tmp_path, "get_zone", json.dumps({"zone_name": "Bedroom"}))
        assert ok["status"] == "ok" and ok["result"]["zone"]["name"] == "Bedroom"
        assert self._dispatch(tmp_path, "nope", "{}")["error"]["type"] == "not_found"
        assert self._dispatch(tmp_path, "get_zone", "{bad")["error"]["type"] == "validation"
        assert self._dispatch(tmp_path, "get_zone", "[]")["error"]["type"] == "validation"
        assert "bad arguments" in self._dispatch(tmp_path, "get_zone", json.dumps({"zone": "B"}))["error"]["message"]
        err = self._dispatch(tmp_path, "update_zone", json.dumps({"zone_name": "Bedroom", "zone": {"fan_dev_id": 999}}))
        assert err["error"]["type"] == "validation" and err["error"]["details"]["errors"]


# ---------------------------------------------------------------------------

class TestZoneDeviceLinks:
    def _config(self, tmp_path, zones):
        from auto_fan.auto_fan_config import AutoFanConfig
        path = tmp_path / "auto_fan_conf.json"
        path.write_text(json.dumps({"plugin_config": {}, "zones": zones}))
        return AutoFanConfig(str(path), state_dir=str(tmp_path / "state")), path

    def _zones(self, *names):
        return [{"name": n, "fan_dev_id": 100 + i, "temp_sensor_dev_ids": [200 + i], "modifiers": {}}
                for i, n in enumerate(names)]

    def test_links_are_recorded_once(self, fake_indigo, tmp_path):
        config, path = self._config(tmp_path, self._zones("A", "B", "C"))
        assert config.persist_zone_device_ids() is True
        ids = [z["indigo_dev_id"] for z in json.loads(path.read_text())["zones"]]
        assert all(ids) and len(set(ids)) == 3
        assert [fake_indigo.devices[i].pluginProps["zone_index"] for i in ids] == ["0", "1", "2"]
        assert config.persist_zone_device_ids() is False

    def test_deleting_a_middle_zone_keeps_the_others_on_their_devices(self, fake_indigo, tmp_path):
        config, path = self._config(tmp_path, self._zones("A", "B", "C"))
        config.persist_zone_device_ids()
        data = json.loads(path.read_text())
        ids = {z["name"]: z["indigo_dev_id"] for z in data["zones"]}
        data["zones"].pop(1)                                  # delete B, as the web page or MCP does
        config, _ = self._config(tmp_path, data["zones"])
        config.persist_zone_device_ids()                      # what every (re)load does
        assert [z.indigo_dev.id for z in config.zones] == [ids["A"], ids["C"]]
        assert fake_indigo.devices[ids["C"]].pluginProps["zone_index"] == "1"
        # a new zone at position 2 gets a new device, not one of the old ones
        data["zones"].append(self._zones("A", "B", "D")[2])
        config, _ = self._config(tmp_path, data["zones"])
        assert config.zones[2].indigo_dev.id not in ids.values()

    def test_legacy_config_adopts_devices_by_position(self, fake_indigo, tmp_path):
        for idx, dev_id in enumerate((9001, 9002)):
            dev = Device(dev_id, name=f"Auto Fan - Z{idx}")
            dev.pluginId, dev.deviceTypeId, dev.pluginProps = "com.vtmikel.autofan", "auto_fan_zone", {"zone_index": str(idx)}
            fake_indigo.devices[dev_id] = dev
        config, path = self._config(tmp_path, self._zones("Z0", "Z1"))
        config.persist_zone_device_ids()
        assert [z["indigo_dev_id"] for z in json.loads(path.read_text())["zones"]] == [9001, 9002]

    def test_a_name_taken_by_another_zones_device_gets_a_new_device(self, fake_indigo, tmp_path):
        """Review finding: a zone renamed in the web editor keeps its device
        'Auto Fan - Office'; a new zone called Office must not adopt it."""
        config, path = self._config(tmp_path, self._zones("Office"))
        config.persist_zone_device_ids()
        study_dev = json.loads(path.read_text())["zones"][0]["indigo_dev_id"]
        zones = json.loads(path.read_text())["zones"]
        zones[0]["name"] = "Study"
        zones.append(self._zones("A", "Office")[1])
        config, path = self._config(tmp_path, zones)
        config.persist_zone_device_ids()
        ids = [z["indigo_dev_id"] for z in json.loads(path.read_text())["zones"]]
        assert ids[0] == study_dev and ids[1] != study_dev
        assert fake_indigo.devices[ids[1]].name == "Auto Fan - Office (2)"

    def test_restoring_a_pre_upgrade_backup_after_a_delete_never_shares_devices(self, fake_indigo, tmp_path):
        """Review finding: ids recorded, zone A deleted with its device, then a
        backup without ids restored. B and C keep their devices by name."""
        config, path = self._config(tmp_path, self._zones("A", "B", "C"))
        config.persist_zone_device_ids()
        ids = {z["name"]: z["indigo_dev_id"] for z in json.loads(path.read_text())["zones"]}
        data = json.loads(path.read_text())
        data["zones"].pop(0)
        fake_indigo.devices.pop(ids["A"])
        config, path = self._config(tmp_path, data["zones"])
        config.persist_zone_device_ids()
        config, path = self._config(tmp_path, self._zones("A", "B", "C"))   # the old backup
        config.persist_zone_device_ids()
        linked = {z["name"]: z["indigo_dev_id"] for z in json.loads(path.read_text())["zones"]}
        assert linked["B"] == ids["B"] and linked["C"] == ids["C"]
        assert len(set(linked.values())) == 3

    def test_a_duplicated_id_in_the_file_is_relinked(self, fake_indigo, tmp_path):
        config, path = self._config(tmp_path, self._zones("A", "B"))
        config.persist_zone_device_ids()
        zones = json.loads(path.read_text())["zones"]
        zones[1]["indigo_dev_id"] = zones[0]["indigo_dev_id"]          # a stale web form post
        config, path = self._config(tmp_path, zones)
        config.persist_zone_device_ids()
        ids = [z["indigo_dev_id"] for z in json.loads(path.read_text())["zones"]]
        assert ids[0] == zones[0]["indigo_dev_id"] and ids[1] != ids[0]

    def test_a_deleted_device_is_replaced(self, fake_indigo, tmp_path):
        zones = self._zones("A")
        zones[0]["indigo_dev_id"] = 4242                      # no longer exists
        config, _ = self._config(tmp_path, zones)
        dev = config.zones[0].indigo_dev
        assert dev.id != 4242 and dev.pluginId == "com.vtmikel.autofan"


def test_backups_in_the_same_second_never_overwrite_each_other(tmp_path):
    """Review finding: a save and the reload's device-link write can land in
    the same second; the backup of the original file must survive."""
    svc = _service(tmp_path)
    original = (tmp_path / "auto_fan_conf.json").read_text()
    with patch("auto_fan.config_writer.datetime") as fake_dt:
        fake_dt.now.return_value = datetime(2026, 12, 2, 22, 0, 0)
        first = svc._editor.save_config(json.loads(original) | {"plugin_config": {"daily_reset_hour": 9}})
        from auto_fan.config_writer import save_config_with_backup
        second = os.path.basename(save_config_with_backup(str(tmp_path / "auto_fan_conf.json"), _saved(tmp_path)))
        manual = [svc.create_backup()["backup_file"], svc.create_backup()["backup_file"]]
    assert first == "auto_backup_20261202220000.json" and second == "auto_backup_20261202220000_02.json"
    assert (tmp_path / "auto_backups" / first).read_text() == original
    assert manual == ["manual_backup_20261202220000.json", "manual_backup_20261202220000_02.json"]
    assert svc.list_backups()["auto"][0] == second
    assert svc.restore_backup("auto", second)["restored"]


def test_delete_zone_prefers_the_running_zones_device(fake_indigo, tmp_path):
    """Review finding: a hand-deleted device was replaced in memory only; the
    file's id is stale, so the delete must use the running zone's link."""
    import types
    for dev_id in (7001, 7003):
        dev = Device(dev_id, name=f"Auto Fan - Bedroom {dev_id}")
        dev.pluginId, dev.deviceTypeId = "com.vtmikel.autofan", "auto_fan_zone"
        fake_indigo.devices[dev_id] = dev
    live_zone = types.SimpleNamespace(name="Bedroom", _indigo_dev_id=7003)
    agent = types.SimpleNamespace(config=types.SimpleNamespace(zones=[live_zone]))
    svc = _service(tmp_path, zones=[_zone("Bedroom", indigo_dev_id=7001), _zone("Office", 101, 201)], agent=agent)
    out = svc.delete_zone("Bedroom")
    assert out["device_id"] == 7003 and 7003 not in fake_indigo.devices and 7001 in fake_indigo.devices


def test_web_delete_removes_the_zone_device(fake_indigo, tmp_path):
    pytest.importorskip("wtforms")
    from config_web_editor.config_editor import WebConfigEditor
    from config_web_editor.iws_web_handler import IWSWebHandler
    dev = Device(7001, name="Auto Fan - Bedroom")
    dev.pluginId, dev.deviceTypeId = "com.vtmikel.autofan", "auto_fan_zone"
    fake_indigo.devices[7001] = dev
    conf = tmp_path / "auto_fan_conf.json"
    conf.write_text(json.dumps({"plugin_config": {}, "zones": [_zone("Bedroom", indigo_dev_id=7001), _zone("Office", 101, 201)]}))
    editor = WebConfigEditor(str(conf), SCHEMA_PATH, str(tmp_path / "b"), str(tmp_path / "ab"))
    editor._indigo_devices_cache["data"] = []
    editor._indigo_variables_cache["data"] = []
    handler = IWSWebHandler(editor, "com.vtmikel.autofan", agent_provider=lambda: None)
    handler.handle_request("POST", {}, {}, {"page": "zone/delete/0"})
    assert 7001 not in fake_indigo.devices
    assert [z["name"] for z in _saved(tmp_path)["zones"]] == ["Office"]


def test_rendering_web_pages_leaves_the_shared_schema_alone(fake_indigo, tmp_path):
    """The web editor and the MCP tools share one schema object; building the
    forms must never write into it (Auto Lights #23: every later MCP write
    failed with "'bool' object is not iterable")."""
    pytest.importorskip("wtforms")
    import copy
    from config_web_editor.iws_web_handler import IWSWebHandler
    svc = _service(tmp_path)
    editor = svc._editor
    editor._indigo_devices_cache["data"] = [{"id": 100, "name": "Fan", "class": "indigo.SpeedControlDevice"},
                                            {"id": 200, "name": "Temp", "class": "indigo.SensorDevice"}]
    editor._indigo_variables_cache["data"] = []
    pristine = copy.deepcopy(editor.config_schema)
    handler = IWSWebHandler(editor, "com.vtmikel.autofan", agent_provider=lambda: None)
    for page in ("zones", "zone/0", "zone/new", "plugin_config"):
        assert handler.handle_request("GET", {}, {}, {"page": page})["status"] == 200, page
    assert editor.config_schema == pristine
    assert svc.update_zone_season("Bedroom", ["fall"], night_window={"start_hour": 21})["saved"]


def test_web_delete_uses_the_zone_at_that_position(fake_indigo, tmp_path):
    """Re-review finding: the web editor allows two zones with one name; its
    delete addresses zones by position, so the device must come from that position."""
    pytest.importorskip("wtforms")
    import types
    from config_web_editor.config_editor import WebConfigEditor
    from config_web_editor.iws_web_handler import IWSWebHandler
    for dev_id, name in ((7001, "Auto Fan - Office"), (7002, "Auto Fan - Office (2)")):
        dev = Device(dev_id, name=name)
        dev.pluginId, dev.deviceTypeId = "com.vtmikel.autofan", "auto_fan_zone"
        fake_indigo.devices[dev_id] = dev
    live = [types.SimpleNamespace(name="Office", _indigo_dev_id=7001), types.SimpleNamespace(name="Office", _indigo_dev_id=7002)]
    agent = types.SimpleNamespace(config=types.SimpleNamespace(zones=live))
    conf = tmp_path / "auto_fan_conf.json"
    conf.write_text(json.dumps({"plugin_config": {}, "zones": [_zone("Office"), _zone("Office", 101, 201)]}))
    editor = WebConfigEditor(str(conf), SCHEMA_PATH, str(tmp_path / "b"), str(tmp_path / "ab"))
    editor._indigo_devices_cache["data"] = []
    editor._indigo_variables_cache["data"] = []
    IWSWebHandler(editor, "com.vtmikel.autofan", agent_provider=lambda: agent).handle_request(
        "POST", {}, {}, {"page": "zone/delete/1"})
    assert 7002 not in fake_indigo.devices and 7001 in fake_indigo.devices


def test_backup_page_shows_dates_of_suffixed_backups(tmp_path):
    pytest.importorskip("wtforms")
    from config_web_editor.iws_web_handler import IWSWebHandler
    svc = _service(tmp_path)
    (tmp_path / "auto_backups").mkdir()
    (tmp_path / "auto_backups" / "auto_backup_20261202220000_02.json").write_text("{}")
    svc._editor._indigo_devices_cache["data"] = []
    svc._editor._indigo_variables_cache["data"] = []
    html = IWSWebHandler(svc._editor, "com.vtmikel.autofan", agent_provider=lambda: None).handle_request(
        "GET", {}, {}, {"page": "config_backup"})["content"]
    assert "2026-12-02 22:00:00" in html
