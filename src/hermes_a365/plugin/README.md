# `agent365` — Hermes gateway platform plugin

Hermes-side entry point for the A365 / Microsoft Teams integration. This
subpackage is discovered by the Hermes plugin loader via its
`hermes_agent.plugins` entry point (declared in the top-level
`pyproject.toml`); no manual drop into `~/.hermes/plugins/` is needed.

## Layout

```
hermes_a365/plugin/
  plugin.yaml         # plugin manifest (loader globs for this lowercase form)
  __init__.py         # re-exports register()
  adapter.py          # Agent365Adapter(BasePlatformAdapter) + register(ctx)
  cli.py              # `hermes a365 <verb>` argparse tree
  conversations.py    # ConversationRef + ConversationRegistry (slice 19o)
  README.md           # this file
```

> ⚠️ The Hermes plugin loader globs for **lowercase `plugin.yaml`**
> (`hermes_cli/plugins.py`). The upstream `ADDING_A_PLATFORM.md`
> docs show `PLUGIN.yaml`, but that variant is silently skipped on
> case-sensitive POSIX filesystems. Don't rename.

## Status — slices 19m + 19n + 19o

The plugin now runs the bridge end-to-end:

- **Inbound** (`/api/messages` route) — JWT validation (slice 19f),
  idempotency dedupe (slice 19i), serviceUrl host-suffix gate
  (slice 19j), then `MessageEvent` dispatch via
  `self.handle_message(event)`. Each accepted activity is
  upserted into the durable conversation registry (slice 19o).
- **Outbound** (`Agent365Adapter.send`) — looks up the cached inbound
  for the target chat from the registry, mints an outbound user-FIC
  bearer (slice 19e), and POSTs the reply via `serviceUrl`.
- **Typing** (`send_typing`) — POSTs a BF `typing` activity to the
  conversation; renders as the trailing-dots indicator on Teams 1:1.
  Best-effort — failures swallow silently so the gateway's typing
  pulse loop can't crash on a transient.
- **Image** (`send_image`) — builds an Adaptive Card with an `Image`
  element + optional caption `TextBlock`; routes through the same
  outbound POST path as `send`.
