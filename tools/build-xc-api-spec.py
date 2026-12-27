#!/usr/bin/env python3
"""Build one F5 XC-importable OpenAPI spec from NimbusBank's seven services.

WHY THIS EXISTS
---------------
Each service declares its own routes bare — accounts-service serves
`/accounts/{account_id}`. The gateway mounts it under `location /api/accounts/`
with `proxy_pass http://accounts:8000/`, and that trailing slash strips the
prefix back off. So:

    what the service's /openapi.json says ...  /accounts/{account_id}
    what F5 XC actually observes on the wire   /api/accounts/accounts/{account_id}

Import a raw service spec into an XC API Definition and every documented
endpoint shows up as *shadow* (seen in traffic, absent from the spec), while
every path in the spec shows up as never-seen. API Discovery and request-schema
validation are both useless in that state.

This tool fixes three things that stand between those specs and XC:

  1. PREFIX   — re-prefixes every path with its gateway mount point, so the
                spec describes the URLs XC sees.
  2. MERGE    — merges all seven services into a single document, namespacing
                component schemas (every FastAPI app emits its own
                `HTTPValidationError`, so a naive merge silently clobbers them)
                and rewriting every `$ref` to match.
  3. DOWNGRADE— FastAPI 0.115 emits OpenAPI **3.1.0**. XC's API Definition
                import expects Swagger 2.0 / OpenAPI **3.0.x**, so this rewrites
                the 3.1-only constructs (`type: [x, "null"]`, numeric
                `exclusiveMinimum`, `const`, schema-level `examples`) into their
                3.0 equivalents and stamps the version as 3.0.3.
  4. AUTH      — the services take the bearer token as a plain
                `authorization: Header(None)` argument, so it lands in the spec
                as just another optional header parameter and nothing marks the
                endpoint as authenticated. This converts that parameter into a
                real `bearerAuth` (JWT) security requirement, which is what lets
                XC API Discovery split authenticated from unauthenticated
                endpoints and what its JWT validation config keys off.

The two shadow endpoints (`/legacy/export`, `/legacy/orders`) are declared
`include_in_schema=False` in the service, so they are absent here too — which is
the point. They should stay undocumented so XC's API Discovery can flag them.

USAGE
-----
Offline (no stack needed — imports each FastAPI app and asks it for its spec).
Needs the service dependencies importable; see tools/README.md:

    python3 tools/build-xc-api-spec.py --offline

From a running gateway (local compose, or your XC-fronted hostname):

    python3 tools/build-xc-api-spec.py --from-url http://localhost
    python3 tools/build-xc-api-spec.py --from-url https://nimbus.example.com

Set the `servers:` entry XC should associate the definition with:

    python3 tools/build-xc-api-spec.py --offline --server-url https://nimbus.example.com

Also write one file per service (useful if you prefer a separate XC API
Definition per service rather than one bank-wide definition):

    python3 tools/build-xc-api-spec.py --offline --split

Lab tooling. The spec it emits describes a deliberately vulnerable app.
"""

from __future__ import annotations

import argparse
import copy
import json
import os
import re
import sys
import urllib.error
import urllib.request

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
NGINX_CONF = os.path.join(REPO_ROOT, "gateway", "nginx.conf")
DEFAULT_OUT = os.path.join(REPO_ROOT, "openapi", "nimbusbank-xc-openapi.json")

# ---------------------------------------------------------------------------
# 1. Where each service is mounted, read from the gateway rather than hardcoded
# ---------------------------------------------------------------------------

LOCATION_RE = re.compile(
    r"location\s+(/api/(?P<prefix>[A-Za-z0-9_-]+)/)\s*\{"
    r"[^}]*?proxy_pass\s+http://(?P<upstream>[A-Za-z0-9_-]+):\d+/;",
    re.DOTALL,
)


