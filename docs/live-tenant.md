# Live tenant validation — Hermes-A365 1.x

This procedure reconciles [`docs/quickstart-path-a.md`](quickstart-path-a.md) and [`docs/quickstart-path-b.md`](quickstart-path-b.md) against the repository’s current operator commands and contracts. Record exact package, Hermes, CLI, host, and tenant conditions for every run.

[`references/live-tenant-test.md`](../references/live-tenant-test.md) is **dated** investigations and numbered historical reference — its original bootstrap and provisioning commands are historical evidence, not the current checklist. Use **this** document for a new deployment.

**Evidence distinction:** the v1.0.0 walk verified fresh and upgraded Path B installations. Path A cloud activation was **unavailable** (tenant capacity/licensing). This revised procedure requires a **fresh live run** before claiming a new live pass.

## Independent prerequisites and preflight

- Record actual `a365` CLI build (keep the Microsoft#408 secret-persistence warning in mind). GA **.NET 8+**, `az` **≥ 2.55** signed into the target tenant, **pwsh 7+**, supported **macOS/Linux** host with OS keychain, and an Entra app named **`Agent 365 CLI`**.
- Seed `a365.config.json` from `a365.config.json.example` **only when absent** — do not overwrite an existing file. Registration merges derived nonempty names over existing values per `src/hermes_a365/register.py`.
- Run `hermes a365 doctor --human` — exit **0** = clear, **1** = warnings requiring review (expect the installed-CLI warning), **2** = errors. After review, run `a365 setup requirements` **interactively** (may install PowerShell modules or change the client app); do **not** use `yes y |`.
- Single-profile operation: leave `gateway.multiplex_profiles` **unset** (default or `--profile`). **Never** disable JWT validation to make a public HTTPS tunnel work.

## Shared registration and consent reconciliation

Applies to **both** paths before path-specific steps.

1. Pin tenant (`--tenant-id`): dry-run `hermes a365 register --agent-name "<display-name>" --tenant-id "<tenant-id>" --m365` (no `--apply`), then apply with the same pins plus `--auto-recover-secret`, `--apply`.
2. **Failure branches:** existing app without a matching per-agent ownership anchor, or ambiguous/mismatched app → **stop** and resolve ownership first. Use `--update-permissions` only for intentional reconciliation of an **owned** blueprint.
3. **Parent `~/.hermes/.env` (unconditional):** once `agentBlueprintId` is in `a365.generated.config.json` — whether `register --apply` completed immediately or paused on deferred consent — protect parent `~/.hermes/.env` (`0600`) with nonempty `A365_TENANT_ID` (same tenant pin) and `A365_APP_ID` (from `agentBlueprintId`, not a BF app id) **before** `consent` or `instance create`; `register --apply` does not write those parent keys.
4. **Happy-path consent verification:** with parent env populated per step 3, run `hermes a365 consent "<display-name>"` (exit **0** and verify the **complete** Microsoft Graph delegated grant) **even when** `register --apply` succeeded immediately — before `instance create`.
5. **`AADSTS90094` / exit 1 deferred admin consent (consent-resume):** with parent env populated per step 3 when a blueprint ID exists, run `hermes a365 consent "<display-name>"` (verify complete delegated Graph grant), then rerun the same tenant-pinned `register --apply`. If deferral happened **before** a blueprint ID was available, **stop** — do not invent an app ID or proceed with an empty parent field.
6. Verify nonempty `A365_BLUEPRINT_CLIENT_SECRET` in protected `~/.hermes/.env` **without printing** the secret (`register --apply` does not write the profile env key; D24 copy/confirm).

## Path A — AI Teammate (Teams)

Ordered procedure (matches [`docs/quickstart-path-a.md`](quickstart-path-a.md)):

1. **shared-registration** — shared registration (above): unconditional parent `~/.hermes/.env` (`0600`), happy-path `consent` verification, deferred-consent resume when needed, blueprint secret check. The gateway reads `A365_BLUEPRINT_CLIENT_SECRET` only from the active Hermes profile.
2. **instance-create** — `hermes a365 instance create <slug> --owner "<owner-email>" --owner-aad-id "<owner-aad-id>" --apply`; confirm `AA_INSTANCE_ID` in `~/.hermes/agents/<slug>/.env`.
3. **gateway-sender-policy** — `hermes gateway setup --platform agent365` and restrictive sender policy (`A365_ALLOWED_USERS` / `A365_ALLOW_ALL_USERS`).
4. **doctor-credential-check** — `hermes a365 doctor --human`, status / **credential-source** check; `hermes a365 activity-bridge verify --slug <slug>` before exposing a public `/api/messages` gateway or tunnel.
5. **publish-aiteammate** — `hermes a365 publish --agent-name "<display-name>" --tenant-id "<tenant-id>" --aiteammate --apply`; use the printed package path.
6. **mac-upload-capacity** — MAC → **Agents** → **Upload custom agent**, Frontier capacity/licensing activation ([#418](https://github.com/Satscryption/Hermes-A365/issues/418)), then **Add instance** to bind the cloud agentic user; set `A365_AGENT_IDENTITY_IDS` / `extra.agent_identity_ids` from that instance when Teams create-instance flows need allowlisting.
7. **gateway-tunnel-health** — start gateway profile; `http://127.0.0.1:3978/healthz` returns `{"ok": true}`; establish public HTTPS tunnel.
8. **activity-bridge-update-endpoint** — plan and apply `hermes a365 activity-bridge update-endpoint --agent-name "<display-name>" --tenant-id "<tenant-id>" --url "https://<tunnel>/api/messages" --apply` (MCP Platform messaging endpoint). On duplicate-name failure ([#140](https://github.com/microsoft/Agent365-devTools/issues/140)), stop and use vendor `a365 cleanup blueprint ... --endpoint-only [--m365] --dry-run` → operator-confirmed cleanup (omit `--m365` if `--no-m365`) → rerun `--apply`; Hermes does not auto-delete. Recheck the profile secret and generated config after successful CLI mutations.
9. **verify-teams-reply** — Teams 1:1 distinctive prompt: record receipt, transport, and **visible reply** separately; confirm **follow-up** and repeat after **restart** (mark unavailable capacity/client evidence **unverified**).
10. **stop-cleanup-plan** — stop local services separately from tenant teardown; dry-run `hermes a365 cleanup --agent-name "<display-name>" --tenant-id "<tenant-id>" --slug <slug> --kinds instance,blueprint`, review each cleanup target, then apply with **`--apply`**, **`--confirm "<display-name>"`**, **`--kinds instance,blueprint`**, per-orphan **`--confirm-orphan`**, and **`--confirm-orphan-user`** when prompted (`--purge-orphans` alone does not clear all leftovers).

## Path B — Custom Engine Agent (M365 Copilot Chat)

Ordered procedure (matches [`docs/quickstart-path-b.md`](quickstart-path-b.md)):

1. **path-b-environment** — supported environment; same Entra tenant + Azure subscription; **Contributor** (working assumption); `Microsoft.BotService` provider registered.
2. **shared-registration-consent** — shared registration (above): parent env handoff, happy-path `consent` verification, deferred-consent resume when needed (skip Path A `publish --aiteammate` and cloud activation).
3. **bf-app-identity** — separate non-agentic BF app (`A365_BF_APP_ID`, protected `A365_BF_CLIENT_SECRET` via `0600` non-echoed write; `https://api.botframework.com/.default` client-credentials mint). The gateway reads both BF values only from the active Hermes profile.
4. **instance-sender-doctor** — `hermes a365 instance create "<slug>" --owner "<owner-email>" --owner-aad-id "<owner-aad-id>" --apply` (confirm `AA_INSTANCE_ID` and BF propagation without printing secrets); `hermes gateway setup --platform agent365`, restrictive sender policy including operator-side `allowlist resolve` under `az login`, and `hermes a365 doctor --human` (review warnings).
5. **gateway-tunnel-before-bot** — start gateway; `{"ok": true}` health; public HTTPS tunnel; record `/api/messages` URL **before** Bot Service creation.
6. **bot-service-create** — plan (no `--apply`) then apply:

   `hermes a365 bot-service create --agent-name "<display-name>" --resource-group "<rg>" --endpoint "https://<tunnel>/api/messages" --tenant-id "<tenant-id>" --subscription-id "<subscription-id>" --appid "<bf-app-id>" --bot-name "<azure-bot-name>" --apply`

   (Omitted `--appid`, `--tenant-id`, or `--subscription-id` read from `~/.hermes/.env` / `az` when set; binds BF app — `properties.msaAppId`.)

7. **arm-teams-reconciliation** — missing sidecar → rerun step 6 with identical pins; bound sidecar → plan then:

   `hermes a365 bot-service enable-channel --agent-name "<display-name>" --channel msteams --confirm-bot-target <arm-resource-id> --apply`

   (schema-v1 sidecars also need `--confirm-legacy-binding "<display-name>"`.) Manual ARM: absent Teams child → **PUT** with `enableCalling: false`, `acceptedTerms: true`, `isEnabled: true`, `deploymentEnvironment: CommercialDeployment`; existing child → **PATCH** **omitting** `enableCalling` while setting `acceptedTerms`, `isEnabled`, and `deploymentEnvironment: CommercialDeployment`.
8. **publish-copilot-chat** — `hermes a365 publish --agent-name "<display-name>" --tenant-id "<tenant-id>" --copilot-chat --bot-id "<bf-app-id>" --app-version "<X.Y.Z>" --apply` (stable `manifest.id` for catalog updates; use the ZIP path printed by `--apply`).
9. **mac-copilot-verify** — MAC **Upload custom agent** / **Update in store**; authenticated Copilot Chat turn + **visible rendered reply**, then **follow-up** and **restart**.
10. **endpoint-rotate-cleanup** — `hermes a365 bot-service update-endpoint --agent-name "<display-name>" --url "https://<new-tunnel>/api/messages" --confirm-bot-target <arm-resource-id> --apply` (exact-match `--confirm-bot-target`; schema-v1 sidecars also need `--confirm-legacy-binding "<display-name>"`; MCP `activity-bridge update-endpoint` optional for Path-B-only). Stop local services separately from Azure cleanup: dry-run `hermes a365 bot-service cleanup --agent-name "<display-name>"`, then `--apply` with `--confirm "<display-name>"` and `--confirm-bot-target <arm-resource-id>` (schema-v1 sidecars also need `--confirm-legacy-binding "<display-name>"`).
