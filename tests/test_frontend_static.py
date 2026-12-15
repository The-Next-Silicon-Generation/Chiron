"""Static checks of the frontend for T001 I4 (item 8): frontend/index.html and frontend/nginx.conf.template.

Offline text checks (no browser, no nginx). Sources: H2 (vitals hr/spo2/sbp/resp/temp end to end),
CONV §5 (triage labels), design round 2 A.10 (same-origin default URL, mock only with ?mode=mock),
D5 (nginx same-origin proxy, 8080), docs/api/websockets.md §2 (dashboard contract), reviewer r1 item 10.

Limits (documented on purpose):
- JavaScript is inspected with regexes plus a small statement scanner (strings, template literals,
  `${}` and brackets). It does not understand regex literals inside an innerHTML statement.
- The esc() check covers `.innerHTML = ...` statements only and treats `<obj>.name/.id/.label` as backend
  data, except on the VARS constants (`v`, `sv`). A comparison such as `a.id===S.sel` yields a boolean
  and is not required to be escaped. insertAdjacentHTML / outerHTML / document.write are forbidden so
  the check stays complete.
- nginx is parsed by brace matching on `location` blocks; `#` comments are stripped first.
"""

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
INDEX = ROOT / "frontend" / "index.html"
NGINX = ROOT / "frontend" / "nginx.conf.template"
CONVENTIONS = ROOT / "docs" / "conventions" / "CONVENTIONS.md"

VITALS = ["hr", "spo2", "sbp", "resp", "temp"]  # CLAUDE.md glossary, H2
LEGACY_KEYS = ("rr", "urine", "bv")  # pre-T001 frontend contract (T7), removed by H2
VARS_CONSTANTS = {"v", "sv"}  # identifiers bound to VARS entries (static, not backend data)


def read(path: Path) -> str:
    assert path.is_file(), f"missing file: {path.relative_to(ROOT)}"
    return path.read_text(encoding="utf-8")


# ----------------------------------------------------------------------------- helpers: index.html


@pytest.fixture(scope="module")
def html() -> str:
    return read(INDEX)


@pytest.fixture(scope="module")
def script(html) -> str:
    """Inline script with JS comments removed (block comments and `//` comments not preceded by `:`)."""
    blocks = re.findall(r"<script>(.*?)</script>", html, re.S)
    assert len(blocks) == 1, f"expected exactly one inline <script>, found {len(blocks)}"
    src = re.sub(r"/\*.*?\*/", "", blocks[0], flags=re.S)
    return re.sub(r"(?<![:'\"\w\\])//[^\n]*", "", src)


@pytest.fixture(scope="module")
def markup(html) -> str:
    return re.sub(r"<script>.*?</script>", "", html, flags=re.S)


def block_after(src: str, header: str, open_char: str = "{") -> str:
    """Body of the bracketed literal that follows the regex `header` (e.g. `const MSG =`)."""
    close_char = {"{": "}", "[": "]"}[open_char]
    m = re.search(header + r"\s*" + re.escape(open_char), src)
    assert m, f"`{header}` literal not found in index.html"
    depth, i = 1, m.end()
    while depth:
        assert i < len(src), f"unbalanced literal after {header}"
        if src[i] == open_char:
            depth += 1
        elif src[i] == close_char:
            depth -= 1
        i += 1
    return src[m.end() : i - 1]


def statement_end(src: str, start: int) -> int:
    """Index of the `;` (or enclosing closer) ending the JS statement that starts at `start`."""
    stack: list[str] = []
    i = start
    while i < len(src):
        c = src[i]
        top = stack[-1] if stack else None
        if top in ("'", '"'):
            if c == "\\":
                i += 2
                continue
            if c == top:
                stack.pop()
        elif top == "`":
            if c == "\\":
                i += 2
                continue
            if c == "`":
                stack.pop()
            elif src.startswith("${", i):
                stack.append("${")
                i += 2
                continue
        elif c in "'\"`":
            stack.append(c)
        elif c in "([{":
            stack.append(c)
        elif c in ")]}":
            if not stack:
                return i
            stack.pop()
        elif c == ";" and not stack:
            return i
        i += 1
    return len(src)


def inner_html_statements(script: str) -> list[str]:
    out = []
    for m in re.finditer(r"\.innerHTML\s*=", script):
        out.append(script[m.end() : statement_end(script, m.end())])
    return out


def vars_keys(script: str) -> list[str]:
    body = block_after(script, r"const\s+VARS\s*=", "[")
    return re.findall(r"(?<![\w.$])k\s*:\s*['\"]([^'\"]+)['\"]", body)


# ----------------------------------------------------------------------------- vitals set (H2)