- **Durable session table** — `~/.hermes/agents/<slug>/conversations.json`
  persists `(conversation_id → {service_url, chat_type, chat_name,
  user info, last activity id, raw inbound})` so the adapter can
  resume conversations across uvicorn restarts and queue proactive
  sends (#4) against rooms it hasn't seen this run.
- **Lifecycle** — `connect()` builds the FastAPI app and runs uvicorn
  in a background task; `disconnect()` shuts uvicorn cleanly and
  closes the httpx client.

### Busy-session caveat (Hermes Plugin Catalog Rule 9)

For Rule 9 compliance this plugin does **not** patch Hermes core
(`GatewayRunner`, `gateway.platforms.base`, or other harness modules).
Single-turn handling and strictly sequential turns keep their normal
origin binding and reply targeting. When a session is already busy,
ordinary inbound messages from a different sender, conversation, tenant, session,
or unproven origin are refused with a retryable HTTP 503 (`origin_busy`) instead
of joining that session; only the same sender, conversation, tenant, and session
can continue queuing turns when a live owner is proven for that busy session. While busy without a proven live
owner (for example leftover ledger state or queued work without one), every origin, including the same sender, gets
retryable HTTP 503 (`origin_busy`) until the session is idle. Other senders' reactions record without a turn (HTTP 200).
Recursive runner-drained queued follow-ups still do
**not** get per-follow-up origin re-binding. Copilot-to-Teams continuations are refused, rather than merged, when either conversation is busy.
See [#414](https://github.com/satscryption/Hermes-A365/issues/414) (from
[#278](https://github.com/satscryption/Hermes-A365/issues/278)).

Bridge helpers (`validate_inbound_jwt`, `_IdempotencyCache`,
`_is_trusted_service_url`, `acquire_outbound_token`, `send_reply`,
…) are imported from `hermes_a365.activity_bridge` rather than
copy-pasted; that module remains the single source of truth and
keeps working as the standalone `hermes-a365 activity-bridge serve`
entry point.

Still TODO:
- `send_document`, `send_voice`, `send_video`, `send_animation` —
  default no-op stubs from `BasePlatformAdapter` are fine for now.
- Group / channel surfaces — registry has the right schema
  (`team_id`, `channel_id` queued), but Teams 1:1 is the validated
  path so far.

Tracking issue: [#1 — Activity bridge — Hermes gateway platform plugin](https://github.com/satscryption/Hermes-A365/issues/1).

## Install (development)

For local development against an unpublished checkout, install the
package editable into the Hermes venv:

```bash
~/.hermes/hermes-agent/venv/bin/pip install -e ".[bridge]"
```

Then enable the platform in `~/.hermes/config.yaml`:

```yaml
gateway:
  platforms:
    agent365:
      enabled: true
      extra:
        slug: inbox-helper
        port: 3978
        # #76 file transfer (Teams 1:1). REQUIRED to enable files — the tenant's
        # exact SharePoint/OneDrive host(s). Unset ⇒ file transfer is disabled
        # (fail-closed) and outbound files degrade to a text notice. A
        # *.sharepoint.com suffix is NOT trusted (customer-registrable), so the
        # tenant host must be pinned exactly. Profile-scoped: with
        # gateway.multiplex_profiles each profile pins its OWN tenant here.
        # Teams 1:1 inbound file attachments are served from the tenant's
        # OneDrive/SharePoint personal-site host (<tenant>-my.sharepoint.com);
        # include that exact host here (or in A365_FILE_HOST_ALLOWLIST when this
        # key is unset) or inbound file downloads are skipped (fail-closed).
        file_host_allowlist:
          - contoso.sharepoint.com
          - contoso-my.sharepoint.com
        # #80 / #180 — record Teams native reactions on the #73 feedback map
        # without invoking the agent (default). Set true only when you want
        # reaction:added:/reaction:removed: synthetic agent turns.
        reactions_dispatch_agent_turn: false
```

Required env vars (already populated by the wrapper's
`register --apply` + `instance create --apply` flow):

- `A365_TENANT_ID`
- `A365_APP_ID`
- `AA_INSTANCE_ID`
- `HERMES_BRIDGE_PORT` (optional listen port; see bind address below)
- `A365_FILE_HOST_ALLOWLIST` (optional single-profile fallback for
  `extra.file_host_allowlist`; comma-separated exact hosts, e.g.
  `contoso.sharepoint.com,contoso-my.sharepoint.com`). Include
  `<tenant>-my.sharepoint.com` for Teams 1:1 uploads. Required to enable #76
  file transfer; unset ⇒ files degrade to text (fail-closed).
- `A365_AGENT_IDENTITY_IDS` (optional comma-separated Entra agentIdentity
  app ids). Teams "Create instance" agents reply as their own agent
  identity, so `recipient.agenticAppId` differs from the blueprint app id
  while `recipient.agenticAppBlueprintId` names the blueprint. Unset ⇒
  only the blueprint id may mint outbound tokens (deny-by-default).
  Gateway fallback when the env var is unset: `extra.agent_identity_ids`
  (a comma-separated string or a list). The activity body is never a
  source for this list.

Gateway secrets (separate from vendor setup; Hermes owns them per profile):
- `A365_BLUEPRINT_CLIENT_SECRET` (required, Path A)
- `A365_BF_CLIENT_SECRET` (optional, Path B; set together with `A365_BF_APP_ID`)
Set them through the masked Hermes credential settings for the active profile.
Generated configuration, YAML `extra` secrets and vendor keychain entries are not gateway sources.

Deprecated gateway `extra` credential keys (migration warning only, not read):
`blueprint_client_secret`, `bf_client_secret`, `generated_config_path`.

## Multi-profile (`gateway.multiplex_profiles`)

Hermes multiplex path prefixes such as `/p/<profile>/` apply to **`api_server`**
and **`webhook` only** — not to `agent365`. Each profile's `Agent365Adapter`
binds its own local listen address (default **`127.0.0.1`**, overridable via
`extra.host`) and serves `/api/messages` at the port root; there is no
`/p/<profile>/` prefix on the adapter.

**Listen port** (per profile): `HERMES_BRIDGE_PORT` → `extra.port` → **`3978`**.
`hermes gateway setup --platform agent365` writes `HERMES_BRIDGE_PORT`, so
changing only `extra.port` after that setup path will **not** move the
listener — set a distinct `HERMES_BRIDGE_PORT` per profile (or clear
`HERMES_BRIDGE_PORT` and set distinct `extra.port` values) so adapters do not
collide on `3978`.

Multi-profile `agent365` therefore needs a **distinct effective port per profile**
and a reverse proxy that strips the public path before forwarding (e.g. public
`https://<host>/<profile>/api/messages` → `http://127.0.0.1:<port>/api/messages`).
Named-profile multiplex `agent365` turn dispatch aligns admission with Hermes
session scheduling on supported hosts (`_event_session_key` or
`_session_key_profile` / `build_session_key(..., profile=...)`). Hosts that
multiplex with profile-scoped keys the adapter cannot reproduce should set
`gateway.standalone: true` for that profile (see
[#409](https://github.com/satscryption/Hermes-A365/issues/409)).

`gateway.multiplex_profiles: false` is **retired**. On a **multi-profile**
host where multiplexing enables, Hermes rewrites it to `true` on startup. On a
**single-profile** host, Hermes treats retired `false` like **unset**, stays
standalone, and does **not** persist `true`. When you need independent
`hermes -p <name> gateway stop` control for a named profile, set
`gateway.standalone: true` in **that profile's** `config.yaml` (see
[`references/live-tenant-test.md`](../../../references/live-tenant-test.md) §9d.3).

## Slice plan

| slice | scope | status |
|---|---|---|
| 19m | skeleton — `plugin.yaml`, adapter class, `register(ctx)` | ✅ |
| 19n | port the FastAPI webhook + bridge runtime under `Agent365Adapter`; map inbound → `handle_message(event)`, outbound → `send()` | ✅ |
| **19o** | durable session table (`conversations.json`) + `send_typing` + `send_image` | ✅ |
| 19p | round-N walkthrough validation against satscryption.io | next |

## Reference

- Upstream contract: `gateway/platforms/ADDING_A_PLATFORM.md` in
  `NousResearch/hermes-agent`.
- Reference plugin: `plugins/platforms/irc/` in the same repo.
- Bridge module (source for the 19n port): `hermes_a365.activity_bridge`.
