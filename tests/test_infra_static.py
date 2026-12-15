"""Static infra checks for T001 I4 (items 9-10): compose, Dockerfiles, ignore files, CI/CD, verify.sh.

Fast and offline: no Docker, no network, no subprocess. Files are parsed as text / YAML (PyYAML,
requirements-dev.txt). Sources: design D5, D7, D9, D11, D13, Q5, Q11, Q13, reviewer R1-R2 and I3 note 4
(progress/T001), TASK §3.6 / §5 (non-root, pinned, multi-stage, healthchecks, no secrets).

Limits (documented on purpose):
- .dockerignore / .gitignore matching is a small re-implementation of the glob rules (`*`, `?`, `[...]`,
  `**`, `!` negation, trailing `/`, anchoring). It is close to Docker / git but not byte-identical; the
  git rule "a file cannot be re-included if a parent directory is excluded" is honoured.
- Dockerfile parsing handles line continuations, comments, ARG defaults in FROM and JSON/shell CMD.
"""

import json
import re
import shlex
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
COMPOSE = ROOT / "docker-compose.yaml"
BACKEND_DOCKERFILE = ROOT / "Dockerfile"
FRONTEND_DOCKERFILE = ROOT / "frontend" / "Dockerfile"
DOCKERIGNORE = ROOT / ".dockerignore"
FRONTEND_DOCKERIGNORE = ROOT / "frontend" / ".dockerignore"
GITIGNORE = ROOT / ".gitignore"
CI = ROOT / ".github" / "workflows" / "ci.yml"
CD = ROOT / ".github" / "workflows" / "cd.yml"
VERIFY = ROOT / "harness" / "verify.sh"
NGINX_TEMPLATE = ROOT / "frontend" / "nginx.conf.template"

SERVICES = {"frontend", "backend", "vitals_ml"}
# Image repository (last path segment) per compose service; must match what cd.yml publishes.
IMAGE_NAMES = {"frontend": "chiron-frontend", "backend": "chiron", "vitals_ml": "chiron-ml"}
# ENV/ARG names that must never carry a value inside an image (TASK §3.6).
SENSITIVE_NAME = re.compile(r"(TOKEN|PASSW(OR)?D|SECRET|API_?KEY|PRIVATE_?KEY|CREDENTIAL)", re.I)
STALE = re.compile(r"ml_worker|autogluon", re.I)


def read(path: Path) -> str:
    assert path.is_file(), f"missing file: {path.relative_to(ROOT)}"
    return path.read_text(encoding="utf-8")


# ----------------------------------------------------------------------------- helpers: compose


@pytest.fixture(scope="module")
def compose_text() -> str:
    return read(COMPOSE)


@pytest.fixture(scope="module")
def compose(compose_text) -> dict:
    data = yaml.safe_load(compose_text)
    assert isinstance(data, dict), "docker-compose.yaml must be a YAML mapping"
    return data


def services(compose: dict) -> dict:
    svcs = compose.get("services")
    assert isinstance(svcs, dict), "docker-compose.yaml has no `services` mapping"
    return svcs


def env_of(service: dict) -> dict:
    """Environment as a dict, from either the mapping or the list (`KEY=VALUE`) form."""
    env = service.get("environment") or {}
    if isinstance(env, list):
        out = {}
        for item in env:
            key, _, value = str(item).partition("=")
            out[key] = value
        return out
    return {str(k): ("" if v is None else str(v)) for k, v in env.items()}


_INTERP = re.compile(r"^\$\{(?P<name>[A-Za-z_][A-Za-z0-9_]*):?-(?P<default>[^}]*)\}$")


def compose_default(value: str) -> str:
    """`${VAR:-default}` -> `default`; a literal value is returned unchanged."""
    m = _INTERP.match(str(value).strip())
    return m.group("default") if m else str(value)


def published_ports(service: dict) -> list[tuple[str | None, str]]:
    """(host port or None for an ephemeral publish, container port) for every `ports` entry."""
    out = []
    for port in service.get("ports") or []:
        if isinstance(port, dict):
            published = port.get("published")
            out.append((None if published is None else str(published), str(port.get("target"))))
            continue
        parts = str(port).split("/")[0].split(":")
        if len(parts) == 1:
            out.append((None, parts[0]))
        else:
            out.append((parts[-2], parts[-1]))
    return out


def healthcheck_cmd(service: dict) -> str:
    test = (service.get("healthcheck") or {}).get("test")
    if isinstance(test, list):
        return " ".join(str(t) for t in test)
    return str(test or "")


# ----------------------------------------------------------------------------- compose tests


def test_compose_has_exactly_the_three_services(compose):
    assert set(services(compose)) == SERVICES, (
        f"compose services must be exactly {sorted(SERVICES)} (D5/H4), got {sorted(services(compose))}"
    )