def read_gateway_mounts(path: str = NGINX_CONF) -> list[tuple[str, str]]:
    """Return [(service_name, gateway_prefix)] parsed from gateway/nginx.conf.

    Parsed rather than hardcoded so that adding a `location /api/foo/` block to
    the gateway is enough — this tool picks it up on the next run.
    """
    with open(path) as fh:
        conf = fh.read()
    mounts = [
        (m.group("upstream"), f"/api/{m.group('prefix')}")
        for m in LOCATION_RE.finditer(conf)
    ]
    if not mounts:
        raise SystemExit(f"No /api/<name>/ proxy_pass blocks found in {path}")
    return mounts


# ---------------------------------------------------------------------------
# 2. Getting each service's raw spec — offline (import) or live (HTTP)
# ---------------------------------------------------------------------------


def spec_offline(service: str) -> dict:
    """Import the service's FastAPI app and ask it for its OpenAPI document.

    Each service is its own package rooted at services/<name>/, so the import
    path is manipulated per service and `app.main` is reloaded from scratch —
    all seven define a module literally called `app.main`.
    """
    svc_dir = os.path.join(REPO_ROOT, "services", service)
    if not os.path.isdir(svc_dir):
        raise SystemExit(f"No such service directory: {svc_dir}")

    # Settings require a database_url; nothing connects during spec generation.
    os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://nimbus:nimbus@localhost/nimbus")

    saved_path = list(sys.path)
    # Drop any previously imported `app.*` so the next service's modules are
    # loaded fresh instead of resolving to the last service's package.
    for name in [m for m in sys.modules if m == "app" or m.startswith("app.")]:
        del sys.modules[name]
    sys.path.insert(0, svc_dir)
    try:
        import importlib

        main = importlib.import_module("app.main")
        return copy.deepcopy(main.app.openapi())
    finally:
        sys.path[:] = saved_path
        for name in [m for m in sys.modules if m == "app" or m.startswith("app.")]:
            del sys.modules[name]


def spec_from_url(base_url: str, prefix: str) -> dict:
    """Fetch <base_url><prefix>/openapi.json from a running gateway."""
    url = f"{base_url.rstrip('/')}{prefix}/openapi.json"
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raise SystemExit(f"{url} -> HTTP {exc.code}. Is the stack up?") from exc
    except urllib.error.URLError as exc:
        raise SystemExit(f"{url} -> {exc.reason}. Is the stack up?") from exc


# ---------------------------------------------------------------------------
# 3. OpenAPI 3.1 -> 3.0 downgrade
# ---------------------------------------------------------------------------


def downgrade_schema(node):
    """Rewrite 3.1-only JSON Schema constructs into their 3.0 equivalents.

    XC's API Definition import accepts Swagger 2.0 and OpenAPI 3.0.x. FastAPI
    emits 3.1.0, whose schema dialect differs in a handful of ways that make a
    3.0 parser either reject the file or silently drop type information.
    """
    if isinstance(node, list):
        return [downgrade_schema(item) for item in node]
    if not isinstance(node, dict):
        return node

    node = {key: downgrade_schema(value) for key, value in node.items()}

    # 3.1: type may be a list, with "null" expressing nullability.
    # 3.0: a single type plus `nullable: true`.
    if isinstance(node.get("type"), list):
        types = [t for t in node["type"] if t != "null"]
        if len(node["type"]) > len(types):
            node["nullable"] = True
        node["type"] = types[0] if len(types) == 1 else types
        if not types:
            node.pop("type")

    # 3.1: anyOf/oneOf containing {"type": "null"} — the shape FastAPI emits for
    # Optional[...] fields. 3.0: drop the null member, set nullable.
    for key in ("anyOf", "oneOf"):
        if isinstance(node.get(key), list):
            members = [m for m in node[key] if m != {"type": "null"}]
            if len(members) < len(node[key]):
                node["nullable"] = True
            if len(members) == 1 and not any(
                k in node for k in ("type", "properties", "items", "$ref")
            ):
                # A single remaining member collapses into the parent, which
                # keeps `nullable` attached to something a 3.0 parser reads.
                collapsed = members[0]
                nullable = node.get("nullable")
                node.pop(key)
                merged = {**collapsed, **node}
                if nullable:
                    merged["nullable"] = True
                node = merged
            else:
                node[key] = members

    # 3.1: exclusiveMinimum/Maximum are numbers. 3.0: booleans beside min/max.
    for bound, limit in (("exclusiveMinimum", "minimum"), ("exclusiveMaximum", "maximum")):
        if isinstance(node.get(bound), (int, float)) and not isinstance(node.get(bound), bool):
            node[limit] = node[bound]
            node[bound] = True

    # 3.1: `const: x`. 3.0: `enum: [x]`.
    if "const" in node:
        node["enum"] = [node.pop("const")]

    # 3.1: schema-level `examples` is an array. 3.0: singular `example`.
    if isinstance(node.get("examples"), list) and node["examples"]:
        node.setdefault("example", node["examples"][0])
        node.pop("examples")

    return node


