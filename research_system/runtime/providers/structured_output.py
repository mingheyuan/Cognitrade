"""Normalize Pydantic JSON Schema for the Codex structured-output contract."""
from copy import deepcopy


def _has_open_map(node: object) -> bool:
    match node:
        case list():
            return any(_has_open_map(child) for child in node)
        case dict():
            if node.get("type") == "object" and (
                isinstance(node.get("additionalProperties"), dict)
                or node.get("additionalProperties") is True
                or (not node.get("properties") and node.get("additionalProperties") is not False)
            ):
                return True
            return any(_has_open_map(child) for child in node.values())
        case _:
            return False


def _close_objects(node: object) -> None:
    if isinstance(node, list):
        for item in node:
            _close_objects(item)
    elif isinstance(node, dict):
        if node.get("type") == "object":
            node["additionalProperties"] = False
            node["required"] = list(node.get("properties", {}))
        if node.get("default", ...) is None:
            node.pop("default")
        for child in node.values():
            if isinstance(child, (dict, list)):
                _close_objects(child)


def strict_schema(schema: dict[str, object]) -> dict[str, object] | None:
    # Closing arbitrary keyed maps would erase report dimensions and evidence fields.
    if _has_open_map(schema):
        return None
    value = deepcopy(schema)
    _close_objects(value)
    return value
