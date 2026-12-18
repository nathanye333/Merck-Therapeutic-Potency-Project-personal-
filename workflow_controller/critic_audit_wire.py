"""Lossless shared-value references for audit transport; canonical evidence stays local."""
from copy import deepcopy
import json

REFERENCE_FIELD = "shared_references"


def encode_payload(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def _child(path, key):
    return path + "/" + str(key).replace("~", "~0").replace("/", "~1")


def pack(payload):
    if REFERENCE_FIELD in payload:
        raise ValueError("Reserved audit transport field")
    seen, references = {}, {}

    def visit(value, path):
        if path == "/schema":
            return deepcopy(value)
        key = encode_payload(value)
        # A reference includes two pointers; do not expand small repeated values.
        if path and len(key) >= 256:
            source = seen.get(key)
            if source is not None and len(key) > len(source) * 2 + len(path) + 80:
                references[path] = source
                return {"$audit_ref": source}
            seen.setdefault(key, path)
        if isinstance(value, dict):
            return {k: visit(v, _child(path, k)) for k, v in value.items()}
        if isinstance(value, list):
            return [visit(v, _child(path, i)) for i, v in enumerate(value)]
        return value

    # Keep the report/checks readable at their primary locations.
    ordered = {k: payload[k] for k in ("schema", "final_report", "checks", "evidence") if k in payload}
    ordered.update({k: v for k, v in payload.items() if k not in ordered})
    packed = visit(ordered, "")
    packed[REFERENCE_FIELD] = references
    if unpack(packed) != payload:
        raise ValueError("Audit transport failed lossless reconstruction")
    return packed


def unpack(packed):
    references = packed.get(REFERENCE_FIELD)
    if references is None:
        return deepcopy(packed)
    if not isinstance(references, dict):
        raise ValueError("Invalid audit references")
    root = {k: v for k, v in packed.items() if k != REFERENCE_FIELD}
    cache, active, used = {}, set(), set()

    def at(path):
        value = root
        for key in path.split("/")[1:]:
            key = key.replace("~1", "/").replace("~0", "~")
            value = value[int(key)] if isinstance(value, list) else value[key]
        return value

    def expand(path):
        if path in active:
            raise ValueError("Cyclic audit reference")
        if path in cache:
            return deepcopy(cache[path])
        active.add(path)
        value = at(path)
        if path in references:
            source = references[path]
            if not isinstance(source, str) or not source.startswith("/") or value != {"$audit_ref": source}:
                raise ValueError("Invalid audit reference")
            used.add(path)
            result = expand(source)
        elif isinstance(value, dict):
            result = {k: expand(_child(path, k)) for k in value}
        elif isinstance(value, list):
            result = [expand(_child(path, i)) for i in range(len(value))]
        else:
            result = value
        active.remove(path)
        cache[path] = result
        return deepcopy(result)

    try:
        result = expand("")
    except (KeyError, IndexError, TypeError) as exc:
        raise ValueError("Unresolved audit reference") from exc
    if used != set(references):
        raise ValueError("Unused audit reference")
    return result
