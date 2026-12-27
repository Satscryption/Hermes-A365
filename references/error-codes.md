# Error codes

Snapshot date: 2026-05-04 (re-verified against v0.7.2 2026-05-29)

Catalogue of AADSTS / A365 / Bot Framework error codes the skill detects,
the surface that emits each one, and the recovery posture. Non-zero `a365`
CLI exits that embed `AADSTS<code>` in captured stdout raise
`hermes_a365.mutator.AADSTSError`; register apply loops handle a few codes
explicitly.

## Codes the skill specifically handles

| Code | Surface | Meaning | Skill behaviour |
|---|---|---|---|
| `AADSTS500011` | `register` (`a365 setup blueprint` + permission steps) | Resource principal `Microsoft.Agent365` not found in tenant — license has not propagated yet. | Retry up to 3× with 30 s backoff (configurable, mockable in tests). |
| `AADSTS90094` | `register` (`permissions-mcp` / `permissions-bot`, etc.) | Admin consent not yet granted for a delegated permission the CLI configures. | `register --apply` sets `consent_deferred=True`, skips remaining steps, prints `hermes a365 consent` follow-up, **exits 1**; operator consents and re-runs the same `register … --apply`. |
| `AADSTS70043` | `activity-bridge` / gateway outbound mint | Refresh token / user-FIC credential expired — rotation needed. | No dedicated handler; surfaces as `hermes_a365.activity_bridge.TokenAcquisitionError` (sync probe path) or an HTTP error from the async token POST on the user-FIC chain — not `hermes_a365.mutator.AADSTSError` (`AADSTS_TOKEN_EXPIRED` in `mutator.py` is unused here). |
| `AADSTS65001` | Any delegated-permission call | Scope not consented or not granted. | Fatal; remediation is `hermes a365 consent` or operator-side consent. |
| `AADSTS82001` | Path B outbound (BF S2S token mint) | Agentic application not permitted to request app-only tokens for a Bot Framework resource — the blueprint/agentic app can't mint BF S2S. | Use a **separate non-agentic Entra app** (`A365_BF_APP_ID` / `A365_BF_CLIENT_SECRET`) for Path B; the gateway surfaces an operator-actionable error pointing at the §11.2.5 registration walk. |

## Codes the skill surfaces but does not specifically handle

These propagate as generic `AADSTSError`; the operator's first port of
call is the spec §9.1 troubleshooting table:

- `AADSTS50034` — user/principal not found.
- `AADSTS90002` — tenant not found.
- `AADSTS50105` — assignment required (license not assigned to the user).
- `AADSTS50076` / `AADSTS50079` — MFA required (operator-side, not skill's
  fault).

## Blueprint delegated Graph scopes

Check `hermes a365 status` (`blueprint_scopes` / `instance_scopes` →
`a365 query-entra blueprint-scopes` / `instance-scopes`) and/or
`hermes a365 consent` Graph readback (`references/live-tenant-test.md`
section 4). Expected delegated permissions
(`hermes_a365.consent.BLUEPRINT_GRAPH_DELEGATED_SCOPES`):
`Mail.ReadWrite`, `Mail.Send`, `Chat.ReadWrite`, `User.Read.All`,
`Sites.Read.All`, `Files.ReadWrite.All`, `ChannelMessage.Read.All`,
`ChannelMessage.Send`.

Blueprint registration uses **delegated** Graph consent. Path B messaging
also needs a separate non-agentic BF app (`AADSTS82001`). Optional allowlist
UPN resolution may add **`User.Read.All` (application)** on the active
credential — distinct from the eight delegated scopes above.

## Bot Framework activity errors

The activity bridge (slices 19a–19o, see
`hermes_a365.activity_bridge` + `hermes_a365.plugin`) handles BF-side
errors distinct from AADSTS. Catalogue captured during round-N
walkthroughs to date:

- `BadRequest` on activity post — malformed Adaptive Card.
- `Forbidden` on activity post — instance not deployed to the channel
  that emitted the activity.
- `NotFound` on conversation reference — stale id; refresh stored
  references per `references/activity-protocol-shapes.md`.
- `401 Unauthorized` on inbound `POST /api/messages` — missing or
  malformed bearer token before validation completes.
- `403 Forbidden` on inbound — JWT validation failure, untrusted
  `serviceUrl`, disallowed channel, or sender not allowlisted. Default
  trusted hosts: `DEFAULT_TRUSTED_SERVICE_URL_HOST_SUFFIXES` in
  `hermes_a365.activity_bridge` (`smba.trafficmanager.net`,
  `.botframework.com`, `.botframework.us`, `.cloud.microsoft`).

Live-tenant rounds 1–6 only validated happy paths; the error shapes
above are documented from BF spec / live miss observations.
Add freshly-observed error envelopes here as walkthroughs surface
them.
