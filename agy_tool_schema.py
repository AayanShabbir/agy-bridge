"""Pure OpenAI tool-schema to CloudCode functionDeclarations conversion.

Stdlib-only, Python 3.9+, stateless, and non-mutating: every call returns fresh
containers so callers can safely mutate outputs without affecting inputs or
subsequent requests.
"""

# Gemini rejects JSON-Schema keywords such as $schema and propertyNames.
# Reduce every tool schema to the OpenAPI subset Gemini accepts.
SCHEMA_KEEP = frozenset({
    "type", "description", "properties", "required", "items", "enum", "format",
    "nullable", "minItems", "maxItems", "minimum", "maximum", "title",
})


def _detach(value):
    if isinstance(value, list):
        return [_detach(item) for item in value]
    if isinstance(value, dict):
        return {k: _detach(v) for k, v in value.items()}
    return value


def claude_safe_schema(node):
    """Promote unions to a single concrete type for Anthropic-on-Vertex.

    Anthropic-on-Vertex rejects JSON-Schema `anyOf`/`oneOf` and `type` lists
    with upstream 400. Promote the first branch and drop the union while
    preserving description and other fields without mutating input.
    """
    if isinstance(node, list):
        return [claude_safe_schema(x) for x in node]
    if not isinstance(node, dict):
        return node
    out = dict(node)
    t = out.get("type")
    if isinstance(t, list) and t:
        out["type"] = t[0]
    union = out.get("anyOf") or out.get("oneOf")
    if union:
        out.pop("anyOf", None)
        out.pop("oneOf", None)
        if "type" not in out:
            branch = next((b for b in union if isinstance(b, dict)), {})
            promoted = claude_safe_schema(branch)
            if isinstance(promoted, dict):
                for k, v in promoted.items():
                    out.setdefault(k, v)
    for k in ("properties", "patternProperties", "$defs", "definitions", "dependentSchemas"):
        sub = out.get(k)
        if isinstance(sub, dict):
            out[k] = {pk: claude_safe_schema(pv) for pk, pv in sub.items()}
    for k in ("items", "not", "contains", "propertyNames"):
        sub = out.get(k)
        if isinstance(sub, (dict, list)):
            out[k] = claude_safe_schema(sub)
    return out


def clean_schema(node):
    """Reduce a JSON Schema to the OpenAPI subset Gemini function declarations accept."""
    if isinstance(node, list):
        return [clean_schema(item) for item in node]
    if not isinstance(node, dict):
        return node
    out = {}
    if "const" in node and "enum" not in node and not isinstance(node["const"], (bool, type(None))):
        out["enum"] = [str(node["const"])]
    for key, value in node.items():
        if key == "properties" and isinstance(value, dict):
            out[key] = {name: clean_schema(sub) for name, sub in value.items()}
        elif key == "anyOf" and isinstance(value, list):
            variants = [clean_schema(v) for v in value if not (isinstance(v, dict) and v.get("type") == "null")]
            if len(variants) == 1 and isinstance(variants[0], dict):
                out.update(variants[0])
                out.setdefault("nullable", True)
            elif variants:
                out["anyOf"] = variants
        elif key == "type" and isinstance(value, list):
            kinds = [k for k in value if k != "null"]
            out["type"] = kinds[0] if kinds else "string"
            if "null" in value:
                out["nullable"] = True
        elif key == "enum" and isinstance(value, list):
            values = [v for v in value if not isinstance(v, (bool, type(None)))]
            if values:
                out["enum"] = [str(v) for v in values]
        elif key in SCHEMA_KEEP:
            if key == "items":
                out[key] = clean_schema(value)
            elif isinstance(value, (dict, list)):
                out[key] = _detach(value)
            else:
                out[key] = value
    required = out.get("required")
    if isinstance(required, list) and isinstance(out.get("properties"), dict):
        out["required"] = [r for r in required if r in out["properties"]]
    return out


def clean_cc_tools(tools, is_claude=False):
    """Convert OpenAI tool definitions into CloudCode functionDeclarations."""
    if not tools:
        return None
    decls = []
    for t in tools:
        fn = t.get("function", t)
        if "parameters" in fn:
            raw_params = fn["parameters"]
        else:
            raw_params = {"type": "object", "properties": {}}
        if is_claude:
            cleaned = clean_schema(claude_safe_schema(raw_params or {}))
        else:
            cleaned = clean_schema(raw_params or {"type": "object"})
        decls.append({
            "name": fn.get("name"),
            "description": fn.get("description", ""),
            "parameters": cleaned,
        })
    return [{"functionDeclarations": decls}]