def test_compose_publishes_only_8080_frontend_and_8001_backend(compose):
    published = {}
    for name, svc in services(compose).items():
        for host, target in published_ports(svc):
            published.setdefault(name, set()).add((host, target))
    assert published == {"frontend": {("8080", "8080")}, "backend": {("8001", "8001")}}, (
        f"only frontend 8080:8080 and backend 8001:8001 may be published (D5, H6); got {published}"
    )


def test_vitals_ml_is_internal_only_on_8002(compose):
    ml = services(compose)["vitals_ml"]
    assert not ml.get("ports"), "vitals_ml must not publish ports (internal only, D5)"
    expose = [str(p).split("/")[0] for p in ml.get("expose") or []]
    assert "8002" in expose, f"vitals_ml must expose 8002 (D5), got {expose}"
    assert ml.get("network_mode") != "host", "vitals_ml must not use host networking"


def test_vitals_ml_env_sets_port_and_disables_forecast(compose):
    env = env_of(services(compose)["vitals_ml"])
    assert compose_default(env.get("ML_PORT", "")) == "8002", (
        "vitals_ml must set ML_PORT=8002 (its image defaults to 8100; reviewer round 2)"
    )
    assert compose_default(env.get("ML_INCLUDE_FORECAST", "")).lower() == "false", (
        "vitals_ml must set ML_INCLUDE_FORECAST=false (D8 Q11)"
    )


def test_backend_ml_url_targets_vitals_ml_8002(compose):
    url = compose_default(env_of(services(compose)["backend"]).get("ML_URL", ""))
    assert re.fullmatch(r"ws://vitals_ml:8002/ws", url), (
        f"backend ML_URL default must be ws://vitals_ml:8002/ws (design B), got {url!r}"
    )


def test_ml_token_defaults_empty_and_is_shared(compose):
    svcs = services(compose)
    for name in ("backend", "vitals_ml"):
        env = env_of(svcs[name])
        assert "ML_TOKEN" in env, f"{name} must receive ML_TOKEN (reviewer r1 item 3)"
        raw = env["ML_TOKEN"].strip()
        assert re.fullmatch(r"\$\{ML_TOKEN:?-\}", raw), (
            f"{name} ML_TOKEN must come from ${{ML_TOKEN:-}} (empty default, no secret in compose); "
            f"got {raw!r}"
        )
    assert "ML_TOKEN" not in env_of(svcs["frontend"]), "the frontend must not receive ML_TOKEN"


@pytest.mark.parametrize(("dependent", "dependency"), [("frontend", "backend"), ("backend", "vitals_ml")])
def test_depends_on_chain_waits_for_healthy(compose, dependent, dependency):
    deps = services(compose)[dependent].get("depends_on")
    assert isinstance(deps, dict), (
        f"{dependent}.depends_on must use the long form with `condition` (TASK §5, D8 Q5), got {deps!r}"
    )
    assert dependency in deps, f"{dependent} must depend on {dependency}"
    assert (deps[dependency] or {}).get("condition") == "service_healthy", (
        f"{dependent} -> {dependency} must use condition: service_healthy"
    )


def test_every_depends_on_uses_service_healthy_and_no_cycle(compose):
    svcs = services(compose)
    graph = {}
    for name, svc in svcs.items():
        deps = svc.get("depends_on") or {}
        if isinstance(deps, list):
            pytest.fail(f"{name}.depends_on uses the short list form (no healthy condition)")
        for dep, spec in deps.items():
            assert dep in svcs, f"{name} depends on unknown service {dep}"
            assert (spec or {}).get("condition") == "service_healthy", f"{name} -> {dep} not service_healthy"
        graph[name] = set(deps)
    assert not graph.get("vitals_ml"), "vitals_ml is the leaf of the chain and must not depend on anything"

    def visit(node, path):
        assert node not in path, f"depends_on cycle: {' -> '.join([*path, node])}"
        for nxt in graph.get(node, ()):
            visit(nxt, [*path, node])

    for name in graph:
        visit(name, [])


@pytest.mark.parametrize("name", sorted(SERVICES))
def test_every_service_has_healthcheck_and_restart_policy(compose, name):
    svc = services(compose)[name]
    hc = svc.get("healthcheck")
    assert isinstance(hc, dict) and hc.get("test"), f"{name} needs a healthcheck with a test (TASK §5)"
    assert not hc.get("disable"), f"{name} healthcheck must not be disabled"
    assert hc["test"] not in (["NONE"], "NONE"), f"{name} healthcheck must not be NONE"
    assert svc.get("restart") == "unless-stopped", f"{name} restart must be unless-stopped"


