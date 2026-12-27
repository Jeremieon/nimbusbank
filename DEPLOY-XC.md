# Deploying NimbusBank behind F5 Distributed Cloud (XC) WAAP — a demo runbook

This puts **F5 Distributed Cloud** in front of NimbusBank as the public edge, then
turns on each WAAP module in turn and fires the matching bot at it, so you can
show a customer a clean **before → after** for every control: WAF, API Security,
Bot Defense, L7 DoS / rate limiting, and Malicious User Detection.

Unlike the BIG-IP guide (one pool per microservice), XC fronts the app as a
single public service and lets the existing Nginx **gateway** keep doing the
path-based routing to the seven services. So the XC side is simple — **one origin
pool, one HTTP load balancer** — and the interesting work is all in the security
policies.

> The XC console is reorganised fairly often, so treat the menu paths here as
> "about right" rather than pixel-exact — the concepts and the order are what
> matter. Every step names what you're configuring so you can find it if F5 has
> moved it.

---

## 1. Target architecture

```
                         ┌──────────────────────────────────────────────┐
  browser / bots ──────► │  F5 XC   HTTP Load Balancer                    │
  (nimbus.<domain>)      │          - custom domain + managed TLS cert    │
                         │          - App Firewall (WAF)                  │
                         │          - API Protection (definition+discovery)│
                         │          - Bot Defense  (JS insertion)         │
                         │          - Rate limiting / L7 DoS              │
                         │          - Malicious User Detection            │
                         └───────────────────┬────────────────────────────┘
                                             │  (public origin, or private
                                             │   origin reached via a CE site)
                                             ▼
                               Origin pool  "nimbusbank-gateway"
                                   HOST:80   (the Nginx gateway)
                                             │
                      ┌──────────────────────┴───────────────────────┐
                      │  Nginx gateway does the /api/<svc> routing     │
                      ▼        ▼        ▼        ▼       ▼      ▼      ▼
                   frontend  auth  accounts transfers kyc  support cards/admin
```

The **origin is the gateway** (the `gateway` service, published on port 80). XC
sends everything there; the gateway's own `/api/*` rules route to the services
exactly as they do today. Nothing in the app changes.

---

## 2. Prerequisites

1. **The lab is running and reachable.** `docker compose up -d`, all services
   healthy, and the gateway answering on `:80`:
   ```bash
   curl -s -o /dev/null -w "%{http_code}\n" http://<lab-host>:80/
   curl -s http://<lab-host>:80/api/auth/health
   ```
2. **An XC tenant** with a namespace you can use, and permission to create
   Origin Pools, HTTP Load Balancers, App Firewall and Bot Defense policies.
3. **A domain you control** (or an `*.<tenant>.ves.io` delegated name XC can
   hand you), so XC can issue a managed TLS certificate for the public hostname.
4. **Decide how XC reaches the origin** — this is the one real decision:

   | Option | When | How |
   |---|---|---|
   | **Public origin** | the lab host has a public IP / DNS name | origin pool points at the public `host:80`. Simplest; fine for a cloud-hosted lab. |
   | **Private origin via a Customer Edge (CE)** | the lab is on a private / home / corp network | deploy an XC CE (Secure Mesh) site on the same network, and the origin pool references the gateway by its **private** address *through that site*. The lab is never exposed to the internet. |

   The CE option is the realistic enterprise pattern and the better demo story,
   but needs a CE deployed first (**Multi-Cloud Network Connect → Site
   Management → Secure Mesh Sites**, then register the node). The rest of this
   runbook is identical either way — only the origin pool's "where is the
   server" differs.

---

## 3. Origin pool

**Web App & API Protection → Manage → Load Balancers → Origin Pools → Add.**

- **Name:** `nimbusbank-gateway`
- **Origin server:**
  - Public origin → *Public DNS Name* or *Public IP* of the lab host.
  - Private origin → *IP address of origin on given sites* (or DNS name on the
    site), and select your CE site.
- **Port:** `80`
- **Health check:** add one that does `GET /` and expects `200` (the gateway
  serves the SPA at `/`; every service also has `/health`, but the gateway root
  is the single check that proves the whole edge is up). Interval 15s is plenty.
- **TLS to origin:** off for the lab (XC terminates TLS at the edge and talks
  HTTP to the gateway). In production you'd re-encrypt.

Save. The pool should go **healthy** within a few seconds; if it doesn't, see §10.

---

## 4. HTTP load balancer

**Web App & API Protection → Manage → Load Balancers → HTTP Load Balancers → Add.**

