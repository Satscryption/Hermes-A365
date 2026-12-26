# Hermes-A365

Integrate Hermes agents into the Microsoft 365 ecosystem using
**Microsoft Agent 365** (A365), the governance / identity / observability
control plane that GA'd 2026-05-01.

## Hermes-A365 vs sibling Hermes Teams plugins

Hermes ships its own **classic-Bot-Framework Microsoft Teams adapter**
(`plugins/platforms/teams/adapter.py`, shipped v2026.4.30; in-flight
work in [hermes-agent#10037](https://github.com/NousResearch/hermes-agent/pull/10037)
and [hermes-agent#13767](https://github.com/NousResearch/hermes-agent/pull/13767)).
**That is the right tool when you want Hermes as a generic Teams chat
bot** — DM, channels, group chats, threading, file attachments.
Setup: Azure App Registration + client secret / certificate / Managed
Identity + Teams app manifest with `bots[]`. No M365 tenant-directory
identity, no Copilot Chat surfacing.

**Hermes-A365 covers what classic Teams bots structurally can't:**

| Path | Surfaces it lights up | Operator prerequisites | Status |
|---|---|---|---|
| **A — AI Teammate** (M365 agentic user) | Hermes appears as a first-class agentic identity in your M365 tenant directory + "Built for your org" picker + M365 People search + agentic-user audit trails. Teams 1:1 chat with M365-native identity. | M365 tenant + per-user GA coverage + one available Frontier seat per AI Teammate instance. **No Azure subscription.** | ✅ Validated round-8 end-to-end 2026-05-11 with streaming (v0.3.0) |
| **B — Custom Engine Agent** (Azure Bot Service + CEA **1.27** manifest from `publish --copilot-chat`) | M365 Copilot Chat agents picker + side-panels in Word/Excel/PowerPoint/Outlook + Copilot **registration** (Microsoft Search **invoke** activities are not handled in this package). Reaches classic Teams surfaces too as a side effect, but the sibling Teams adapter is the cleaner tool for those. | M365 tenant, shared blueprint and consent (skip Path A cloud activation) **+ Azure subscription** + a **separate non-agentic Entra app** (`A365_BF_APP_ID` / `A365_BF_CLIENT_SECRET`) for Bot Service S2S — the blueprint/agentic app can't mint BF tokens (`AADSTS82001`). | ✅ GA since v0.6.0 (2026-05-18); live Copilot Chat round-trip validated. Provision via the `bot-service` wrapper family (slice 20). |

Both paths share the same blueprint Entra app, service principal, and
bot endpoint, so an operator with both prerequisites can run both
surfaces from one Hermes-A365 install. They are not mutually
exclusive — and they are NOT in overlap with the sibling Teams
adapter.

**When to pick what:**

- *"Hermes is a chat bot in Teams (DM / channels / group / file
  uploads)"* → sibling Hermes Teams adapter (classic BF).
- *"Hermes is a first-class agentic user in our M365 tenant directory"* →
  Hermes-A365 Path A (AI Teammate).
- *"Hermes surfaces in M365 Copilot Chat and Copilot side-panels"* →
  Hermes-A365 Path B (Custom Engine Agent). Requires Azure
  subscription.
- *"All of the above"* → install both the sibling Teams adapter
  AND Hermes-A365; configure each for its lane.

**Not a third path: user-delegated OBO on Copilot.** Microsoft also
documents an *On-Behalf-Of (OBO)* execution mode, where an agent
reached through Copilot Chat (via Azure Bot Service and a Bot OAuth
connection) calls downstream APIs and MCP tools **as the signed-in
user** instead of as its own agentic identity. This is sometimes
described as an "agentic path to Copilot" gateway. It reaches the
same surfaces as Path B, so it isn't a separate surface. It changes
only **whose identity downstream calls carry**. Hermes-A365 1.0 does
**not** support it: Path A acts as the agent's own agentic user, and
Path B uses Bot Service S2S for messaging. A Graph token minted for a
Path B activity is an app-only token of the Path B app (the blueprint
app when no separate Bot Framework app is set). MCP tool tokens are
unwired. Delegated user sign-in (OAuth cards / Teams SSO token
exchange / chained OBO) is deferred pending operator demand. If you
need per-user delegated data access on Copilot surfaces today, that
is outside this package. See the deferred tracking issue
([#174](../../issues/174)).

See [`references/m365-surface-coverage.md`](references/m365-surface-coverage.md)
for the full surface-by-surface matrix and the architectural
reasoning behind the split.

## Status

Path A (AI Teammate) and Path B (M365 Copilot Chat through Azure Bot Service)
are **generally available**. Track shipping versions via
[Latest stable release](https://github.com/Satscryption/Hermes-A365/releases/latest)
and per-release notes in [CHANGELOG.md](CHANGELOG.md). Review
[Known limitations](#known-limitations) before deployment.

Operator quickstarts:
[`docs/quickstart-path-a.md`](docs/quickstart-path-a.md) (Path A) and
[`docs/quickstart-path-b.md`](docs/quickstart-path-b.md) (Path B).
[`references/live-tenant-test.md`](references/live-tenant-test.md) is dated
end-to-end validation evidence (§11 for Path B); feature explanations below
still cite the historical version tags and walks that proved each behaviour.

### Compatibility floors and gateway modes

**Standalone CLI** — Python `>=3.11` (CI covers 3.11–3.14; later Python
versions are unverified on this path). Supported operator hosts: **macOS** and
**Linux**.

**Gateway plugin** — Python **3.14** in the Hermes gateway venv; supported
operator hosts: **macOS** and **Linux**. Documented Hermes calendar-tag
floors (a separate Copilot-to-Teams session-pin **safety** floor vs
**resolution** floor is in
[`references/hermes-runtime-compatibility.md`](references/hermes-runtime-compatibility.md)):

| Floor | Calendar tag | Semver (typical `hermes --version`) |
|---|---|---|
| Plugin baseline | `v2026.4.30` | `0.12.0` |
| Multiplex / named-profile dispatch | `v2026.6.19` | `0.17.0` |
| Copilot→Teams session-pin resolution | `v2026.9.7` | `0.21.1` |

**Single-profile vs multiplex.** A single-profile gateway leaves
`gateway.multiplex_profiles` unset. On a **multi-profile** host where multiplexing
enables, Hermes rewrites a retired `false` to `true` on startup (use
`gateway.standalone: true` in the named profile's `config.yaml` and restart for
independent `hermes gateway run --profile <name>` execution); on a
**single-profile** host, retired `false` is treated like unset and does **not**
persist `true`. A named profile that needs its own agent loop and messaging
endpoint should set `gateway.standalone: true` in that profile's `config.yaml`
and restart (`hermes gateway run --profile <name>`). A secondary
`activity-bridge serve` connects an operator responder **without** the
gateway's Hermes agent loop. **Hermes** owns runtime, config, skills, memory,
and secrets; **Hermes-A365** consumes the selected profile through the
registrar CLI, activity bridge, and `agent365` gateway plugin.

**Multiplex limits.** Each `agent365` adapter listens on its own effective
port, in order: `HERMES_BRIDGE_PORT`, then `extra.port`, then **3978**.
`hermes gateway setup --platform agent365` writes `HERMES_BRIDGE_PORT`, so
changing only `extra.port` afterward does not move the listener unless you
update or clear `HERMES_BRIDGE_PORT` (see
[`src/hermes_a365/plugin/README.md`](src/hermes_a365/plugin/README.md)). It
serves Bot Framework traffic at `/api/messages` on that port root — strip
profile path prefixes at any public reverse proxy. Session keys are host- or
profile-aware. Unsupported profiled schedulers surface `unsupported_multiplex`
(recovery: `gateway.standalone: true` on that profile, restart, rerun with
`--profile`). Health checks and inbound auth alone do **not** prove turn
delivery or cross-profile isolation.

Operator tooling pins and the full matrix table are under [Install](#install).

## What works today

Lift of the per-surface matrix from
[`references/m365-surface-coverage.md`](references/m365-surface-coverage.md).
Legend: ✅ shipped + validated · 🟡 shipped, validation deferred ·
🔵 sibling-plugin lane · 🔴 out of scope · ⚪ non-surface.

| Surface | Best Hermes-stack path | Hermes-A365 coverage |
|---|---|---|
| **Teams 1:1 chat with M365 agentic identity** | Hermes-A365 Path A | ✅ round-8 E2E + streaming 2026-05-11 |
| Teams 1:1 chat (generic chat bot, no M365 identity) | Sibling Teams adapter | 🔵 use sibling |
| Teams group chat / channel / meetings | Sibling Teams adapter | 🔵 use sibling |
| Teams file attachments (image, PDF, DOCX, …) | Sibling Teams adapter (PR #13767) | 🔵 classic group/channel/meeting attachments stay on the sibling adapter; Hermes-A365 handles **Teams personal 1:1** `fileConsent/invoke` on **Path A**, and on Path B only in a personal Teams chat (Copilot Chat / group / channel file sends fall back to text) |
| **M365 Copilot Chat (standalone)** | Hermes-A365 Path B | ✅ GA since v0.6.0; provisioned via `bot-service` |
| Word / Excel / PowerPoint Copilot side-panels (Hermes as Copilot agent) | Hermes-A365 Path B | ✅ same Custom Engine Agent registration |
| Outlook — Copilot Chat side-panel inside Outlook | Hermes-A365 Path B | ✅ same |
| Microsoft Search invocation | Hermes-A365 Path B | 🟡 Path B GA; search invokes are not handled in this release (see [`docs/SURFACE.md`](docs/SURFACE.md)) |
| Outlook compose-action (`task/fetch` / `task/submit`) | Path B (Copilot fabric) or sibling adapter | 🟡 / 🔵 |
| Teams compose extensions (`composeExtension/*`) | Sibling Teams adapter | 🔵 use sibling |
| Cron / proactive sends on M365 surfaces (Path A) | Hermes-A365 | ✅ shipped in v0.5.0 / v0.5.1 (slices 19x-a..e, #4 closed); Hermes default **cron preflight** blocks agent-turn cron to `agent365` until [#404](https://github.com/Satscryption/Hermes-A365/issues/404) lands (`cron.preflight: false` or script-only cron today) |
| Word / Excel / PowerPoint as declarative Copilot agents | Separate skill | 🔴 different runtime |
| Office Add-ins / Loop / OneNote | Separate skills | 🔴 different SDKs |
| Web chat / Direct Line / SharePoint Embedded | Separate Direct Line skill | 🔴 bypasses M365 |
| Slack / Telegram / WhatsApp / etc. | Use Hermes' respective platform adapters | 🔵 use the dedicated adapter |

## Known limitations

This release ships both paths GA: Path A (AI Teammate) and Path B
(Copilot Chat via the `bot-service` wrapper family). The items below
are documented limits and known issues for this release, not regressions.

- **Busy sessions (gateway plugin).** Single-turn and strictly sequential
  turns keep their normal reply origin. A queued recursive follow-up while a
  session is busy may lack a fresh origin binding, and concurrent messages
  from different origins can lack isolation during pending-message merging.
  Do not rely on cross-origin guarantees in shared-origin workflows. See the
  [Rule 9 caveat](src/hermes_a365/plugin/README.md#busy-session-caveat-hermes-plugin-catalog-rule-9)
  and [#414](https://github.com/Satscryption/Hermes-A365/issues/414).
- **Path B (Copilot Chat) requires Azure + a separate Entra app.** The
  Custom Engine Agent surfaces in Copilot Chat via an Azure Bot Service
  registration, provisioned with `hermes a365 bot-service create
  --apply`. It needs a **separate non-agentic Entra app**
  (`A365_BF_APP_ID` / `A365_BF_CLIENT_SECRET`) for Bot Framework S2S —
  the blueprint/agentic app can't mint BF tokens (`AADSTS82001`). This
  is a setup requirement, not a gap: Path B is GA and live-validated
  since v0.6.0. See the §11 runbook in
  [`references/live-tenant-test.md`](references/live-tenant-test.md).
- **Invoke activities (Path B).** The frozen invoke wire names this release
  handles are listed in [`docs/SURFACE.md`](docs/SURFACE.md) under **Invoke wire
  names** (`task/fetch`, `handoff/action`, `message/fetchTask`,
  `message/submitAction`). **Teams personal 1:1** `fileConsent/invoke` is a
  separate adapter handler (not a `docs/SURFACE.md` registry name): Path A
  (validated Teams 1:1), and Path B only when that registration is used in a
  personal Teams chat; Copilot Chat / group / channel file sends fall back to
  text. Classic Teams file attachments in group chat or channels remain the
  sibling Teams adapter lane.
  Microsoft Search invocation, Outlook compose-action submit
  (`task/submit`) and OAuth sign-in invokes for tools inside Copilot
  Chat have no handler. Teams compose-extension invokes
  (`composeExtension/*`) are sibling-plugin lane, not Hermes-A365's.
- **Plaintext on-disk secret on macOS / Linux.** DPAPI is Windows-only;
  on macOS / Linux the GA CLI writes the agent blueprint client secret
  to `a365.generated.config.json` in plaintext. See [Security
  model](#security-model). A keychain option is described under [Secrets
  at rest](#secrets-at-rest).
- **macOS 26 device-code prompt volume.** On macOS 26.x the GA `a365`
  CLI falls back to device-code per Entra-side mutation, so `register
  --apply --m365` hits ~10–12 prompts instead of 1–2. Documented in
  `references/live-tenant-test.md` §3.
- **AI Teammate-flow `agentRegistry` entries cannot be deleted by
  operators** (only "blocked" via the M365 Admin Centre). Microsoft
  platform limitation, not a wrapper bug.
- **Working text in Copilot app replies.** Since v0.9.9, short working
  remarks that the agent sends before or between tool calls are left out
  of the start of the final reply. Two cases are not covered. First, a
  remark the agent sends as part of the answer, for example as a reply
  or an editable answer message, is treated as answer text and stays in
  the final reply. Second, a single message that mixes a working remark
  with the answer is delivered as written, because the adapter has no
  reliable way to tell where the remark ends and the answer begins.
  Hermes does not guess in either case, so genuine answer text sent
  before a tool call is never dropped. A later release may let the agent
  mark exactly which text is the answer. Tracked in
  [#383](../../issues/383).
- **First reply in a new Copilot Chat conversation (Copilot app).** In
  Microsoft 365 Copilot Chat on the web, the first reply in a brand-new
  conversation is sometimes not shown live, even though the agent sent
  the reply. The reply may appear later or after the conversation is
  reopened. Later replies in the same conversation were not affected in
  our testing. Default delivery is unchanged. Tracked in
  [#290](../../issues/290).
- **Combined dashboard and bridge install (#220).** Four cases matter for
  Hermes Agent **v1.1.1** (Python 3.14); full resolver evidence is in
  [`references/hermes-runtime-compatibility.md`](references/hermes-runtime-compatibility.md):
  **(a)** Hermes **core only** plus `hermes-a365[bridge]` resolves without
  overrides (for example `fastapi==0.168.5` on v1.1.1).
  **(b)** The plugin catalog base pin `hermes-agent[all]` together with
  `hermes-a365==1.0.1` **without** `[bridge]` is compatible: upstream
  `[web]`/`[all]` pins `fastapi==0.133.1`, which does not conflict with the
  catalog pin that omits bridge extras.
  **(c)** `hermes-agent[web]` or `[all]` together with `hermes-a365[bridge]`
  **without** an override stays unsatisfiable: upstream pins
  `fastapi==0.133.1` while bridge requires `fastapi>=0.141.1`.
  **(d)** Joint dashboard + bridge installs must use **`uv pip install
  --override overrides.txt`** with an **editable** Hermes checkout (`-e`);
  `pip install -r overrides.txt` cannot replace upstream exact pins and fails
  with `ResolutionImpossible`. **Any** Hermes Agent **v1.1.1** git checkout
  (core, bridge, `[web]`, `[all]`, etc.) must be installed editable (`-e`);
  non-editable wheels or `git+https` installs fail with
  `RuntimeError: Building wheels or sdists for hermes-agent is not supported.`
  Live concurrent `hermes gateway run`
  and `hermes dashboard` on one resolver outcome remains open under
  [#220](../../issues/220).
- **Sender allowlist on Path B.** Path B activities carry the sender's
  Entra object ID, so list object IDs (`hermes-a365 allowlist resolve`
  prints them). Details are under [Operator setup](#operator-setup).
  Known limits:
  - *Literal UPN/email matching.* A UPN or email entry in
    `A365_ALLOWED_USERS` that is not resolved to an object ID stays in the
    list and can still match the activity's `userPrincipalName` or `email`
    field. This is the current behaviour, including when the activity also
    carries a different `aadObjectId`.
  - *Runtime lookup is by UPN only.* An email that is not the UPN is not
    resolved to an object ID at runtime; `allowlist resolve` also tries
    `mail`.
  - *Persisted sender fields.* The saved conversation reference keeps the
    inbound `from` fields, which can include `userPrincipalName` or
    `email`, in the per-agent `conversations.json`.
  - *Session keys.* In group and channel chats with per-user sessions (the
    adapter default) the session key can contain the sender's identifier.
    Hermes-A365 logs a digest of the key in its warnings; how Hermes core
    composes the key is not covered by this package's tests.
  - *Warning wording.* The resolver summary line says unresolved entries
    `match no Path B sender`, the Path B startup warning says they `match
    nobody on Path B`, and the setup wizard says they `match no Path B sender
    by object ID`. That wording refers to matching by object ID and is
    unchanged in this release; the literal-match behaviour above still
    applies.
  - *Retry after a failed lookup.* A failed runtime lookup resolves no
    object ID for that entry until a retry succeeds. Retries run only
    during qualifying inbound traffic, 60 s after the failure, or 300 s
    after it when Graph answers 400, 401, 403 or 404. A 429 or 503 halts
    the lookup pass and backs off for a numeric-seconds Retry-After between
    60 s and 3600 s, or 60 s without one.
- **Deferred beyond 1.0.** Making the pluggable secrets provider the primary
  store (the two-tier read and the keychain provider ship; see [Secrets at
  rest](#secrets-at-rest)), the activity-bridge library split
  ([#20](../../issues/20)), Work IQ V2 invoke amplifiers
  ([#21](../../issues/21)) and user-delegated OBO on Path B
  ([#174](../../issues/174)) are deferred until there is concrete operator
  demand. User-delegated OBO is out of scope for 1.0.
- **Teams Stop control and streaming time limit.** Teams 1:1 does not offer
  a Stop control on streamed replies; the Microsoft 365 Copilot app may show
  Stop, but it is client-side only and does not signal the agent. Copilot
  Chat streams must finish within ten minutes. See
  [`references/activity-protocol-shapes.md`](references/activity-protocol-shapes.md)
  for details.

Three issues filed upstream during the validation walkthroughs:
[microsoft/Agent365-devTools#402](https://github.com/microsoft/Agent365-devTools/issues/402)
(cosmetic logging — fixed in 1.1.174),
[microsoft/Agent365-devTools#408](https://github.com/microsoft/Agent365-devTools/issues/408)
(`agentBlueprintClientSecret` null-on-disk regression — wrapper-side
detection and `--auto-recover-secret` are part of the wrapper), and
[NousResearch/hermes-agent#20133](https://github.com/NousResearch/hermes-agent/issues/20133)
(upstream skill-contribution check-in).

## Security model

**The agent blueprint client secret is the most sensitive artefact
this skill handles.** Where it lives + how to keep it that way:

- **Windows operators**: `a365 setup blueprint` writes the secret
  to `a365.generated.config.json` and protects it via DPAPI. The
  `agentBlueprintClientSecretProtected` flag in the file is `true`.
- **macOS / Linux operators**: DPAPI is Windows-only. The GA CLI
  writes the secret in plaintext (`agentBlueprintClientSecretProtected:
  false`). The wrapper tightens the file mode to `0600` after
  `register --apply`. To move a secret out of plaintext, store it in the
  OS keychain yourself. On macOS, the `security` CLI can only accept a new
  password through argv, so writes require the explicit
  `HERMES_A365_ALLOW_INSECURE_MACOS_KEYCHAIN_CLI=1` opt-in; reads and runtime
  miss-fill remain available without it. Run
  `python -m hermes_a365.keychain store --tenant <id> --app-id <id>` —
  and remove it from the plaintext file; the runtime then resolves it
  through the secrets provider (#19). Nothing mirrors secrets into the
  keychain automatically: the plaintext source always wins where it is
  present, so a rotated secret can never be shadowed by a stale keychain
  entry. See "Secrets at rest" below.
- **Source control**: the `.gitignore` blocks `a365.config.json*`,
  `*.generated.config.json*`, `a365.config.backup-*.json`, and
  `a365.generated.config.backup-*.json` (and any operator-suffixed
  variants like `…json.r5-cleared`). Don't override these.
- **Per-agent `.env` at `~/.hermes/agents/<slug>/.env`** never carries
  the *blueprint* secret — only tenant id, app id, and runtime metadata.
  Source it into the gateway shell + export
  `A365_BLUEPRINT_CLIENT_SECRET` separately (see
  [Operator setup](#operator-setup)). It **does** carry
  `A365_BF_CLIENT_SECRET` when a Path B identity is configured
  (`instance create` propagates it from the operator `.env`), so it is a
  plaintext secret file on Path B deployments — mode `0600`, and a
  candidate for keychain storage per "Secrets at rest".
- **`microsoft/Agent365-devTools#408`** — the GA CLI sometimes drops
  the secret entirely (writes `agentBlueprintClientSecret: null` to
  disk despite reporting success). `register --apply --auto-recover-secret`
  detects this and runs `az ad app credential reset --append` to mint
  a fresh secret in-place. Use the flag whenever you're not on Windows.
- **`setup permissions` clobbers the blueprint secret (D24).** After
  `a365 setup blueprint`, copy `agentBlueprintClientSecret` into
  `A365_BLUEPRINT_CLIENT_SECRET` in the profile `~/.hermes/.env` **before**
  `setup permissions mcp` / `bot` — the **gateway plugin** resolves Path A
  from that file (not from keychain alone). Those permission steps rewrite
  `a365.generated.config.json` and drop the field the blueprint step wrote.
  Keychain storage is an alternative for **`activity-bridge serve`** via the
  secrets provider; it does not replace the profile `.env` for `hermes gateway
  run`.

### Secrets at rest

Both client secrets — `A365_BLUEPRINT_CLIENT_SECRET` (Path A) and
`A365_BF_CLIENT_SECRET` (Path B, #36) — resolve through a pluggable
provider (`hermes_a365.secrets_provider`, #19). Every read is two-tier:
**the plaintext source for that site, then the provider.** Which plaintext
source applies differs per runtime and identity — it is *not* one flat
list:

| Runtime | Identity | Plaintext tier (checked first) |
|---|---|---|
| Gateway plugin | Path A blueprint | profile-scoped `A365_BLUEPRINT_CLIENT_SECRET` → platform `extra` → `a365.generated.config.json` |
| Gateway plugin | Path B BF | profile-scoped `A365_BF_CLIENT_SECRET` → platform `extra` |
| `activity-bridge serve` | Path A blueprint | `a365.generated.config.json` only (never env) |
| `activity-bridge serve` | Path B BF | per-agent `~/.hermes/agents/<slug>/.env` only |

`activity-bridge verify` uses the same two-tier resolution as `serve`, so
the preflight agrees with what the runtime will actually use. It reports a
value-free source/reachability result for both the Path A blueprint secret
and the optional Path B BF secret.

In single-profile mode, "profile-scoped" in rows 1–2 means the gateway
process environment. `hermes gateway run` sources your operator
`~/.hermes/.env`, and the documented Path B start sequence may also source
`~/.hermes/agents/<slug>/.env`; an `export` in the launching shell therefore
participates too. With Hermes multiplexing enabled, the adapter instead uses
the active profile's secret scope and active `HERMES_HOME`; process-global
values from another/default profile are deliberately ignored. On **`serve`**
the operator `~/.hermes/.env` is not a runtime source; there it only feeds
provisioning (`instance create` copies the BF secret from it into the
per-agent `.env`, which `serve` then reads directly).

**The plaintext tier always wins; the provider fills only a miss.** That
ordering is deliberate: it means enabling the provider cannot change which
credential a running deployment uses, and a secret freshly rotated into
the generated config by `register --apply` can never be shadowed by a
stale keychain entry.

To keep a secret out of plaintext:

```bash
# macOS only: acknowledge that `security add-generic-password` carries the
# new value in child-process argv. Linux uses stdin and needs no opt-in.
export HERMES_A365_ALLOW_INSECURE_MACOS_KEYCHAIN_CLI=1
python -m hermes_a365.keychain store --tenant <tenant-id> --app-id <app-id>
```

then clear the plaintext tier for your runtime and identity, per the table
above. **The rule is what matters, not the list: the provider is consulted
only when the plaintext tier is empty, so any surviving copy in a source
active for the selected runtime and multiplex mode keeps winning silently.**
The usual places, which is not a guarantee of completeness:

| Where | Applies to |
|---|---|
| `agentBlueprintClientSecret` in `a365.generated.config.json` | Both runtimes, Path A |
| `A365_BF_CLIENT_SECRET` in `~/.hermes/agents/<slug>/.env` | `serve`; also a single-profile **gateway** when the documented start sequence sources this file |
| `A365_BLUEPRINT_CLIENT_SECRET` / `A365_BF_CLIENT_SECRET` in the active profile's `.env` | Gateway; multiplex mode isolates this to the active `HERMES_HOME` |
| `extra.blueprint_client_secret` / `extra.bf_client_secret` under `gateway.platforms.agent365` in `~/.hermes/config.yaml` | Gateway — easy to miss |
| Any `export` in your shell rc, launch script, or service unit | Single-profile gateway only; multiplex mode ignores process-global credentials |

For **`serve`**, you can check rather than trust this list:
`hermes a365 activity-bridge verify` reports which tier answered for Path A
(`secret loaded from provider: os-keychain` vs `from generated config`) and
Path B (`agent .env` vs provider). If it does not say the provider, a plaintext
copy is still winning somewhere. The gateway has no equivalent source report,
so use the table for that runtime.

Two caveats. `hermes a365 instance create --apply` **re-writes**
`A365_BF_CLIENT_SECRET` into the per-agent `.env` from your operator
`~/.hermes/.env`, so clearing only the per-agent copy is undone the next time
you run it. Clear the operator copy and the problem goes away for good: the
key is one `instance create` manages, so with no source value it stops
emitting the line entirely rather than preserving the old one. And removing a value
stops it being *resolved*, not *recoverable*: it may survive in shell
history, editor and `.env` backups, and — if `a365.generated.config.json`
was copied rather than symlinked to its XDG location — in that second copy.
Treat a secret that has been in plaintext as exposed, and rotate it with
`register --apply` if that matters to you.

The runtime then resolves it from the keychain on the next start. Put the
line back to return to the plaintext tier. An unavailable keychain (no
`security`/`secret-tool`, unsupported platform) is treated as a miss, not
an error — Path-A-only operators with no Path B identity are unaffected.
When a Path B app id is configured, its client secret is now required at
startup; a half-configured identity fails before the first Microsoft request.
Generated config, active-profile `.env`, and per-agent `.env` files must be mode `0600`. This is
enforced even when their final parsed value is empty, so duplicate keys cannot
hide an earlier plaintext secret in a group/world-readable file.

When Hermes multiplexing is active (`gateway.multiplex_profiles: true`),
gateway credential reads follow Hermes' active profile secret scope. A
secondary profile cannot borrow the default profile's `A365_*` values, and its
conversation, bridge-log, PID, and media paths resolve under that profile's
`HERMES_HOME`. An otherwise unspecified generated config defaults under that
active profile home rather than the process working directory; an explicit
profile-scoped `A365_GENERATED_CONFIG_PATH` or `extra.generated_config_path`
still wins. A single-profile gateway leaves `gateway.multiplex_profiles`
unset; credential reads follow the gateway process environment as documented
above.

Note this section is the one place that asks you to leave
`agentBlueprintClientSecret` null. Elsewhere this README treats a null there
as the Microsoft#408 regression and tells you to pass
`--auto-recover-secret`; that advice is for operators who have *not* moved
the secret to rest. `hermes gateway setup --platform agent365` distinguishes
the two by consulting the provider before reporting #408.

Embedding applications can register a different backend
(Vault / AWS Secrets Manager / Azure Key Vault / 1Password) with
`secrets_provider.set_default_provider(...)`; the interface is
`resolve(tenant, app_id) -> str | None` plus a `name: str` used in log and
diagnostic lines (omit it and the class name is used instead). Making the provider the
*primary* store — routing rotation and the setup wizard's writes through
it — is deferred to post-1.0 enhancement scope.

### Inbound webhook accepted residuals (#86)

These are deliberate limits of the Bot Framework / A365 connector
authentication model and the in-process dedupe cache. They do **not**
block a 1.0 security claim once recorded here (see
[#206](https://github.com/Satscryption/Hermes-A365/issues/206)).

**M3 — body-derived dedupe pre-seed (F5).** Microsoft does not sign a
per-delivery or per-sender nonce on connector→bot or A365 inbound JWTs
(`jti` / `uti` name a token issuance, not an activity). A caller who can
present a bearer this process will verify can POST the victim's unsigned
activity body first; a later genuine delivery with the same
`tenant_id|validated_path|from|recipient.id|conversation.id|activity.id|type`
key is answered with `{"status":"duplicate"}` for the idempotency TTL
(default 3600s). **Impact:** availability only (suppressed delivery, not
forged identity). **Prerequisites:** a valid platform/connector bearer for
this blueprint and tenant, plus the victim's channel-assigned activity id
and the other body fields in the key.

**Per-process dedupe (F7).** Idempotency state lives on the `serve` app or
gateway adapter instance. `activity-bridge serve` starts a single uvicorn
process; a restart or a second worker treats a retry inside the TTL as new.
Multiplex mode gives each profile its own adapter cache, not a shared store.

## What is A365?

[**Microsoft Agent 365**](https://learn.microsoft.com/en-us/microsoft-agent-365/developer/)
is a governance / identity / observability control plane for AI agents
that GA'd 2026-05-01. It is **not** an agent framework — it bolts on top
of whichever agent stack you use (Microsoft Agent Framework, Microsoft
365 Agents SDK, OpenAI Agents SDK, OpenClaw, Claude Code SDK, etc.) and
adds (platform capabilities — not all are implemented in this package):

- Entra-backed agent identity and tenant licensing for agentic users
- Per-user Agent 365 governance (`AGENT_365` at $15/user/mo, included in Microsoft 365 E7)
- Agent blueprints, registered via `a365 setup blueprint`
- Microsoft platform Work IQ / MCP-mediated M365 data access (unwired here — [#21](../../issues/21))
- Bot Framework Activity protocol for messaging + Adaptive Card invokes
- Teams / Outlook / Microsoft 365 Copilot channel adapters

`hermes-a365` is the Hermes-side **package** — registrar CLI, activity
bridge, and `agent365` gateway plugin — that implements Agent 365
registration and Bot Framework messaging for Hermes operators. It does not
implement Work IQ V2 tool-token bootstrap, delegated Microsoft Search invoke
routing, or Copilot user-delegated OBO ([#174](../../issues/174)).

## Repo split

This repo ships the **`hermes-a365` PyPI package** — references, scripts,
templates, the activity bridge, and the Hermes gateway `agent365` plugin —
plus [`SKILL.md`](SKILL.md) for upstream optional-skill contribution.
[`src/hermes_a365/plugin/plugin.yaml`](src/hermes_a365/plugin/plugin.yaml)
and the plugin README are the Hermes Plugin Catalog artefacts; catalog
manifest preparation is tracked in [#317](../../issues/317) (an earlier
harness submission remains historical context in the commit log). Upstream
skill path:
`hermes-agent/optional-skills/cloud-platforms/hermes-a365/SKILL.md`, pulling
these artefacts in at contribution time. The original v0.1 design draft is
archived at
[`docs/historical/SPEC-v0.1-draft.md`](docs/historical/SPEC-v0.1-draft.md).

## Repo layout

```
.
├── README.md                # This file (current spec — what ships, how to run it)
├── CHANGELOG.md             # Per-tag highlights + known limitations
├── SKILL.md                 # Validator-compliant upstream optional-skill draft
├── LICENSE                  # MIT
├── pyproject.toml           # Python 3.11+ (Hermes gateway runtime: 3.14); uv-managed; optional [bridge] extras
├── a365.config.json.example # Seed copy for new tenant setup
├── docs/
│   ├── historical/          # Archived design drafts (e.g. SPEC-v0.1-draft.md)
│   └── submissions/         # Archived drafts of upstream issues we've filed
├── references/              # Dated snapshots + operator runbooks
│   ├── a365-cli-reference.md
│   ├── activity-protocol-shapes.md
│   ├── entra-blueprint-properties.md
│   ├── error-codes.md
│   ├── exposing-the-bot-endpoint.md # Tunnel/reverse-proxy options (non-prescriptive)
│   ├── license-cost-table.md
│   ├── live-tenant-test.md          # End-to-end runbook (operator-side)
│   ├── releasing.md                 # PyPI + GitHub Release operator flow
│   ├── m365-surface-coverage.md     # Surface matrix per slice 19t
│   ├── opentelemetry-config.md
│   ├── README.md                    # Index
│   └── webhook-contract.md          # Bridge → responder JSON contract
├── scripts/
│   └── release_integrity.py         # Tag/version/changelog preflight (#98)
├── src/hermes_a365/         # The installed package
│   ├── __init__.py
│   ├── _common.py               # parse_env, slugify, safe_run, jinja_env, deep_diff
│   ├── a365_config.py           # a365.config.json round-trip
│   ├── activity_bridge.py       # verify + serve + update-endpoint (standalone)
│   ├── cleanup.py
│   ├── cli.py                   # `hermes-a365 <verb>` console entry point
│   ├── consent.py
│   ├── doctor.py
│   ├── emit_card.py
│   ├── hermes_responder.py      # Reference responder (slice 19c)
│   ├── instance_create.py
│   ├── keychain.py              # OS-keychain wrapper (macOS + Linux)
│   ├── license.py
│   ├── mutator.py               # Line-streamed subprocess driver + AADSTS handling
│   ├── publish.py
│   ├── reconcile_app.py
│   ├── reconcile_blueprint.py
│   ├── register.py
│   ├── render_instance_env.py
│   ├── status.py
│   ├── plugin/                  # Hermes gateway platform plugin
│   │   ├── plugin.yaml              # Manifest (loader globs lowercase)
│   │   ├── __init__.py              # register(ctx): platform + CLI subcommand
│   │   ├── adapter.py               # Agent365Adapter(BasePlatformAdapter)
│   │   ├── cli.py                   # `hermes a365 <verb>` argparse tree
│   │   ├── conversations.py         # ConversationRef + ConversationRegistry
│   │   └── README.md
│   └── _data/                   # Packaged Jinja templates (importlib.resources)
│       └── templates/
│           ├── blueprint.json.j2
│           ├── consent-url.txt.j2
│           ├── instance.env.j2
│           └── adaptive-cards/      # greeting / confirmation / error
└── tests/                   # pytest suite (ruff clean)
    ├── conftest.py
    ├── golden/
    └── test_*.py
```

## Install

**v1 support matrix:** supported Python versions, host OSes (macOS and
Linux; Windows is explicitly unsupported for end-to-end flows), Hermes
gateway floors, and Microsoft tooling pins are documented in
[`references/v1-compatibility-matrix.md`](references/v1-compatibility-matrix.md).

From 1.0.0, versions follow SemVer 2.0.0 for the public surface frozen in docs/SURFACE.md. A 1.x release does not remove or retarget a frozen CLI verb, flag, exit code, public env key, HTTP route, or sidecar shape. 1.x keeps the sidecar migration promise in docs/SURFACE.md and does not widen it. Breaking changes are major-only. Security fixes after 1.0 follow SECURITY.md: the latest 1.x minor only.

`hermes-a365` ships as a PyPI package. There are two install paths,
depending on what you want:

**Standalone CLI** — for operators who just need to drive `register` /
`cleanup` / `doctor` / `status` / `activity-bridge serve` outside a
Hermes harness:

```bash
pipx install 'hermes-a365[bridge]'   # `bridge` extras only needed for `activity-bridge serve`
hermes-a365 doctor --human
```

**Gateway plugin** — installs the package into the Hermes venv so the
plugin loader auto-discovers `agent365` via the
`hermes_agent.plugins` entry point. No `~/.hermes/plugins/agent365/`
directory required:

0.9.0+ ships against Hermes' Python 3.14 runtime. This package still requires
`pyjwt[crypto]>=2.15.0` and does not lower that floor. Hermes tags **>= v0.22.3**
(including **v0.22.5**, recommended) pin `PyJWT[crypto]==2.15.1` on Python 3.14
([NousResearch/hermes-agent#134394](https://github.com/NousResearch/hermes-agent/issues/134394)).
Older supported Hermes refs (through **v0.22.2** and the v1 matrix floors) still
pin `2.13.0`. PyPI **`hermes-agent` has no 0.22.x or 0.23.x release** (latest is
`0.19.0`, which pins `PyJWT[crypto]==2.13.0` and
`cryptography==46.0.7`). Install Hermes from the git tag or the Hermes
installer / `hermes update`, not `pip install hermes-agent==0.22.5`.
Re-checked 8 December 2026: Hermes Agent **v1.0.0** (previously **v0.23.6**,
3 December) still pins `fastapi==0.133.1` in `hermes-agent[web]` (and
`[all]`), below our `fastapi>=0.141.1` floor. **v1.1.1** (December 2026) keeps
the same `web` / `[all]` pin; use `uv pip install --override overrides.txt`
with an editable Hermes checkout when you need the dashboard and
`hermes-a365[bridge]` together — refs
[#220](https://github.com/Satscryption/Hermes-A365/issues/220) and
[#148](https://github.com/Satscryption/Hermes-A365/issues/148).

**Hermes >= v0.22.3**, core only (no `[web]` / `[all]`), after Hermes is on the
machine:

```bash
uv pip install 'hermes-a365[bridge]'
hermes plugins list                # `agent365` should appear with source=entrypoint
```

**Older Hermes**, or any install that includes `hermes-agent[web]` / `[all]`,
use `overrides.txt` (PyJWT for Hermes < v0.22.3; FastAPI for the web extra; the
PyJWT line is harmless on v0.22.3+):

```text
pyjwt[crypto]>=2.15.0
fastapi>=0.143
```

```bash
uv pip install --override overrides.txt 'hermes-a365[bridge]'
```

Point install commands at the Hermes environment when it is not already
selected, for example
`uv pip install --python ~/.hermes/hermes-agent/venv/bin/python --override overrides.txt 'hermes-a365[bridge]'`.
Details: [`references/hermes-runtime-compatibility.md`](references/hermes-runtime-compatibility.md).

**Local development** (from a checkout):

```bash
git clone https://github.com/satscryption/Hermes-A365.git
cd Hermes-A365
uv sync --all-extras
uv run pytest
```

Once Hermes is on your machine ([`NousResearch/hermes-agent`](https://github.com/NousResearch/hermes-agent))
and the plugin install above is done, the [Operator setup](#operator-setup)
section below covers the two remaining manual config edits.

To move an existing install to a newer release, see [Upgrade and semver policy](#upgrade-and-semver-policy).

## Quick start

The canonical end-to-end walkthrough is
[`references/live-tenant-test.md`](references/live-tenant-test.md). A shorter Path A (AI Teammate) guide is [`docs/quickstart-path-a.md`](docs/quickstart-path-a.md). The Path B (Custom Engine Agent / Copilot Chat) guide is [`docs/quickstart-path-b.md`](docs/quickstart-path-b.md). At a
glance, against an **Agents > Overview > Try now** / **Billing > Licenses**-enrolled M365 tenant where you hold
Global Admin: check the Path A template in MAC; standalone
`AGENT_365` trial seats alone cannot enable **Add instance**.

> **Budget time before you start.** On macOS 26.x the GA `a365` CLI
> falls back to device-code per Entra mutation, so `register --apply
> --m365` typically hits **10–12 device-code prompts** in a row (each
> on a fresh tab) before it returns. On Linux / Windows the prompt
> count is 1–2. If you can run the apply path from Linux, do.

```bash
# 0. Seed the per-tenant config from the example. The wrapper auto-fills
#    most fields at apply time; the example documents the shape.
cp a365.config.json.example a365.config.json

# 1. Pre-deploy diagnostic
hermes a365 doctor --human                                # exit 0/1/2

# 2. Estimate per-user GA costs offline. Check Frontier capacity separately.
hermes a365 license --users 12 --agents 3 --plan E5

# 3. Register the blueprint + MCP/Bot permissions.
#    --tenant-id (or A365_TENANT_ID) is required; az account show is only
#    checked against that pin. --m365 is forwarded to setup blueprint and
#    does not register the messaging endpoint — step 8 does that.
#    --auto-recover-secret patches the GA CLI's macOS / Linux secret-null
#    regression (Microsoft#408) in place.
hermes a365 register --agent-name "Inbox Helper" \
    --tenant-id "<tenant-guid>" \
    --m365 --apply --auto-recover-secret

# 3b. Before consent or instance create, put nonempty A365_TENANT_ID and
#     A365_APP_ID (agentBlueprintId from a365.generated.config.json) in
#     ~/.hermes/.env (chmod 600). register does not write the parent file.
#     echo "A365_TENANT_ID=<tenant-guid>" >> ~/.hermes/.env
#     echo "A365_APP_ID=<agentBlueprintId>" >> ~/.hermes/.env
#     chmod 600 ~/.hermes/.env

# 4. (Verify admin consent — usually granted automatically by setup blueprint;
#     poll explicitly if `register` reported a deferred consent step)
hermes a365 consent "Inbox Helper" --no-open

# 5. Per-agent runtime config (writes ~/.hermes/agents/<slug>/.env)
hermes a365 instance create inbox-helper \
    --owner sadiq@contoso.com --owner-aad-id <oid> --apply

# 6. Package the manifest zip for admin-centre upload.
#    --aiteammate alone:  AI Teammate manifest (Teams 1:1 "Built for your org");
#                         upload at M365 Admin Centre, then select Add instance
#                         to create/bind the agentic Entra user.
#    --copilot-chat alone: Custom Engine Agent manifest (M365 Copilot Chat
#                         agents picker); upload at Microsoft Admin Centre → Agents → Upload custom agent.
#    --aiteammate --copilot-chat: both zips side-by-side (Copilot Chat zip
#                         lands at <original>.copilot-chat.zip).
hermes a365 publish --agent-name "Inbox Helper" --aiteammate --apply

# 7. Operator: in M365 Admin Centre → Agents → All agents → Upload
#    custom agent, upload the zip emitted by step 6, then confirm Frontier
#    capacity and select Add instance for the AI Teammate.
#    (For --copilot-chat zips, upload at Microsoft Admin Centre →
#     Agents → Upload custom agent.)

# 8. Re-point the messaging endpoint at whatever public HTTPS URL
#    fronts your local port 3978. The skill is tunnel-agnostic —
#    cloudflared / devtunnels / ngrok / Azure App Service / custom
#    reverse-proxy all work. See references/exposing-the-bot-endpoint.md.
hermes a365 activity-bridge update-endpoint \
    --agent-name "Inbox Helper" \
    --url https://<your-public-host>/api/messages --apply

# 9a. Standalone bridge (debug / no Hermes harness involved)
HERMES_BRIDGE_WEBHOOK=https://my-responder/respond \
    hermes a365 activity-bridge serve --slug inbox-helper

# 9b. Hermes plugin path (production: agent loop runs in the gateway)
hermes gateway run --profile inbox-helper

# 10. Status sanity (any time)
hermes a365 status inbox-helper --human

# 11. Tear down
# First run without --apply and copy the exact Bot Service ARM id shown as
# "confirm target". Legacy schema-v1 sidecars also require
# --confirm-legacy-binding "Inbox Helper".
hermes a365 cleanup --agent-name "Inbox Helper" \
    --slug inbox-helper --apply --confirm "Inbox Helper" \
    --confirm-bot-target "/subscriptions/<sub>/resourceGroups/<rg>/providers/Microsoft.BotService/botServices/<bot>"
```

> **Running the CLI standalone.** Every `hermes a365 <verb>` mirrors
> `hermes-a365 <verb>` exactly — same flags, same behaviour. The
> `hermes-a365` script comes with `pipx install hermes-a365` and is
> handy when iterating without a configured Hermes harness.

### Quick start — Path B (Custom Engine Agent / Copilot Chat)

Operator entry: [`docs/quickstart-path-b.md`](docs/quickstart-path-b.md) — blueprint, separate BF identity, tunnel-first Bot Service, CEA publish, and MAC upload. Path B does **not** require Path A `publish --aiteammate` or admin-centre activation. The compressed bash below is a reminder only; canonical detail is the quickstart and
[`references/live-tenant-test.md`](references/live-tenant-test.md) §11
(CEA contract in §11.0).

```bash
# 1. Path B Entra app + BF secret in ~/.hermes/.env (portal or az).
hermes a365 instance create <slug> \
    --owner <email> --owner-aad-id <oid> --apply
#    (--apply required so A365_BF_* copy into ~/.hermes/agents/<slug>/.env)

# 2. Azure Bot Service bound to the BF app (not the blueprint app id).
hermes a365 bot-service create \
    --agent-name "Inbox Helper" \
    --resource-group hermes-a365-bots \
    --endpoint https://<tunnel-host>/api/messages \
    --appid <bf-app-id> \
    --apply

# 3. MCP Platform messaging endpoint (independent of register --m365).
#    Runs a365 setup blueprint --m365 --update-endpoint (consent/secret risk;
#    on "already exists" may cleanup blueprint --endpoint-only — see §11.0).
hermes a365 activity-bridge update-endpoint \
    --agent-name "Inbox Helper" \
    --tenant-id "<tenant-guid>" \
    --url https://<tunnel-host>/api/messages --apply

# 4. CEA zip — bots.botId MUST be the BF app id registered in step 2.
hermes a365 publish --agent-name "Inbox Helper" \
    --tenant-id "<tenant-guid>" \
    --copilot-chat --bot-id <bf-app-id> --apply
# Upload <cwd>/manifest/manifest.zip at MAC → Agents → Upload custom agent.
# Re-uploads: MAC → agent → Update in store (no assignment step).
# copilot-chat-publish.json (per tenant + profile via publish --profile or
# HERMES_PROFILE, matching gateway --profile) tracks manifest.id +
# lastAppVersion. No matching record → pass --app-version above MAC.
# Reserve --manifest-id auto for combined A+B; Path-B updates omit auto.

# 5. Gateway (see §9d.3 if --profile is refused: gateway.standalone: true)
hermes gateway run --profile inbox-helper
```

Skipping step 2 (`bot-service create`) while still passing
`--bot-id <bf-app-id>` registers a BF app id that was never provisioned in
Azure. Omitting `--bot-id` leaves `bots.botId` on the blueprint app and
surfaces **"Invalid bot"** in Teams (#117).

## Operator setup

After the gateway-plugin pip install above (`~/.hermes/hermes-agent/venv/bin/pip
install 'hermes-a365[bridge]'`), the plugin is auto-discovered via its
`hermes_agent.plugins` entry point. Run the setup wizard to wire the
platform into Hermes:

```bash
hermes gateway setup --platform agent365
```

The wizard (slice 19r in v0.2.0; hardened in v0.4.0 by 19r-bis +
19r-a-bis) prompts through the generated-config path, tenant id,
blueprint app id, slug, port, secret bootstrap, and allow-all
toggle. It patches `~/.hermes/.env` (env vars) and
`~/.hermes/config.yaml` (`plugins.enabled` +
`gateway.platforms.agent365` block) and is fully idempotent —
re-running detects existing values, offers update-vs-keep, and
surfaces drift (stale `A365_APP_ID`, orphan slugs, missing
`tenantId` / `clientAppId` in `~/a365.config.json`, unreachable
`generated_config_path`, **missing or wrong-target XDG symlink at
`~/.config/a365/a365.generated.config.json`**) with auto-fixers
where possible. The `config.yaml` write is skipped when the
agent365 stanza hasn't materially changed, keeping the file
git-reviewable across wizard re-runs.

After the wizard, source the profile `~/.hermes/.env` — that file is the
sender allowlist for both the gateway and `activity-bridge serve` — and
then the per-agent env for agent-scoped settings. Do not put a different
`A365_ALLOWED_USERS` or `A365_ALLOW_ALL_USERS` in the per-agent file.
Then start the gateway:

```bash
set -a
. ~/.hermes/.env
. ~/.hermes/agents/<slug>/.env
set +a
hermes gateway run
```

`hermes a365 status <slug>` should now show the `activity_bridge` row
as `ok`.

> **Hand-edit fallback.** If you need to script the setup non-interactively
> (CI seed scripts, configuration management), the resulting
> `~/.hermes/config.yaml` block is:
>
> ```yaml
> plugins:
>   enabled:
>     - agent365
> gateway:
>   platforms:
>     agent365:
>       enabled: true
>       extra:
>         slug: inbox-helper
>         port: 3978
>         host: 127.0.0.1
>         generated_config_path: /Users/<you>/a365.generated.config.json
> ```
>
> …paired with `A365_TENANT_ID`, `A365_APP_ID`, `A365_BLUEPRINT_CLIENT_SECRET`,
> and either `A365_ALLOW_ALL_USERS=true` (testing) or
> `A365_ALLOWED_USERS=<csv>` (production) in `~/.hermes/.env`. Optional
> `A365_ALLOW_CLIENT_BF_CHANNELS=true` opts into Direct Line / Web Chat /
> emulator traffic (default off). That profile
> file is the sender allowlist for both the gateway and `activity-bridge serve`.
> A silent process adopts that file, so `serve` does not need the allowlist
> exported when the keys are in `~/.hermes/.env`. A policy that exists only
> in the process environment is refused by both, whether or not the profile
> file exists. A disagreement between the file and the process is refused by
> both. A different value in `~/.hermes/agents/<slug>/.env` is
> refused at startup, including when the gateway has no slug and any agent
> directory states a different policy. If neither file sets a policy, both
> runtimes deny every end user. The profile file must be owner-only
> (`chmod 600`); a group- or world-readable file is refused without printing
> its contents. Path B senders are matched by Entra object ID (`aadObjectId`).
> Recommended (no Graph application permission): convert UPN/email entries
> once with your own `az login`: `printf '%s\n' <entries> |
> hermes-a365 allowlist resolve`, then paste the printed
> `A365_ALLOWED_USERS=` line.
> Optional runtime resolution: UPN/email entries left in `A365_ALLOWED_USERS`
> are resolved through Graph only when the app minting the Path B Graph token
> (`A365_BF_APP_ID` when set, else the blueprint) has User.Read.All
> (application, admin consent), the documented least-privileged permission
> for this lookup; without it they match no Path B sender by object ID.
> If the app was granted only User.ReadBasic.All (application), grant
> User.Read.All or use the offline `allowlist resolve` instead.
> Runtime resolution is a cache: each entry is looked up once per 3600 s after
> a success. A failed lookup resolves no object ID and becomes eligible for a
> retry 300 s later when Graph answers 400, 401, 403 or 404, or 60 s later for
> other failures. Eligible entries are retried only during qualifying inbound
> traffic, and an eligible entry may wait for a later pass. A 429 or 503 halts
> the pass: the throttled entry and the due entries it skipped share one backoff,
> set by a numeric-seconds Retry-After (at least 60 s, at most 3600 s) or 60 s
> without one, while entries already looked up in that pass keep their own retry
> times. Due entries are looked up least recently tried first. Path B keeps an expired id for at most 15 s after it expires
> while a refresh runs; Path A never does. The resolved object ID of a renamed
> or deleted user stops matching at the next refresh, and a UPN reassigned to
> someone else admits the new person. Object IDs do not follow reassignment. Resolved ids are
> checked next to `A365_ALLOWED_USERS`; the configured value is not
> changed, and edits to it need a restart. Runtime lookup is by UPN only, so
> an email that is not the UPN is not resolved to an object ID; `allowlist
> resolve` also tries `mail`. An unresolved UPN or email entry stays in the
> list and can still match the activity's `userPrincipalName` or `email`
> fields.
> Bot Framework `personal` /
> `groupChat` / `channel` values
> are normalized to Hermes `dm` / `group` / `channel`; JWT-authenticated
> lifecycle/control activities are acknowledged without pretending their
> Microsoft system identity is an end user. Teams Create-instance agents
> also need `A365_AGENT_IDENTITY_IDS` (comma-separated Entra agentIdentity
> app ids) or `extra.agent_identity_ids`; without it, outbound replies
> under those instance ids are refused.

## Upgrade and semver policy

This section is the operator procedure for moving an existing install to a newer release. The compatibility promise is the SemVer statement under [Install](#install) together with the sidecar and security-support text in [`docs/SURFACE.md`](docs/SURFACE.md). This section adds no deprecation period and no further promise.

Three version numbers are easy to confuse:

- **Package version** is `project.version` in `pyproject.toml`, also available as `hermes_a365.__version__`. SemVer applies to this number.
- **Manifest schema version** is the `manifestVersion` inside a publish zip. Path A (`publish --aiteammate`) forwards what the installed `a365` CLI emits; Path B (`publish --copilot-chat`) writes `1.27`. See [`references/manifest-schema-currency.md`](references/manifest-schema-currency.md).
- **Catalog app version** is the Teams app `version` inside that manifest. Microsoft Admin Center accepts an update of a Custom Engine Agent only when this value is strictly greater than the installed one, and Hermes records the last published value in `copilot-chat-publish.json`.

A sidecar `schemaVersion` is a separate number; see [Sidecars and migration gates](#sidecars-and-migration-gates).

### Before upgrading

1. Read the [CHANGELOG](CHANGELOG.md) sections between your installed version and the target version.
2. Record the installed package version, for example `python -c 'import hermes_a365; print(hermes_a365.__version__)'` in the environment that holds the package, and the slug and Hermes profile of each agent you run.
3. Stop the affected runtime: the Hermes gateway, or `activity-bridge serve` on the standalone path.
4. Copy the sidecars that exist for your setup, listed under [Sidecars and migration gates](#sidecars-and-migration-gates), to a location outside the directories they live in.

### Upgrade procedure

1. Upgrade in the same environment as the original install. Standalone CLI: `pipx upgrade hermes-a365`. Gateway plugin: repeat the install command from [Install](#install) with `--upgrade`, keeping `--override overrides.txt` and the Hermes interpreter path if you used them. A pipx copy and a Hermes-venv copy are separate installs, so upgrade the one you run; see the PATH note in [`references/live-tenant-test.md`](references/live-tenant-test.md).
2. Restart the runtime.
3. Run `hermes-a365 doctor --human` and `hermes a365 status [<slug>] --human`.
4. Send a message on the path you used before the upgrade (Teams 1:1 or Copilot Chat) and confirm that the reply arrives.

### Sidecars and migration gates

Within 1.x, Hermes-A365 reads every Hermes-owned sidecar written by any 1.x release and every 0.9.x shape listed in [`docs/SURFACE.md`](docs/SURFACE.md).

| Hermes-owned sidecar | Location | Schema written / read | Migration gate |
|---|---|---|---|
| `conversations.json` | `$HERMES_HOME/agents/<slug>/` (or the path in `conversations_path`) | 1 / 1; a missing `schemaVersion` means 1 | None; the stamp is additive only |
| `copilot-chat-publish.json` | `$HERMES_HOME/agents/<slug>/` | 2 / 1, 2 | v1 to v2 requires `--app-version` strictly above the Admin Center version |
| `a365.bot-service.config.json` | working directory (`--sidecar`) | 2 / 1, 2 | v1 to v2 requires `--confirm-legacy-binding` equal to `--agent-name` and `--confirm-bot-target` equal to the ARM id |

- **Backups.** The additive `schemaVersion` stamp on `conversations.json` and the Copilot Chat publish state runs once under an exclusive lock. The original bytes are copied to a sibling `*.backup-<UTC-timestamp>.json` with mode `0600` before the first rewrite, and a second run against an already-current file does not write another backup.
- **Newer schema.** Load and save on those two paths refuse a `schemaVersion` newer than the installed build and leave the file untouched. 1.x does not claim to read 2.x sidecars.
- **Not Hermes-owned.** `a365.config.json` and `a365.generated.config.json` are upstream sidecars. Logs, the media cache, the keychain and `.env` files are not schema artifacts.

### Downgrade

Downgrade restores the matching backup. It is not an automatic rewrite to 0.9.x. Stop the runtime, install the earlier package version in the same environment, and put back the sidecar copies you took before upgrading, or the `*.backup-<UTC-timestamp>.json` that Hermes wrote when it first stamped a file. Then restart and repeat steps 3 and 4 of the upgrade procedure.

### Security support

After v1.0, security fixes are provided for the latest 1.x minor release only. Earlier 1.x minors and all 0.x releases are unsupported. Report suspected vulnerabilities as described in [`SECURITY.md`](SECURITY.md).

## Subcommand reference

For exhaustive flags on any verb, run `hermes a365 <verb> --help`
(or `hermes-a365 <verb> --help` outside a Hermes harness). The shape:

```bash
# === Read-only diagnostics ===
hermes a365 doctor [--human|--no-network]
hermes a365 license --users <n> --agents <n> --plan E3|E5|E7 [--bundled-security]
hermes a365 status [<slug>] [--human]
hermes a365 activity-bridge verify --slug <slug> [--human]

# === Apply-path orchestrators ===
hermes a365 register --agent-name "<display>" [--m365] \
    [--no-endpoint] [--auto-recover-secret] [--apply]
hermes a365 consent "<agent-name>" [--no-open] [--timeout 60]
hermes a365 instance create <slug> --owner <email> --owner-aad-id <oid> [--apply]
hermes a365 publish --agent-name "<display>" [--aiteammate] [--copilot-chat] \
    [--bot-id <guid>] [--apply]
hermes a365 cleanup --agent-name "<display>" [--slug <slug>] [--kinds=...] \
    [--purge-orphans] [--orphan-instance-id <guid>] [--orphan-user-id <guid>] \
    [--confirm-orphan <guid>] [--confirm-orphan-user <guid>] \
    [--confirm-bot-target <arm-id>] --apply --confirm "<display>"

# === Activity bridge ===
hermes a365 activity-bridge verify --slug <slug>
hermes a365 activity-bridge serve --slug <slug> --port 3978
hermes a365 activity-bridge update-endpoint --agent-name "<display>" \
    --url <https://...> [--apply]
```

The internal helpers (`emit_card`, `keychain`, `reconcile_app`,
`reconcile_blueprint`, `render_instance_env`, `hermes_responder`) are
not surfaced as `hermes a365 <verb>` subcommands; they're libraries
the orchestrators import. Run them as `python -m hermes_a365.<x>` if
you need to.

> **macOS note for the keychain shim.** First write to the login
> keychain pops a UI dialog. Click "Always Allow" to avoid further
> prompts. CI / headless contexts may fail with `rc=36 User
> interaction is not allowed` — `security unlock-keychain` first.

## Open work

External issues filed:

- **[Microsoft#402](https://github.com/microsoft/Agent365-devTools/issues/402)** —
  `setup permissions bot` cosmetic logging gap. Filed 2026-05-05;
  Microsoft replied same day confirming Observability-only S2S
  assignment is intended (the other two resources use delegated
  OAuth2 only) — three message/log fixes queued for the next CLI
  release. **Fixes shipped in 1.1.174 (verified 2026-05-07).**
  Resolution captured in
  [`references/live-tenant-test.md`](references/live-tenant-test.md)
  (bug #18).
- **[Microsoft#408](https://github.com/microsoft/Agent365-devTools/issues/408)** —
  `setup blueprint`: `agentBlueprintClientSecret` persists as `null`
  on macOS despite successful credential creation. Filed 2026-05-07
  after round-6 walkthrough confirmed the regression is still
  present in CLI 1.1.174 (reproduces 100% across rounds 3, 4, 5, 6
  spanning 1.1.171 → 1.1.174). Re-checked 2026-05-15 for issue #35:
  NuGet release notes first mention the intended fix in 1.1.178, but
  a live R9 registration still reproduced the null-on-disk state on
  1.1.181. Wrapper-side coverage shipped in slice 19s — see closure
  of [#14](../../issues/14) below.
- **[Hermes#20133](https://github.com/NousResearch/hermes-agent/issues/20133)** —
  upstream proposal to add `hermes-a365` as an official optional
  skill. Filed 2026-05-05. Reframed in slice 19l after the SPEC §10
  Q1 contract turned out to already exist in the harness; awaiting
  NousResearch guidance on naming + placement.

Open issues in this repo (run `gh issue list` for current state).
Issues are tagged with `priority:next` / `priority:ready` /
`priority:conditional` / `blocked` / `deferred-pending-demand`
labels — `gh issue list --label "priority:ready"` surfaces the
working set.

Both paths are GA; the open backlog is feature extension and internal cleanup. Invoke-activity handling ([#18](../../issues/18)) closed on 2026-07-01 with the v0.8.0 foundation, and the invoke names this release handles are listed in [`docs/SURFACE.md`](docs/SURFACE.md). Deferred items are described under **Deferred (pending operator demand)** below; `gh issue list --label deferred-pending-demand` shows the current labelled set. Known issues for this release are under [Known limitations](#known-limitations).

**Deferred (pending operator demand):**

These are architecturally-sound future moves that we will not pick up
until a concrete operator pain point surfaces — designing them in a
vacuum risks getting the API surface wrong. Each issue body lists the
explicit triggers that would re-prioritise it.

- **Pluggable secrets provider follow-ons.** The v0.9.0 minimum from #19 is
  shipped: `hermes_a365.secrets_provider` defines the
  `SecretsProvider` interface, ships a keychain-backed default, and is
  wired into both runtimes' secret reads (see "Secrets at rest").
  Post-1.0 stretch scope is making the provider the *primary* store —
  routing `register --apply` rotation and the setup wizard's writes
  through it — and shipping non-keychain backends (Vault / AWS Secrets
  Manager / Azure Key Vault / 1Password), or consuming a Hermes-side
  abstraction if one lands first.
- **[#20](../../issues/20)** — Split `activity-bridge` into BF-wire
  library + reference runtimes. The standalone `serve` and the
  `Agent365Adapter` plugin are already thin wrappers around mostly
  library-shaped logic (`_activity_to_event`, JWT validator,
  idempotency cache, FIC chain). Defer the formal split until a
  third runtime (e.g., embed in operator's FastAPI app, serverless
  function) is concretely needed.
- **[#21](../../issues/21)** — Work IQ V2 tool-token bootstrap and
  delegated Microsoft Search / compose-extension invoke routing.
  Hermes-A365 handles Agent 365 registration and Bot Framework messaging;
  Work IQ V2 amplifiers remain **unimplemented** and belong to #21 following
  [#174](../../issues/174) (user-delegated OBO on Path B) and
  [#81](../../issues/81). Teams `composeExtension/*` invokes remain the
  sibling Teams adapter lane. Per-name invoke handlers shipped under
  [#18](../../issues/18) (v0.8.0) are limited to the wire names in
  [`docs/SURFACE.md`](docs/SURFACE.md).
- **[#174](../../issues/174)** — User-delegated OBO on Path B.
  Downstream Graph/MCP calls on Copilot Chat as the signed-in user
  (Bot OAuth, OAuth cards, Teams SSO token exchange, or chained OBO).
  Same surfaces as Path B; differs only in token subject. Out of
  scope for 1.0 (decision [#88](../../issues/88)). Path A acts as the
  agent's own agentic user; Path B messaging is Bot Service S2S, and
  a Path B Graph token is an app-only token of the Path B app.

**Recent closures:**

Closures from v0.7.3 on are recorded per release in [CHANGELOG.md](CHANGELOG.md); the list below covers v0.7.2 and earlier.

- ~~#54~~ / ~~#55~~ / ~~#62~~ / ~~#26~~ / ~~#38~~ — **v0.7.2**
  Copilot Chat reply-quality (coalesce non-streaming replies into one
  bubble, drop the duplicate agent-name line, stale-stream liveness
  guard, `publish --manifest-id auto`, non-2xx reply-POST failures).
- ~~#47~~ / ~~#51~~ — **v0.7.1** Path B operator polish + docs
  corrections.
- bot-service wrapper family (`create` / `verify` / `update-endpoint`
  / `cleanup`) — **v0.7.0** (slice 20).
- ~~#16~~ / ~~#34~~ / ~~#36~~ — **v0.6.0 Path B Copilot Chat GA**: the
  end-to-end live walk (#16), inbound BF-shaped JWT validation (#34),
  and the separate non-agentic Bot Framework app for BF S2S (#36).
- ~~#27~~ — `send()` proactive fall-through unreachable in
  production. **Closed 2026-05-13** in v0.5.1 (slice 19x-e).
  Surfaced during the v0.5.0 soak: the registry persists `raw`
  to disk, so `_cached_inbound_for` returned the persisted value
  on every gateway restart and `send()` never fell through to
  `_send_proactive`. Fixed by gating on a per-lifetime
  `set[str]` of chat_ids the `/api/messages` route has captured
  this gateway boot.
- ~~#4~~ — Activity bridge proactive long-running reply pattern.
  **Closed 2026-05-13** in v0.5.0 (slices 19x-a..d). `send()`
  falls through to `_send_proactive` when this lifetime hasn't
  captured an inbound for the chat; POSTs to
  `<serviceUrl>/v3/conversations/<conv_id>/activities`
  (`sendToConversation`, no `replyToId`). Mints the agentic
  three-stage user-FIC chain against a synthetic activity-shape.
  `ConversationRegistry.prune_old_entries` mirrors Hermes'
  `SessionStore.prune_old_entries`; `pin` / `unpin` /
  `mark_used` explicit mutators. Path B proactive (agent-initiated
  sends on a Path B target) was validated on the v0.7.5 live walk
  ([#67](../../issues/67)).
- ~~#25~~ — Setup wizard XDG symlink gap. **Closed 2026-05-12**
  in v0.4.0 (slice 19r-bis). Wizard now creates / repairs a
  symlink at `~/.config/a365/a365.generated.config.json` pointing
  at the operator's `A365_GENERATED_CONFIG_PATH`. Drift check
  surfaces `xdg_symlink_missing` / `xdg_symlink_wrong_target`
  with auto-fixer.
- ~~#24~~ — Custom Engine Agent publish path for Copilot Chat
  surface. **Closed 2026-05-12** in v0.4.0 (slice 19u-a).
  `hermes a365 publish --copilot-chat` opened the Copilot Chat manifest
  path (manifest schema **1.27** today; see
  [Upgrade and semver policy](#upgrade-and-semver-policy));
  optional `--bot-id` overrides; combine with `--aiteammate` for
  side-by-side zips. Live Copilot Chat surfacing shipped in v0.6.0
  ([#16](../../issues/16) / #34 / #36), provisioned via the
  `bot-service` wrapper family.
- ~~#22~~ — Setup wizard polish (slug + YAML diff noise).
  **Closed 2026-05-12** in v0.4.0 (slice 19r-a-bis). Slug
  prompt uses `prompt_choice` when >1 agent dirs;
  `~/.hermes/config.yaml` write skipped when stanza unchanged.
- ~~#17~~ — Slice 19v: Teams group + channel walkthrough.
  **Closed 2026-05-12** as superseded by the M365-ecosystem
  reframe. Teams group / channel surfaces are
  sibling-plugin-lane (classic Bot Framework via Hermes'
  `plugins/platforms/teams/`); Hermes-A365 doesn't own this
  surface.
- ~~#13~~ — Slice 19r: `interactive_setup()` for
  `hermes gateway setup` wizard. **Closed 2026-05-11** in v0.2.0.
  Hardened further in v0.4.0 (slice 19r-bis + 19r-a-bis, closing
  #25 + #22).
- ~~#3~~ — Activity bridge streaming responses. **Closed
  2026-05-11** in v0.3.0 (slices 19s + 19s-bis). Validated
  end-to-end in round-8 Teams 1:1 walkthrough.
- ~~#14~~ — GA CLI client-secret persistence regression. **Closed
  2026-05-07** after slice 19s shipped layer 1 (detection +
  `--auto-recover-secret` flag) and round-6 walkthrough validated
  end-to-end against CLI 1.1.174. Issue #35 re-check on 2026-05-15
  reproduced the upstream persistence gap on CLI 1.1.181, so layer 1
  remains required for live setup. Layer 2 filed upstream as
  [Microsoft#408](https://github.com/microsoft/Agent365-devTools/issues/408).
  Live-found bug fixed during validation: `_run_streaming` (slice
  18j) merges stderr into stdout, so `az -o json` output begins
  with a credential-protection `WARNING:` line that broke the
  initial `json.loads` parser; fixed via `_extract_first_json_object`
  using `JSONDecoder.raw_decode` from the first `{`.
- ~~#1~~ — Hermes gateway platform plugin. **Closed 2026-05-06** after
  §9d round-5 walkthrough validated the plugin path end-to-end.
  Slices 19m / 19n / 19o / 19o-followup / 19p delivered.
- ~~#5~~ — Invoke action types. **Closed 2026-05-06** as superseded
  by #18 (per-name split).
- ~~#6~~ — Outbound auth refactor. **Closed 2026-05-05** by slice 19e
  (agentic three-stage user-FIC chain).
- ~~#7~~ — AAD-v2 inbound JWT validator. **Closed 2026-05-05** by
  slice 19f.
- ~~#8 / #9 / #10 / #11~~ — orphan agentic-user purge / orphan
  agentRegistry surface / inbound idempotency / serviceUrl host
  allowlist. **Closed 2026-05-05** by slices 19g / 19h / 19i / 19j.
- ~~#12~~ — Filter agents-channel synthetic events. **Closed
  2026-05-06** by slice 19q + follow-up.
- ~~#15~~ — M365 surface coverage audit. **Closed 2026-05-06** by
  slice 19t (`references/m365-surface-coverage.md` + 3 child issues).

## Status meta

Slice timeline at week-grain (per-slice detail is in the commit log):

- **2026-05-04** — v0.2 foundation: slices 18a–18g land
  (`mutator.py` + `a365_config.py` + apply-path rebuild for
  `register` / `instance_create` / `cleanup` / `publish` + read-path
  rework against `query-entra`). Live-tenant runbook 18h.
- **2026-05-05** — round-2 walkthrough surfaces 18 wrapper bugs;
  slices 18i–18x fix all 17 in-code/docs. Bug #18 filed upstream as
  [Microsoft#402](https://github.com/microsoft/Agent365-devTools/issues/402)
  and resolved same-day as cosmetic-logging-only.
- **2026-05-05** — slices 19a–19c: bridge `verify` + `serve` +
  reference responder; round-3 walkthrough exposes the
  AADSTS82001 outbound-auth defect on agentic apps. Slice 19e
  refactors outbound to the canonical
  [agentic three-stage user-FIC chain](https://learn.microsoft.com/en-us/entra/agent-id/agent-user-oauth-flow).
- **2026-05-05** — round-3 + round-4 walkthroughs end-to-end:
  inbound AAD-v2 JWT (19f, [#7](https://github.com/satscryption/Hermes-A365/issues/7)),
  orphan agentic-user purge (19g, [#8](https://github.com/satscryption/Hermes-A365/issues/8)),
  inbound idempotency (19i, [#10](https://github.com/satscryption/Hermes-A365/issues/10)),
  orphan agentRegistry surface + `--orphan-instance-id` flag
  (19h + round-4, [#9](https://github.com/satscryption/Hermes-A365/issues/9)),
  serviceUrl host allowlist (19j,
  [#11](https://github.com/satscryption/Hermes-A365/issues/11)).
  Microsoft#402 framing realignment (19k); SPEC §10 Q1 resolution
  via the upstream Hermes plugin contract (19l). Bridge-standalone
  Teams round-trip with JWT-on validated end-to-end.
- **2026-05-06** — Hermes plugin path: slice 19m skeleton, 19n
  bridge-runtime port, 19o durable session table + `send_typing` /
  `send_image`, 19o follow-up (lowercase `plugin.yaml` + 1-arg
  `is_connected`). §9d runbook drafted with explicit prerequisites
  checklist.
- **2026-05-06** — round-5 §9d walkthrough validates the **Hermes
  plugin path end-to-end**: agent loads through `hermes gateway
  run`, Teams DM dispatches via `handle_message`, agent reasons,
  reply lands; gateway-restart durability check passes.
  [#1](https://github.com/satscryption/Hermes-A365/issues/1) closed.
- **2026-05-06** — slice 19q filters `agents`-channel synthetic
  events from the agent loop (eliminates onboarding-typing 404
  spam). Slice 19t M365 surface coverage audit produces
  [`references/m365-surface-coverage.md`](references/m365-surface-coverage.md)
  + child issues [#16](https://github.com/satscryption/Hermes-A365/issues/16)
  / [#17](https://github.com/satscryption/Hermes-A365/issues/17) /
  [#18](https://github.com/satscryption/Hermes-A365/issues/18).
- **2026-05-07** — README narrows
  [#18](https://github.com/satscryption/Hermes-A365/issues/18) scope
  to BF wire-protocol foundation + per-name handlers, splits Work IQ
  V2 amplifier work to new
  [#21](https://github.com/satscryption/Hermes-A365/issues/21).
  Slice 19s ships layer 1 of
  [#14](https://github.com/satscryption/Hermes-A365/issues/14) —
  detection + `--auto-recover-secret` for the GA CLI's
  `agentBlueprintClientSecret` persistence regression. Round-6
  validation walkthrough against CLI 1.1.174 confirms the regression
  is still present (filed upstream as
  [Microsoft#408](https://github.com/microsoft/Agent365-devTools/issues/408))
  and validates layer 1 end-to-end (one live-found JSON-parser bug
  fixed in commit `4b1a2e8`). #14 closed.

## License

MIT — see [`LICENSE`](LICENSE).