# ---------------------------------------------------------------------------
# 4. Namespacing + prefixing + merge
# ---------------------------------------------------------------------------


BEARER_SCHEME = {
    "type": "http",
    "scheme": "bearer",
    "bearerFormat": "JWT",
    "description": (
        "RS256 access token minted by auth-service, verifiable against "
        "GET /api/auth/.well-known/jwks.json. Point XC's JWT validation at that "
        "JWKS URL. Note that support-service accepts EXPIRED tokens on purpose "
        "(verify_exp=False) — that gap is what XC's own validation is meant to close."
    ),
}

HTTP_METHODS = {"get", "put", "post", "delete", "patch", "head", "options", "trace"}


def apply_bearer_security(operation: dict) -> bool:
    """Turn an `authorization` header parameter into a bearerAuth requirement.

    Returns True if the operation was authenticated. The services declare the
    token as `authorization: str | None = Header(None)`, which FastAPI renders as
    an ordinary optional header parameter — indistinguishable, to a spec reader,
    from any other header. Replacing it with `security` states the intent in the
    form XC reads.
    """
    params = operation.get("parameters") or []
    remaining = [
        p
        for p in params
        if not (str(p.get("name", "")).lower() == "authorization" and p.get("in") == "header")
    ]
    if len(remaining) == len(params):
        return False

    if remaining:
        operation["parameters"] = remaining
    else:
        operation.pop("parameters", None)
    operation["security"] = [{"bearerAuth": []}]
    return True


def namespace_refs(node, mapping: dict[str, str]):
    """Rewrite every `$ref` to #/components/schemas/<old> to the namespaced name."""
    if isinstance(node, list):
        return [namespace_refs(item, mapping) for item in node]
    if not isinstance(node, dict):
        return node
    out = {}
    for key, value in node.items():
        if key == "$ref" and isinstance(value, str):
            prefix = "#/components/schemas/"
            if value.startswith(prefix):
                old = value[len(prefix) :]
                value = prefix + mapping.get(old, old)
            out[key] = value
        else:
            out[key] = namespace_refs(value, mapping)
    return out


def prepare_service_spec(service: str, prefix: str, raw: dict) -> dict:
    """Prefix paths, namespace schemas, tag operations, downgrade to 3.0."""
    spec = downgrade_schema(copy.deepcopy(raw))

    # Namespace component schemas: every FastAPI app emits HTTPValidationError
    # and ValidationError, so merging seven specs without this quietly keeps
    # only the last one.
    schemas = spec.get("components", {}).get("schemas", {}) or {}
    camel = "".join(part.capitalize() for part in re.split(r"[^A-Za-z0-9]+", service) if part)
    mapping = {name: f"{camel}_{name}" for name in schemas}
    spec = namespace_refs(spec, mapping)
    renamed = {mapping[name]: body for name, body in spec["components"]["schemas"].items()} if schemas else {}

    # Prefix paths with the gateway mount point.
    prefixed_paths = {}
    authenticated = 0
    for path, item in spec.get("paths", {}).items():
        new_path = f"{prefix}{path}"
        # Tag every operation with the service so the XC console groups them.
        for method, operation in item.items():
            if method.lower() in HTTP_METHODS and isinstance(operation, dict):
                operation["tags"] = [service]
                # operationIds are unique per service but not across the
                # merged document; prefix them so nothing collides.
                if "operationId" in operation:
                    operation["operationId"] = f"{service}_{operation['operationId']}"
                if apply_bearer_security(operation):
                    authenticated += 1
        prefixed_paths[new_path] = item

    return {
        "paths": prefixed_paths,
        "schemas": renamed,
        "security_schemes": spec.get("components", {}).get("securitySchemes", {}) or {},
        "authenticated": authenticated,
    }