@pytest.mark.parametrize(
    ("name", "fragment"),
    [
        ("frontend", "8080/healthz"),
        ("backend", "8001/health"),
        ("vitals_ml", "8002/health"),
    ],
)
def test_healthchecks_probe_the_right_port_and_path(compose, name, fragment):
    cmd = healthcheck_cmd(services(compose)[name])
    assert fragment in cmd, f"{name} healthcheck must probe {fragment}, got {cmd!r}"


def test_backend_mounts_named_volume_at_data(compose):
    backend = services(compose)["backend"]
    mounts = []
    for vol in backend.get("volumes") or []:
        if isinstance(vol, dict):
            mounts.append((str(vol.get("source")), str(vol.get("target"))))
        else:
            parts = str(vol).split(":")
            mounts.append((parts[0], parts[1] if len(parts) > 1 else ""))
    data_mounts = [src for src, target in mounts if target.rstrip("/") == "/data"]
    assert data_mounts, f"backend must mount a volume at /data (H3), got {mounts}"
    source = data_mounts[0]
    assert not source.startswith((".", "/", "~")), (
        f"/data must be a named volume, not a bind mount ({source})"
    )
    assert source in (compose.get("volumes") or {}), f"named volume {source} must be declared top-level"
    db_path = compose_default(env_of(backend).get("DB_PATH", ""))
    assert db_path.startswith("/data/"), f"DB_PATH default must live under /data, got {db_path!r}"


def test_every_interpolated_variable_has_a_default(compose_text):
    """The stack must start without a .env file (TASK §8, `cp .env.example .env` optional)."""
    text = compose_text.replace("$$", "")  # $$ is an escaped literal dollar
    missing = []
    for m in re.finditer(r"\$\{([^}]*)\}", text):
        inner = m.group(1)
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*:?-.*", inner):
            missing.append(m.group(0))
    bare = re.findall(r"\$[A-Za-z_][A-Za-z0-9_]*", text)
    assert not missing, f"variables without a default (`${{VAR:-default}}`): {missing}"
    assert not bare, f"bare $VAR references cannot carry a default: {bare}"


def test_compose_does_not_require_env_file(compose):
    for name, svc in services(compose).items():
        env_file = svc.get("env_file")
        if env_file is None:
            continue
        entries = env_file if isinstance(env_file, list) else [env_file]
        for entry in entries:
            assert isinstance(entry, dict) and entry.get("required") is False, (
                f"{name}.env_file {entry!r} makes .env mandatory; use defaults or required: false"
            )


def test_no_service_runs_as_root_or_privileged(compose):
    for name, svc in services(compose).items():
        user = str(svc.get("user", "")).split(":")[0]
        assert user not in ("root", "0"), f"{name} must not override the image user with root"
        assert not svc.get("privileged"), f"{name} must not be privileged"


def test_compose_images_match_published_names(compose):
    for name, image in IMAGE_NAMES.items():
        ref = str(services(compose)[name].get("image", ""))
        # last path segment without tag/digest; the tag may itself be `${IMAGE_TAG:-latest}`
        repo_name = ref.split("@")[0].rsplit("/", 1)[-1].split(":", 1)[0]
        assert repo_name == image, f"{name} image must be .../{image}, got {ref!r}"


def test_compose_build_contexts(compose):
    svcs = services(compose)
    expected = {"frontend": "./frontend", "backend": ".", "vitals_ml": "./vitals_ml"}
    for name, context in expected.items():
        build = svcs[name].get("build")
        ctx = build.get("context") if isinstance(build, dict) else build
        assert str(ctx).rstrip("/") in (context, context.removeprefix("./")), (
            f"{name} build context must be {context}, got {ctx!r}"
        )


def test_frontend_upstream_default_points_at_backend_8001(compose):
    upstream = compose_default(env_of(services(compose)["frontend"]).get("BACKEND_UPSTREAM", ""))
    assert upstream == "backend:8001", (
        f"frontend BACKEND_UPSTREAM default must be backend:8001, got {upstream!r}"
    )


# ----------------------------------------------------------------------------- stale references


@pytest.mark.parametrize(
    "path",
    [
        COMPOSE,
        BACKEND_DOCKERFILE,
        FRONTEND_DOCKERFILE,
        DOCKERIGNORE,
        GITIGNORE,
        CI,
        CD,
        VERIFY,
        NGINX_TEMPLATE,
    ],
    ids=lambda p: str(p.relative_to(ROOT)),
)
def test_no_ml_worker_or_autogluon_references(path):
    hits = [f"{i}: {line.strip()}" for i, line in enumerate(read(path).splitlines(), 1) if STALE.search(line)]
    assert not hits, "stale ml_worker/AutoGluon references (H1, D7):\n" + "\n".join(hits)