def test_vars_keys_are_exactly_the_glossary_vitals(script):
    keys = vars_keys(script)
    assert len(keys) == len(set(keys)), f"duplicate VARS keys: {keys}"
    assert sorted(keys) == sorted(VITALS), f"VARS keys must be exactly {VITALS} (H2), got {keys}"


def test_msg_texts_cover_exactly_the_vitals(script):
    body = block_after(script, r"const\s+MSG\s*=", "{")
    keys = re.findall(r"^\s*(\w+)\s*:\s*\[", body, re.M)
    assert sorted(keys) == sorted(VITALS), f"MSG keys must be exactly {VITALS}, got {keys}"


def test_svg_zones_use_the_vitals(markup):
    zones = set(re.findall(r'class="z"[^>]*\bdata-k="([^"]+)"', markup))
    zones |= set(re.findall(r'\bdata-k="([^"$]+)"[^>]*class="z"', markup))
    assert zones == set(VITALS), f"astronaut SVG zones (data-k) must be exactly {VITALS}, got {sorted(zones)}"


@pytest.mark.parametrize("key", LEGACY_KEYS)
def test_no_legacy_vital_keys(html, key):
    patterns = [
        rf"(?<![\w$.-]){key}\s*:",  # object key
        rf"\.{key}\b",  # property access
        rf"['\"]{key}['\"]",  # string key / lookup
        rf'data-k="{key}"',  # svg zone
    ]
    hits = [p for p in patterns if re.search(p, html)]
    assert not hits, f"legacy vital {key!r} still referenced in index.html (H2): patterns {hits}"


# ----------------------------------------------------------------------------- CONV §5 labels


def conv_labels() -> list[str]:
    text = read(CONVENTIONS)
    m = re.search(r"^## 5\..*?(?=^## |\Z)", text, re.S | re.M)
    assert m, "CONVENTIONS.md §5 not found"
    labels = re.findall(r'^-\s*"([^"]+)"', m.group(0), re.M)
    assert len(labels) == 3, f"CONV §5 should list 3 triage levels, found {labels}"
    return labels


def test_labels_match_conventions_section_5(script):
    body = block_after(script, r"const\s+LABEL\s*=", "{")
    label = {k: v for k, _, v in re.findall(r"(\w+)\s*:\s*(['\"])(.*?)\2", body)}
    expected = dict(zip(("green", "amber", "red"), conv_labels(), strict=True))
    assert label == expected, (
        f"LABEL must map green/amber/red to the exact CONV §5 strings {expected}, got {label}"
    )
    assert expected == {"green": "Rangos normales", "amber": "Vigilancia", "red": "Atención inmediata"}


# ----------------------------------------------------------------------------- connection / mode


def config_body(script: str) -> str:
    return block_after(script, r"const\s+CONFIG\s*=", "{")


def test_default_mode_is_ws(script):
    body = config_body(script)
    assert re.search(r"\bmode\s*:\s*Q\.get\(\s*['\"]mode['\"]\s*\)\s*\|\|\s*['\"]ws['\"]", body), (
        "CONFIG.mode must default to 'ws' (?mode= override only)"
    )


def test_mock_only_on_explicit_mode(script):
    m = re.search(r"\(\s*\{([^}]*)\}\s*\[\s*CONFIG\.mode\s*\]\s*\|\|\s*(\w+)\s*\)\s*\(\s*\)", script)
    assert m, "connector dispatch `({...}[CONFIG.mode] || fallback)()` not found; update this test"
    mapping, fallback = m.group(1), m.group(2)
    assert fallback == "openWS", f"unknown modes must fall back to the websocket connector, got {fallback}"
    assert re.search(r"\bws\s*:\s*openWS\b", mapping), "mode 'ws' must map to openWS"
    direct_calls = re.findall(r"(?<!function )\bmock\s*\(\s*\)", script)
    assert not direct_calls, "mock() must only be reachable through ?mode=mock, never called directly"


def test_default_url_is_same_origin_dashboard(script):
    m = re.search(r"^\s*url\s*:\s*(.+)$", config_body(script), re.M)
    assert m, "CONFIG.url not found"
    url = m.group(1)
    assert re.search(r"Q\.get\(\s*['\"]url['\"]\s*\)", url), "?url= must override the default URL"
    assert "location.host" in url, "default URL must use location.host (same origin, design A.10)"
    assert "/ws/dashboard" in url, "default URL path must be /ws/dashboard (websockets.md §2)"
    assert re.search(r"location\.protocol\s*===\s*['\"]https:['\"]\s*\?\s*['\"]wss['\"]", url), (
        "default URL must switch to wss:// on https pages"
    )
    assert not re.search(r":\d{2,5}\b", url.replace("'https:'", "")), (
        f"default URL must not hard-code a port: {url}"
    )


