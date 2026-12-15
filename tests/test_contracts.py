"""Contract tests (T001 I1, contracts item 2; CLAUDE.md "message formats match the contract field by field").

1. Every component schema of docs/api/openapi.yaml that maps to a pydantic model in app/schemas.py
   has the same properties, the same required fields, the same nullability and the same enums/bounds.
2. Live responses of the app (/health, /ready, error bodies) validate against openapi.yaml.
3. Every HTTP route served by the app is documented in openapi.yaml.
4. The JSON examples of docs/api/websockets.md parse with the pydantic models (and the dashboard
   example validates against openapi.yaml DashboardMessage).

Needs PyYAML to read openapi.yaml (not yet pinned in requirements-dev.txt: see T001 progress).
"""

import json
import re
import types
import typing
from pathlib import Path

import pytest
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from pydantic import BaseModel

from app.main import MLPlaceholder, create_app
from app.schemas import (
    ID_PATTERN,
    LEVEL_NAMES,
    TRIAGE_COLOURS,
    VITAL_BOUNDS,
    VITAL_NAMES,
    AckMessage,
    BaselineIn,
    BaselineOut,
    CrewMember,
    DashboardMessage,
    DashboardMl,
    ErrorBody,
    ErrorResponse,
    Health,
    IngestMessage,
    Level,
    MlStatus,
    Mode,
    News2,
    Ready,
    ReadyChecks,
    Source,
    WsErrorMessage,
)

yaml = pytest.importorskip("yaml", reason="PyYAML is required to parse docs/api/openapi.yaml")

ROOT = Path(__file__).resolve().parents[1]
OPENAPI_PATH = ROOT / "docs" / "api" / "openapi.yaml"
WEBSOCKETS_MD = ROOT / "docs" / "api" / "websockets.md"