def test_ml_worker_sources_are_gone():
    """ml_worker/ was deleted in I4; a leftover __pycache__ alone is tolerated (git-ignored)."""
    leftovers = []
    folder = ROOT / "ml_worker"
    if folder.exists():
        leftovers = [
            str(p.relative_to(ROOT))
            for p in folder.rglob("*")
            if p.is_file() and "__pycache__" not in p.parts
        ]
    assert not leftovers, f"ml_worker files still present: {leftovers}"


# ----------------------------------------------------------------------------- helpers: Dockerfile


def dockerfile_instructions(path: Path) -> list[tuple[str, str]]:
    """[(INSTRUCTION, args)] with line continuations joined and comments removed."""
    out, buf = [], ""
    for raw in read(path).splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue  # blank lines and comments (also inside continuations) are dropped
        if line.endswith("\\"):
            buf += line[:-1] + " "
            continue
        buf += line
        instr, _, args = buf.strip().partition(" ")
        out.append((instr.upper(), args.strip()))
        buf = ""
    if buf.strip():
        instr, _, args = buf.strip().partition(" ")
        out.append((instr.upper(), args.strip()))
    return out


def parse_assignments(args: str) -> dict:
    """ENV/ARG arguments -> {name: value}; supports `K=V K2="V 2"`, legacy `ENV K V` and `ARG K`."""
    tokens = shlex.split(args)
    if tokens and "=" not in tokens[0]:
        return {tokens[0]: " ".join(tokens[1:])}
    out = {}
    for tok in tokens:
        key, _, value = tok.partition("=")
        out[key] = value
    return out


def stages(path: Path) -> list[dict]:
    """One dict per FROM: {image (ARG-resolved), name, instructions}."""
    instructions = dockerfile_instructions(path)
    global_args = {}
    result = []
    for instr, args in instructions:
        if instr == "ARG" and not result:
            global_args.update(parse_assignments(args))
            continue
        if instr == "FROM":
            tokens = [t for t in args.split() if not t.startswith("--")]
            image = re.sub(
                r"\$\{?([A-Za-z_][A-Za-z0-9_]*)\}?",
                lambda m: global_args.get(m.group(1), m.group(0)),
                tokens[0],
            )
            name = tokens[2] if len(tokens) >= 3 and tokens[1].lower() == "as" else None
            result.append({"image": image, "name": name, "instructions": []})
            continue
        if result:
            result[-1]["instructions"].append((instr, args))
    return result


def image_tag(ref: str) -> str | None:
    if "@sha256:" in ref:
        return ref.split("@", 1)[1]
    last = ref.rsplit("/", 1)[-1]
    return last.split(":", 1)[1] if ":" in last else None


def exec_form(args: str) -> list[str]:
    args = args.strip()
    if args.startswith("["):
        return [str(x) for x in json.loads(args)]
    return shlex.split(args)


def last_value(instructions, name: str) -> str | None:
    values = [args for instr, args in instructions if instr == name]
    return values[-1] if values else None


@pytest.fixture(scope="module")
def backend_stages():
    return stages(BACKEND_DOCKERFILE)


@pytest.fixture(scope="module")
def frontend_stages():
    return stages(FRONTEND_DOCKERFILE)


# ----------------------------------------------------------------------------- backend Dockerfile


def test_backend_dockerfile_is_multistage(backend_stages):
    assert len(backend_stages) >= 2, (
        f"backend Dockerfile must be multi-stage (TASK §5), {len(backend_stages)} FROM"
    )


def test_backend_base_images_are_pinned_python_313(backend_stages):
    names = {s["name"] for s in backend_stages if s["name"]}
    for stage in backend_stages:
        ref = stage["image"]
        if ref in names:
            continue  # FROM an earlier stage
        assert "$" not in ref, f"FROM {ref!r}: unresolved ARG (needs a default)"
        tag = image_tag(ref)
        assert tag and tag != "latest", f"FROM {ref!r} must use a pinned tag, not latest/none"
        assert re.search(r"\d+\.\d+", tag), f"FROM {ref!r}: tag must carry a version number"
        assert ref.split("/")[-1].startswith("python:3.13"), (
            f"backend runs on python 3.13 (D8 Q13), got {ref!r}"
        )


def test_backend_runs_as_uid_10001(backend_stages):
    user = last_value(backend_stages[-1]["instructions"], "USER")
    assert user is not None, "runtime stage must set USER (non-root, TASK §5)"
    assert user.split(":")[0] == "10001", f"runtime USER must be uid 10001 (design item 9), got {user!r}"


def test_backend_data_dir_is_chowned_before_user(backend_stages):
    instructions = backend_stages[-1]["instructions"]
    user_idx = max(i for i, (instr, _) in enumerate(instructions) if instr == "USER")
    chown = re.compile(r"chown\s+(?:-R\s+)?(?:10001|chiron)(?::(?:10001|chiron))?\s+(?:\S+\s+)*?/data\b")
    chown_idx = [i for i, (instr, args) in enumerate(instructions) if instr == "RUN" and chown.search(args)]
    assert chown_idx, "runtime stage must chown /data to uid 10001 (reviewer r1 item 8)"
    assert min(chown_idx) < user_idx, "/data must be chowned before USER drops privileges"
    mkdir = [
        args
        for instr, args in instructions[:user_idx]
        if instr == "RUN" and re.search(r"mkdir.*\s/data\b", args)
    ]
    assert mkdir, "/data must be created in the image before USER"