def test_no_hard_coded_hosts_or_ports(script):
    forbidden = [
        r"\bwss?://[A-Za-z0-9]",
        r"localhost",
        r"127\.0\.0\.1",
        r"0\.0\.0\.0",
        r":(8001|8002|8080)\b",
    ]
    hits = [p for p in forbidden if re.search(p, script)]
    assert not hits, f"index.html script hard-codes a host/port (D5, TASK Phase 4): {hits}"


def test_websocket_is_the_only_live_transport(script):
    assert re.search(r"new\s+WebSocket\(\s*CONFIG\.url\s*\)", script), "openWS must connect to CONFIG.url"
    for api in ("EventSource", "fetch(", "XMLHttpRequest"):
        assert api not in script, f"{api} found: the live transport is websocket only (CONV §1)"


def test_no_external_scripts(html):
    external = re.findall(r"<script[^>]*\bsrc=", html)
    assert not external, (
        f"index.html must not load external scripts (api.js stays unloaded, D8 Q8): {external}"
    )


def test_accepts_snapshot_arrays(script):
    assert re.search(r"Array\.isArray\(\s*m\s*\)\s*\)\s*return\s+m\.forEach\(\s*ingest\s*\)", script), (
        "ingest() must accept the snapshot array sent on connect (websockets.md §2)"
    )


def test_backend_triage_and_flags_are_validated(script):
    assert re.search(r"isTri\(\s*ml\.triage\s*\)", script), "ml.triage must be validated (green/amber/red)"
    assert re.search(r"isTri\(\s*flags\[\s*v\.k\s*\]\s*\)", script), "ml.flags values must be validated"


# ----------------------------------------------------------------------------- XSS: esc()


def test_esc_escapes_html_metacharacters(script):
    m = re.search(r"const\s+esc\s*=\s*(.+?);\s*$", script, re.M)
    assert m, "esc() helper not found"
    body = m.group(1)
    for entity in ("&amp;", "&lt;", "&gt;", "&quot;"):
        assert entity in body, f"esc() must produce {entity}"


def test_no_unchecked_html_sinks(script):
    for sink in ("insertAdjacentHTML", "outerHTML", "document.write"):
        assert sink not in script, f"{sink} bypasses the innerHTML esc() check; use innerHTML + esc()"


def test_backend_strings_are_escaped_in_inner_html(script):
    statements = inner_html_statements(script)
    assert len(statements) >= 3, (
        f"expected the innerHTML renderers (cards, chips, caption, classifier): {statements}"
    )
    ref = re.compile(r"(?<![\w.$])((?:[A-Za-z_]\w*\.)*?)([A-Za-z_]\w*)\.(name|id|label)\b")
    unescaped, escaped = [], 0
    for stmt in statements:
        for m in ref.finditer(stmt):
            chain = (m.group(1) + m.group(2)).split(".")
            if chain[0] in VARS_CONSTANTS:
                continue
            after = stmt[m.end() :].lstrip()
            if after.startswith(("===", "!==", "==", "!=", "&&")):
                continue  # comparison / guard: the string itself is not inserted
            if after.startswith("?") and not after.startswith(("??", "?.")):
                continue  # ternary condition (`ml.label ? ... : ...`)
            if re.search(r"\besc\(\s*$", stmt[: m.start()]):
                escaped += 1
                continue
            unescaped.append(m.group(0))
    assert not unescaped, f"backend strings inserted with innerHTML without esc(): {unescaped}"
    assert escaped >= 3, "expected esc() around name, id and label (non-vacuous check)"


def test_chip_id_attribute_is_quoted(script):
    assert re.search(r'data-id="\$\{\s*esc\(\s*a\.id\s*\)\s*\}"', script), (
        "chip data-id must be a double-quoted attribute with esc(a.id) (esc() escapes `\"` only)"
    )


# ----------------------------------------------------------------------------- helpers: nginx


@pytest.fixture(scope="module")
def nginx() -> str:
    return re.sub(r"#[^\n]*", "", read(NGINX))


def locations(conf: str) -> dict[str, tuple[str, str]]:
    """{path: (modifier, body)} for every `location [modifier] path { ... }`."""
    out = {}
    for m in re.finditer(r"\blocation\s+(=|\^~|~\*?)?\s*(\S+)\s*\{", conf):
        depth, i = 1, m.end()
        while depth:
            assert i < len(conf), f"unbalanced braces in location {m.group(2)}"
            if conf[i] == "{":
                depth += 1
            elif conf[i] == "}":
                depth -= 1
            i += 1
        out[m.group(2)] = (m.group(1) or "", conf[m.end() : i - 1])
    return out


