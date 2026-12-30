# Path A quickstart (AI Teammate) — rounds C1.1 and C1.2

Path A covers **AI Teammate**: an M365 agentic directory identity and Teams 1:1 chat (`manifestVersion: devPreview` from GA `a365 publish` — see [`references/v1-compatibility-matrix.md`](../references/v1-compatibility-matrix.md)). This document covers **C1.1 and C1.2**: prerequisites, install/preflight, blueprint registration, and admin consent (C1.1), followed by local instance, runtime configuration, publish, MAC **Add instance**, tunnel, and Teams verification (C1.2). The full numbered runbook remains [`references/live-tenant-test.md`](../references/live-tenant-test.md). Hermes product contract (CLI, env, HTTP): [`docs/SURFACE.md`](SURFACE.md).

## Prerequisites and operator inputs

Supported Python, OS (macOS/Linux; Windows is not supported for v1 end-to-end flows), Hermes gateway floors (live **`v2026.6.19`** / **`0.17.0+`**: [`README.md`](../README.md), [`references/hermes-runtime-compatibility.md`](../references/hermes-runtime-compatibility.md)), and Microsoft tooling pins are in [`references/v1-compatibility-matrix.md`](../references/v1-compatibility-matrix.md) (**v1.0** snapshot **`v2026.4.30`** / **`0.12.0`**; see **Python**, **Host operating systems**, **Hermes Agent**, **Microsoft operator tooling**). Combined-environment install details: [`references/hermes-runtime-compatibility.md`](../references/hermes-runtime-compatibility.md).

You also need:

- An M365 tenant where you hold **Global Administrator** or **Agent Administrator**, with per-user GA (`AGENT_365` or E7) and Path A Frontier pool capacity — check **Agents > Overview > Try now** and **Billing > Licenses**; standalone GA trial seats alone cannot enable **Add instance**. SKU notes: [`references/license-cost-table.md`](../references/license-cost-table.md).
- `a365` (GA `Microsoft.Agents.A365.DevTools.Cli`), `az` (signed in to the target tenant), `pwsh` 7+, and a supported OS keychain backend — summarized in [`SKILL.md`](../SKILL.md) → **Prerequisites** and in [`references/live-tenant-test.md`](../references/live-tenant-test.md) → **What you need before starting**.
- A Hermes install with `hermes-a365[bridge]` in the Hermes venv so `agent365` loads via `hermes_agent.plugins` — see [`README.md`](../README.md) → **Install** (gateway plugin path).

Define these placeholders before you run commands (same names as the runbook table in [`references/live-tenant-test.md`](../references/live-tenant-test.md) → **What you need before starting**):

| Placeholder | Example | Role |
| --- | --- | --- |
| `<tenant-id>` | `<guid>` | Entra tenant id (pin for `register --apply`) |
| `<display-name>` | `<short agent name>` | `hermes a365 register --agent-name` (CLI derives Identity/Blueprint display names) |
| `<slug>` | `slugify(<display-name>)` | Local `~/.hermes/agents/<slug>/` — Path A `<slug>` must equal `slugify(<display-name>)` so `register` and `instance create` share one anchor |

## Gateway mode, Hermes floors, and profile ownership

Hermes gateway reads `gateway.multiplex_profiles` from Hermes config — live gateway plugin floors **`v2026.6.19`** / **`0.17.0+`** in [`README.md`](../README.md) and [`references/hermes-runtime-compatibility.md`](../references/hermes-runtime-compatibility.md); historical **v1.0** snapshot **`v2026.4.30`** / **`0.12.0`** in [`references/v1-compatibility-matrix.md`](../references/v1-compatibility-matrix.md) → **Hermes Agent (gateway plugin)**):

