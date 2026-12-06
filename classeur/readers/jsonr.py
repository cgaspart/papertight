"""Generic JSON reader: knows no format. Each object becomes one element, located by its JSON path."""
import json
import re
from pathlib import Path

from classeur.readers import Element, ReadResult, decode_text

_IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def _child_path(path: str, key: str) -> str:
    return f"{path}.{key}" if _IDENTIFIER.fullmatch(key) else f"{path}[{json.dumps(key, ensure_ascii=False)}]"


def _is_scalar(value) -> bool:
    return value is None or isinstance(value, (str, int, float, bool))


def _render(value) -> str:
    return value if isinstance(value, str) else json.dumps(value)  # true/false, numbers as written in JSON


def _flatten(obj: dict, path: str, prefix: str, fields: list[str], lists: list[tuple[str, list]]) -> None:
    """Collects `key: value` leaves (nested dicts as dotted keys) and the lists of objects to walk separately."""
    for key, value in obj.items():
        key = str(key)
        if value is None:
            continue
        if isinstance(value, dict):
            _flatten(value, _child_path(path, key), f"{prefix}{key}.", fields, lists)
        elif isinstance(value, list) and all(_is_scalar(v) for v in value):
            rendered = [_render(v) for v in value if v is not None]
            if rendered:
                fields.append(f"{prefix}{key}: {', '.join(rendered)}")
        elif isinstance(value, list):
            lists.append((_child_path(path, key), value))
        else:
            fields.append(f"{prefix}{key}: {_render(value)}")


def _list_elements(items: list, path: str) -> list[Element]:
    out, scalars = [], []
    for i, item in enumerate(items):
        if isinstance(item, (dict, list)):
            out += json_elements(item, f"{path}[{i}]", in_list=True)
        elif item is not None:
            scalars.append(_render(item))
    if scalars:
        out.append(Element("values", ", ".join(scalars), locator={"path": path}))
    return out


def json_elements(value, path: str = "$", in_list: bool = False) -> list[Element]:
    if isinstance(value, dict):
        fields, lists = [], []
        _flatten(value, path, "", fields, lists)
        out = [Element("item" if in_list else "fields", " | ".join(fields), locator={"path": path})] if fields else []
        for list_path, items in lists:
            out += _list_elements(items, list_path)
        return out
    if isinstance(value, list):
        return _list_elements(value, path)
    return [] if value is None else [Element("values", _render(value), locator={"path": path})]


def read_json(path: Path) -> ReadResult:
    return ReadResult(method="json", elements=json_elements(json.loads(decode_text(path.read_bytes()))))