def test_backend_healthcheck_and_expose(backend_stages):
    instructions = backend_stages[-1]["instructions"]
    hc = last_value(instructions, "HEALTHCHECK")
    assert hc and not hc.upper().startswith("NONE"), "backend image needs a HEALTHCHECK"
    assert "8001/health" in hc, f"HEALTHCHECK must probe :8001/health, got {hc!r}"
    exposed = " ".join(args for instr, args in instructions if instr == "EXPOSE").split()
    assert "8001" in [p.split("/")[0] for p in exposed], f"backend must EXPOSE 8001, got {exposed}"


def test_backend_cmd_single_worker_and_ws_max_size(backend_stages):
    cmd = last_value(backend_stages[-1]["instructions"], "CMD")
    assert cmd, "backend image needs a CMD"
    argv = exec_form(cmd)

    def opt(flag):
        assert flag in argv, f"CMD must pass {flag}: {argv}"
        idx = argv.index(flag)
        assert idx + 1 < len(argv), f"{flag} needs a value"
        return argv[idx + 1]

    assert "uvicorn" in argv[0], f"CMD must start uvicorn, got {argv}"
    assert "app.main:app" in argv, f"CMD must serve app.main:app, got {argv}"
    assert opt("--workers") == "1", "one worker on purpose (per-astronaut state in process, design item 1)"
    assert opt("--ws-max-size") == "65536", "--ws-max-size 65536 (reviewer I3 note 4, websockets.md §1.2)"
    assert opt("--port") == "8001"


def test_backend_db_path_default_under_data(backend_stages):
    env = {}
    for instr, args in backend_stages[-1]["instructions"]:
        if instr == "ENV":
            env.update(parse_assignments(args))
    if "DB_PATH" in env:
        assert env["DB_PATH"].startswith("/data/"), (
            f"image DB_PATH must be under /data, got {env['DB_PATH']!r}"
        )


def test_backend_image_copies_only_app(backend_stages):
    copies = [args for instr, args in backend_stages[-1]["instructions"] if instr in ("COPY", "ADD")]
    for args in copies:
        srcs = [t for t in args.split() if not t.startswith("--")][:-1]
        assert "." not in srcs and "./" not in srcs, f"COPY of the whole context is not allowed: {args!r}"
        for src in srcs:
            assert not src.startswith(("tests", ".env", "vitals_ml", "frontend")), (
                f"unexpected COPY source {src}"
            )
    assert any(re.search(r"(^|\s)app/?(\s|$)", a) for a in copies), "runtime stage must COPY app/"


# ----------------------------------------------------------------------------- frontend Dockerfile


def test_frontend_uses_pinned_nginx_unprivileged(frontend_stages):
    assert frontend_stages, "frontend Dockerfile has no FROM"
    ref = frontend_stages[-1]["image"]
    repo = ref.split("@")[0].rsplit(":", 1)[0]
    assert repo.endswith("nginx-unprivileged"), f"frontend must use an nginx-unprivileged image, got {ref!r}"
    tag = image_tag(ref)
    assert tag and tag != "latest" and re.search(r"\d+\.\d+", tag), (
        f"frontend base image must be pinned: {ref!r}"
    )


def test_frontend_image_is_non_root_and_healthy(frontend_stages):
    instructions = frontend_stages[-1]["instructions"]
    user = last_value(instructions, "USER")
    if user is not None:
        assert user.split(":")[0] not in ("root", "0"), f"frontend USER must not be root, got {user!r}"
    hc = last_value(instructions, "HEALTHCHECK")
    assert hc and "8080/healthz" in hc, f"frontend HEALTHCHECK must probe :8080/healthz, got {hc!r}"
    exposed = " ".join(args for instr, args in instructions if instr == "EXPOSE").split()
    assert "8080" in [p.split("/")[0] for p in exposed], "frontend must EXPOSE 8080"


def test_frontend_image_ships_page_and_template(frontend_stages):
    copies = [args for instr, args in frontend_stages[-1]["instructions"] if instr == "COPY"]
    joined = "\n".join(copies)
    assert re.search(r"nginx\.conf\.template\s+/etc/nginx/templates/\S+\.template\b", joined), (
        "nginx.conf.template must be copied to /etc/nginx/templates/*.template (envsubst at start)"
    )
    assert re.search(r"index\.html\s+/usr/share/nginx/html/", joined), "index.html must be served by nginx"