- A **single-profile** host runs **standalone by default** — leave `gateway.multiplex_profiles` **unset** (retired `false` is treated like unset on a single-profile host; explicit `false` is unnecessary). A single-agent operator does **not** need to enable multiplex.
- **`gateway.multiplex_profiles: true`** turns on multiplex mode. **Live gateway plugin** and multiplex floors are calendar tag **`v2026.6.19`** / Hermes Agent **`0.17.0+`** — see [`README.md`](../README.md) → **Compatibility floors and gateway modes** and [`references/hermes-runtime-compatibility.md`](../references/hermes-runtime-compatibility.md). [`references/v1-compatibility-matrix.md`](../references/v1-compatibility-matrix.md) is the historical **v1.0** snapshot (plugin baseline **`v2026.4.30`** / **`0.12.0`** there). Standalone CLI may still run on older hosts.
- **Hermes owns** the profile **runtime**, **config**, **skills**, **memory**, and **secrets**. The Hermes-A365 bridge consumes the **selected** Hermes profile; profile ownership is **not** transferred to Hermes-A365.

For single-agent Path A, leave multiplex **unset**: **do not** set multiplex to `true` unless you are deliberately running multiplex mode and meet the multiplex floor above.

## Install and preflight

1. **Install the package** into the active Hermes Python environment (see [`README.md`](../README.md) → **Install** — `pipx` for standalone CLI, or `uv pip install 'hermes-a365[bridge]'` for the gateway plugin).
2. **Confirm discovery:** `hermes plugins list` should show `agent365` (entry-point discovery — [`SKILL.md`](../SKILL.md) → **Prerequisites**).
3. **Seed operator config when absent** (preserve an existing file):

   ```bash
   test -f a365.config.json || cp a365.config.json.example a365.config.json
   ```

   Field semantics: [`docs/SURFACE.md`](SURFACE.md) → **`A365Config` fields**. `register --apply` **merges derived nonempty** Identity/Blueprint display names (and tenant id when provided) **over** values already in `a365.config.json` — it does not wipe unrelated operator edits.
4. **Operator env shell:** you will need nonempty `A365_TENANT_ID` and `A365_APP_ID` in `~/.hermes/.env` before `consent` and `instance create`; seeding `A365_TENANT_ID` early is fine ([`references/live-tenant-test.md`](../references/live-tenant-test.md) → **0. Local bootstrap**).
5. Run **`hermes a365 doctor --human`** — exit `0` means OK, `1` means warnings, and `2` means errors. The installed `a365` CLI probe currently always warns, so expect exit `1` when no errors are present; review each warning before continuing and resolve errors before proceeding ([`SKILL.md`](../SKILL.md) → **`hermes a365 doctor`**).
6. Run **`hermes a365 license --users <n> --agents <n> --plan E3|E5|E7`** for an offline per-user GA estimate; check Frontier capacity separately ([`SKILL.md`](../SKILL.md) → **`hermes a365 license`**).
7. Run **`a365 setup requirements` interactively** after reviewing which PowerShell modules or client-app fixes it proposes — answer each prompt deliberately; do not pipe unconditional `yes` ([`references/live-tenant-test.md`](../references/live-tenant-test.md) → **1. doctor**).

This preflight is written for **single-profile** operation (leave `gateway.multiplex_profiles` **unset**) — multiplex is not required for the steps above.

## Register blueprint and grant consent

Registration orchestrates `a365 setup blueprint`, then MCP and Bot permission steps — behaviour and flags in [`SKILL.md`](../SKILL.md) → **`hermes a365 register`** ([`references/live-tenant-test.md`](../references/live-tenant-test.md) → **3. register**).

**Always plan first** (no `--apply`) to inspect resolved identity, ownership, and the composed step list:

```bash
hermes a365 register \
  --agent-name "<display-name>" \
  --tenant-id "<tenant-id>" \
  --m365
```

**Fresh tenant apply** — pin the tenant, forward `--m365`, and keep `--auto-recover-secret` on live tenants while the GA CLI secret-persistence gap is open ([`SKILL.md`](../SKILL.md) → **`hermes a365 register`**):

```bash
hermes a365 register \
  --agent-name "<display-name>" \
  --tenant-id "<tenant-id>" \
  --m365 \
  --auto-recover-secret \
  --apply
```

`--tenant-id` (or `A365_TENANT_ID`) is required before `--apply`; the wrapper checks `az account show` against that pin only.