def proxy_target(conf: str, body: str) -> str | None:
    """proxy_pass target; an nginx variable is resolved through its `set` directive."""
    m = re.search(r"\bproxy_pass\s+([^;]+);", body)
    if not m:
        return None
    target = m.group(1).strip().strip("\"'")
    var = re.fullmatch(r"\$(\w+)", target)
    if var:
        s = re.search(rf"\bset\s+\${var.group(1)}\s+([^;]+);", conf)
        assert s, f"proxy_pass ${var.group(1)} has no matching `set`"
        target = s.group(1).strip().strip("\"'")
    return target


def directive(body: str, name: str) -> list[str]:
    return [v.strip() for v in re.findall(rf"\b{name}\s+([^;]+);", body)]


# ----------------------------------------------------------------------------- nginx tests


def test_nginx_listens_only_on_8080(nginx):
    listens = directive(nginx, "listen")
    assert listens, "nginx template must have a listen directive"
    for value in listens:
        assert re.match(r"(\[::\]:)?8080\b", value), (
            f"nginx must listen on 8080 only (unprivileged), got {value!r}"
        )


@pytest.mark.parametrize("path", ["/api/", "/health", "/ready", "/ws/dashboard"])
def test_nginx_proxies_backend_paths(nginx, path):
    locs = locations(nginx)
    assert path in locs, f"nginx must have a location for {path} (D5), has {sorted(locs)}"
    target = proxy_target(nginx, locs[path][1])
    assert target and "${BACKEND_UPSTREAM}" in target, (
        f"{path} must proxy_pass to ${{BACKEND_UPSTREAM}} (directly or via set), got {target!r}"
    )


def test_nginx_dashboard_location_upgrades_websocket(nginx):
    body = locations(nginx)["/ws/dashboard"][1]
    assert "1.1" in directive(body, "proxy_http_version"), "websocket proxy needs proxy_http_version 1.1"
    headers = " | ".join(directive(body, "proxy_set_header"))
    assert re.search(r"\bUpgrade\s+\$http_upgrade\b", headers), (
        "missing proxy_set_header Upgrade $http_upgrade"
    )
    conn = re.search(r"\bConnection\s+(\S+)", headers)
    assert conn, "missing proxy_set_header Connection"
    value = conn.group(1).strip("\"'")
    if value.startswith("$"):
        map_re = rf"\bmap\s+\$http_upgrade\s+{re.escape(value)}\s*\{{"
        assert re.search(map_re, nginx), f"{value} needs a map on $http_upgrade"
    else:
        assert value.lower() == "upgrade", f"Connection header must be upgrade, got {value!r}"


def test_nginx_healthz_is_answered_locally(nginx):
    locs = locations(nginx)
    assert "/healthz" in locs, "nginx must expose /healthz (compose + image healthcheck)"
    body = locs["/healthz"][1]
    assert re.search(r"\breturn\s+200\b", body), "/healthz must return 200 from nginx itself"
    assert proxy_target(nginx, body) is None, "/healthz must not depend on the backend"


def test_nginx_does_not_proxy_ingest(nginx):
    """/ws/vitals is the astronaut stream on 8001 only; the dashboard origin must not expose it."""
    for path, (modifier, body) in locations(nginx).items():
        if proxy_target(nginx, body) is None:
            continue
        if modifier == "=":
            covers = path == "/ws/vitals"
        elif modifier.startswith("~"):
            covers = re.search(path, "/ws/vitals", re.I if modifier == "~*" else 0) is not None
        else:
            covers = "/ws/vitals".startswith(path)
        assert not covers, f"location {modifier} {path} proxies /ws/vitals to the backend"


def test_nginx_root_location_is_static(nginx):
    body = locations(nginx)["/"][1]
    assert proxy_target(nginx, body) is None, "location / must serve static files only"


@pytest.mark.parametrize(
    ("header", "values"),
    [
        ("X-Content-Type-Options", ("nosniff",)),
        ("X-Frame-Options", ("DENY", "SAMEORIGIN")),
        ("Referrer-Policy", None),
    ],
)
def test_nginx_security_headers(nginx, header, values):
    m = re.search(rf"\badd_header\s+{re.escape(header)}\s+\"?([^\";\s]+)\"?", nginx)
    assert m, f"nginx must add the {header} security header"
    if values:
        assert m.group(1) in values, f"{header} must be one of {values}, got {m.group(1)!r}"


def test_nginx_hides_version(nginx):
    assert re.search(r"\bserver_tokens\s+off\s*;", nginx), "server_tokens off expected"


def test_nginx_template_only_substitutes_known_variables():
    """envsubst runs on the template; any other ${VAR} would be rendered empty or break nginx."""
    names = set(re.findall(r"\$\{([^}]+)\}", read(NGINX)))
    assert names <= {"BACKEND_UPSTREAM", "NGINX_LOCAL_RESOLVERS"}, f"unexpected template variables: {names}"
    assert "BACKEND_UPSTREAM" in names