def test_frontend_upstream_default_matches_compose(frontend_stages):
    env = {}
    for instr, args in frontend_stages[-1]["instructions"]:
        if instr == "ENV":
            env.update(parse_assignments(args))
    assert env.get("BACKEND_UPSTREAM") == "backend:8001", (
        f"image default BACKEND_UPSTREAM must be backend:8001, got {env.get('BACKEND_UPSTREAM')!r}"
    )


@pytest.mark.parametrize("path", [BACKEND_DOCKERFILE, FRONTEND_DOCKERFILE], ids=["backend", "frontend"])
def test_no_secrets_in_env_or_arg(path):
    leaks = []
    for instr, args in dockerfile_instructions(path):
        if instr not in ("ENV", "ARG"):
            continue
        for key, value in parse_assignments(args).items():
            if SENSITIVE_NAME.search(key) and value.strip():
                leaks.append(f"{instr} {key}=***")
    assert not leaks, f"secrets must come from the runtime environment, not the image (TASK §3.6): {leaks}"


# ----------------------------------------------------------------------------- helpers: ignore files


def glob_regex(pattern: str) -> re.Pattern:
    """Glob -> regex: `**/` any dirs (incl. none), `**` anything, `*`/`?` in one segment, `[...]` class."""
    out, i = [], 0
    while i < len(pattern):
        if pattern.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
            continue
        if pattern.startswith("**", i):
            out.append(".*")
            i += 2
            continue
        c = pattern[i]
        if c == "*":
            out.append("[^/]*")
        elif c == "?":
            out.append("[^/]")
        elif c == "[" and pattern.find("]", i + 1) != -1:
            j = pattern.find("]", i + 1)
            body = pattern[i + 1 : j]
            if body.startswith("!"):
                body = "^" + body[1:]
            out.append("[" + body + "]")
            i = j + 1
            continue
        else:
            out.append(re.escape(c))
        i += 1
    return re.compile("".join(out))


def ignore_lines(path: Path) -> list[str]:
    lines = []
    for raw in read(path).splitlines():
        line = raw.strip()
        if line and not line.startswith("#"):
            lines.append(line)
    return lines


def docker_excluded(patterns: list[str], path: str) -> bool:
    """Docker build-context rules: last match wins, a pattern matching a parent dir matches the path."""
    parts = path.split("/")
    candidates = ["/".join(parts[: n + 1]) for n in range(len(parts))]
    excluded = False
    for pattern in patterns:
        negate = pattern.startswith("!")
        rx = glob_regex(pattern.lstrip("!").lstrip("/").rstrip("/"))
        if any(rx.fullmatch(c) for c in candidates):
            excluded = not negate
    return excluded


def _git_match(rules, path: str, is_dir: bool) -> bool:
    result = False
    base = path.rsplit("/", 1)[-1]
    for rx, negate, dir_only, anchored in rules:
        if dir_only and not is_dir:
            continue
        if rx.fullmatch(path if anchored else base):
            result = not negate
    return result


def git_ignored(patterns: list[str], path: str) -> bool:
    rules = []
    for pattern in patterns:
        negate = pattern.startswith("!")
        body = pattern[1:] if negate else pattern
        dir_only = body.endswith("/")
        body = body.rstrip("/")
        anchored = "/" in body
        rules.append((glob_regex(body.lstrip("/")), negate, dir_only, anchored))
    parts = path.split("/")
    for n in range(1, len(parts)):
        if _git_match(rules, "/".join(parts[:n]), is_dir=True):
            return True  # a file cannot be re-included when a parent directory is ignored
    return _git_match(rules, path, is_dir=False)


# ----------------------------------------------------------------------------- .dockerignore


@pytest.mark.parametrize(
    "path",
    [
        ".git/HEAD",
        ".env",
        ".env.local",
        "app/.env",
        "tests/test_ingest.py",
        "frontend/index.html",
        "vitals_ml/models/gru_v1.pt",
        "chiron.db",
        "data/chiron.db",
        "app/repository/local.db",
        ".venv/bin/python",
    ],
)
def test_backend_dockerignore_excludes(path):
    assert docker_excluded(ignore_lines(DOCKERIGNORE), path), f".dockerignore must exclude {path}"


@pytest.mark.parametrize(
    "path",
    ["app/main.py", "app/repository/migrations/001_init.sql", "requirements.txt"],
)
def test_backend_dockerignore_keeps_build_inputs(path):
    assert not docker_excluded(ignore_lines(DOCKERIGNORE), path), (
        f".dockerignore must not exclude {path}: the backend image needs it"
    )


@pytest.mark.parametrize("path", ["index.html", "nginx.conf.template"])
def test_frontend_dockerignore_keeps_page_and_template(path):
    assert not docker_excluded(ignore_lines(FRONTEND_DOCKERIGNORE), path), f"frontend context needs {path}"


