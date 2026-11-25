"""``${...}`` references in workflow step arguments, and step ``if:`` conditions.

``${input.x}``, ``${steps.<id>.result.<path>}``, ``${item}`` and ``${index}`` (inside ``for_each``). A numeric
path segment indexes a list. A value that is exactly one reference keeps its type; a reference inside a
longer string is interpolated as text (JSON for non-strings).

A ``*`` segment maps the rest of the path over every element of a list and concatenates the results, so
``${steps.parse.result.*.low_quality}`` is one flat list of every document's low-quality pages and
``${steps.parse.result.*.markdown_file_id}`` a list of IDs. With ``?``, elements missing the path are
left out.

``${path?}`` resolves to null when the path is missing (a skipped step's result is null), instead of failing.
``${a ?? b}`` takes ``b`` when ``a`` is missing or null; the last alternative fails unless it ends in ``?``.

Conditions (``if:``) take one of three forms: ``${ref}`` (truthy), ``<value> in ${ref}`` and
``${ref} == <value>`` / ``${ref} != <value>``, where ``<value>`` is a JSON literal or a bare word.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal

_PATH = r"[A-Za-z_][\w-]*(?:\.(?:[\w-]+|\*))*"
_EXPR = rf"{_PATH}\??(?:\s*\?\?\s*{_PATH}\??)*"
REFERENCE = re.compile(rf"\$\{{\s*({_EXPR})\s*\}}")
_COALESCE = re.compile(r"\?\?(?=\s*[A-Za-z_])")
ROOTS = frozenset({"input", "steps", "item", "index"})

_LITERAL = r"\"(?:[^\"\\]|\\.)*\"|'[^']*'|-?\d+(?:\.\d+)?|[A-Za-z_][\w.-]*"
_REF = rf"\$\{{\s*{_EXPR}\s*\}}"
_IN = re.compile(rf"^\s*(?P<value>{_LITERAL})\s+in\s+(?P<ref>{_REF})\s*$")
_COMPARE = re.compile(rf"^\s*(?P<ref>{_REF})\s*(?P<op>==|!=)\s*(?P<value>{_LITERAL})\s*$")


class TemplateError(ValueError):
    pass


def lookup(path: str, scope: Mapping[str, Any], *, optional: bool = False) -> Any:
    root, *rest = path.split(".")
    if root not in ROOTS:
        raise TemplateError(f"${{{path}}}: unknown root {root!r} (use input, steps, item or index)")
    if root not in scope:
        raise TemplateError(f"${{{path}}}: {root!r} is not available here")
    return _walk(scope[root], rest, root, path, optional)


def _walk(value: Any, parts: list[str], walked: str, path: str, optional: bool) -> Any:
    for i, part in enumerate(parts):
        if part == "*":
            if not isinstance(value, list):
                if optional:
                    return None
                raise TemplateError(f"${{{path}}}: '*' needs a list at {walked!r}")
            found: list[Any] = []
            for element in value:
                each = _walk(element, parts[i + 1 :], f"{walked}.*", path, optional)
                if isinstance(each, list):
                    found.extend(each)
                elif each is not None or not optional:
                    found.append(each)
            return found
        if isinstance(value, Mapping) and part in value:
            value = value[part]
        elif isinstance(value, list) and part.isdigit() and int(part) < len(value):
            value = value[int(part)]
        elif optional:
            return None
        else:
            raise TemplateError(f"${{{path}}}: nothing at {part!r} under {walked!r}")
        walked = f"{walked}.{part}"
    return value


def _alternatives(expr: str) -> list[tuple[str, bool]]:
    """``a ?? b?`` -> [("a", False), ("b", True)]."""
    return [(p.strip().rstrip("?"), p.strip().endswith("?")) for p in _COALESCE.split(expr)]


def resolve(expr: str, scope: Mapping[str, Any]) -> Any:
    *first, (last, last_optional) = _alternatives(expr)
    for path, _ in first:
        value = lookup(path, scope, optional=True)
        if value is not None:
            return value
    return lookup(last, scope, optional=last_optional)


def _text(value: Any) -> str:
    return value if isinstance(value, str) else json.dumps(value, default=str)


def render(value: Any, scope: Mapping[str, Any]) -> Any:
    if isinstance(value, str):
        whole = REFERENCE.fullmatch(value.strip())
        if whole:
            return resolve(whole.group(1), scope)
        return REFERENCE.sub(lambda m: _text(resolve(m.group(1), scope)), value)
    if isinstance(value, Mapping):
        return {k: render(v, scope) for k, v in value.items()}
    if isinstance(value, list):
        return [render(v, scope) for v in value]
    return value


def references(value: Any) -> set[str]:
    """Every ``${...}`` path in ``value`` (recursively), without ``?`` markers."""
    if isinstance(value, str):
        return {path for m in REFERENCE.finditer(value) for path, _ in _alternatives(m.group(1))}
    if isinstance(value, Mapping):
        return set().union(*(references(v) for v in value.values())) if value else set()
    if isinstance(value, list):
        return set().union(*(references(v) for v in value)) if value else set()
    return set()


def step_references(value: Any) -> set[str]:
    """Step IDs referenced through ``${steps.<id>...}``."""
    return {p.split(".")[1] for p in references(value) if p.startswith("steps.") and p.count(".") >= 1}


@dataclass(frozen=True)
class Condition:
    op: Literal["truthy", "in", "==", "!="]
    ref: str
    value: Any = None

    def evaluate(self, scope: Mapping[str, Any]) -> bool:
        found = render(self.ref, scope)
        if self.op == "truthy":
            return bool(found)
        if self.op == "==":
            return bool(found == self.value)
        if self.op == "!=":
            return bool(found != self.value)
        if found is None:
            return False
        if isinstance(found, str):
            return isinstance(self.value, str) and self.value in found
        if isinstance(found, list | Mapping):
            return self.value in found
        raise TemplateError(f"{self.ref}: 'in' needs a list, object or string, got {type(found).__name__}")


def _literal(text: str) -> Any:
    if text.startswith("'"):
        return text[1:-1]
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return text


def parse_condition(text: str) -> Condition:
    if REFERENCE.fullmatch(text.strip()):
        return Condition("truthy", text.strip())
    if m := _IN.match(text):
        return Condition("in", m["ref"], _literal(m["value"]))
    if m := _COMPARE.match(text):
        return Condition(m["op"], m["ref"], _literal(m["value"]))  # type: ignore[arg-type]
    raise ValueError(
        f"unsupported condition {text!r}: use '${{ref}}', '<value> in ${{ref}}' or '${{ref}} == <value>'"
    )
