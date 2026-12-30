---
name: hermes-a365
description: Use when integrating a Hermes agent into the Microsoft 365 ecosystem — agent-as-tenant-directory-identity (AI Teammate / agentic user) or Copilot Chat surfacing (Custom Engine Agent + Azure Bot Service). Distinct from Hermes' sibling Teams adapter (`plugins/platforms/teams/`) which covers classic Bot-Framework Teams chat. Wraps the GA `Microsoft.Agents.A365.DevTools.Cli` verbs, ships the BF activity bridge that backs the `agent365` gateway platform, and emits both AI Teammate and Custom Engine Agent manifests.
version: 1.0.1
author: Hermes Agent
license: MIT
metadata:
  hermes:
    tags:
      - microsoft
      - agent-365
      - a365
      - entra
      - bot-framework
      - mcp
      - cloud-platforms
      - copilot-chat
    related_skills:
      - hermes-agent-skill-authoring
---

# Hermes A365

## Overview

Hermes-A365 is the **M365 Copilot ecosystem path** for Hermes agents.
It covers the surfaces a classic Bot Framework Teams bot structurally
cannot reach:

- **Path A — AI Teammate (M365 agentic user):** the Hermes agent
  appears as a first-class agentic identity in your M365 tenant
  directory, in the "Built for your org" picker, in M365 People
  search, and in agentic-user audit trails. Teams 1:1 chat with
  M365-native identity. No Azure subscription required.
- **Path B — Custom Engine Agent (Azure Bot Service + 1.27 manifest):**
  the Hermes agent appears in M365 Copilot Chat's agents picker, in
  Copilot side-panels inside Word / Excel / PowerPoint / Outlook,
  and reaches the Copilot fabric's invoke surfaces (Microsoft Search,
  Outlook compose-action). Requires an Azure subscription and a
  **separate non-agentic Entra app** registered in Azure Bot Service;
  the CEA manifest's `bots.botId` must be that Bot Framework app id
  (the blueprint app cannot mint BF S2S tokens — `AADSTS82001`).