@pytest.mark.parametrize("path", ["api.js", ".env", "notes/x.txt"])
def test_frontend_dockerignore_excludes_everything_else(path):
    assert docker_excluded(ignore_lines(FRONTEND_DOCKERIGNORE), path), f"frontend context must exclude {path}"


# ----------------------------------------------------------------------------- .gitignore


@pytest.mark.parametrize(
    "path",
    [".env", ".env.local", "data/chiron.db", "chiron.db", "app/chiron.db", "chiron.db-wal", "data/x.db-shm"],
)
def test_gitignore_ignores_local_secrets_and_db(path):
    assert git_ignored(ignore_lines(GITIGNORE), path), f".gitignore must ignore {path}"


@pytest.mark.parametrize(
    "path",
    [
        ".env.example",
        "vitals_ml/models/gru_v1.pt",
        "vitals_ml/models/zone_thresholds.json",
        "app/main.py",
        "app/repository/migrations/001_init.sql",
        "frontend/nginx.conf.template",
    ],
)
def test_gitignore_keeps_committed_files(path):
    """Weights are committed and baked into the ML image (H5); .env.example is committed (TASK §3.6)."""
    assert not git_ignored(ignore_lines(GITIGNORE), path), f".gitignore must NOT ignore {path}"


# ----------------------------------------------------------------------------- CI / CD


IMAGE_BUILDS = (
    ("Dockerfile", "."),
    ("vitals_ml/Dockerfile", "vitals_ml"),
    ("frontend/Dockerfile", "frontend"),
)


def build_pattern(dockerfile: str, context: str) -> str:
    """`docker build ... -f <dockerfile> <context>` on one line."""
    return rf"docker\s+build\b[^\n]*-f\s+{re.escape(dockerfile)}\s+{re.escape(context)}(\s|$)"


def load_workflow(path: Path) -> dict:
    data = yaml.safe_load(read(path))
    assert isinstance(data, dict), f"{path.name} is not a YAML mapping"
    return data


def job_steps(job: dict) -> list[dict]:
    steps = job.get("steps") or []
    assert steps, "job has no steps"
    return steps


def job_runs(job: dict) -> str:
    return "\n".join(str(s.get("run", "")) for s in job_steps(job))


def setup_python_version(job: dict) -> str | None:
    for step in job_steps(job):
        if str(step.get("uses", "")).startswith("actions/setup-python@"):
            return str((step.get("with") or {}).get("python-version"))
    return None


@pytest.fixture(scope="module")
def ci() -> dict:
    return load_workflow(CI)


@pytest.fixture(scope="module")
def cd() -> dict:
    return load_workflow(CD)


def test_ci_has_the_three_jobs(ci):
    jobs = ci.get("jobs") or {}
    for name in ("backend", "vitals_ml", "docker-build"):
        assert name in jobs, f"ci.yml must define job {name!r} (design item 10), has {sorted(jobs)}"


def test_ci_runs_on_push_and_pull_request(ci):
    trigger = ci.get("on", ci.get(True))  # PyYAML 1.1 reads the bare key `on` as True
    keys = set(trigger) if isinstance(trigger, (dict, list)) else {trigger}
    assert {"push", "pull_request"} <= keys, f"CI must run on push and pull_request, got {trigger!r}"


def test_ci_backend_job_py313_ruff_pytest(ci):
    job = ci["jobs"]["backend"]
    assert setup_python_version(job) == "3.13", "backend job must use python 3.13 (D8 Q13)"
    runs = job_runs(job)
    assert re.search(r"\bruff\s+check\b", runs), "backend job must lint with ruff (D8 Q12, D17)"
    assert re.search(r"\bpytest\b", runs), "backend job must run pytest"
    assert "requirements-dev.txt" in runs, "backend job must install requirements-dev.txt (ruff, pytest)"


def test_ci_vitals_ml_job_py312_cpu_torch(ci):
    job = ci["jobs"]["vitals_ml"]
    assert setup_python_version(job) == "3.12", "vitals_ml job must use python 3.12 (D8 Q13)"
    runs = job_runs(job)
    assert re.search(r"--(extra-)?index-url\s+\S*download\.pytorch\.org/whl/cpu", runs), (
        "vitals_ml job must install torch from the CPU wheel index (same as the ML image)"
    )
    assert re.search(r"\bpytest\b", runs), "vitals_ml job must run its tests (D10)"
    workdir = ((job.get("defaults") or {}).get("run") or {}).get("working-directory")
    per_step = [s.get("working-directory") for s in job_steps(job) if s.get("run")]
    assert workdir == "vitals_ml" or all(w == "vitals_ml" for w in per_step), (
        "vitals_ml job must run inside vitals_ml/ (its own pyproject / requirements)"
    )


