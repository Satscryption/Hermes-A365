# Security model (design reference)

Hermes-A365 bridges Microsoft Agent 365 / Bot Framework ingress to an operator-controlled HTTPS endpoint and an optional downstream responder. The authoritative **public HTTP contract** is [`docs/SURFACE.md`](SURFACE.md) → **HTTP (product)**. This document describes the implemented design for outbound authentication, inbound validation, routing, secret storage, and trust boundaries. Residual inbound limits remain in [`README.md`](../README.md) → **Inbound webhook accepted residuals (#86)** — they are not duplicated here.

## Components, routes and trust boundaries

| Zone | Role |
| --- | --- |
| **Microsoft platform** | Agent 365 connector and Microsoft Entra ID issue and validate platform tokens; Entra mints outbound exchange tokens at the tenant v2.0 token endpoint (`https://login.microsoftonline.com/<tenant-id>/oauth2/v2.0/token`). |
| **Operator HTTPS ingress** | A TLS-terminated URL the operator exposes (tunnel, reverse proxy, or App Service) that reaches the bridge process. |
| **Gateway or secondary bridge** | `Agent365Adapter` inside Hermes gateway (`build_app`), or standalone `hermes a365 activity-bridge serve`. Both expose the same product routes; for authenticated ingress, successful JWT validation binds outbound Path A vs Path B (`validated_path`), and `acquire_reply_token` honors that binding instead of re-deriving the path from the unauthenticated activity body. |
| **Agent / responder** | Hermes gateway plugin drives the conversational agent. In **secondary bridge** mode, `activity-bridge serve` forwards eligible **message** and **invoke** activities to an operator-configured HTTPS webhook after applicable validation gates (`WEBHOOK_FORWARD_ACTIVITY_TYPES`), while other types are acknowledged without webhook POST; the bridge keeps Bot Framework wire handling ([`references/webhook-contract.md`](../references/webhook-contract.md)). |
| **Local configuration / secret store** | Instance keys in operator `.env`; gateway adapter Path A/B secrets come from profile-scoped `A365_BLUEPRINT_CLIENT_SECRET` and `A365_BF_CLIENT_SECRET` only; optional keychain/file provider applies to `activity-bridge serve`/`verify` and other non-gateway runtimes (inventory: [`docs/SURFACE.md`](SURFACE.md) → **Gateway config**). Blueprint and optional separate Bot Framework app credentials supply client secrets consumed at runtime. |

**Frozen product HTTP surface** ([`docs/SURFACE.md`](SURFACE.md) at the HTTP product block):

| Route | Behavior |
| --- | --- |
| `POST /api/messages` | Inbound Bot Framework / connector activities. Response categories: `400` bad activity; `401` bearer; `403` for `serviceUrl`, allowlist, or user; `200` acknowledgment bodies; gateway plugin-only `503` while connect failed. |
| `GET /healthz` | `200` with body `{"ok": true}`. |

Standalone `activity-bridge serve` additionally implements operator webhook contract version `"1"` when a `--webhook` / `HERMES_BRIDGE_WEBHOOK` responder is configured ([`docs/SURFACE.md`](SURFACE.md) HTTP line; request/response JSON in [`references/webhook-contract.md`](../references/webhook-contract.md)).

```mermaid
flowchart LR
  subgraph MS["Microsoft platform and Entra"]
    CONN["Connector / BF ingress"]
    ENTRA["Entra token endpoint"]
  end
  subgraph OP["Operator network"]
    ING["HTTPS ingress"]
  end
  subgraph BRIDGE["Gateway or activity-bridge serve"]
    API["POST /api/messages"]
    HZ["GET /healthz"]
  end
  subgraph RUNTIME["Agent or webhook responder"]
    AG["Hermes agent365 adapter"]
    WH["HTTPS webhook responder"]
  end
  subgraph LOCAL["Local host"]
    CFG["Gateway profile-scoped env; serve keychain or provider"]
  end
  CONN -->|"inbound JWT + activity"| ING
  ING --> API
  API --> AG
  API -.->|"optional contract v1"| WH
  AG -->|"reply content"| API
  WH -->|"reply content"| API
  API -->|"token exchange"| ENTRA
  ENTRA -->|"bearer"| API
  API -->|"reply Activity"| CONN
  CFG --> BRIDGE
```

Trust boundaries: Microsoft signs the inbound **bearer JWT**; the activity JSON body is **unsigned**. The bridge verifies the bearer (RS256, issuer/audience/time, and branch-specific checks) and applies trusted `serviceUrl`, channel, and sender authorization before handler logic. Operator TLS and network policy protect the ingress URL. Secrets never appear in documentation examples — use placeholders such as `<tenant-id>`, `<blueprint-client-id>`, and `<agent-app-instance-id>`.

## Path A outbound: T1 → T2 → user-FIC

For **authenticated** inbound traffic, when JWT validation succeeds and binds `validated_path` to `"A"`, outbound replies use Path A even if the activity also carries Bot Framework–shaped fields; recipient and `serviceUrl` shape do not override that binding. Classification from activity shape (`_inbound_path_tag`: agentic ids on the recipient) applies only when validation is skipped (development) or the caller opts into decoupled routing (`None` / `"DECOUPLED"`).

Outbound replies to the connector use a **three-stage** Entra exchange (not classic Bot Framework app-only `client_credentials` against `api.botframework.com`), implemented in `src/hermes_a365/activity_bridge.py` (`acquire_reply_token` forwards the validated path).

All stages POST form-encoded requests to `TENANT_TOKEN_URL_TEMPLATE` for the configured tenant.

| Stage | Function | Grant / inputs |
| --- | --- | --- |
| **T1** | `acquire_t1_token` | Blueprint **client_credentials** with `scope=api://AzureADTokenExchange/.default`, `fmi_path=<agent-app-instance-id>`, and blueprint client id + secret. |
| **T2** | `acquire_t2_token` | Agent instance **client_credentials** with the same FMI scope; `client_assertion` is the T1 access token (`JWT_BEARER_ASSERTION_TYPE`). |
| **user-FIC** | `acquire_user_fic_token` | `grant_type=user_fic` with `client_assertion` = T1, `user_federated_identity_credential` = T2, and `user_id` = **agentic user id**; default scope targets the Messaging Bot API service principal (`<messaging-bot-api-sp-id>/.default`). |

The messaging access token from the final stage authorizes HTTPS calls back to the inbound activity's `serviceUrl` / connector resource for that user context. Transient tokens are cached in-process with refresh skew; blueprint and agent-instance secrets load from the local configuration store described above.

## Path B outbound: BF S2S

For **authenticated** inbound traffic, when JWT validation succeeds and binds `validated_path` to `"B"` (for example inbound JWT issuer is the Bot Framework issuer), outbound replies use Path B even when the activity carries agentic recipient fields. Shape-only classification (agentic ids absent and `serviceUrl` matching classic BF suffixes) is the fallback when validation is skipped or routing is explicitly decoupled.

Outbound auth uses **Bot Framework server-to-server** minting via `acquire_bf_s2s_token`: **client_credentials** against the same per-tenant token endpoint, with scope `https://api.botframework.com/.default` (Bot Connector resource).

Credentials:

- **Preferred:** separate single-tenant Bot Framework Entra application — `A365_BF_APP_ID` and `A365_BF_CLIENT_SECRET` (see [`docs/SURFACE.md`](SURFACE.md) instance create keys).
- **Fallback:** blueprint client id + secret when BF-specific secrets are absent; agentic blueprint apps may receive Entra error **AADSTS82001** (app-only tokens refused for BF resources), which surfaces as an operator-actionable token error in code.

This path is **application-only** S2S: the bridge caches BF S2S tokens in-process keyed by `(tenant_id, scope)` for the configured BF app credentials on that runtime instance (typically one cache entry per process for that identity scope). Separate gateway profiles or bridge processes do not share that cache or credential binding. It is **not** delegated end-user on-behalf-of (OBO): there is no step that exchanges a user refresh token or presents a user session to Entra; identity is the registered bot application.

## Inbound validation and authorization

Both runtimes read the bearer JWT's unverified `iss` claim (`peek_unverified_iss`) and dispatch to exactly one validator. The peek is a routing hint only; the chosen branch performs a full RS256 signature check. BF issuer `https://api.botframework.com` selects Path B validation and binds `validated_path` to `"B"`; any other peek result (including parse failure) selects Path A and binds `"A"`. That binding drives outbound `acquire_reply_token` instead of re-deriving the path from the activity body.

| Inbound branch | Signing keys (JWKS) | Algorithm | Issuer / audience / time | Additional checks | `validated_path` |
| --- | --- | --- | --- | --- | --- |
| **Path A** — A365 / MCP platform (AAD v2) | Tenant OpenID discovery → JWKS URI (`_fetch_aad_v2_keys`) | RS256 | `iss` = `https://login.microsoftonline.com/<tenant-id>/v2.0`; `aud` = blueprint Entra app id; `exp` / `nbf` required (300s leeway) | `azp` must appear in `inbound_azp_allowlist` (empty list fails closed). No `serviceUrl` claim check on this branch. | `"A"` |
| **Path B** — Bot Framework connector S2S | Static BF OpenID config at `login.botframework.com` (`_fetch_bf_jwks_keys`) | RS256 | `iss` = `https://api.botframework.com`; `aud` = `bf_app_id` when configured, else blueprint app id; `exp` / `nbf` required (300s leeway) | If the token carries a non-empty `serviceUrl` claim, it must equal the activity's `serviceUrl`. The verified signing key's JWKS `endorsements` must include the activity's `channelId` (trimmed, case-insensitive); a missing or non-matching list fails closed. No `azp` check. | `"B"` |

After JWT validation, both runtimes reject unsupported `channelId` values (`_inbound_channel_rejection_reason`). Optional client Bot Framework channels require explicit enablement.

The gateway plugin enforces sender allowlist policy only from the active Hermes profile scope (`A365_ALLOWED_USERS` / `A365_ALLOW_ALL_USERS`), checked for consistency against Hermes' profile secret snapshot; it does not read per-agent `~/.hermes/agents/<slug>/.env` for that policy. `activity-bridge serve` still reconciles profile and per-agent env files.

**End-user authorization** runs on activities that require a user principal. Candidate senders are built in preference order: delegated JWT `oid` when present, then — on Microsoft 365 authenticated channels only — lowercase-normalized aliases from the activity body's `from` object (`aadObjectId`, `id`, `userPrincipalName`, `email`). On client or unknown channels, body `from` fields are never treated as Entra identities; only a validated JWT oid may match the allowlist. The gateway additionally evaluates body-only aliases through Hermes sender pairing (`_activity_body_user_candidates`) before the bridge allowlist check; standalone `activity-bridge serve` uses the bridge allowlist directly. Authorization succeeds when any candidate matches the configured user list or allow-all is enabled.

**UPN/email allowlist entries on Path B.** Path B activities carry the sender's Entra object ID, not a UPN or email. The recommended configuration lists object IDs, which operators can resolve once under the operator's own `az login` with `hermes-a365 allowlist resolve` (the command resolves UPN or `mail` entries to Entra object IDs via Microsoft Graph through `az rest`). UPN/email entries left in the list are resolved at runtime through Microsoft Graph only if the app minting the Path B Graph token has User.Read.All (application, admin consent), the documented least-privileged permission for this lookup. Resolved object IDs are appended to the set checked at admission; the configured policy is not changed, and edits to it need a restart. Successful lookups are cached for 3600 s. An entry whose lookup failed matches no object ID once the pass publishes and becomes eligible for a retry 300 s later for a Graph 400, 401, 403 or 404 answer, or 60 s later for any other failure. Eligible entries are retried only during qualifying inbound traffic, and an eligible entry may wait for a later pass. A 429 or 503 halts the pass: the throttled entry and the due entries it skipped share one backoff, set by a numeric-seconds Retry-After (at least 60 s and at most 3600 s) or 60 s without one, while entries already looked up in that pass keep their own retry times. Due entries are looked up least recently tried first. One lookup pass runs at a time, and a retry only replaces an expired entry. A failed lookup drops the alias when the pass publishes; until then the old object ID may remain eligible under the existing grace. While a refresh runs, Path B keeps an expired object ID for at most 15 s after its expiry; Path A never does. The resolved object ID of a renamed or deleted user stops matching at the next refresh; a UPN reassigned to another person admits the new person, whereas listed object IDs are unaffected. Runtime lookup is by UPN only (no `mail` filter), so an email that is not the UPN is not resolved to an object ID. An unresolved UPN or email entry stays in the configured list and can still match the activity body's `userPrincipalName` or `email` fields.

Aliases live in the **activity body**; inbound platform authenticity is established by JWT validation, not by calling the activity "signed."

## Routing gate and delivery idempotency

**Trusted `serviceUrl`.** Before JWT handling, both runtimes reject activities whose `serviceUrl` is not HTTPS or whose hostname fails `_is_trusted_service_url`. Allowlist entries are shape-sensitive: a leading-dot entry (for example `.botframework.com`) matches host suffixes in Microsoft's non-registrable zones; a bare hostname (for example `smba.trafficmanager.net`) matches exactly so registrable zones cannot be suffix-matched. An empty allowlist is a configuration error and yields `403`.

**Scoped delivery identity.** Dedupe keys are built by `_activity_delivery_id` from `tenant_id`, `validated_path`, canonical sender, `recipient.id`, `conversation.id`, `activity.id`, and activity `type`, with length-prefixed segments so Teams conversation ids cannot collide across parses. Missing conversation or activity ids yield `None` (not dedupable).

**Gateway plugin** (`Agent365Adapter` route): invoke activities bypass the message dedupe so Bot Framework retries receive a valid invoke response, not `{"status":"duplicate"}`. For messages, when a key exists the cache's `is_duplicate` returns `{"status":"duplicate"}`; certain lifecycle or backlog-full paths call `forget` so a retriable failure can be re-attempted. Gateway `extra.idempotency_max_entries` caps cache **capacity**; the adapter builds the cache with the default TTL (**3,600 s** from `DEFAULT_IDEMPOTENCY_TTL_SECONDS`), not a separate gateway extra.

**Busy-session origin admission.** While a Hermes session key is busy, new ordinary messages must present the same proven turn authority tuple (`user_id`, `conversation_id`, `tenant_id`, `session_key`) as the work already holding that key when a live owner is proven for that key. While busy without a proven live owner (for example leftover ledger state or queued work without one), every origin, including the same sender, receives HTTP 503 with `reason: origin_busy` until the session is idle. A different sender, an unproven origin, or a legacy fallback key cannot change pending state, the conversation registry, or reach Hermes pending merge; the gateway answers with HTTP 503 and `reason: origin_busy` so Bot Framework can retry later. Other senders' reactions record without a turn (HTTP 200).

**Secondary bridge** (`activity-bridge serve`): uses the same key function with `claim` state transitions (`new`, `inflight`, `done`, `busy`) and HTTP `503` backpressure while work is in flight. Channel-control types without routable ids, or dedupe disabled (`max_entries <= 0`), use a per-request ephemeral cache so nothing is retained after the request. Completed duplicates return `{"status":"duplicate"}` except invoke, which replays an empty invoke ack.

## Secret inventory and storage

Hermes owns the profile **runtime, config, skills, memory, and secrets**. Hermes-A365 consumes the selected Hermes profile and instance keys; it does not take over profile ownership.

| Secret / cache | Purpose | Consumer | Persistence | Storage owner |
| --- | --- | --- | --- | --- |
| Blueprint client id + secret | Path A inbound `aud`, Path A outbound T1/T2/FIC | Gateway adapter, `activity-bridge serve` | At rest until rotated | Gateway: Hermes-scoped profile env only (miss fails); `activity-bridge serve`/`verify` and other non-gateway: operator tiers below + keychain/provider fill-on-miss; GA `a365` on Windows may DPAPI blueprint secrets ([`v1-compatibility-matrix.md`](../references/v1-compatibility-matrix.md)) |
| BF app id + client secret (`A365_BF_*`) | Path B inbound `aud` (when set), Path B outbound S2S | Same runtimes | At rest until rotated | Gateway: Hermes-scoped profile env only (miss fails); `activity-bridge serve`/`verify` and other non-gateway: operator tiers below + keychain/provider fill-on-miss |
| T1 / T2 FMI pair | Path A outbound exchange | Bridge token mint | In-process TTL cache (`_FmiCache`) | Process memory |
| Per-user messaging token | Path A reply bearer | Bridge reply POST | In-process TTL cache (`_UserTokenCache`) | Process memory |
| BF S2S access token | Path B reply bearer | Bridge reply POST | In-process TTL cache (`_BfTokenCache`) | Process memory |
| Inbound JWKS material | JWT signature verification | Both runtimes | In-process TTL refresh cache | Process memory |
| Delivery idempotency records | Connector retry suppression | Gateway cache / serve cache | In-process TTL + entry cap | Process memory |
| `a365` CLI MSAL token cache | Upstream `a365` operator CLI auth | Operator workstation | CLI app data path ([`a365-cli-reference.md`](../references/a365-cli-reference.md)) | Operator host |

**Gateway profile-scoped credentials (miss fails); non-gateway plaintext-before-provider** (before `resolve_secret` / `resolve_secret_state` for non-gateway runtimes):

| Runtime | Identity | Credential source |
| --- | --- | --- |
| Gateway plugin | Path A blueprint | Active Hermes profile `A365_BLUEPRINT_CLIENT_SECRET` only |
| Gateway plugin | Path B BF | Active Hermes profile `A365_BF_CLIENT_SECRET` only |
| `activity-bridge serve` / `verify` | Path A blueprint | `a365.generated.config.json` only (not operator `.env`) |
| `activity-bridge serve` / `verify` | Path B BF | Per-agent `~/.hermes/agents/<slug>/.env` |

- **0600 / provider:** The gateway adapter enforces `0600` on the active profile `.env`; `activity-bridge` enforces `0600` on generated config and per-agent `.env`; not on `gateway.extra` in `config.yaml`. For `activity-bridge serve`/`verify` and other non-gateway runtimes, the provider fills plaintext miss only; stale plaintext overrides newer keychain—clear every tier. The gateway adapter reads only profile-scoped `A365_BLUEPRINT_CLIENT_SECRET` / `A365_BF_CLIENT_SECRET` and fails on a miss (no provider lookup).
- **Multiplex / instance / rotation:** Single-profile gateways use process profile env; multiplex reads only the active `HERMES_HOME`. Per-agent `.env` is Path B for `serve` (not blueprint); `instance create --apply` copies BF values from operator `~/.hermes/.env`. Restart/reconnect after rotation; backups and shell history may retain old values.
- **macOS keychain writes:** `HERMES_A365_ALLOW_INSECURE_MACOS_KEYCHAIN_CLI=1` required (`security add-generic-password` uses argv).
- **Microsoft#408 vs provider null / composite register:** On non-gateway runtimes, provider-backed null blueprint secret is expected at rest; check the provider store yourself before blaming #408. `register --apply` has no pause between blueprint and permissions—verify recovery first.

See also [`README.md` → Secrets at rest](../README.md#secrets-at-rest).

## Rotation and reporting

Client secret rotation uses Entra overlap windows—not general `register --apply`. Procedure: [`references/client-secret-rotation.md`](../references/client-secret-rotation.md). Report suspected vulnerabilities privately per [`SECURITY.md`](../SECURITY.md) (GitHub private advisories preferred).

Deliberate inbound authentication and dedupe limits (M3, F7) stay in [`README.md`](../README.md) → **Inbound webhook accepted residuals (#86)**; they are not expanded here.
