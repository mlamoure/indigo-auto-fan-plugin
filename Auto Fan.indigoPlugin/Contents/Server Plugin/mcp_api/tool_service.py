"""
The Auto Fan MCP tools (declared in Contents/Resources/mcp-manifest.json).

Zones are addressed by name: locks, comfort offsets, the manual-change record
and learning are all kept by zone name, and names are what people use.

Every config write follows one cycle: read the file strictly (an unreadable
file raises; it never looks like an empty config) -> change a copy ->
validate the whole document (schema + Auto Fan rules) -> save, which takes an
automatic backup, writes atomically and reloads the plugin. Validation fails
only on errors the change introduces, so an old quirk elsewhere in the config
never blocks an unrelated edit. A save keeps locks and comfort offsets, but
every zone is re-evaluated at once, so fans can change speed straight away.

Errors travel in-band as ToolError -> {"status": "error", ...}; see
tool_dispatcher.
"""

import copy
import json
import logging
import os
import re
from datetime import timedelta
from typing import Any, Callable, Dict, List, Optional

from . import checks
from .validator import schema_defaults, validate

logger = logging.getLogger("Plugin")

SEASONS = checks.SEASONS
UNTIL_CHOICES = ("night_end", "night_start", "daily_reset", "hours")
REC_STATUSES = ("open", "applied", "dismissed", "superseded", "withdrawn", "confirmed",
                "watch_inconclusive", "watch_failed", "all")
BACKUP_NAME = re.compile(r"^(manual|auto)_backup_\d{14}(_\d{2,})?\.json$")
MAX_CHANGES = 200
MCP_SOURCE = "MCP"

# Zone keys the plugin manages itself
MANAGED_ZONE_KEYS = {
    "zone_index": "zone_index is the zone's position, managed by the plugin",
    "indigo_dev_id": "indigo_dev_id links the zone to its Indigo device and is managed by the plugin",
    "enabled": ("a zone is enabled or disabled by turning its Indigo device ('Auto Fan - <zone>') "
                "on or off, not through the config"),
}
SEASON_SECTIONS = {
    "ideal_temp": ("seasonal_ideal_temp", {"source", "value", "var_id", "max_temp_enabled", "max_temp_value"}),
    "night_window": ("night_window", {"start_hour", "end_hour"}),
    "night_speed_limits": (None, {"min_pct", "max_pct"}),
    "comfort_offset": ("comfort_offset", {"day", "night"}),
    "fan_curve": ("seasonal_curves", {"temperature_range", "points", "speeds"}),
}


class ToolError(Exception):
    """In-band tool failure carried to the reply envelope."""

    def __init__(self, error_type: str, message: str, details: Any = None):
        super().__init__(message)
        self.error_type = error_type
        self.message = message
        self.details = details


# ---------------------------------------------------------------------------
# Indigo lookups (injectable for tests)