def test_ci_docker_build_job_builds_three_images(ci):
    job = ci["jobs"]["docker-build"]
    needs = job.get("needs") or []
    needs = [needs] if isinstance(needs, str) else needs
    assert {"backend", "vitals_ml"} <= set(needs), "docker-build must wait for the test jobs"
    runs = job_runs(job)
    for dockerfile, context in IMAGE_BUILDS:
        assert re.search(build_pattern(dockerfile, context), runs), (
            f"docker-build must build -f {dockerfile} {context}"
        )


@pytest.mark.parametrize("path", [CI, CD], ids=["ci", "cd"])
def test_all_actions_pinned_to_full_sha(path):
    workflow = load_workflow(path)
    bad, seen = [], 0
    for job_name, job in (workflow.get("jobs") or {}).items():
        refs = [job.get("uses")] if job.get("uses") else []
        refs += [s.get("uses") for s in job.get("steps") or [] if s.get("uses")]
        for ref in refs:
            ref = str(ref)
            if ref.startswith(("./", "docker://")):
                continue
            seen += 1
            _, _, version = ref.partition("@")
            if not re.fullmatch(r"[0-9a-f]{40}", version):
                bad.append(f"{job_name}: {ref}")
    assert seen, f"{path.name}: no `uses:` found (parser out of date?)"
    assert not bad, f"actions must be pinned to a 40-hex commit SHA: {bad}"


def test_ci_permissions_read_only(ci):
    perms = ci.get("permissions")
    assert perms in ({"contents": "read"}, "read-all"), (
        f"CI must run with read-only permissions, got {perms!r}"
    )


def test_cd_publishes_three_images(cd):
    text = read(CD)
    names = set(re.findall(r"ghcr\.io/[^/\s\"']+/(chiron[\w-]*)", text))
    assert {"chiron", "chiron-ml", "chiron-frontend"} <= names, (
        f"cd.yml must publish the 3 images, found {names}"
    )
    assert len(re.findall(r"\bdocker\s+push\b", text)) >= 3, "cd.yml must push every image"
    assert re.search(r"-f\s+vitals_ml/Dockerfile\s+vitals_ml\b", text), "ML image built from vitals_ml/"
    assert re.search(r"-f\s+frontend/Dockerfile\s+frontend\b", text), "frontend image built from frontend/"


def test_cd_runs_only_after_successful_ci_on_main(cd):
    trigger = cd.get("on", cd.get(True)) or {}
    run = trigger.get("workflow_run") or {}
    assert "CI" in (run.get("workflows") or []), "CD must be triggered by the CI workflow"
    assert "main" in (run.get("branches") or []), "CD must only run for main"
    conditions = " ".join(str(j.get("if", "")) for j in (cd.get("jobs") or {}).values())
    assert "conclusion == 'success'" in conditions, "CD jobs must require a successful CI run"


def test_cd_uses_only_the_github_token(cd):
    secrets = set(re.findall(r"secrets\.([A-Za-z0-9_]+)", read(CD)))
    assert secrets <= {"GITHUB_TOKEN"}, f"cd.yml must not depend on extra secrets: {secrets}"


# ----------------------------------------------------------------------------- harness/verify.sh


@pytest.fixture(scope="module")
def verify_text() -> str:
    return read(VERIFY)


def test_verify_is_strict_bash(verify_text):
    assert verify_text.startswith("#!/usr/bin/env bash") or verify_text.startswith("#!/bin/bash")
    assert re.search(r"^set -euo pipefail", verify_text, re.M), "verify.sh must use set -euo pipefail"


def test_verify_accepts_fast_full_stack(verify_text):
    assert re.search(r"--fast\s*\|\s*--full\s*\|\s*--stack\s*\)", verify_text), (
        "verify.sh must accept --fast|--full|--stack in its argument case"
    )
    assert re.search(r'MODE="\$\{1:---fast\}"', verify_text), "--fast must be the default mode"
    assert re.search(r"\bexit\s+2\b", verify_text), "unknown options must exit with a usage error"


def test_verify_runs_ruff_and_pytest(verify_text):
    assert re.search(r"\bruff\s+check\b[^\n]*\bapp\b[^\n]*\btests\b", verify_text), (
        "verify.sh must lint app and tests with ruff (D17)"
    )
    assert re.search(r"\bpytest\s+tests\b", verify_text), "verify.sh must run pytest tests"


def test_verify_full_builds_three_images_and_stack_runs_script(verify_text):
    for dockerfile, context in IMAGE_BUILDS:
        assert re.search(build_pattern(dockerfile, context), verify_text), (
            f"--full must build -f {dockerfile} {context}"
        )
    assert "scripts/verify_stack.sh" in verify_text, "--stack must run scripts/verify_stack.sh (TASK §7)"