**Existing blueprint / composite behaviour (D24).** Composite `hermes a365 register --apply` runs `setup blueprint` and the MCP/Bot permission steps **without an intervening pause** for manual copy-paste between them (staged `a365` CLI use is separate). After completion or when resuming a deferred run, verify `a365.generated.config.json` and that a **nonempty** blueprint client credential is persisted (check presence only — **do not print secret values**). Copy or confirm the profile `A365_BLUEPRINT_CLIENT_SECRET` **only after** apply completes — not mid-run. Handoff and post-apply credential verification: [`README.md`](../README.md) → **Secrets at rest** and [`SKILL.md`](../SKILL.md) → **`hermes a365 register`**.

**Reconcile before publication** using the ownership anchor at `~/.hermes/agents/<slug>/.env` (`register --apply` may record this after blueprint bind even when a deferred `AADSTS90094` step then exits `1`; Path A `<slug>` must equal `slugify(<display-name>)`):

| Situation | Action |
| --- | --- |
| Both MCP and Bot permission markers present for an **owned** app | No-op — proceed to parent env + consent/instance gates below. |
| Owned app with **missing** permission markers | Re-run the same tenant-pinned `register ... --apply` (or resume after consent) — only the missing permission steps run. |
| Unowned, ambiguous, or mismatched application vs anchor | **Stop** — register does not adopt foreign apps ([`SKILL.md`](../SKILL.md) → conflict table). |
| Intentional permission reconciliation on an owned blueprint (including missing service principal) | Add `--update-permissions` to the owned `register --apply` command. |

**Parent `~/.hermes/.env` before `consent` or `instance create`:** protect the file **before** writing identifiers (`chmod 600`), then populate nonempty `A365_TENANT_ID` (same pin as registration) and `A365_APP_ID` from **`agentBlueprintId`** in `a365.generated.config.json` — **not** a Bot Framework app id. `register --apply` records ownership in the per-agent anchor; it does **not** write those parent keys.

```bash
touch ~/.hermes/.env
chmod 600 ~/.hermes/.env
echo "A365_TENANT_ID=<tenant-id>" >> ~/.hermes/.env
echo "A365_APP_ID=<agentBlueprintId-from-generated-config>" >> ~/.hermes/.env
```

**Verify consent on the happy path** (even when `setup blueprint` already granted consent during `register --apply`):

```bash
hermes a365 consent "<display-name>"
```

Confirm the **complete** Microsoft Graph delegated grant ([`SKILL.md`](../SKILL.md) → **`hermes a365 consent`**; [`references/live-tenant-test.md`](../references/live-tenant-test.md) → **4. consent**). Add `--no-open` when a browser cannot be launched locally.

**Deferred admin consent (`AADSTS90094`).** If `register --apply` stops with deferred admin consent (exit `1`), do **not** invent an app id: if deferral happened **before** `agentBlueprintId` was written, stop and resolve identification and ownership first — parent `A365_APP_ID` must not be empty. Once `agentBlueprintId` is available and the anchor is consistent, ensure parent `~/.hermes/.env` already holds nonempty `A365_TENANT_ID` and `A365_APP_ID` (from `agentBlueprintId`, mode `0600`) — complete **Parent `~/.hermes/.env`** above if you jumped here:

```bash
hermes a365 consent "<display-name>"
```

Verify the **complete** Microsoft Graph delegated grant ([`SKILL.md`](../SKILL.md) → **`hermes a365 consent`**; [`references/live-tenant-test.md`](../references/live-tenant-test.md) → **4. consent**), then **re-run the same tenant-pinned** apply:

```bash
hermes a365 register \
  --agent-name "<display-name>" \
  --tenant-id "<tenant-id>" \
  --m365 \
  --auto-recover-secret \
  --apply
```

Recheck the persisted credential (without printing values) and ownership anchor after resumption.