def _is_int(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def indigo_device_problem(dev_id) -> Optional[str]:
    import indigo
    if not _is_int(dev_id):
        return f"device id {dev_id!r} is not an integer"
    try:
        if dev_id in indigo.devices:
            return None
    except Exception as e:
        return f"could not look up device {dev_id}: {e}"
    return f"no Indigo device with id {dev_id}"


def indigo_variable_problem(var_id) -> Optional[str]:
    import indigo
    if not _is_int(var_id):
        return f"variable id {var_id!r} is not an integer"
    try:
        if var_id in indigo.variables:
            return None
    except Exception as e:
        return f"could not look up variable {var_id}: {e}"
    return f"no Indigo variable with id {var_id}"


def indigo_fan_problem(dev_id) -> Optional[str]:
    problem = indigo_device_problem(dev_id)
    if problem:
        return problem
    import indigo
    from auto_fan.utils import is_baf_fan
    dev = indigo.devices[dev_id]
    if is_baf_fan(dev) or isinstance(dev, (indigo.SpeedControlDevice, indigo.DimmerDevice, indigo.RelayDevice)):
        return None
    return (f"device {dev_id} ('{dev.name}') cannot drive a fan: use a speed control, "
            f"dimmer, relay or BAF fan device")


# ---------------------------------------------------------------------------
# helpers

def deep_merge(target: Dict[str, Any], patch: Dict[str, Any]) -> None:
    """Merge `patch` into `target`: objects merge key by key at every level;
    arrays, scalars and null replace the old value."""
    for key, value in patch.items():
        if isinstance(value, dict) and isinstance(target.get(key), dict):
            deep_merge(target[key], value)
        else:
            target[key] = copy.deepcopy(value)


_MISSING = object()


def _diff(before: Any, after: Any, path: str, out: List[Dict[str, Any]]) -> None:
    if isinstance(before, dict) and isinstance(after, dict):
        for key in sorted(set(before) | set(after), key=str):
            _diff(before.get(key, _MISSING), after.get(key, _MISSING), f"{path}.{key}", out)
        return
    if before is _MISSING and after is None or after is _MISSING and before is None:
        return
    if before != after:
        out.append({"path": path,
                    "before": None if before is _MISSING else before,
                    "after": None if after is _MISSING else after})


def config_changes(before: Dict[str, Any], after: Dict[str, Any]) -> List[Dict[str, Any]]:
    """What a write changed, with zones named rather than numbered."""
    out: List[Dict[str, Any]] = []
    _diff(before.get("plugin_config") or {}, after.get("plugin_config") or {}, "plugin_config", out)
    b = {z.get("name"): z for z in before.get("zones") or [] if isinstance(z, dict)}
    a = {z.get("name"): z for z in after.get("zones") or [] if isinstance(z, dict)}
    for name in list(b) + [n for n in a if n not in b]:
        path = f'zones["{name}"]'
        if name not in a:
            out.append({"path": path, "before": "(zone)", "after": None})
        elif name not in b:
            out.append({"path": path, "before": None, "after": "(new zone)"})
        else:
            _diff(b[name], a[name], path, out)
    return out


def _num(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _obj(parent: Dict[str, Any], key: str) -> Dict[str, Any]:
    """parent[key] as an object, replacing a missing or null value."""
    if not isinstance(parent.get(key), dict):
        parent[key] = {}
    return parent[key]


def _require_dict(value, name: str) -> Dict[str, Any]:
    if not isinstance(value, dict):
        raise ToolError("validation", f"{name} must be an object")
    return value


def _check_keys(obj: Dict[str, Any], allowed, name: str) -> None:
    unknown = sorted(set(obj) - set(allowed))
    if unknown:
        raise ToolError("validation", f"{name} has unknown keys {unknown}; allowed: {sorted(allowed)}")


def _iso(when) -> Optional[str]:
    return when.isoformat(timespec="minutes") if when else None


class ToolService:
    """Implements the tools advertised in Contents/Resources/mcp-manifest.json."""

    def __init__(self, config_editor, agent_provider: Optional[Callable[[], Any]] = None,
                 dev_lookup=indigo_device_problem, var_lookup=indigo_variable_problem,
                 fan_lookup=indigo_fan_problem):
        self._editor = config_editor
        self._agent_provider = agent_provider
        self._schema = config_editor.config_schema
        self._dev_lookup = dev_lookup
        self._var_lookup = var_lookup
        self._fan_lookup = fan_lookup

    # ------------------------------------------------------------------
    # plumbing

    def _agent(self):
        agent = None
        try:
            agent = self._agent_provider() if self._agent_provider else None
        except Exception as e:
            logger.warning(f"agent_provider failed: {e}")
        if agent is None:
            raise ToolError("internal", "Auto Fan's automation is not running yet (the plugin is "
                                        "starting or reloading); retry in a moment")
        return agent

    def _optional_agent(self):
        try:
            return self._agent_provider() if self._agent_provider else None
        except Exception:
            return None

    def _load(self) -> Dict[str, Any]:
        try:
            config = self._editor.load_config_strict()
        except Exception as e:
            raise ToolError("internal", f"Could not read the Auto Fan config file: {e}") from e
        config.setdefault("plugin_config", {})
        config.setdefault("zones", [])
        return config

    @staticmethod
    def _zone_names(config: Dict[str, Any]) -> List[str]:
        return [z.get("name") for z in config.get("zones", []) if isinstance(z, dict)]

    def _zone_index(self, config: Dict[str, Any], zone_name) -> int:
        if not isinstance(zone_name, str) or not zone_name.strip():
            raise ToolError("validation", "zone_name must be a non-empty string")
        zones = config.get("zones", [])
        for i, zone in enumerate(zones):
            if isinstance(zone, dict) and zone.get("name") == zone_name:
                return i
        wanted = zone_name.strip().lower()
        matches = [i for i, z in enumerate(zones)
                   if isinstance(z, dict) and str(z.get("name", "")).strip().lower() == wanted]
        if len(matches) == 1:
            return matches[0]
        raise ToolError("not_found", f"No zone named {zone_name!r}",
                        {"zones": self._zone_names(config)})

    def _agent_zone(self, agent, zone_name):
        if not isinstance(zone_name, str) or not zone_name.strip():
            raise ToolError("validation", "zone_name must be a non-empty string")
        zones = agent.config.zones
        for zone in zones:
            if zone.name == zone_name:
                return zone
        wanted = zone_name.strip().lower()
        matches = [z for z in zones if z.name.strip().lower() == wanted]
        if len(matches) == 1:
            return matches[0]
        raise ToolError("not_found", f"No zone named {zone_name!r}",
                        {"zones": [z.name for z in zones]})

    @staticmethod
    def _named(error: Dict[str, str], config: Dict[str, Any]) -> Dict[str, str]:
        match = re.match(r"^zones\[(\d+)\](.*)$", error["path"])
        if match:
            zones = config.get("zones", [])
            idx = int(match.group(1))
            if idx < len(zones) and isinstance(zones[idx], dict) and zones[idx].get("name"):
                return {"path": f'zones["{zones[idx]["name"]}"]{match.group(2)}', "message": error["message"]}
        return error

    def _errors(self, config: Dict[str, Any]) -> List[Dict[str, str]]:
        errors = validate(config, self._schema)
        errors += checks.check_config(config, self._dev_lookup, self._var_lookup, self._fan_lookup)
        return [self._named(e, config) for e in errors]

    def _commit(self, before: Dict[str, Any], after: Dict[str, Any], dry_run: bool,
                result: Dict[str, Any]) -> Dict[str, Any]:
        known = {(e["path"], e["message"]) for e in self._errors(before)}
        new_errors = [e for e in self._errors(after) if (e["path"], e["message"]) not in known]
        if new_errors:
            raise ToolError("validation", "The change does not pass Auto Fan's config checks; nothing was saved",
                            {"errors": new_errors})
        changes = config_changes(before, after)
        out = dict(result)
        out["dry_run"] = bool(dry_run)
        out["changes"] = changes[:MAX_CHANGES]
        if len(changes) > MAX_CHANGES:
            out["changes_truncated"] = len(changes) - MAX_CHANGES
        if not changes:
            out["saved"] = False
            out["message"] = "Nothing changed; the config was not saved"
            return out
        if dry_run:
            out["saved"] = False
            out["message"] = "Dry run: validated, not saved"
            return out
        # automatic backup of the previous file, atomic write, plugin reload
        out["backup_file"] = self._editor.save_config(after)
        out["saved"] = True
        return out

    def _saved_zone(self, zone_name: str, fallback: Dict[str, Any]) -> Dict[str, Any]:
        """The zone as now on disk (the reload adds its device link)."""
        try:
            config = self._load()
            return config["zones"][self._zone_index(config, zone_name)]
        except ToolError:
            return fallback

    def _zone_defaults(self) -> Dict[str, Any]:
        zone_schema = self._schema["properties"]["zones"]["items"]
        defaults = schema_defaults(zone_schema, self._schema) or {}
        for key in MANAGED_ZONE_KEYS:
            if key != "enabled":
                defaults.pop(key, None)
        return defaults

    # ------------------------------------------------------------------
    # config: reads

    def get_config(self) -> Dict[str, Any]:
        config = self._load()
        return {"config": config,
                "zones": [{"zone_index": i, "name": z.get("name")} for i, z in enumerate(config["zones"])]}

    def list_zones(self) -> Dict[str, Any]:
        config = self._load()
        agent = self._optional_agent()
        live = {z.name: z for z in agent.config.zones} if agent is not None else {}
        zones = []
        for i, zone_d in enumerate(config["zones"]):
            entry = {"name": zone_d.get("name"), "zone_index": i,
                     "fan_dev_id": zone_d.get("fan_dev_id"), "indigo_dev_id": zone_d.get("indigo_dev_id")}
            zone = live.get(zone_d.get("name"))
            if zone is not None:
                try:
                    entry.update({
                        "enabled": zone.enabled,
                        "locked": bool(zone.locked),
                        "temporary_offset": zone.temporary_offset if zone.temporary_offset_active() else None,
                        "open_recommendations": len(agent.recommender.open_for_zone(zone.name)),
                    })
                except Exception as e:
                    entry["status_error"] = str(e)
            zones.append(entry)
        out = {"zones": zones}
        if agent is not None:
            try:
                out["plugin_enabled"] = bool(agent.config.enabled)
            except Exception:
                pass
        return out

    def get_zone(self, zone_name: str) -> Dict[str, Any]:
        config = self._load()
        i = self._zone_index(config, zone_name)
        return {"zone_index": i, "zone": config["zones"][i]}

    # ------------------------------------------------------------------
    # config: writes

    def create_zone(self, zone: Dict[str, Any], dry_run: bool = False) -> Dict[str, Any]:
        _require_dict(zone, "zone")
        managed = sorted(set(zone) & set(MANAGED_ZONE_KEYS))
        if managed:
            raise ToolError("validation", "; ".join(MANAGED_ZONE_KEYS[k] for k in managed),
                            {"refused_keys": managed})
        name = zone.get("name")
        if not isinstance(name, str) or not name.strip():
            raise ToolError("validation", "zone.name is required")
        if zone.get("fan_dev_id") is None:
            raise ToolError("validation", "zone.fan_dev_id is required: the fan this zone drives")
        before = self._load()
        if name.strip().lower() in {str(n).strip().lower() for n in self._zone_names(before)}:
            raise ToolError("conflict", f"A zone named {name!r} already exists")
        new_zone = self._zone_defaults()
        deep_merge(new_zone, zone)
        after = copy.deepcopy(before)
        after["zones"].append(new_zone)
        out = self._commit(before, after, dry_run, {"zone_name": name})
        out["zone"] = self._saved_zone(name, new_zone) if out.get("saved") else new_zone
        if out.get("saved"):
            out["note"] = (f"Zone created and enabled; Auto Fan created its Indigo device "
                           f"'Auto Fan - {name}' and now drives the fan")
        return out

    def update_zone(self, zone_name: str, zone: Dict[str, Any], dry_run: bool = False) -> Dict[str, Any]:
        _require_dict(zone, "zone")
        before = self._load()
        i = self._zone_index(before, zone_name)
        current = before["zones"][i]
        managed = sorted(set(zone) & set(MANAGED_ZONE_KEYS))
        if managed:
            raise ToolError("validation", "; ".join(MANAGED_ZONE_KEYS[k] for k in managed),
                            {"refused_keys": managed})
        if "name" in zone and zone["name"] != current.get("name"):
            raise ToolError("validation",
                            "Renaming a zone is not available through MCP: its locks, comfort offsets, "
                            "manual-change record and learning are kept by zone name. Rename it in the "
                            "Auto Fan web editor if you accept starting that history over.")
        after = copy.deepcopy(before)
        deep_merge(after["zones"][i], zone)
        out = self._commit(before, after, dry_run, {"zone_name": current.get("name")})
        out["zone"] = (self._saved_zone(current.get("name"), after["zones"][i])
                       if out.get("saved") else after["zones"][i])
        return out

    def delete_zone(self, zone_name: str) -> Dict[str, Any]:
        before = self._load()
        i = self._zone_index(before, zone_name)
        zone_d = before["zones"][i]
        name = zone_d.get("name")
        # The running zone's link first: the file's can be stale when a zone
        # device was deleted by hand and replaced since the last reload
        agent = self._optional_agent()
        live = next((z for z in agent.config.zones if z.name == name), None) if agent else None
        dev_id = getattr(live, "_indigo_dev_id", None) or zone_d.get("indigo_dev_id")
        after = copy.deepcopy(before)
        after["zones"].pop(i)
        out = self._commit(before, after, False, {"zone_name": name})
        from auto_fan.auto_fan_config import delete_zone_device
        out["device_deleted"] = delete_zone_device(dev_id, name, logger) if out.get("saved") else False
        out["device_id"] = dev_id
        out["note"] = ("The zone stopped driving its fan. Its manual-change records stay in the "
                       "history; its lock and comfort offset are gone.")
        return out

    def update_zone_season(self, zone_name: str, seasons: List[str], ideal_temp: Optional[Dict] = None,
                           night_window: Optional[Dict] = None, night_speed_limits: Optional[Dict] = None,
                           comfort_offset: Optional[Dict] = None, fan_curve: Optional[Dict] = None,
                           dry_run: bool = False) -> Dict[str, Any]:
        if isinstance(seasons, str):
            seasons = [seasons]
        if not isinstance(seasons, list) or not seasons:
            raise ToolError("validation", f"seasons must be a non-empty list of {list(SEASONS)}")
        bad = [s for s in seasons if s not in SEASONS]
        if bad:
            raise ToolError("validation", f"unknown seasons {bad}; use {list(SEASONS)}")
        given = {"ideal_temp": ideal_temp, "night_window": night_window,
                 "night_speed_limits": night_speed_limits, "comfort_offset": comfort_offset,
                 "fan_curve": fan_curve}
        given = {k: v for k, v in given.items() if v is not None}
        if not given:
            raise ToolError("validation", f"give at least one of {sorted(SEASON_SECTIONS)}")
        for key, value in given.items():
            _require_dict(value, key)
            _check_keys(value, SEASON_SECTIONS[key][1], key)
        if fan_curve is not None:
            if "points" in fan_curve and "speeds" in fan_curve:
                raise ToolError("validation", "fan_curve takes points or speeds, not both")
            if not ({"points", "speeds", "temperature_range"} & set(fan_curve)):
                raise ToolError("validation", "fan_curve needs points, speeds or temperature_range")

        before = self._load()
        i = self._zone_index(before, zone_name)
        after = copy.deepcopy(before)
        zone = after["zones"][i]
        defaults = self._zone_defaults()
        for season in dict.fromkeys(seasons):
            for key, value in given.items():
                if key == "night_speed_limits":
                    night = _obj(_obj(zone, "modifiers"), "nighttime")
                    if not isinstance(night.get(season), dict):
                        night[season] = copy.deepcopy(
                            defaults.get("modifiers", {}).get("nighttime", {}).get(season, {}))
                    clamp = night[season]
                    if "min_pct" in value:
                        clamp["clamp_min_pct"] = value["min_pct"]
                    if "max_pct" in value:
                        clamp["clamp_max_pct"] = value["max_pct"]
                    continue
                section = SEASON_SECTIONS[key][0]
                block = _obj(zone, section)
                if not isinstance(block.get(season), dict):
                    block[season] = copy.deepcopy(defaults.get(section, {}).get(season, {}))
                if key == "fan_curve":
                    block[season] = self._new_curve(block[season], value)
                else:
                    deep_merge(block[season], value)
        out = self._commit(before, after, dry_run, {"zone_name": zone.get("name"), "seasons": seasons})
        saved_zone = self._saved_zone(zone.get("name"), zone) if out.get("saved") else zone
        out["zone_seasons"] = {s: self._season_view(saved_zone, s) for s in dict.fromkeys(seasons)}
        return out

    @staticmethod
    def _new_curve(current: Dict[str, Any], change: Dict[str, Any]) -> Dict[str, Any]:
        curve = copy.deepcopy(current) if isinstance(current, dict) else {}
        old_range = curve.get("temperature_range") or 3
        new_range = change.get("temperature_range", old_range)
        if not _is_int(new_range):
            raise ToolError("validation", "fan_curve.temperature_range must be an integer 1-5 (°F)")
        if "speeds" in change:
            speeds = change["speeds"]
            if not isinstance(speeds, list) or not 3 <= len(speeds) <= 11 or not all(_num(s) for s in speeds):
                raise ToolError("validation", "fan_curve.speeds must be 3-11 numbers (fan %), lowest offset first")
            n = len(speeds)
            curve["points"] = [{"offset": round(-new_range + k * 2 * new_range / (n - 1), 2), "speed": s}
                               for k, s in enumerate(speeds)]
        elif "points" in change:
            points = change["points"]
            if not isinstance(points, list):
                raise ToolError("validation", "fan_curve.points must be a list of {offset, speed}")
            curve["points"] = copy.deepcopy(points)
        elif new_range != old_range and isinstance(curve.get("points"), list):
            # only the range changed: stretch the existing points to it
            curve["points"] = [dict(p, offset=round(p["offset"] * new_range / old_range, 2))
                               if isinstance(p, dict) and _num(p.get("offset")) else p
                               for p in curve["points"]]
        curve["temperature_range"] = new_range
        if isinstance(curve.get("points"), list):
            curve["num_points"] = len(curve["points"])
        return curve

    @staticmethod
    def _season_view(zone: Dict[str, Any], season: str) -> Dict[str, Any]:
        night = ((zone.get("modifiers") or {}).get("nighttime") or {}).get(season) or {}
        return {
            "ideal_temp": (zone.get("seasonal_ideal_temp") or {}).get(season),
            "night_window": (zone.get("night_window") or {}).get(season),
            "night_speed_limits": {"min_pct": night.get("clamp_min_pct"), "max_pct": night.get("clamp_max_pct")},
            "comfort_offset": (zone.get("comfort_offset") or {}).get(season),
            "fan_curve": (zone.get("seasonal_curves") or {}).get(season),
        }

    def update_plugin_config(self, plugin_config: Dict[str, Any], dry_run: bool = False) -> Dict[str, Any]:
        _require_dict(plugin_config, "plugin_config")
        _check_keys(plugin_config, self._schema["properties"]["plugin_config"]["properties"], "plugin_config")
        before = self._load()
        after = copy.deepcopy(before)
        after["plugin_config"].update(copy.deepcopy(plugin_config))
        out = self._commit(before, after, dry_run, {})
        out["plugin_config"] = after["plugin_config"]
        return out

    # ------------------------------------------------------------------
    # backups

    def list_backups(self) -> Dict[str, Any]:
        return {
            "manual": sorted(self._editor.list_manual_backups(), reverse=True),
            "auto": [os.path.basename(p) for p in self._editor.list_auto_backups()],
        }

    def create_backup(self) -> Dict[str, Any]:
        self._load()   # refuse to back up a file that is not a readable config
        return {"backup_file": self._editor.create_manual_backup()}

    def restore_backup(self, backup_type: str, backup_file: str) -> Dict[str, Any]:
        if backup_type not in ("manual", "auto"):
            raise ToolError("validation", "backup_type must be 'manual' or 'auto'")
        if not isinstance(backup_file, str) or not BACKUP_NAME.match(backup_file) \
                or not backup_file.startswith(f"{backup_type}_backup_"):
            raise ToolError("validation", f"backup_file must be a {backup_type} backup filename from list_backups")
        folder = self._editor.backup_dir if backup_type == "manual" else self._editor.auto_backup_dir
        path = os.path.join(str(folder), backup_file)
        if not os.path.exists(path):
            raise ToolError("not_found", f"No {backup_type} backup named {backup_file!r}")
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception as e:
            raise ToolError("validation", f"The backup is not readable JSON: {e}") from e
        if not isinstance(data, dict) or not isinstance(data.get("zones"), list):
            raise ToolError("validation", "The backup is not an Auto Fan config")
        before = self._load()
        changes = config_changes(before, data)
        # save_config backs up the current file first, so a restore can be undone
        previous = self._editor.save_config(data)
        return {"restored": True, "backup_file": backup_file,
                "previous_config_backup": previous,
                "changes": changes[:MAX_CHANGES]}

    # ------------------------------------------------------------------
    # runtime

    def get_zone_status(self, zone_name: Optional[str] = None) -> Dict[str, Any]:
        agent = self._agent()
        zones = [self._agent_zone(agent, zone_name)] if zone_name is not None else list(agent.config.zones)
        out = {"zones": [agent.zone_breakdown(z) for z in zones]}
        try:
            out["plugin_enabled"] = bool(agent.config.enabled)
            out["home"] = bool(agent.config.is_home())
        except Exception as e:
            out["plugin_state_error"] = str(e)
        return out

    @staticmethod
    def _offset_view(zone) -> Dict[str, Any]:
        active = zone.temporary_offset_active()
        return {
            "zone_name": zone.name,
            "temporary_offset": ({"value": zone.temporary_offset, "expires": _iso(zone.temporary_offset_expires),
                                  "source": zone.temporary_offset_source} if active else None),
            "standing_offset": zone.standing_offset_value(),
            "effective_ideal": zone.get_ideal_temperature(),
            "target_speed_pct": zone._target_speed_pct,
            "locked": bool(zone.locked),
        }

    def set_comfort_offset(self, zone_name: str, offset: float, until: str = "daily_reset",
                           hours: Optional[float] = None) -> Dict[str, Any]:
        if not _num(offset):
            raise ToolError("validation", "offset must be a number of °F")
        if offset == 0:
            raise ToolError("validation", "offset 0 sets nothing; use clear_comfort_offset to remove an offset")
        if abs(offset) > checks.OFFSET_LIMIT or abs(offset / checks.OFFSET_STEP - round(offset / checks.OFFSET_STEP)) > 1e-9:
            raise ToolError("validation", f"offset must be within ±{checks.OFFSET_LIMIT:g}°F in "
                                          f"{checks.OFFSET_STEP:g}° steps (negative = cooler)")
        if until not in UNTIL_CHOICES:
            raise ToolError("validation", f"until must be one of {list(UNTIL_CHOICES)}")
        if until == "hours":
            if not _num(hours) or not 0 < hours <= 24:
                raise ToolError("validation", "until 'hours' needs hours between 0 and 24")
        agent = self._agent()
        zone = self._agent_zone(agent, zone_name)
        if not agent.set_comfort_offset(zone.name, float(offset), until=until,
                                        hours=hours if until == "hours" else None, source=MCP_SOURCE):
            raise ToolError("internal", f"Auto Fan did not accept the offset for {zone.name!r}")
        return self._offset_view(zone)

    def clear_comfort_offset(self, zone_name: str) -> Dict[str, Any]:
        agent = self._agent()
        zone = self._agent_zone(agent, zone_name)
        if not zone.temporary_offset_active():
            out = self._offset_view(zone)
            out.update({"cleared": False, "message": "The zone has no temporary comfort offset"})
            return out
        agent.clear_comfort_offset(zone.name, source=MCP_SOURCE)
        out = self._offset_view(zone)
        out["cleared"] = True
        return out

    def clear_lock(self, zone_name: Optional[str] = None, all_zones: bool = False) -> Dict[str, Any]:
        if (zone_name is None) == (not all_zones):
            raise ToolError("validation", "give zone_name, or all_zones=true (not both)")
        agent = self._agent()
        zones = list(agent.config.zones) if all_zones else [self._agent_zone(agent, zone_name)]
        locked = [z.name for z in zones if z.locked]
        if all_zones:
            agent.reset_locks(None, reason="cleared through MCP")
        elif locked:
            agent.reset_locks(locked[0], reason="cleared through MCP")
        return {"released": locked,
                "not_locked": [z.name for z in zones if z.name not in locked],
                "target_speed_pct": {z.name: z._target_speed_pct for z in zones}}

    # ------------------------------------------------------------------
    # comfort learning

    def list_recommendations(self, zone_name: Optional[str] = None, status: str = "open") -> Dict[str, Any]:
        if status not in REC_STATUSES:
            raise ToolError("validation", f"status must be one of {list(REC_STATUSES)}")
        agent = self._agent()
        if zone_name is not None:
            try:
                zone_name = self._agent_zone(agent, zone_name).name
            except ToolError:
                pass   # a deleted zone's recommendations are still listed by exact name
        items = []
        for rec in agent.recommender.recommendations():
            if status != "all" and rec.get("status") != status:
                continue
            if zone_name is not None and rec.get("zone") != zone_name:
                continue
            items.append(rec)
        items.sort(key=lambda r: str(r.get("created", "")), reverse=True)
        return {"recommendations": items, "count": len(items)}

    def decide_recommendation(self, rec_id: str, decision: str) -> Dict[str, Any]:
        if decision not in ("apply", "dismiss"):
            raise ToolError("validation", "decision must be 'apply' or 'dismiss'")
        if not isinstance(rec_id, str) or not rec_id:
            raise ToolError("validation", "rec_id must be a recommendation id from list_recommendations")
        agent = self._agent()
        rec = next((r for r in agent.recommender.recommendations() if r.get("id") == rec_id), None)
        if rec is None:
            raise ToolError("not_found", f"No recommendation with id {rec_id!r}")
        if rec.get("status") != "open":
            raise ToolError("conflict", f"Recommendation {rec_id} is {rec.get('status')}, not open", {"recommendation": rec})
        handler = agent.apply_recommendation if decision == "apply" else agent.dismiss_recommendation
        ok, message = handler(rec_id)
        if not ok:
            raise ToolError("conflict", message)
        # applying reloads the plugin; read the record from the current agent
        current = self._optional_agent() or agent
        after = next((r for r in current.recommender.recommendations() if r.get("id") == rec_id), rec)
        return {"message": message, "recommendation": after}

    def get_override_summary(self, days: int = 30, zone_name: Optional[str] = None,
                             recent_records: int = 0) -> Dict[str, Any]:
        if not _is_int(days) or not 1 <= days <= 400:
            raise ToolError("validation", "days must be an integer 1-400")
        if not _is_int(recent_records) or not 0 <= recent_records <= 200:
            raise ToolError("validation", "recent_records must be an integer 0-200")
        agent = self._agent()
        if zone_name is not None:
            try:
                zone_name = self._agent_zone(agent, zone_name).name
            except ToolError:
                pass
        rows = [r for r in agent.override_log.summarize(days=days)
                if zone_name is None or r.get("zone") == zone_name]
        out = {"days": days, "summary": rows}
        if recent_records:
            from auto_fan import clock
            records = [r for r in agent.override_log.records_since(clock.now() - timedelta(days=days))
                       if zone_name is None or r.get("zone") == zone_name]
            out["recent_records"] = records[-recent_records:]
        return out