- **Name:** `nimbusbank`
- **Domains:** `nimbus.<your-domain>` (the public hostname customers/bots will hit)
- **Load Balancer type:** HTTPS with *Automatic Certificate* (XC issues and
  renews the Let's Encrypt cert). It will show you the DNS record to create
  (a CNAME to the XC-provided name, or an A record) — create it and wait for
  validation.
- **Default origin pool:** `nimbusbank-gateway` from §3.
- Leave every security feature **off** for now — you'll turn them on one at a
  time in §6 so each has a clean before/after.

Save, let the certificate go **Valid**, then prove the edge works end to end:

```bash
curl -s -o /dev/null -w "%{http_code}\n" https://nimbus.<your-domain>/
curl -s https://nimbus.<your-domain>/api/auth/health
```

Open `https://nimbus.<your-domain>/` in a browser and log in as a seeded user
(`alice@nimbusbank.io` / `password123`) to confirm the full app works through XC.

---

## 5. Point the tooling at XC

Every bot and the spec builder take the target as one variable, so you drive the
XC-fronted app exactly like the local lab — just change the URL.

```bash
export NIMBUS_URL=https://nimbus.<your-domain>
```

Rebuild the API definition so its `servers:` entry is the XC hostname (this is
the file you'll upload in §6.2):

```bash
python3 tools/build-xc-api-spec.py --from-url "$NIMBUS_URL" \
  --server-url "$NIMBUS_URL"
```

A good habit before each demo: send a minute of clean traffic first, so XC has a
baseline of "known good" to contrast the attacks against.

```bash
NIMBUS_URL=$NIMBUS_URL python3 nimbusbank-bots/legit/normal_users.py --cycles 5
```

---

## 6. Turn on the modules, one at a time

The pattern for every module is the same three beats:

1. **Monitor** — enable in detect-only, fire the bot, read the events.
2. **Block** — flip to blocking, fire the same bot, show it stopped.
3. **Baseline** — re-run the legit traffic, show it still passes.

Edit the `nimbusbank` load balancer and add each control under its section.

### 6.1 App Firewall (WAF)

**What it catches here:** SQL injection, stored XSS, path traversal, SSRF probes.
**Repo gaps:** `accounts/search` (SQLi), the two `dangerouslySetInnerHTML`
renders (XSS), `get_statement`/KYC upload (traversal), `link-external` (SSRF).

1. **App Firewall → Add App Firewall**, name `nimbusbank-waf`, mode
   **Monitoring**. Attach it to the LB (LB edit → *Web Application Firewall* →
   Enable → select the policy).
2. Fire the signatures:
   ```bash
   NIMBUS_URL=$NIMBUS_URL python3 nimbusbank-bots/xc/sqli_signatures.py --set all
   NIMBUS_URL=$NIMBUS_URL python3 nimbusbank-bots/xc/malicious_user_xss.py
   ```
3. **Security → Monitoring → Security Events** on the LB: you should see SQLi
   and XSS signature hits, with confidence levels. This is your "tail -f".
4. Flip the policy to **Blocking**, re-run — the attack requests now return the
   XC block page (HTTP 403 with a support ID). Re-run `normal_users.py` to show
   good traffic untouched.

### 6.2 API Security — definition, discovery, schema & sensitive data

**Repo gaps:** shadow endpoints (`/legacy/export`, `/legacy/orders`), sensitive
fields (SSN, DOB, full PAN, CVV), loose/undocumented contracts.

1. **Upload the definition.** LB edit → *API Protection* → *API Definition* →
   add, upload `openapi/nimbusbank-xc-openapi.json` (built in §5). This is the
   file that would have read as all-shadow if you'd uploaded a raw service spec —
   `tools/build-xc-api-spec.py` fixed the path prefixes, so now it matches what
   XC sees on the wire.
2. **API Discovery.** Enable it on the LB. Send real traffic
   (`normal_users.py`), then the shadow probe:
   ```bash
   NIMBUS_URL=$NIMBUS_URL python3 nimbusbank-bots/xc/shadow_api.py
   ```
   In **API Protection → API Inventory / Discovered APIs**, the two `/legacy/*`
   endpoints surface as **shadow** (in traffic, not in the definition) while the
   documented endpoints match. That contrast is the whole point of §5.
3. **Schema validation.** Add an API protection rule that **validates requests
   against the definition**, in monitor. Fire:
   ```bash
   NIMBUS_URL=$NIMBUS_URL python3 nimbusbank-bots/xc/api_schema_abuse.py
   ```
   Wrong types, extra fields and missing required fields now violate a contract
   XC knows about. Flip to blocking to enforce it.
4. **Sensitive Data.** Enable **Sensitive Data Discovery / PII**. Then:
   ```bash
   NIMBUS_URL=$NIMBUS_URL python3 nimbusbank-bots/xc/sensitive_data_probe.py
   ```
   XC flags responses carrying SSN / DOB / PAN / CVV — the fields the response
   schemas in the definition name. Add a masking rule to redact them at the edge.
5. **JWT validation (the standout demo).** The definition's `bearerAuth` scheme
   documents the JWKS URL. Add a **JWT validation** control pointing at
   `https://nimbus.<your-domain>/api/auth/.well-known/jwks.json`, validating the
   `exp` claim. Now show the gap it closes: support-service accepts **expired**
   tokens on purpose (`verify_exp=False`), so a token that `accounts` rejects
   still works on `support` — until XC validates `exp` at the edge and rejects it
   for every service. This is a flaw no WAF signature would ever catch, which is
   why it lands well.
   > For JWT validation to work, XC must be able to reach the JWKS URL. With a
   > private origin, confirm the CE/XC can fetch `/api/auth/.well-known/jwks.json`.

### 6.3 Bot Defense

**What it catches here:** automated clients that *look like browsers* — the case
a UA rule or a WAF signature waves through. This is where the real-browser bots
in `nimbusbank-bots/browser/` earn their keep.

1. Enable **Bot Defense** on the LB. XC Bot Defense works by **inserting
   JavaScript** that profiles the client; make sure JS insertion is on for the
   app's pages (and the login route in particular).
2. Protect the login endpoint. Start in monitor, then:
   ```bash
   # baseline first — this should score HUMAN and stay allowed
   NIMBUS_URL=$NIMBUS_URL python3 nimbusbank-bots/browser/browser_session_bot.py --profile human

   # automated browser sessions — should score AUTOMATION
   NIMBUS_URL=$NIMBUS_URL python3 nimbusbank-bots/browser/browser_session_bot.py --sessions 10 --parallel 3

   # credential stuffing through the real login form
   NIMBUS_URL=$NIMBUS_URL python3 nimbusbank-bots/browser/credential_stuffing_browser.py
   ```
3. In the **Bot Defense dashboard**, the scripted sessions show as automation;
   the `--profile human` run shows as human. Flip to **block/challenge** on the
   login route and re-run the stuffing bot — against the undefended lab it finds
   `password123`; with Bot Defense blocking it's stopped before a hit.
4. **Evasion fails.** Re-run with `--profile stealth` (spoofed UA, `webdriver`
   masked). It should *still* be classified as automation — XC scores many
   signals, not just the two the stealth profile hides. That's the slide that
   pre-empts the "but can't they just change the User-Agent?" question.

> The browser bots need Playwright + a browser; see
> `nimbusbank-bots/browser/README.md`. Run them from a host (or the
> `browser-bots` compose service), not the slim httpx image.

### 6.4 Rate limiting / L7 DoS

**Repo gaps:** no `limit_req` anywhere in the gateway; the KYC upload has no size
cap; `accounts/search` is expensive by design.

1. Add **Rate Limiting** on the LB (and/or an **API rate limit** per endpoint).
   Start generous and in monitor.
2. Leave the sustained generator running while you tune:
   ```bash
   NIMBUS_URL=$NIMBUS_URL python3 nimbusbank-bots/attacks/sustained_dos.py \
     --duration 300 --rate 40
   ```
   Its live table shows `2xx / 429 / 403` per lane. As you lower the limit and
   move the policy to enforce, watch **429** climb and **2xx** fall on the attack
   lanes while legit traffic stays clean.
3. The three lanes map to three different controls, so demo them separately:
   - **flood** → per-client request-rate limit.
   - **slowpost** (Slowloris trickle to the uncapped KYC upload) → **L7 DoS /
     slow-request** protection; a plain req/s limit misses this one, which makes
     the point that rate limiting ≠ DoS protection.
   - **bigbody** (multi-MB uploads) → a **request-body size limit**.

### 6.5 Malicious User Detection

**What it is:** XC scores each *identified user's* behaviour over time and can
auto-mitigate the ones accumulating violations — a layer above per-request
blocking.

1. **User identification.** XC must know who a "user" is. The app's RS256 access
   token carries the user in its `sub` claim and is sent as
   `Authorization: Bearer …`. Configure a **User Identification policy** on the
   LB to identify users by that bearer token (or the `sub` claim), so violations
   attribute to a customer, not just a client IP.
2. Enable **Malicious User Detection / Mitigation** on the LB.
3. Drive sustained violations from one identity:
   ```bash
   NIMBUS_URL=$NIMBUS_URL python3 nimbusbank-bots/xc/malicious_user_xss.py
   ```
   The user's threat score climbs across requests; in **Security → Malicious
   Users** you can watch it rise and then show auto-mitigation (challenge/block)
   kick in for that user while everyone else is unaffected.

### 6.6 Service policy — custom header / "zero-day"

Add a **Service Policy** rule matching a custom request header (name + value),
then:
```bash
NIMBUS_URL=$NIMBUS_URL python3 nimbusbank-bots/xc/custom_header_attack.py --rename
```
Shows how you'd block a bespoke indicator (a known-bad header a scanner sends)
and how the `--rename` variant demonstrates re-tuning the rule when the attacker
changes it.

---

## 7. One command to light everything up

Once the modules are on, the campaign script fires the full API-attack set in
sequence — good for a single "watch the dashboards" moment in a demo:

```bash
NIMBUS_URL=$NIMBUS_URL python3 nimbusbank-bots/xc/xc_campaign.py
```

Pair it with the continuous engine if you want a steady mixed stream while you
talk through the consoles:

```bash
NIMBUS_URL=$NIMBUS_URL python3 nimbusbank-bots/attack_engine.py --duration 600
```

---

## 8. Suggested demo order

The sequence that tells the cleanest story to a customer:

1. **Clean traffic** — show the app working, baseline on every dashboard.
2. **WAF** — SQLi/XSS caught on signatures (the familiar one).
3. **API Security** — discovery finds the shadow endpoints, schema validation
   catches contract abuse, and **JWT validation closes the expired-token gap the
   app itself leaves open** (the "WAF can't do this" moment).
4. **Bot Defense** — automation caught where a UA rule wouldn't, and stealth
   failing anyway.
5. **Rate limiting / L7 DoS** — the live 429 table, and slow-POST proving DoS
   protection ≠ rate limiting.
6. **Malicious User** — per-user scoring and auto-mitigation, the layer above
   single-request blocking.

---

## 9. Hardening the app alongside XC (optional)

The point of the lab is to mitigate at the edge, but if you want to show
defence-in-depth, the `INTENTIONALLY VULNERABLE` markers in `services/` are the
app-side fixes that pair with each XC control (e.g. parameterising
`accounts/search` behind the WAF, adding ownership checks behind API Protection,
a `limit_req` zone behind XC rate limiting). Keep the gaps open for the demo;
close them when showing the "and we fixed the origin too" epilogue.

---

## 10. Troubleshooting

| Symptom | Likely cause | Fix |
|---|---|---|
| Origin pool **down** | XC can't reach the gateway | Public origin: is `:80` actually reachable from the internet? Private origin: is the CE healthy and on the same network as the lab? Test `GET /` from the CE. |
| LB cert stuck **pending** | DNS record not created / not propagated | Create the CNAME/A record XC shows you; recheck after propagation. |
| App loads but **login fails** through XC | XC stripping or not forwarding something | Confirm `POST /api/auth/login` returns 200 directly against the origin; compare headers through XC. The app needs the `Authorization` header and its refresh cookie passed through. |
| **JWT validation** rejects everything | XC can't fetch JWKS | Make `/api/auth/.well-known/jwks.json` reachable from XC/CE; confirm the key set loads. |
| Bot Defense sees **no clients** | JS insertion not applied to the page | Ensure JS insertion is enabled for the app/login paths; the httpx bots won't execute it — use the `browser/` bots. |
| Rate-limit lanes show **all 2xx** | limit not low enough or still in monitor | Lower the threshold and move the policy to enforce; re-run `sustained_dos.py`. |
| Everything 403s, including good traffic | a policy left in blocking with too-broad a rule | Drop the newest control back to monitor, read the events, narrow it. |

---

## 11. Where this sits in the lab

- Local / BIG-IP paths: [`README.md`](README.md), [`DEPLOY-BIGIP.md`](DEPLOY-BIGIP.md),
  [`BIGIP-API-SECURITY.md`](BIGIP-API-SECURITY.md).
- The API definition this runbook uploads: [`openapi/`](openapi/), built by
  [`tools/build-xc-api-spec.py`](tools/build-xc-api-spec.py) (see
  [`tools/README.md`](tools/README.md)).
- The attack/traffic tooling it fires: [`nimbusbank-bots/`](nimbusbank-bots/)
  (xc pack, `attacks/sustained_dos.py`, and the `browser/` Bot Defense bots).