**C1.1 exit criteria:** blueprint + permission plan complete, `a365.generated.config.json` exists (gitignored), parent env carries both ids and a nonempty `A365_BLUEPRINT_CLIENT_SECRET`, `consent` exits `0` once scopes are granted — including verification of the complete Microsoft Graph delegated grant even when `setup blueprint` already granted consent — checkboxes in [`references/live-tenant-test.md`](../references/live-tenant-test.md) → **3. register** and **4. consent**. **Do not publish** until registration and consent gates above are green.

Round **C1.2** continues below.

## Create local instance and configure runtime (C1.2)

`instance create` is **local file generation only** — it writes `~/.hermes/agents/<slug>/.env` with slug, owner metadata, and inherited tenant/app ids; it does **not** create the cloud agentic user (MAC upload, Frontier capacity, and **Add instance** do). Behaviour: [`SKILL.md`](../SKILL.md) → **`hermes a365 instance create`**; checklist: [`references/live-tenant-test.md`](../references/live-tenant-test.md) → **5. instance**.

**Placeholders:** `<owner-email>` and `<owner-aad-id>` (Entra object id for the instance owner).

```bash
hermes a365 instance create <slug> \
  --owner "<owner-email>" \
  --owner-aad-id "<owner-aad-id>" \
  --apply
```

**Expected:** `~/.hermes/agents/<slug>/.env` includes **`AA_INSTANCE_ID`**. Confirm blueprint **client secret** keys are **absent** from that file (inspect key names only — do not print secret values) — see grep guidance in [`references/live-tenant-test.md`](../references/live-tenant-test.md) → **5. instance**.

Configure the gateway plugin and sender policy:

