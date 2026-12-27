# tools/ — lab tooling

## `build-xc-api-spec.py` — one XC-importable OpenAPI spec

### The problem it solves

Each service declares its routes bare. accounts-service serves
`/accounts/{account_id}`. The gateway mounts it under `location /api/accounts/`
with `proxy_pass http://accounts:8000/` — and that **trailing slash strips the
prefix back off** before proxying. So the two views disagree:

| | path |
|---|---|
| what `/api/accounts/openapi.json` says | `/accounts/{account_id}` |
| what F5 XC observes on the wire | `/api/accounts/accounts/{account_id}` |

Upload a raw service spec to an XC API Definition and you get the worst of both
worlds: every endpoint in your spec reads as *never seen in traffic*, and every
endpoint XC actually observes reads as **shadow**. API Discovery becomes noise
and request-schema validation has nothing correct to validate against.

Four things stand between those seven specs and a working XC API Definition.
This tool fixes all four:

1. **Prefix** — re-prefixes every path with its gateway mount point, read out of
   `gateway/nginx.conf` rather than hardcoded, so adding a `location /api/foo/`
   block is picked up automatically.
2. **Merge** — merges all seven services into one document. Component schemas get
   namespaced per service first: every FastAPI app emits its own
   `HTTPValidationError` and `ValidationError`, so a naive merge silently keeps
   only the last service's copy and quietly corrupts the others' `$ref`s.
3. **Downgrade** — FastAPI 0.115 emits OpenAPI **3.1.0**; XC's API Definition
   import expects Swagger 2.0 / OpenAPI **3.0.x**. The 3.1-only constructs get
   rewritten: `type: ["string","null"]` and `anyOf` with a null member become
   `nullable: true`, numeric `exclusiveMinimum` becomes the boolean form,
   `const` becomes a single-value `enum`, and schema-level `examples` arrays
   collapse to `example`.
4. **Auth** — the services take the token as a plain
   `authorization: str | None = Header(None)` argument, so it lands in the spec
   as just another optional header and *nothing marks the endpoint as
   authenticated*. The tool converts it into a real `bearerAuth` (JWT) security
   requirement. That's what lets XC API Discovery split authenticated from
   unauthenticated endpoints, and what its JWT validation keys off.

### Running it

**Offline** — imports each FastAPI app and asks it for its spec. No stack, no
database, no network:

```bash
python3 tools/build-xc-api-spec.py --offline
```

It needs the service dependencies importable. A throwaway venv is enough:

```bash
python3 -m venv /tmp/nimbus-spec
```

```bash
/tmp/nimbus-spec/bin/pip install -r tools/requirements.txt
```

```bash
/tmp/nimbus-spec/bin/python tools/build-xc-api-spec.py --offline
```

**From a running gateway** — fetches `<base>/api/<service>/openapi.json`. Both
modes produce byte-identical output:

```bash
python3 tools/build-xc-api-spec.py --from-url http://localhost
```

Set the hostname XC fronts, so `servers[0].url` matches your load balancer's
domain:

```bash
python3 tools/build-xc-api-spec.py --offline --server-url https://nimbus.example.com
```

Prefer one XC API Definition per service instead of one bank-wide definition?

```bash
python3 tools/build-xc-api-spec.py --offline --split   # -> openapi/by-service/*.json
```

The tool verifies its own output before writing: no dangling `$ref`s, every path
gateway-prefixed, no surviving 3.1-only constructs, every security scheme
declared. It exits non-zero and writes nothing if any check fails.

### Output

| file | contents |
|---|---|
| `openapi/nimbusbank-xc-openapi.json` | all seven services, 46 paths / 52 operations (34 `bearerAuth`, 18 unauthenticated) |
| `openapi/by-service/<service>.json` | one prefixed spec per service (`--split`) |

Both are checked in. Regenerate rather than hand-editing — a hand edit is lost
on the next run.

### What is deliberately NOT in the spec

The two shadow endpoints are declared `include_in_schema=False` in
accounts-service, so they are absent from the generated spec too:

- `GET /api/accounts/legacy/export` — dumps every account including full SSN
- `POST /api/accounts/legacy/orders` — undocumented contract, `amount` is a string

**That omission is the point.** Served but undocumented is exactly the shape XC's
API Discovery is built to surface. Keep them out.

### Using it in XC

1. **Web App & API Protection → App Firewall / Load Balancer → API Definition →
   Add API Definition**, upload `openapi/nimbusbank-xc-openapi.json`.
2. Attach the definition to the HTTP Load Balancer fronting NimbusBank, under
   **API Protection**.
3. Turn on **API Discovery** and send traffic — `nimbusbank-bots/legit/normal_users.py`
   for the baseline, then `nimbusbank-bots/xc/shadow_api.py`. The two `/legacy/*`
   endpoints should surface as shadow/undocumented while everything else matches
   the definition.
4. Enable **API request/response schema validation** against the definition, then
   fire `nimbusbank-bots/xc/api_schema_abuse.py` — wrong types, extra fields and
   missing required fields now violate a contract XC knows about.
5. For **JWT validation**, point XC at the JWKS the spec's `bearerAuth` scheme
   documents: `https://<your-host>/api/auth/.well-known/jwks.json`. Worth a demo
   beat of its own — support-service accepts **expired** tokens on purpose
   (`verify_exp=False`), so XC validating `exp` at the edge visibly closes a gap
   the app itself leaves open.
6. For **Sensitive Data Discovery**, the response schemas now name the fields to
   watch: `ssn`, `date_of_birth`, `card_number`, `cvv`.

### Keeping it current

Re-run after any route change. A quick drift check:

```bash
python3 tools/build-xc-api-spec.py --offline --out /tmp/spec-check.json
diff <(jq -S . openapi/nimbusbank-xc-openapi.json) <(jq -S . /tmp/spec-check.json) \
  && echo "spec is current"
```