Both paths share the same Path A blueprint Entra app + `/api/messages`
handler; Path B adds its own BF identity and Bot Service registration.
Operators with both prerequisites can run both surfaces from one
Hermes-A365 install. User-delegated OBO on Copilot (downstream calls
as the signed-in user on the same Path B surfaces) is out of scope
for 1.0. See the deferred tracking issue
([#174](../../issues/174)).

**Distinct from Hermes' sibling Teams adapter** at
`plugins/platforms/teams/adapter.py` (shipped v2026.4.30 + in-flight
work in `hermes-agent#10037` and `#13767`). That adapter is the right
tool for generic Teams chat bots — DM, channels, group chats,
threading, file attachments — using classic Bot Framework with an
Azure App Registration + client secret / certificate / Managed
Identity. It gives no M365 directory identity and no Copilot Chat
surfacing.

Microsoft Agent 365 (A365, GA 2026-05-01) is the governance / identity
/ observability control plane Hermes-A365 plugs into: Entra-backed
agentic identity, tenant licensing, agent blueprints, MCP-mediated
Microsoft 365 data access ("Work IQ"), and the
channel adapters for Teams / Outlook / M365 Copilot.

The wrapper is built directly on the GA `Microsoft.Agents.A365.DevTools.Cli`
verbs. For current operator guidance and corrections to the frozen CLI
snapshot, see
[`references/README.md#current-cli-guidance-and-snapshot-corrections`](references/README.md#current-cli-guidance-and-snapshot-corrections);
the historical dated snapshot is
[`references/a365-cli-reference.md`](references/a365-cli-reference.md).
The skill composes them into idempotent plan/apply flows, fills the
gaps the CLI doesn't cover (license decision, admin consent grant,
runtime `.env` generation, Custom Engine Agent manifest transform),
and ships a Bot Framework activity bridge + Hermes gateway platform
plugin (`agent365`) that round-trips messages between A365 and the
Hermes agent loop.

## When to Use

Use when the user wants any of:

- Hermes registered as a first-class M365 **agentic identity** —
  appears in the tenant directory, agentic-user audit, "Built for
  your org" picker. Path A.
- Hermes available in **M365 Copilot Chat** (agents picker /
  `@`-mention / side-panels in Word / Excel / PowerPoint / Outlook).
  Path B. Requires Azure subscription.
- A Bot Framework activity bridge backed by **A365 governance**
  (Entra-backed identity, MCP-mediated Microsoft 365 data).
- Migrating an OpenClaw-on-A365 deployment to Hermes (the
  blueprint stays; only the runtime endpoint changes).

Don't use when:

- The goal is a **generic Teams chat bot** with no M365 directory
  identity or Copilot surfacing — use Hermes' sibling Teams adapter
  (`plugins/platforms/teams/`, shipped v2026.4.30). It handles
  DM / channels / group / threading / file attachments via classic
  Bot Framework without A365 prerequisites.
- Generic Microsoft Graph access is the goal — use a Graph-only skill.
- Deploying a Bot Framework bot **outside** any M365 / A365
  governance surface — pick a classic BF skill.
- Setting up OpenAI Agents SDK or another framework end-to-end — A365
  governs the runtime; pick the appropriate framework skill for the
  agent itself.

## Prerequisites

Live Hermes gateway floors (`v2026.6.19` / `0.17.0+`): [`README.md`](README.md) → **Compatibility floors and gateway modes** and [`references/hermes-runtime-compatibility.md`](references/hermes-runtime-compatibility.md) (Python, host OSes, Microsoft tooling there). [`references/v1-compatibility-matrix.md`](references/v1-compatibility-matrix.md) is the **v1.0** snapshot (`v2026.4.30` / `0.12.0`).

- A Microsoft 365 tenant where the operator has **Global Administrator**
  or **Agent Administrator** role. Path A: verify Microsoft 365 Frontier
  for AI Teammates / Autopilots under **Agents > Overview > Try now** and
  **Billing > Licenses**; Path B skips this cloud activation step.
- The A365 CLI on PATH: `Microsoft.Agents.A365.DevTools.Cli` (.NET tool,
  ships as `a365`). Only the .NET tool ships at
  GA — the npm `atk` variant referenced in pre-GA documentation never
  landed. No CLI build is currently live-verified clean for
  Microsoft#408: the secret-persistence regression still reproduced on
  1.1.181 during the 2026-05-15 R9 walk. Doctor therefore warns for all
  versions and live setup should keep `--auto-recover-secret` enabled
  until a fixed build is walked clean.
- `az` CLI ≥ 2.55.0, signed into the target tenant. Many `a365`
  subcommands shell out to `az` for Entra reads.
- **PowerShell 7+ (`pwsh`) on PATH.** The CLI invokes `pwsh` for some
  setup steps; missing `pwsh` causes `a365 setup requirements` to fail.
- A custom Entra client app (Microsoft's convention: display name
  `Agent 365 CLI`) registered in the tenant. The CLI uses it as the
  device-code/auth-code client. Doctor verifies discoverability via the
  signed-in `az` context.
- An OS keychain: macOS Security or Linux libsecret (`secret-tool`).
  Windows is **unsupported for v1** (no Credential Manager backend in this
  package); see the compatibility matrix.
- Per-user GA coverage via **`AGENT_365`** ($15/user/month) or **Microsoft
  365 E7** (included). Standalone GA trial seats alone cannot enable
  **Add instance** — see [`references/license-cost-table.md`](references/license-cost-table.md).
- A Hermes harness with `hermes-a365` installed into its venv
  (`~/.hermes/hermes-agent/venv/bin/pip install 'hermes-a365[bridge]'`)
  so the plugin loader auto-discovers `agent365` via the
  `hermes_agent.plugins` entry point, plus `plugins.enabled` and a
  `gateway.platforms.agent365` block configured in
  `~/.hermes/config.yaml`. The README quickstart walks through this
  end-to-end.

## Core procedures

State-mutating subcommands default to **dry-run**; pass `--apply` to
execute. **Idempotency is operation-specific:** `register` reconciles
ownership and permission-step markers; `publish` can advance Copilot Chat
`--app-version` when local publish state exists; destructive flows keep
`--confirm` / `--confirm-*` gates.

### `hermes a365 doctor`

Read-only environment probe. Exit 0/1/2. Probes: Python, host OS, `a365`
(Microsoft#408 warn), .NET runtime, `az` (signed in), `pwsh`, `Agent 365
CLI` Entra app, network reachability, agent-instance allowlist, keychain,
`~/.hermes` config, file-transfer posture, Path B Bot Service diagnostics,
Hermes harness, client-secret expiry. With `--no-network`, the network probe
is omitted; agent-instance allowlist and client-secret expiry report
`ok` / `skipped; --no-network`; Bot Service probes stop after local sidecar
checks (config + MSA app id), skipping Azure subscription/resource/channel
and runtime auth probes. Frontier Preview enrollment is not auto-verifiable.

### `hermes a365 license --users <n> --agents <n> --plan <E3|E5|E7> [--bundled-security]`

Read-only; runs offline without purchases or file writes. Recommends per-user
GA (`AGENT_365` add-on or E7) from
[`references/license-cost-table.md`](references/license-cost-table.md).
E7 already includes GA coverage. Neither `license` nor `doctor` confirms
cloud activation or Frontier pool capacity.

### `hermes a365 register --agent-name <name> [--tenant-id <id>] [--m365] [--no-endpoint] [--skip-requirements] [--apply] [--update-permissions] [--auto-recover-secret]`

Composite plan that orchestrates the three real CLI steps a blueprint
needs:

1. `a365 setup blueprint --agent-name <name>` — registers the Entra app
   and service principal that back the blueprint.
2. `a365 setup permissions mcp --agent-name <name>` — configures MCP
   OAuth grants and inheritable permissions.
3. `a365 setup permissions bot --agent-name <name>` — configures the
   Messaging Bot API OAuth grants.

Register reads Entra before it composes a mutating argv. A re-run is a
no-op when the per-agent `A365_APP_ID` (in
`~/.hermes/agents/<slug>/.env`) is the existing agent-identity blueprint,
the display name matches, a Graph `uniqueName` (when the blueprint
cast returns one) matches the registration slug, and both permission-step
markers are already present: an Observability app-role assignment, and a
delegated grant for
a resource other than Microsoft Graph, Messaging Bot, Observability, or
Power Platform. Graph admin consent from `a365 setup blueprint` does not
count as either marker, so a consent-deferred re-run resumes only the
permission steps that are still missing:

- MCP marker present, bot marker missing → run `setup permissions bot` only.
- Neither marker present (blueprint admin consent alone) → run MCP, then bot.
- Both markers present → no-op: no `a365` call, no consent, no secret mint.
- An application that matches by display name but is not anchored by the
  per-agent `A365_APP_ID` → abort; register does not adopt unowned apps.

It does not re-run `a365 setup blueprint` against an application it
already owns — that command grants consent and may mint a client secret.
`--update-permissions` on an owned blueprint re-runs `setup permissions
mcp` and `setup permissions bot` when both markers are present; when the
owned blueprint has **no service principal**, it also re-runs
`a365 setup blueprint` (full create path), which grants consent and may
mint a client secret. It does not override an ownership, tier, or
name-collision refusal. A missing,
ambiguous, or unreadable directory fails closed. After a create that
Graph confirms, register records `A365_APP_ID` in the per-agent env and
does not copy the client secret there. The gateway reads that secret only from the active Hermes profile. The skill still composes argv,
runs the remaining steps via the `Mutator` protocol, persists derived
display names to `a365.config.json`, and surfaces known auth errors:

- `AADSTS500011` (license not propagated; possible propagation delay):
  retried up to `--retries` times with `--backoff` seconds (defaults:
  3 × 30 s, mockable in tests via `sleep_fn`).
- `AADSTS90094` (admin consent required): surfaced as
  "deferred — run `hermes a365 consent`" rather than failing the run.
  The blueprint apps remain created.

`--tenant-id` (or `A365_TENANT_ID` in the operator env) is required before
`--apply`. The active `az account show` tenant is checked against that pin
and is not used as the pin.
`--m365` is forwarded to `a365 setup blueprint`. Current a365 CLI builds do
not register the messaging endpoint from that flag alone; after the tunnel
exists, run `activity-bridge update-endpoint`.
`register` runs blueprint + permission setup only. The agentic user is
still created by `hermes a365 publish --aiteammate --apply`, then MAC
upload and **Add instance** once Frontier capacity is available.
`--no-endpoint` and `--skip-requirements` are passthroughs to
`a365 setup blueprint`.

### `hermes a365 consent`

The agent display name is required as the positional argument unless
`--print-url-only` is used. Renders the admin-consent URL from
`templates/consent-url.txt.j2`, opens it in the default browser (unless
`--no-open`), then polls Microsoft Graph `oauth2PermissionGrants` on the
blueprint service principal until the exact eight delegated scopes are
proven on a single `AllPrincipals` row for Microsoft Graph
(`00000003-0000-0000-c000-000000000000`), with active-tenant binding
rechecked during polling. Preflight resolves blueprint and Graph service
principals by **application id** (`appId eq '…'`), not display-name search.
With `--print-url-only`, prints the URL and exits `0` without Azure or Graph
calls; that exit `0` does not prove a grant. In the default polling path, exit
`0` when that delegated grant is proven and the active `az` tenant still
matches the profile `A365_TENANT_ID`; `1` when trustworthy reads stayed
pending through the poll timeout (including a missing `AllPrincipals` row or
a proper subset of the eight scopes); `2` when verification is unavailable or
untrustworthy, input is invalid, tenants mismatch, access is denied, Graph
returns a malformed or paged collection page, duplicate Graph `AllPrincipals`
rows, a wrong `clientId`, malformed grant rows, or scopes outside the
expected eight-scope set. Requires the Azure CLI session to already hold
delegated read access for applications and service principals plus delegated
permission grants (see the Graph read hint in `entra_state.py`). Manual
belt-and-braces reads: `references/live-tenant-test.md` §4. Idempotent; after
a proven grant, a re-run exits `0` on the first successful Graph read while
still printing the admin-consent URL and opening the browser unless `--no-open`
is passed.

### `hermes a365 instance create <slug> --owner <email> --owner-aad-id <oid> [...]`

Pure local config-file writer. The cloud agentic user is created at MAC
**Add instance** (after Frontier capacity check), not here; this command
only produces the per-agent `~/.hermes/agents/<slug>/.env` that runtime
consumers read for slug, owner, and business-hours metadata.

Inherits `A365_APP_ID` and `A365_TENANT_ID` from
`~/.hermes/.env`; both must be set there before `--apply` (copy
`agentBlueprintId` from `a365.generated.config.json` for `A365_APP_ID`).
An existing `AA_INSTANCE_ID` is preserved across
re-runs; business-hours fields from a prior run are also preserved
unless explicitly overridden. The per-agent `.env` never carries the
blueprint client secret (pitfall #7); when Path B BF credentials are
configured, `A365_BF_APP_ID` / `A365_BF_CLIENT_SECRET` are written into
this protected per-agent file for standalone `activity-bridge` use only.

### `hermes a365 publish --agent-name <name> [--aiteammate] [--copilot-chat] [--bot-id <guid>] [--manifest-id <guid|auto>] [--app-version <semver>] [--slug <slug>] [--profile <name>] [--use-blueprint] [--tenant-id <id>] [--apply]`

Wraps `a365 publish` to package the agent manifest into a zip the
operator uploads to the relevant admin surface. The output mode
follows the M365-ecosystem path:

- **`--aiteammate`** (Path A) — emits an AI Teammate manifest
  (`agenticUserTemplates`, `manifestVersion: devPreview`). Upload at
  **M365 Admin Centre → Agents → Upload custom agent**, then **Add
  instance** after confirming Frontier capacity. Surfaces in Teams 1:1
  "Built for your org".
- **`--copilot-chat`** (Path B, slice 19u-a in v0.4.0) — emits a
  **Custom Engine Agent** manifest (`manifestVersion: "1.27"`,
  `bots` + `copilotAgents.customEngineAgents` blocks). Upload at
  **Microsoft Admin Centre → Agents → Upload custom agent**.
  Surfaces in M365 Copilot Chat's agents picker + Copilot
  side-panels. Implementation post-processes the GA CLI's AI
  Teammate zip in-place (or to a sibling `.copilot-chat.zip` when
  combined with `--aiteammate`).
- **`--aiteammate --copilot-chat`** — emits both side by side
  (Copilot Chat zip lands at `<original>.copilot-chat.zip`).
- **`--bot-id <guid>`** — overrides the `botId` written into the
  Custom Engine Agent manifest. Default extraction order:
  `webApplicationInfo.id` → `bots[0].botId` → manifest top-level
  `id` (the GA CLI 1.1.174+ AI Teammate emit only populates the
  last).
- **No surface flag** — blueprint-only Graph instance registration (no zip).

Copilot Chat `--app-version`: required when there is no matching local
`copilot-chat-publish.json` record (same tenant, profile, catalog
`manifest.id`), including a Path-B-only first Hermes publish that keeps the
zip's catalog id. When a record exists, omitting `--app-version`
auto-bumps the patch; an explicit `--app-version` must be strictly greater
than `lastAppVersion`. Combined surfaces default `--manifest-id auto`.
Prints each `.zip` path plus upload URL hints. Channel deployment is
**operator-side**.

> **Path B additionally requires Azure Bot Service registration**
> bound to the **separate** `A365_BF_APP_ID` Entra app (Microsoft Teams
> channel enabled) and `publish --bot-id <bf-app-id>` — registering the
> blueprint as the bot identity leaves **Invalid bot** in Teams. See
> `references/m365-surface-coverage.md` and `references/live-tenant-test.md`
> §11 for the prerequisite detail.

### `hermes a365 status [<slug>]`

Per-component report; missing parent `.env` short-circuits (exit `3`).

- `local_config` — parent + per-agent `.env` (when `<slug>` given).
- `blueprint_scopes` — `a365 query-entra blueprint-scopes` retrieval
  heuristic (an `ok` row reflects that CLI read, not Microsoft Graph delegated-grant proof — use `hermes a365 consent` or runbook §4).
- `instance_scopes` — `a365 query-entra instance-scopes`.
- `bot_service` — Path B Azure/sidecar probes (skipped without sidecar).
- `activity_bridge` — slug-dependent `bridge.pid` probe (`ok` /
  `missing` / `error`).
- `client_secret_expiry` — blueprint and BF secret horizons.

Exit codes: `0` ok, `1` partial, `2` broken, `3` skill not yet bootstrapped.

### `hermes a365 cleanup --agent-name <name> [--kinds=...] --confirm=<name> --apply`

Destructive teardown. Default kinds (in order):
`bot-service` → `azure` → `instance` → `blueprint` (safe → unsafe).
Local artefacts under `~/.hermes/agents/<slug>/` are removed after all
cloud steps succeed. `--kinds=<subset>` runs only the requested kinds.
`--confirm` must equal `--agent-name`. On `--apply`, pass the extra
arguments printed by the dry-run (plan run), including
`--confirm-bot-target` when `a365.bot-service.config.json` exists
(must match its ARM resource id) and `--confirm-legacy-binding` for a
schema-v1 sidecar (equal to the agent name). The plan is always printed
for operator audit before any mutation.

### `hermes a365 activity-bridge`

The Bot Framework adapter daemon. Two main modes are available either
as a standalone process (operator launches it) or as the runtime that
backs the `agent365` Hermes gateway platform plugin (the gateway
loads it in-process when an agent has the `agent365` platform enabled).

- `verify --slug <slug>` — one-shot diagnostic (config + auth +
  reachability). Exit 0/1/2.
- `serve --slug <slug> --port 3978` — inbound JWT branch by issuer: Path A
  AAD-v2 (`validate_inbound_jwt`) + outbound T1→T2→user-FIC; Path B BF
  connector (`validate_inbound_jwt_bf`) + BF S2S. Gateway plugin runs
  production turns; `hermes_responder` is reference-only.
- `update-endpoint --agent-name <n> --url <https> [--tenant-id <id>]`
  — Path A: `a365 setup blueprint --m365 --update-endpoint` (may mint
  secret). On [#140](https://github.com/microsoft/Agent365-devTools/issues/140)
  duplicate-name errors, `--apply` exits without cleanup or retry; review
  vendor `a365 cleanup blueprint ... --endpoint-only [--m365] --dry-run`
  (omit `--m365` when you passed `--no-m365`), confirm cleanup yourself,
  then rerun `--apply`. Path B endpoint moves: `bot-service update-endpoint`
  on the ARM bot resource.

Topology: Teams (or other M365 surface) → A365 BF → `<tunnel>/api/messages`
→ bridge → Hermes agent loop → reply via `serviceUrl`. Activity-shape
catalogue: [`references/activity-protocol-shapes.md`](references/activity-protocol-shapes.md);
operator-side network exposure options:
[`references/exposing-the-bot-endpoint.md`](references/exposing-the-bot-endpoint.md).

**Surfaces that work today:**

- **Path A (AI Teammate) Teams 1:1 chat** — validated end-to-end
  across rounds 3 → 8, with BF streaming protocol round-trip
  on round-8 (2026-05-11, v0.3.0). Agent appears in "Built for
  your org" picker.
- **Path A cron-driven proactive sends** — shipped in v0.5.0 +
  v0.5.1 (slices 19x-a..e, closes #4 and #27). Wire-validated
  against the live tenant 2026-05-13. `Agent365Adapter.send()`
  routes through `sendToConversation` (no `replyToId`) when the
  current gateway lifetime hasn't captured an inbound for
  `chat_id`; mints the agentic three-stage user-FIC chain against
  a target-spec built from the persisted `ConversationRegistry`.
  `prune_old_entries` + `pin` / `unpin` / `mark_used` mutators
  let operators manage the registry without restarting.
- **Path B (Custom Engine Agent) Copilot Chat** — live since
  v0.6.0 (#16 / #34 / #36 closed). Provisioned with the
  `bot-service` verbs (`create --agent-name "<display>" --resource-group <rg>
  --endpoint <https://...>`, `enable-channel`, `update-endpoint
  --agent-name "<display>" --url <https://...>`, `verify` without `--human`
  plus optional `--directline-probe`, `cleanup`; slice 20) on a separate BF
  app (`A365_BF_APP_ID`). Reply delivery: Teams personal BF
  streaming; Copilot `groupChat` buffers to informative-stream finals with
  documented fallbacks. See
  [`references/activity-protocol-shapes.md`](references/activity-protocol-shapes.md)
  → *Streaming and reply delivery*; current live validation is
  [`docs/live-tenant.md`](docs/live-tenant.md). Dated historical walks:
  [`references/live-tenant-test.md`](references/live-tenant-test.md) (§11 provisioning evidence).

Group/channel/threading/compose invokes use the sibling Teams adapter;
Hermes-A365 covers **Teams personal 1:1** `fileConsent/invoke` (Path A;
Path B personal chat only). See [`references/m365-surface-coverage.md`](references/m365-surface-coverage.md)
for the per-surface matrix and the architectural reasoning behind
the split.

## Conflict resolution

| Conflict | Behaviour |
|---|---|
| Blueprint app already exists for the same name | Read first. No-op when per-agent `A365_APP_ID` proves ownership and both MCP and bot permission-step markers are present (Graph admin consent from `setup blueprint` does not count). A missing marker resumes only that permission step; unowned or ambiguous apps abort. `--update-permissions` re-grants on an owned blueprint (and re-runs `setup blueprint` when the owned app has no service principal); it does not override ownership, tier, or name refusal. |
| Permissions step fails with `AADSTS90094` | Reported as "deferred — run `hermes a365 consent`"; blueprint stays created. |
| Instance .env exists with a previous `AA_INSTANCE_ID` | `instance create` preserves the id (cloud state is unchanged). |
| Cleanup target has no recorded state | The corresponding kind is skipped, not errored. |
| License missing or insufficient | `register` retries `AADSTS500011` with backoff; on exhaustion confirm per-user **`AGENT_365`** / E7 propagation in **Billing > Licenses**, Frontier pool at MAC **Add instance** (GA seats alone are insufficient), then re-try. |
| `pwsh` missing on PATH | Doctor flags it; `a365 setup` itself fails fast with a CLI error referencing `setup requirements`. |

## Common pitfalls

1. **Channel deployment is operator-side.** There is no `deploy` verb.
   `publish` produces the zip; the M365 admin uploads and approves it.
2. **Delegated permissions, not application permissions.** A365
   explicitly requires delegated permissions. Pasting an application-
   permission consent URL silently breaks at runtime.
3. **One agent name, derived sub-names.** `--agent-name "Inbox Helper"`
   produces `Inbox Helper Identity` and `Inbox Helper Blueprint` inside
   the CLI. Don't pass those derived names directly — pass the base.
4. **Blueprint slug ≠ agent name.** `register` operates on the CLI
   `--agent-name`. The local `<slug>` used in `instance create` /
   `status` / `cleanup` is the per-agent dir name under
   `~/.hermes/agents/`. Keep them aligned (lowercased / hyphenated) by
   convention; the skill never silently re-derives one from the other.
5. **License propagation lag.** A365 license assignment can lag 5–30
   min after purchase. `register` retries `AADSTS500011` 3× with 30 s
   backoff; if you're outside that window, `hermes a365 doctor` is the
   first port of call.
6. **`AA_INSTANCE_ID` reuse across re-runs.** `instance create`
   preserves the existing id. Don't manually edit the per-agent .env to
   "reset" it without first running `cleanup` — the cloud instance will
   linger.
7. **Blueprint client secret on disk in plaintext (macOS / Linux).**
   `a365 setup blueprint` writes the secret to
   `a365.generated.config.json` — DPAPI-encrypted on Windows,
   plaintext elsewhere. That file and the `cleanup -y`-emitted
   `*.backup-*.json` are gitignored; treat both as keychain-grade.
   CLI versions 1.1.171, 1.1.174, and 1.1.181 reproduce Microsoft#408,
   where the secret is minted but persisted as `null` on macOS / Linux.
   Keep `--auto-recover-secret` enabled for live setup regardless of
   CLI version until a later build is live-verified fixed; doctor stays
   warning-only across all version branches to avoid a false green. Store the gateway secret in the active Hermes profile.

## Verification checklist

- [ ] `hermes a365 doctor` exits 0 when all enabled probes are clear;
      review exit 1 warnings and stop on exit 2.
- [ ] `hermes a365 status <slug>`: `local_config ok`, `blueprint_scopes ok`
      (retrieval evidence only — not full runtime readiness), plus sensible
      `instance_scopes` / Path B rows when configured.
- [ ] Publish zip uploaded and approved on the right admin surface.
- [ ] Test message returns a **visible rendered answer** (plain text or a
      supported card), not only transport success.
- [ ] `hermes a365 cleanup --agent-name <name>` (dry-run) lists exactly
      the resources the operator expects to remove.

## One-shot recipes

### Bootstrap a single agent on a clean tenant

```
hermes a365 doctor                                                     # health check
hermes a365 license --users <n> --agents <n> --plan E5                 # decide license
hermes a365 register --agent-name "<Display Name>" [--m365]            # plan
hermes a365 register --agent-name "<Display Name>" --tenant-id "<tenant-guid>" --m365 --apply --auto-recover-secret
printf 'A365_TENANT_ID=%s\nA365_APP_ID=%s\n' "<tenant-guid>" "<agentBlueprintId>" >> ~/.hermes/.env
chmod 600 ~/.hermes/.env
# AADSTS90094 only: hermes a365 consent "<Display Name>" && hermes a365 register --agent-name "<Display Name>" --tenant-id "<tenant-guid>" --m365 --apply
hermes a365 instance create <slug> --owner <email> --owner-aad-id <oid> --apply
hermes a365 publish --agent-name "<Display Name>" --tenant-id "<tenant-guid>" --aiteammate --apply
# MAC upload printed zip → Add instance (Path A)
# The started profile must hold A365_TENANT_ID, A365_APP_ID and A365_BLUEPRINT_CLIENT_SECRET.
hermes gateway run --profile <slug>                                         # /healthz, then tunnel
hermes a365 activity-bridge update-endpoint --agent-name "<Display Name>" --url <https://...> --apply
hermes a365 activity-bridge verify --slug <slug>
hermes a365 status <slug>
```

### Re-target an existing OpenClaw-on-A365 agent at Hermes

The blueprint stays in place; only the runtime endpoint and per-agent
config change:

```
hermes a365 instance create <slug> --owner <email> --owner-aad-id <oid> --apply
# Start gateway (+ tunnel /healthz), then activity-bridge update-endpoint and/or
# bot-service update-endpoint --agent-name "<display>" --url <https://...>.
# New zip only when needed: publish --aiteammate or --copilot-chat [--app-version …].
```

### Decommission an agent cleanly

```
hermes a365 cleanup --agent-name "<Display Name>"                              # plan
# --apply: plan --confirm* flags; --purge-orphans needs --confirm-orphan* / --orphan-*.
hermes a365 cleanup --agent-name "<Display Name>" --apply --confirm="<Display Name>"
```

`--kinds=instance,blueprint` skips Azure when the App Service was
provisioned out-of-band. Tenant-wide infrastructure (Frontier Preview
enrollment, the custom `Agent 365 CLI` client app, license) is never
touched.

---

Subcommand implementations live under `src/hermes_a365/`; each is a
thin CLI over a planner + applier pair parameterised by a `Mutator`
protocol so the apply path is unit-testable without the live A365 CLI.
Packaged Jinja templates resolve via `importlib.resources` against
`hermes_a365._data.templates`; dated reference snapshots live under
`references/`. For per-subcommand flags see `hermes a365 <verb> --help`;
the original v0.1 design draft is archived at
`docs/historical/SPEC-v0.1-draft.md`.
