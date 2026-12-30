# `references/`

Reference material for the `hermes-a365` skill. Most files here are
**dated snapshots** of an external surface (Microsoft Agent 365 CLI,
Entra error codes, blueprint properties, OTLP non-export policy (#189),
Bot Framework activity shapes, license catalog) — *not* a source of truth.

The current executable operator runbook is
[`../docs/live-tenant.md`](../docs/live-tenant.md), together with
[`../docs/quickstart-path-a.md`](../docs/quickstart-path-a.md) and
[`../docs/quickstart-path-b.md`](../docs/quickstart-path-b.md).
[`live-tenant-test.md`](live-tenant-test.md) is a dated historical
reference snapshot (preserved unchanged).

`hermes_a365.doctor` (`src/hermes_a365/doctor.py`) probes specific runtime,
tooling, and configuration conditions (CLI presence/version, `az` sign-in,
`dotnet` runtime, `pwsh`, custom client-app discoverability, network,
keychain, local Hermes config, and related checks). It does **not**
automatically read or cross-check every snapshot file in `references/`.
When live tooling diverges from a dated snapshot here, the live surface is
authoritative; update the corresponding file and bump the snapshot date.

Snapshot date convention: every snapshot file carries a top-level
`Snapshot date: YYYY-MM-DD` line. The skill's release notes call out
which references files were refreshed.

## Index

| File | Covers | Spec |
|---|---|---|
| [`a365-cli-reference.md`](a365-cli-reference.md) | **Historical** — dated CLI snapshot (hash-preserved; see [Current CLI guidance and snapshot corrections](#current-cli-guidance-and-snapshot-corrections) below) | §6.2.2, §7.4 |
| [`error-codes.md`](error-codes.md) | AADSTS / A365 error codes the skill detects | §6.2, §9.1 |
| [`entra-blueprint-properties.md`](entra-blueprint-properties.md) | Known A365 blueprint properties | §6.4 |
| [`opentelemetry-config.md`](opentelemetry-config.md) | OTLP not exported by Hermes-A365 (#189); Hermes ``hermes_otel`` vs A365 platform | §6.8 |
| [`activity-protocol-shapes.md`](activity-protocol-shapes.md) | Bot Framework activity shapes (Teams/Outlook/Copilot) | §6.7, §14.1 |
| [`license-cost-table.md`](license-cost-table.md) | Per-user GA (`AGENT_365` / E7) pricing matrix; Path A Frontier pool capacity is separate | §6.1 |
| [`live-tenant-test.md`](live-tenant-test.md) | **Historical** — dated walkthrough/evidence ledger; superseded as primary runbook by [`../docs/live-tenant.md`](../docs/live-tenant.md) | — |
| [`walk-v0.7.5.md`](walk-v0.7.5.md) | **Historical** — retired one-time walk (preserved evidence) | — |
| [`walk-v0.9.0.md`](walk-v0.9.0.md) | Focused hardening walk, preflight findings and live acceptance ledger (#123) | — |
| [`releasing.md`](releasing.md) | Operator flow for a PyPI release and its GitHub Release (#98) | — |
| [`v1-compatibility-matrix.md`](v1-compatibility-matrix.md) | **v1.0 support policy floor snapshot** (hash-preserved) — Python, OS, Hermes, Microsoft tooling, manifest/schema (#126) | — |
| [`hermes-runtime-compatibility.md`](hermes-runtime-compatibility.md) | Hermes Agent install contract versus the bridge security floors (#148, #220), plus the #82 session pin (safety floor `v2026.7.20`, resolution floor `v2026.9.7`) | — |
| [`webhook-contract.md`](webhook-contract.md) | Stable JSON contract between `activity-bridge serve` and the operator's responder (slice 19b) | — |
| [`exposing-the-bot-endpoint.md`](exposing-the-bot-endpoint.md) | Operator-side options for exposing the local bridge to Microsoft (cloudflared / devtunnels / ngrok / reverse-proxy) | — |
| [`m365-surface-coverage.md`](m365-surface-coverage.md) | Per-surface coverage matrix for the `agent365` plugin (Teams 1:1, group/channel, Copilot Chat, Outlook) | — |
| [`manifest-schema-currency.md`](manifest-schema-currency.md) | Teams app-manifest schema versions — current CEA authoring uses **1.27**; **1.21** / **1.25** are historical investigation notes | §6.2.2 |
| [`client-secret-rotation.md`](client-secret-rotation.md) | Rotate blueprint and Path B Bot Framework client secrets; doctor/status expiry thresholds | #191 |

## Current CLI guidance and snapshot corrections

The hash-preserved snapshot [`a365-cli-reference.md`](a365-cli-reference.md) is
retained verbatim for drift detection. Operators should treat the live CLI and
[`src/hermes_a365/doctor.py`](../src/hermes_a365/doctor.py) as authoritative;
use this section when the frozen snapshot wording is stale.

1. **NuGet version note (`a365-cli-reference.md`:7–19).** The June 2026
   observation that NuGet latest was **1.1.214** is a dated data point. The
   recorded **live-verified affected** upstream build is **1.1.181**. Do not
   claim a current NuGet latest from this snapshot or that Microsoft #408 is
   fixed in a particular newer build until re-verified.
2. **`--m365` at blueprint time (`:79`).** The spec-drift table says
   `--m365` at `setup blueprint` registers the messaging endpoint. See the
   later correction at `:127–134`: `hermes-a365 register --m365` forwards
   `--m365`, but messaging-endpoint registration is a separate
   `setup blueprint --endpoint-only --m365` or `activity-bridge
   update-endpoint` step once a tunnel URL exists.
3. **`setup requirements` read-only (`:112`).** The table labels
   `setup requirements` as read-only validation. Live runs also use
   `a365 setup requirements` to install Graph PowerShell modules and may
   prompt for client-app permission or redirect-uri changes — see
   [`live-tenant-test.md`](live-tenant-test.md) lines 171–183.
4. **Scope query vs delegated-grant proof (`:149–150`).**
   `query-entra blueprint-scopes` / `instance-scopes` retrieve configured
   scopes and consent status from the CLI; they are not a substitute for
   complete Microsoft Graph delegated-grant verification — use
   `hermes a365 consent` for that proof.
5. **`publish` output shape (`:172–175`).** The snapshot says `publish`
   "produces a package zip". On CLI **≥ 1.1.181** upstream behavior may
   extract a template instead of emitting a zip; the Hermes wrapper adds
   packaging where needed. Follow the command output on the installed build.
6. **Custom client app name (`:202–205`).** The snapshot allows naming the
   Entra client "or whatever the operator names it". Recorded tooling expects
   the display name **`Agent 365 CLI`**; `A365_CLIENT_APP_NAME` only affects
   wrapper discovery, not upstream CLI lookup — see
   [`live-tenant-test.md`](live-tenant-test.md) lines 86–90 and 154–161.
7. **`activity-bridge update-endpoint` duplicate endpoint (`#140`).**
   `hermes a365 activity-bridge update-endpoint --apply` does not pipe
   confirmation into `a365 cleanup blueprint --endpoint-only` or retry setup
   when the vendor reports an existing endpoint. Verify agent name, tenant,
   and credentials from the failed attempt; run vendor
   `a365 cleanup blueprint --agent-name <name> --tenant-id <id>
   --endpoint-only [--m365] --dry-run` (omit `--m365` when `--no-m365` was
   used), then apply cleanup with operator confirmation and rerun
   `update-endpoint --apply`.
8. **Gateway setup and credentials (`live-tenant-test.md`:803–816, 852–908, 948–955).**
   The setup wizard no longer reads generated configuration, runs `az`,
   manages the XDG symlink, reseeds `~/a365.config.json` or bootstraps
   secrets. Its drift check covers only orphan slugs. Put the gateway
   secret in the active Hermes profile. `extra.generated_config_path` is
   ignored, and per-agent `.env` files should not be sourced for the gateway.