1. Run **`hermes gateway setup --platform agent365`** — patches `~/.hermes/.env` and `~/.hermes/config.yaml` ([`README.md`](../README.md) → **Operator setup**). The wizard reads no generated configuration and writes no secrets.
2. In **`~/.hermes/.env`**, prefer **`A365_ALLOWED_USERS=<csv>`** (Entra object IDs or resolved UPNs); treat **`A365_ALLOW_ALL_USERS=true`** as **dev-only**.
3. Leave **`gateway.multiplex_profiles` unset** unless you deliberately run multiplex (floors in [Gateway mode](#gateway-mode-hermes-floors-and-profile-ownership)).

**C1.2 checkpoint:** wizard completes; `hermes a365 doctor --human` shows no errors (review warnings; expect exit `1` with the installed-CLI probe); `hermes a365 activity-bridge verify --slug <slug>` is ready before exposing `/api/messages` ([`docs/SURFACE.md`](SURFACE.md) → **CLI**). The gateway credential source is the active Hermes profile only ([`README.md`](../README.md) → **Secrets at rest**).

## Publish AI Teammate package — MAC upload and Add instance (C1.2)

Path A publish requires **`--aiteammate`** and a tenant pin ([`SKILL.md`](../SKILL.md) → **`hermes a365 publish`**):

```bash
hermes a365 publish \
  --agent-name "<display-name>" \
  --tenant-id "<tenant-id>" \
  --aiteammate \
  --apply
```

**Expected:** printed **manifest zip path**; file on disk — [`references/live-tenant-test.md`](../references/live-tenant-test.md) → **6. publish**. Recheck credential source after `publish --apply` (GA `a365 publish` can clobber local generated fields — warning in the same section).

**Operator steps (UI):** M365 Admin Centre → **Agents > Upload custom agent** with the zip → confirm **Frontier** capacity under **Billing > Licenses** → **Add instance** to bind the agentic Entra user ([`references/live-tenant-test.md`](../references/live-tenant-test.md) → **7. Operator step — Admin Centre (AI Teammate flow only)**).

Teams **Create-instance** flows also need outbound allowlisting: set **`A365_AGENT_IDENTITY_IDS`** (comma-separated Entra agentIdentity app ids from Add instance) or `gateway.platforms.agent365.extra.agent_identity_ids` in `config.yaml` ([`README.md`](../README.md) → **Operator setup**).

## Start gateway, tunnel, and messaging endpoint (C1.2)

Microsoft delivers inbound activities to a **public HTTPS** URL registered for `/api/messages`. Use any tunnel/reverse proxy that keeps **live bearer JWT validation** on the gateway path — **never bypass or disable** inbound JWT checks ([`references/exposing-the-bot-endpoint.md`](../references/exposing-the-bot-endpoint.md) → **What Microsoft requires**).

**Typical layout (two terminals):**

1. **Gateway:**

   ```bash
   hermes gateway run
   ```

   **Sanity:** `curl -fsS http://127.0.0.1:3978/healthz` returns JSON `{"ok": true}` ([`references/live-tenant-test.md`](../references/live-tenant-test.md) → **9d.3**).

2. **Tunnel** — publish `http://localhost:3978` to `https://<tunnel-host>/api/messages` per [`references/exposing-the-bot-endpoint.md`](../references/exposing-the-bot-endpoint.md) → **Options**; JWT validation must remain enabled end-to-end.

3. **Messaging endpoint:**

   ```bash
   hermes a365 activity-bridge update-endpoint \
     --agent-name "<display-name>" \
     --tenant-id "<tenant-id>" \
     --url "https://<tunnel-host>/api/messages" \
     --apply
   ```

If `--apply` exits because an endpoint already exists ([#140](https://github.com/microsoft/Agent365-devTools/issues/140)), Hermes does not delete or retry. Confirm the agent name and tenant, check whether the failed run left partial vendor state or new credentials, then:

   ```bash
   a365 cleanup blueprint --agent-name "<display-name>" --tenant-id "<tenant-id>" \
     --endpoint-only --m365 --dry-run
   ```

Omit `--m365` when you used `--no-m365` on `update-endpoint`. Run the same command without `--dry-run`, answer the vendor confirmation yourself, then rerun `update-endpoint --apply`.

Recheck credential source after `update-endpoint --apply`. Expect adapter **connected** logs and `/api/messages` traffic ([`references/live-tenant-test.md`](../references/live-tenant-test.md) → **9d.4** / **9d.5**).

## Verify Teams 1:1 reply (C1.2)

In **Microsoft Teams**, open a **1:1 chat** with the agent, send a **distinctive test prompt**, and record evidence separately:

| Signal | What to check |
| --- | --- |
| **Receipt** | Gateway / adapter logs show the inbound activity handled. |
| **Transport** | No 401/403 on `POST /api/messages`; outbound POST returns 2xx. |
| **Visible reply** | Assistant message bubble appears in the Teams thread (primary pass/fail). |

Send a **follow-up** in the same thread, then **restart** the gateway and repeat — [`references/live-tenant-test.md`](../references/live-tenant-test.md) → **9d.5** / **9d.6**. Record unavailable client UI or Frontier capacity as **unverified**, not a silent pass.

## Stop, optional cleanup, further reading (C1.2)

**Stop runtime only** (keep tenant registrations): stop gateway and tunnel separately ([`references/live-tenant-test.md`](../references/live-tenant-test.md) → **9d.7 — Tear down**).

**Full tenant cleanup:** dry-run first, review **each cleanup target** and resolved local slug, then apply with explicit confirmation gates — **`--confirm "<display-name>"`**, per-orphan **`--confirm-orphan`** for surfaced orphan instances, and **`--confirm-orphan-user`** for agentic-user orphans when prompted; **`--purge-orphans` alone does not clear every leftover** (AI Teammate agentRegistry and store-managed deletes need manual follow-up per runbook §10).

```bash
hermes a365 cleanup \
  --agent-name "<display-name>" \
  --tenant-id "<tenant-id>" \
  --slug <slug> \
  --kinds instance,blueprint
# After reviewing the printed plan:
# hermes a365 cleanup ... --apply --confirm "<display-name>" [--purge-orphans ...]
```

Details: [`references/live-tenant-test.md`](../references/live-tenant-test.md) → **10. cleanup**.

**Migration / support contract pointer (hand-edited surfaces):** [`docs/SURFACE.md`](SURFACE.md) → **Sidecars** (D6 additive auto-stamps; read-only in this round).
