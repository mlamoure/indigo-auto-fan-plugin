"""
Dependency-free JSON-schema validator for the Auto Fan config schema.

Covers the keywords config_schema.json uses: type, enum, minimum, maximum,
properties, required, items and local $ref ("#/definitions/<name>"). Other
keywords (title, tooltip, default, x-*) are ignored. A hand-rolled walker is
used because Indigo plugins cannot easily bundle compiled dependencies.

Errors are {"path": "zones[2].seasonal_curves.fall.points[0].speed",
"message": "..."} dicts so an AI caller can correct itself precisely.
"""

from typing import Any, Dict, List, Optional

# bool is a subclass of int in Python; integer/number checks must exclude it
_TYPE_CHECKS = {
    "object": lambda v: isinstance(v, dict),
    "array": lambda v: isinstance(v, list),
    "string": lambda v: isinstance(v, str),
    "boolean": lambda v: isinstance(v, bool),
    "integer": lambda v: isinstance(v, int) and not isinstance(v, bool),
    "number": lambda v: isinstance(v, (int, float)) and not isinstance(v, bool),
}


def resolve_ref(schema: Dict[str, Any], root: Dict[str, Any]) -> Dict[str, Any]:
    """Follow a local "$ref" ("#/definitions/name") to its schema."""
    ref = schema.get("$ref")
    if not ref:
        return schema
    if not ref.startswith("#/"):
        raise ValueError(f"unsupported $ref {ref!r}")
    node: Any = root
    for part in ref[2:].split("/"):
        node = node[part]
    return resolve_ref(node, root)


def validate(instance: Any, schema: Dict[str, Any], root: Optional[Dict[str, Any]] = None,
             path: str = "") -> List[Dict[str, str]]:
    """Validate `instance` against `schema`, returning a list of errors."""
    root = root if root is not None else schema
    schema = resolve_ref(schema, root)
    errors: List[Dict[str, str]] = []
    label = path or "(root)"

    # null is "unset" everywhere: the web editor (WTForms) writes None for
    # empty optional fields and the plugin treats them as absent
    if instance is None:
        return errors

    expected_type = schema.get("type")
    if expected_type is not None:
        check = _TYPE_CHECKS.get(expected_type)
        if check is not None and not check(instance):
            errors.append({"path": label,
                           "message": f"expected {expected_type}, got {type(instance).__name__}"})
            return errors  # deeper checks are meaningless after a type mismatch

    if "enum" in schema and instance not in schema["enum"]:
        errors.append({"path": label, "message": f"value {instance!r} is not one of {schema['enum']!r}"})

    if isinstance(instance, (int, float)) and not isinstance(instance, bool):
        if "minimum" in schema and instance < schema["minimum"]:
            errors.append({"path": label, "message": f"value {instance} is below minimum {schema['minimum']}"})
        if "maximum" in schema and instance > schema["maximum"]:
            errors.append({"path": label, "message": f"value {instance} is above maximum {schema['maximum']}"})

    if isinstance(instance, dict):
        required = schema.get("required", [])
        for key in required if isinstance(required, list) else []:
            if key not in instance:
                errors.append({"path": label, "message": f"required property '{key}' is missing"})
        for key, sub_schema in schema.get("properties", {}).items():
            if key in instance:
                errors.extend(validate(instance[key], sub_schema, root, f"{path}.{key}" if path else key))

    if isinstance(instance, list) and "items" in schema:
        for i, item in enumerate(instance):
            errors.extend(validate(item, schema["items"], root, f"{path}[{i}]"))

    return errors


def schema_defaults(schema: Dict[str, Any], root: Dict[str, Any]) -> Any:
    """The default value a schema node describes: its "default", or for an
    object without one, an object of its properties' defaults (properties
    without a default are left out)."""
    schema = resolve_ref(schema, root)
    if "default" in schema:
        value = schema["default"]
        # copy mutable defaults so callers can change them freely
        return [dict(v) if isinstance(v, dict) else v for v in value] if isinstance(value, list) else value
    if schema.get("type") == "object" and "properties" in schema:
        out = {}
        for key, sub in schema["properties"].items():
            value = schema_defaults(sub, root)
            if value is not None and value != {}:
                out[key] = value
        return out
    return None