def build(sources: dict[str, dict], mounts: list[tuple[str, str]], server_url: str) -> dict:
    merged = {
        "openapi": "3.0.3",
        "info": {
            "title": "NimbusBank — gateway API (all services)",
            "version": "1.0.0",
            "description": (
                "Every NimbusBank service as F5 Distributed Cloud observes it at the "
                "gateway: paths carry their /api/<service> mount prefix, component "
                "schemas are namespaced per service, and the document is OpenAPI 3.0.3 "
                "rather than the 3.1.0 FastAPI emits.\n\n"
                "Generated by tools/build-xc-api-spec.py — do not hand-edit; re-run the "
                "tool instead.\n\n"
                "Endpoints deliberately left OUT of this spec (they are served but "
                "declared include_in_schema=False) are the shadow endpoints "
                "GET /api/accounts/legacy/export and POST /api/accounts/legacy/orders. "
                "They are omitted on purpose so XC API Discovery has something "
                "undocumented to find."
            ),
        },
        "servers": [{"url": server_url}],
        "tags": [{"name": service, "description": f"{service}-service, mounted at {prefix}"}
                 for service, prefix in mounts if service in sources],
        "paths": {},
        "components": {"schemas": {}},
    }

    security_schemes: dict = {}
    authenticated = 0
    for service, prefix in mounts:
        if service not in sources:
            continue
        part = prepare_service_spec(service, prefix, sources[service])
        for path, item in part["paths"].items():
            if path in merged["paths"]:
                raise SystemExit(f"Path collision after prefixing: {path}")
            merged["paths"][path] = item
        merged["components"]["schemas"].update(part["schemas"])
        security_schemes.update(part["security_schemes"])
        authenticated += part["authenticated"]

    if authenticated:
        security_schemes.setdefault("bearerAuth", BEARER_SCHEME)
    if security_schemes:
        merged["components"]["securitySchemes"] = security_schemes

    merged["x-nimbusbank-authenticated-operations"] = authenticated
    return merged


# ---------------------------------------------------------------------------
# 5. Sanity checks on the merged document
# ---------------------------------------------------------------------------


def verify(spec: dict) -> list[str]:
    """Return a list of problems; empty means the document looks importable."""
    problems = []

    if not spec["paths"]:
        problems.append("merged spec has no paths")

    for path in spec["paths"]:
        if not path.startswith("/api/"):
            problems.append(f"path is not gateway-prefixed: {path}")

    # Every $ref must resolve inside this document.
    known = set(spec.get("components", {}).get("schemas", {}))
    refs: set[str] = set()

    def walk(node):
        if isinstance(node, list):
            for item in node:
                walk(item)
        elif isinstance(node, dict):
            for key, value in node.items():
                if key == "$ref" and isinstance(value, str):
                    refs.add(value)
                else:
                    walk(value)

    walk(spec["paths"])
    walk(spec.get("components", {}).get("schemas", {}))
    for ref in sorted(refs):
        prefix = "#/components/schemas/"
        if not ref.startswith(prefix):
            problems.append(f"unexpected $ref target: {ref}")
        elif ref[len(prefix) :] not in known:
            problems.append(f"dangling $ref: {ref}")

    # No 3.1-only constructs should survive the downgrade.
    def check_31(node, where="components"):
        if isinstance(node, list):
            for item in node:
                check_31(item, where)
        elif isinstance(node, dict):
            if isinstance(node.get("type"), list):
                problems.append(f"3.1 list-type survived at {where}: {node['type']}")
            if "const" in node:
                problems.append(f"3.1 const survived at {where}")
            for bound in ("exclusiveMinimum", "exclusiveMaximum"):
                if bound in node and not isinstance(node[bound], bool):
                    problems.append(f"3.1 numeric {bound} survived at {where}")
            for key, value in node.items():
                check_31(value, f"{where}.{key}")

    check_31(spec["paths"], "paths")
    check_31(spec.get("components", {}).get("schemas", {}), "components.schemas")

    # Every security requirement must name a declared scheme, and no operation
    # should still be carrying the bearer token as a bare header parameter.
    declared = set(spec.get("components", {}).get("securitySchemes", {}))
    for path, item in spec["paths"].items():
        for method, operation in item.items():
            if method.lower() not in HTTP_METHODS or not isinstance(operation, dict):
                continue
            for requirement in operation.get("security", []):
                for scheme in requirement:
                    if scheme not in declared:
                        problems.append(f"undeclared security scheme {scheme} on {method.upper()} {path}")
            for param in operation.get("parameters") or []:
                if str(param.get("name", "")).lower() == "authorization" and param.get("in") == "header":
                    problems.append(f"authorization still a header param on {method.upper()} {path}")

    return problems