@pytest.fixture(scope="module")
def spec() -> dict:
    return yaml.safe_load(OPENAPI_PATH.read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def components(spec) -> dict:
    return spec["components"]["schemas"]


# Component schema -> pydantic model (top level).
MODEL_MAP: dict[str, type[BaseModel]] = {
    "Health": Health,
    "Ready": Ready,
    "CrewMember": CrewMember,
    "Baseline": BaselineIn,
    "BaselineOut": BaselineOut,
    "DashboardMl": DashboardMl,
    "DashboardMessage": DashboardMessage,
    "Error": ErrorResponse,
}
# (component, property) -> pydantic model of the inline nested object.
NESTED_MAP: dict[tuple[str, str], type[BaseModel]] = {
    ("Ready", "checks"): ReadyChecks,
    ("Error", "error"): ErrorBody,
    ("DashboardMl", "news2"): News2,
}
# Component schemas that are scalars / free-form maps, checked by dedicated tests below.
NOT_MODELS = {"AstronautId", "Vitals", "Triage", "LevelName"}
# Request bodies: "required" follows pydantic is_required(). Responses: every field is always serialised,
# so every model field must be listed as required in the spec.
REQUEST_SCHEMAS = {"Baseline"}


# ------------------------------------------------------------------ helpers
def resolve(schema: dict, components: dict) -> dict:
    while "$ref" in schema:
        name = schema["$ref"].rsplit("/", 1)[-1]
        schema = components[name]
    return schema


def accepts_none(annotation) -> bool:
    origin = typing.get_origin(annotation)
    if origin in (typing.Union, types.UnionType):
        return type(None) in typing.get_args(annotation)
    return annotation is type(None)


def spec_nullable(prop: dict) -> bool:
    t = prop.get("type")
    if t is None:
        return "$ref" not in prop  # untyped (free-form) property accepts null
    return "null" in t if isinstance(t, list) else t == "null"


_JSON_TYPES = {
    "object": dict,
    "array": list,
    "string": str,
    "integer": int,
    "number": (int, float),
    "boolean": bool,
    "null": type(None),
}


def validate(instance, schema: dict, components: dict, path: str = "$") -> None:
    """Minimal JSON-schema check for the subset used in openapi.yaml. Raises AssertionError."""
    schema = resolve(schema, components)
    if "type" in schema:
        allowed = schema["type"] if isinstance(schema["type"], list) else [schema["type"]]
        ok = False
        for t in allowed:
            if t in ("integer", "number") and isinstance(instance, bool):
                continue
            if isinstance(instance, _JSON_TYPES[t]):
                ok = True
        assert ok, f"{path}: {instance!r} is not of type {allowed}"
    if "const" in schema:
        assert instance == schema["const"], f"{path}: {instance!r} != const {schema['const']!r}"
    if "enum" in schema:
        assert instance in schema["enum"], f"{path}: {instance!r} not in {schema['enum']}"
    if isinstance(instance, (int, float)) and not isinstance(instance, bool):
        if "minimum" in schema:
            assert instance >= schema["minimum"], f"{path}: {instance} < minimum"
        if "maximum" in schema:
            assert instance <= schema["maximum"], f"{path}: {instance} > maximum"
    if isinstance(instance, str):
        if "pattern" in schema:
            assert re.search(schema["pattern"], instance), f"{path}: {instance!r} !~ {schema['pattern']}"
        if "minLength" in schema:
            assert len(instance) >= schema["minLength"], f"{path}: too short"
        if "maxLength" in schema:
            assert len(instance) <= schema["maxLength"], f"{path}: too long"
    if isinstance(instance, dict):
        props = schema.get("properties", {})
        for key in schema.get("required", []):
            assert key in instance, f"{path}: missing required {key!r}"
        extra = schema.get("additionalProperties", True)
        for key, value in instance.items():
            if key in props:
                validate(value, props[key], components, f"{path}.{key}")
            elif extra is False:
                raise AssertionError(f"{path}: unexpected property {key!r}")
            elif isinstance(extra, dict):
                validate(value, extra, components, f"{path}.{key}")
    if isinstance(instance, list) and "items" in schema:
        for i, item in enumerate(instance):
            validate(item, schema["items"], components, f"{path}[{i}]")


def model_pairs(components: dict):
    for name, model in MODEL_MAP.items():
        yield name, components[name], model
    for (name, prop), model in NESTED_MAP.items():
        yield f"{name}.{prop}", resolve(components[name]["properties"][prop], components), model


PAIR_IDS = [*MODEL_MAP, *(f"{n}.{p}" for n, p in NESTED_MAP)]


@pytest.fixture(scope="module")
def pairs(components) -> dict:
    return {name: (schema, model) for name, schema, model in model_pairs(components)}


# ------------------------------------------------------------------ 1. schema <-> model
def test_every_component_schema_is_covered(components):
    assert set(components) == set(MODEL_MAP) | NOT_MODELS, (
        "openapi.yaml components changed: map the new schema to its pydantic model in MODEL_MAP "
        "(or add it to NOT_MODELS with a dedicated test)"
    )


@pytest.mark.parametrize("name", PAIR_IDS)
def test_same_properties(pairs, name):
    schema, model = pairs[name]
    assert set(schema.get("properties", {})) == set(model.model_fields), name


@pytest.mark.parametrize("name", PAIR_IDS)
def test_same_required(pairs, name):
    schema, model = pairs[name]
    spec_required = set(schema.get("required", []))
    model_required = {f for f, info in model.model_fields.items() if info.is_required()}
    assert model_required <= spec_required, f"{name}: required in model but optional in spec"
    if name in REQUEST_SCHEMAS:
        assert spec_required == model_required, name
    else:
        assert spec_required == set(model.model_fields), f"{name}: response fields are always present"


@pytest.mark.parametrize("name", PAIR_IDS)
def test_same_nullability(pairs, components, name):
    schema, model = pairs[name]
    for prop_name, prop in schema.get("properties", {}).items():
        annotation = model.model_fields[prop_name].annotation
        assert spec_nullable(prop) == accepts_none(annotation), f"{name}.{prop_name}"


@pytest.mark.parametrize("name", PAIR_IDS)
def test_additional_properties_false(pairs, name):
    schema, _ = pairs[name]
    assert schema.get("additionalProperties") is False, name


def test_request_body_forbids_extra_keys():
    assert BaselineIn.model_config.get("extra") == "forbid"


def test_enums_match(components):
    ready = components["Ready"]["properties"]
    assert ready["status"]["const"] == "ok"
    assert components["Health"]["properties"]["status"]["const"] == "ok"
    assert tuple(ready["mode"]["enum"]) == typing.get_args(Mode)
    checks = ready["checks"]["properties"]
    assert tuple(checks["db"]["enum"]) == typing.get_args(ReadyChecks.model_fields["db"].annotation)
    assert tuple(checks["ml"]["enum"]) == typing.get_args(ReadyChecks.model_fields["ml"].annotation)

    ml = components["DashboardMl"]["properties"]
    assert tuple(ml["status"]["enum"]) == typing.get_args(MlStatus)
    assert tuple(ml["source"]["enum"]) == typing.get_args(Source)
    assert tuple(ml["mode"]["enum"]) == typing.get_args(Mode)
    assert tuple(ml["level"]["enum"]) == typing.get_args(Level)
    assert tuple(components["Triage"]["enum"]) == TRIAGE_COLOURS
    assert tuple(components["LevelName"]["enum"]) == LEVEL_NAMES


def test_astronaut_id_pattern(components):
    assert components["AstronautId"]["pattern"] == ID_PATTERN


def test_baseline_bounds_and_vitals(components):
    baseline = components["Baseline"]
    assert tuple(baseline["required"]) == VITAL_NAMES
    for name, (low, high) in VITAL_BOUNDS.items():
        prop = baseline["properties"][name]
        assert prop["type"] == "number"
        assert (prop["minimum"], prop["maximum"]) == (low, high), name
    assert tuple(components["Vitals"]["properties"]) == VITAL_NAMES


def test_crew_name_length(components):
    name = components["CrewMember"]["properties"]["name"]
    assert (name["minLength"], name["maxLength"]) == (1, 64)


def test_error_codes_documented(components):
    description = components["Error"]["description"]
    for code in ("invalid_id", "validation_error", "not_found", "method_not_allowed",
                 "db_unavailable", "internal_error", "http_error"):
        assert f"`{code}`" in description, code


def test_history_limit_contract(spec):
    params = spec["paths"]["/api/v1/crew/{astronaut_id}/history"]["get"]["parameters"]
    limit = next(p for p in params if p.get("name") == "limit")
    assert limit["schema"] == {"type": "integer", "minimum": 1, "maximum": 1000, "default": 100}


# ------------------------------------------------------------------ 2. live responses
def _response_schema(spec, path, method, status):
    content = spec["paths"][path][method]["responses"][str(status)]["content"]["application/json"]
    return content["schema"]


def test_live_health_matches_spec(client, spec, components):
    r = client.get("/health")
    validate(r.json(), _response_schema(spec, "/health", "get", 200), components)


def test_live_ready_safe_matches_spec(client, spec, components):
    r = client.get("/ready")
    assert r.status_code == 200
    validate(r.json(), _response_schema(spec, "/ready", "get", 200), components)
    examples = spec["paths"]["/ready"]["get"]["responses"]["200"]["content"]["application/json"]["examples"]
    assert r.json() == examples["safe"]["value"]


def test_live_ready_ml_matches_spec(client, spec, components):
    client.app.state.ml = MLPlaceholder(connected=True, model_version="gru_v1")
    r = client.get("/ready")
    validate(r.json(), _response_schema(spec, "/ready", "get", 200), components)
    examples = spec["paths"]["/ready"]["get"]["responses"]["200"]["content"]["application/json"]["examples"]
    assert r.json() == examples["ml"]["value"]


def test_live_ready_503_matches_spec(settings, spec, components):
    r = TestClient(create_app(settings)).get("/ready")
    assert r.status_code == 503
    validate(r.json(), _response_schema(spec, "/ready", "get", 503), components)
    example = spec["paths"]["/ready"]["get"]["responses"]["503"]["content"]["application/json"]["example"]
    assert r.json() == example


@pytest.mark.parametrize(("method", "path"), [("get", "/nope"), ("post", "/health")])
def test_live_error_bodies_match_spec(client, components, method, path):
    r = getattr(client, method)(path)
    assert r.status_code in (404, 405)
    validate(r.json(), {"$ref": "#/components/schemas/Error"}, components)


# ------------------------------------------------------------------ 3. routes documented
def test_every_http_route_is_documented(settings, spec):
    app = create_app(settings)
    for route in app.routes:
        if not isinstance(route, APIRoute) or not route.include_in_schema:
            continue
        assert route.path in spec["paths"], f"{route.path} missing from openapi.yaml"
        documented = {m.upper() for m in spec["paths"][route.path]}
        assert route.methods - {"HEAD", "OPTIONS"} <= documented, route.path


# ------------------------------------------------------------------ 4. websockets.md examples
def _ws_examples() -> list[object]:
    text = WEBSOCKETS_MD.read_text(encoding="utf-8")
    return [json.loads(block) for block in re.findall(r"```json\n(.*?)```", text, flags=re.DOTALL)]


def test_websockets_examples_parse_with_models(components):
    examples = _ws_examples()
    seen = set()
    for ex in examples:
        assert isinstance(ex, dict)
        if ex.get("type") == "ack":
            AckMessage.model_validate(ex)
            seen.add("ack")
        elif ex.get("type") == "error":
            WsErrorMessage.model_validate(ex)
            seen.add("error")
        elif "ml" in ex:
            DashboardMessage.model_validate(ex)
            validate(ex, {"$ref": "#/components/schemas/DashboardMessage"}, components)
            seen.add("dashboard")
        else:
            IngestMessage.model_validate(ex)
            seen.add("ingest")
    assert seen == {"ack", "error", "dashboard", "ingest"}


def test_websockets_ack_example_ts_is_ms_of_ingest_timestamp():
    examples = _ws_examples()
    ingest = next(e for e in examples if "timestamp" in e)
    ack = next(e for e in examples if e.get("type") == "ack")
    assert ack["ts"] == round(ingest["timestamp"] * 1000)
    assert ack["msg_id"] == ingest["msg_id"]


def test_websockets_error_example_is_rr_typo():
    examples = _ws_examples()
    err = next(e for e in examples if e.get("type") == "error")
    assert err["error"]["code"] == "invalid_message"
    assert err["error"]["details"][0]["loc"] == ["vitals", "rr"]
