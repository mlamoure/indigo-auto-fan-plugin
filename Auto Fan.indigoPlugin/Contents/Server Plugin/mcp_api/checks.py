"""
Auto Fan rules the JSON schema cannot express. Same error shape as the
validator: {"path": ..., "message": ...}, with zone paths by index (the tool
service renames them to zone names).

Device and variable existence is checked through injectable lookups so the
rules stay testable outside Indigo.
"""

from typing import Any, Callable, Dict, List, Optional

SEASONS = ("spring", "summer", "fall", "winter")
OFFSET_LIMIT = 3.0       # comfort offsets: degrees F either way (auto_fan.comfort)
OFFSET_STEP = 0.5
IDEAL_MIN, IDEAL_MAX = 40.0, 100.0   # plausible ideal temperatures, °F

Lookup = Callable[[int], Optional[str]]   # id -> problem text, or None when fine


def _num(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _check_curve(curve: Any, path: str, errors: List[Dict[str, str]]) -> None:
    if not isinstance(curve, dict):
        return
    points = curve.get("points")
    if points is None:
        return
    if not isinstance(points, list) or not points:
        errors.append({"path": f"{path}.points", "message": "a fan curve needs at least one point"})
        return
    offsets = [p.get("offset") for p in points if isinstance(p, dict)]
    if len(offsets) != len(points) or not all(_num(o) for o in offsets):
        return  # the schema reports malformed points
    if any(b <= a for a, b in zip(offsets, offsets[1:])):
        errors.append({"path": f"{path}.points",
                       "message": f"point offsets must strictly increase, got {offsets}"})
    rng = curve.get("temperature_range")
    if _num(rng):
        outside = [o for o in offsets if abs(o) > rng + 1e-9]
        if outside:
            errors.append({"path": f"{path}.points",
                           "message": f"offsets {outside} are outside the curve's ±{rng}°F temperature_range"})
    num = curve.get("num_points")
    if _num(num) and num != len(points):
        errors.append({"path": f"{path}.num_points",
                       "message": f"num_points is {num} but the curve has {len(points)} points"})


def _check_ideal(cfg: Any, zone: Dict[str, Any], path: str, errors: List[Dict[str, str]],
                 var_lookup: Lookup) -> None:
    if not isinstance(cfg, dict):
        return
    source = cfg.get("source", "static")
    if source == "static":
        value = cfg.get("value")
        if _num(value) and not IDEAL_MIN <= value <= IDEAL_MAX:
            errors.append({"path": f"{path}.value",
                           "message": f"ideal temperature {value}°F is outside {IDEAL_MIN:g}–{IDEAL_MAX:g}°F"})
    elif source == "variable":
        if cfg.get("var_id") is None:
            errors.append({"path": f"{path}.var_id", "message": "source 'variable' needs var_id"})
        else:
            problem = var_lookup(cfg["var_id"])
            if problem:
                errors.append({"path": f"{path}.var_id", "message": problem})
    elif source == "thermostat" and zone.get("thermostat_dev_id") is None:
        errors.append({"path": f"{path}.source", "message": "source 'thermostat' needs the zone's thermostat_dev_id"})
    if cfg.get("max_temp_enabled") and not _num(cfg.get("max_temp_value")):
        errors.append({"path": f"{path}.max_temp_value", "message": "max_temp_enabled needs a numeric max_temp_value"})


def check_config(config: Dict[str, Any], dev_lookup: Lookup, var_lookup: Lookup,
                 fan_lookup: Lookup) -> List[Dict[str, str]]:
    """Return the rule errors in a full Auto Fan config document."""
    errors: List[Dict[str, str]] = []
    plugin = config.get("plugin_config") or {}
    if isinstance(plugin, dict):
        for key in ("weather_dev_id",):
            if plugin.get(key) is not None:
                problem = dev_lookup(plugin[key])
                if problem:
                    errors.append({"path": f"plugin_config.{key}", "message": problem})
        for key in ("away_var_id", "season_var_id"):
            if plugin.get(key) is not None:
                problem = var_lookup(plugin[key])
                if problem:
                    errors.append({"path": f"plugin_config.{key}", "message": problem})
        for key in ("default_lock_duration", "default_lock_extension_duration", "max_lock_hours"):
            if _num(plugin.get(key)) and plugin[key] < 0:
                errors.append({"path": f"plugin_config.{key}", "message": "must not be negative"})
        if plugin.get("season_detection_mode") == "variable" and plugin.get("season_var_id") is None:
            errors.append({"path": "plugin_config.season_var_id",
                           "message": "season_detection_mode 'variable' needs season_var_id"})

    seen = {}
    for i, zone in enumerate(config.get("zones") or []):
        if not isinstance(zone, dict):
            continue
        zp = f"zones[{i}]"
        name = zone.get("name")
        if not isinstance(name, str) or not name.strip():
            errors.append({"path": f"{zp}.name", "message": "a zone needs a non-empty name"})
        else:
            key = name.strip().lower()
            if key in seen:
                errors.append({"path": f"{zp}.name",
                               "message": f"zone name {name!r} is already used by another zone"})
            seen[key] = i

        sensors = zone.get("temp_sensor_dev_ids")
        if not isinstance(sensors, list) or not sensors:
            errors.append({"path": f"{zp}.temp_sensor_dev_ids", "message": "at least one temperature sensor is required"})

        if zone.get("fan_dev_id") is not None:
            problem = fan_lookup(zone["fan_dev_id"])
            if problem:
                errors.append({"path": f"{zp}.fan_dev_id", "message": problem})
        if zone.get("thermostat_dev_id") is not None:
            problem = dev_lookup(zone["thermostat_dev_id"])
            if problem:
                errors.append({"path": f"{zp}.thermostat_dev_id", "message": problem})
        for key in ("temp_sensor_dev_ids", "presence_dev_ids", "humidity_dev_ids"):
            ids = zone.get(key)
            if isinstance(ids, list):
                for j, dev_id in enumerate(ids):
                    problem = dev_lookup(dev_id) if dev_id is not None else "device id is null"
                    if problem:
                        errors.append({"path": f"{zp}.{key}[{j}]", "message": problem})

        for key in ("lock_duration", "lock_extension_duration"):
            if _num(zone.get(key)) and zone[key] < -1:
                errors.append({"path": f"{zp}.{key}", "message": "use minutes ≥ 0, or -1 for the plugin default"})

        offsets = zone.get("comfort_offset")
        if isinstance(offsets, dict):
            for season, periods in offsets.items():
                if not isinstance(periods, dict):
                    continue
                for period, value in periods.items():
                    if not _num(value):
                        continue
                    if abs(value) > OFFSET_LIMIT + 1e-9 or abs(value / OFFSET_STEP - round(value / OFFSET_STEP)) > 1e-9:
                        errors.append({"path": f"{zp}.comfort_offset.{season}.{period}",
                                       "message": f"comfort offset {value} must be within ±{OFFSET_LIMIT:g}°F in {OFFSET_STEP:g}° steps"})

        curves = zone.get("seasonal_curves")
        if isinstance(curves, dict):
            for season, curve in curves.items():
                _check_curve(curve, f"{zp}.seasonal_curves.{season}", errors)

        ideals = zone.get("seasonal_ideal_temp")
        if isinstance(ideals, dict):
            for season, cfg in ideals.items():
                _check_ideal(cfg, zone, f"{zp}.seasonal_ideal_temp.{season}", errors, var_lookup)

        night = ((zone.get("modifiers") or {}).get("nighttime") or {}) if isinstance(zone.get("modifiers"), dict) else {}
        if isinstance(night, dict):
            for season, clamp in night.items():
                if isinstance(clamp, dict) and _num(clamp.get("clamp_min_pct")) and _num(clamp.get("clamp_max_pct")):
                    if clamp["clamp_min_pct"] > clamp["clamp_max_pct"]:
                        errors.append({"path": f"{zp}.modifiers.nighttime.{season}",
                                       "message": f"night minimum {clamp['clamp_min_pct']}% is above the maximum {clamp['clamp_max_pct']}%"})
    return errors