# ---------------------------------------------------------------------------


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Build an F5 XC-importable OpenAPI spec for the NimbusBank gateway.",
    )
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument(
        "--offline",
        action="store_true",
        help="import each FastAPI app locally instead of calling a running stack",
    )
    source.add_argument(
        "--from-url",
        metavar="BASE_URL",
        help="fetch <BASE_URL>/api/<service>/openapi.json from a running gateway",
    )
    parser.add_argument(
        "--server-url",
        default="http://localhost",
        help="value for the spec's servers[0].url — set this to the hostname XC fronts "
             "(default: %(default)s)",
    )
    parser.add_argument(
        "--out",
        default=DEFAULT_OUT,
        help="output path for the merged spec (default: openapi/nimbusbank-xc-openapi.json)",
    )
    parser.add_argument(
        "--split",
        action="store_true",
        help="additionally write one prefixed spec per service, for per-service XC "
             "API Definitions",
    )
    args = parser.parse_args()

    mounts = read_gateway_mounts()
    print(f"gateway mounts from nginx.conf: {', '.join(f'{s} -> {p}' for s, p in mounts)}\n")

    sources: dict[str, dict] = {}
    for service, prefix in mounts:
        if args.offline:
            raw = spec_offline(service)
        else:
            raw = spec_from_url(args.from_url, prefix)
        sources[service] = raw
        print(f"  {service:<10} {len(raw.get('paths', {})):>2} paths  (openapi {raw.get('openapi', '?')})")

    merged = build(sources, mounts, args.server_url)

    problems = verify(merged)
    if problems:
        print("\nFAILED verification:", file=sys.stderr)
        for problem in problems:
            print(f"  - {problem}", file=sys.stderr)
        return 1

    os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
    with open(args.out, "w") as fh:
        json.dump(merged, fh, indent=2, sort_keys=False)
        fh.write("\n")

    operations = sum(
        1
        for item in merged["paths"].values()
        for method in item
        if method.lower() in HTTP_METHODS
    )
    authed = merged["x-nimbusbank-authenticated-operations"]
    print(
        f"\nwrote {args.out}"
        f"\n  openapi   {merged['openapi']}"
        f"\n  servers   {merged['servers'][0]['url']}"
        f"\n  paths     {len(merged['paths'])}"
        f"\n  ops       {operations}  ({authed} bearerAuth, {operations - authed} unauthenticated)"
        f"\n  schemas   {len(merged['components']['schemas'])}"
        f"\n  verified  no dangling $refs, every path gateway-prefixed,"
        f"\n            no 3.1-only constructs, every security scheme declared"
    )

    if args.split:
        split_dir = os.path.join(os.path.dirname(os.path.abspath(args.out)), "by-service")
        os.makedirs(split_dir, exist_ok=True)
        for service, prefix in mounts:
            if service not in sources:
                continue
            one = build({service: sources[service]}, [(service, prefix)], args.server_url)
            one["info"]["title"] = f"NimbusBank — {service}-service (at {prefix})"
            path = os.path.join(split_dir, f"{service}.json")
            with open(path, "w") as fh:
                json.dump(one, fh, indent=2)
                fh.write("\n")
            print(f"  wrote {path}  ({len(one['paths'])} paths)")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
