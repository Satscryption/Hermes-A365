# Changelog

All notable changes to the `hermes-a365` skill / plugin live here. Format
follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/); versions
follow [SemVer](https://semver.org/spec/v2.0.0.html).

From 1.0.0, versions follow SemVer 2.0.0 for the public surface frozen in docs/SURFACE.md. A 1.x release does not remove or retarget a frozen CLI verb, flag, exit code, public env key, HTTP route, or sidecar shape. 1.x keeps the sidecar migration promise in docs/SURFACE.md and does not widen it. Breaking changes are major-only. Security fixes after 1.0 follow SECURITY.md: the latest 1.x minor only.

## [Unreleased]

## [1.0.1] — 2026-12-24

Hermes plugin catalog manifest metadata and Rule 9 compliance for catalog installs.
Ships from ``main`` via PR #415, PR #416, and PR #417.

### Changed

- **#317 — Hermes Plugin Catalog manifest metadata:** ``src/hermes_a365/plugin/plugin.yaml``
  declares ``python_dependencies: ["hermes-a365==1.0.1"]`` and
  ``requires_hermes: ">=0.12.0"`` for isolated-venv catalog validation and
  installation. Catalog installs omit ``[bridge]`` because Hermes's own runtime
  supplies the web dependencies and ``hermes-agent[all]`` pins ``fastapi==0.133.1``
  (``#220``).
- **#317 / #415 — Hermes Plugin Catalog Rule 9 compliance:** Removed runtime
  monkey-patches of ``GatewayRunner._run_agent_inner`` and
  ``gateway.platforms.base.merge_pending_message_event`` from
  ``src/hermes_a365/plugin/adapter.py``, and documented the busy-session
  follow-up caveat (``#278``, follow-up tracked in ``#414``) in
  ``src/hermes_a365/plugin/README.md``.

## [1.0.0] — 2026-12-24

First stable release: the package is marked Production/Stable and
``register --aiteammate`` is removed.
From 1.0.0 the public surface frozen in docs/SURFACE.md follows SemVer.
Ships from ``main`` via PRs #395, #397, #398, #400, #401, #402, #403, #405,
#406, #407 and #412.

### Changed

- **#341 — The package classifier is now ``Development Status :: 5 - Production/Stable``.**
  The package version is 1.0.0. Refs
  [#341](https://github.com/Satscryption/Hermes-A365/issues/341).
- **#405 — Teams channel provisioning through Azure Resource Manager.** ``bot-service
  create --apply`` and ``enable-channel --apply`` provision a missing Microsoft Teams
  channel with a commercial-deployment ARM PUT, strict readback checks, and PATCH only
  when terms or enabled flags are not boolean true, instead of ``az bot msteams create``.
  Refs [#405](https://github.com/Satscryption/Hermes-A365/pull/405).
- **#406 — Blueprint admin consent and Graph grant verification.** ``consent`` builds
  the v2.0 blueprint admin-consent URL with Graph delegated scopes, pins the active
  Azure CLI tenant to the profile, and polls ``oauth2PermissionGrants`` for grant proof
  with allowlisted Graph reads and operator-safe exit codes. Refs
  [#406](https://github.com/Satscryption/Hermes-A365/pull/406).

### Removed

- **#342 — `register --aiteammate`.** Passing it exits 2 with a message that
  points to ``publish --aiteammate``, and does not build or apply a plan. The
  option is no longer in ``register --help``.
  `publish --aiteammate` is unchanged. Refs
  [#342](https://github.com/Satscryption/Hermes-A365/issues/342),
  [#85](https://github.com/Satscryption/Hermes-A365/issues/85).

### Fixed

- Session-key references in uninstall and retirement warnings are now digests,
  and several handoff and card-action error logs record only the exception
  type. A Path B resolver id no longer stays eligible beyond 15 seconds after
  it expires. A failed Path B resolver lookup now becomes eligible for a retry
  after 60 s, or after 300 s when Graph answers 400, 401, 403 or 404, instead
  of after 3600 s; retries run on qualifying inbound traffic. A 429 or 503
  halts the lookup pass and sets one backoff (a numeric-seconds Retry-After,
  at least 60 s and at most 3600 s, or 60 s without one) for the throttled
  entry and the due entries skipped in that pass. Refs [#325](https://github.com/Satscryption/Hermes-A365/issues/325).

### Docs

- Path B allowlist docs describe the resolver cache, refresh and admission
  behaviour. Refs [#325](https://github.com/Satscryption/Hermes-A365/issues/325).
- The README has an upgrade and semver policy section: the upgrade procedure,
  sidecar migration and backup behaviour, downgrade and the security-support
  window. Refs [#87](https://github.com/Satscryption/Hermes-A365/issues/87).
- **#403 — Operator step corrections in README, SKILL, and quickstarts.** Corrects
  documented steps for register, consent, publish, and cleanup; aligns the
  ``--copilot-chat`` upload path in the README flag legend and related reference
  pages. Refs [#403](https://github.com/Satscryption/Hermes-A365/pull/403).
- **#407 — Path B Bot Framework outbound client-credentials mint.** Documents the
  separate non-agentic app acquiring tokens with
  ``https://api.botframework.com/.default`` without a mandatory Bot.Connector
  application permission. Refs
  [#407](https://github.com/Satscryption/Hermes-A365/pull/407).
- **#412 — Operator docs for multi-profile ``agent365`` routing and Teams file
  attachments.** Documents port precedence
  ``HERMES_BRIDGE_PORT`` → ``extra.port`` → ``3978``, default bind
  ``127.0.0.1`` / ``extra.host``, root ``/api/messages`` (no
  ``/p/<profile>/`` prefix), and ``gateway.multiplex_profiles`` behaviour in
  standalone vs multi-profile installs. Records that multiplexed named-profile
  ``agent365`` turn dispatch has a known limitation
  ([#409](https://github.com/Satscryption/Hermes-A365/issues/409)); standalone
  single-profile operation is the ``1.0.0`` default. Documents pinning an explicit
  ``<tenant>-my.sharepoint.com`` host in ``A365_FILE_HOST_ALLOWLIST`` /
  ``extra.file_host_allowlist`` for Teams 1:1 inbound file attachments. Refs
  [#410](https://github.com/Satscryption/Hermes-A365/issues/410),
  [#411](https://github.com/Satscryption/Hermes-A365/issues/411).

### Known issues

- [#409](https://github.com/Satscryption/Hermes-A365/issues/409): multiplexed
  named-profile ``agent365`` turn dispatch has a known limitation; standalone
  single-profile operation (leave ``gateway.multiplex_profiles`` unset) is the
  ``1.0.0`` recommended default.
- [#290](https://github.com/Satscryption/Hermes-A365/issues/290): in Microsoft 365 Copilot Chat on the web, the first reply in a brand-new conversation is sometimes not shown live, even though the agent sent the reply. The reply may appear later or after the conversation is reopened. Later replies in the same conversation were not affected in our testing. Default delivery is unchanged.
- [#383](https://github.com/Satscryption/Hermes-A365/issues/383): remarks the agent sends as part of the answer stay in the final reply. A single message that mixes a working remark with the answer is delivered as written, because the adapter has no reliable way to tell where the remark ends and the answer begins. Hermes does not guess, so genuine answer text sent before a tool call is never dropped.
- [#220](https://github.com/Satscryption/Hermes-A365/issues/220): the optional `hermes-agent[web]` extra (and `[all]`) pins `fastapi==0.133.1`, below this package's `fastapi>=0.141.1` floor, so selecting it together with `hermes-a365[bridge]` in one environment does not resolve on its own. Combined dashboard plus bridge installs use `overrides.txt` (`fastapi>=0.143`).
- [#325](https://github.com/Satscryption/Hermes-A365/issues/325): a UPN or email entry in `A365_ALLOWED_USERS` that is not resolved to an object ID can still match the activity's `userPrincipalName` or `email` field. Runtime lookup is by UPN only; `allowlist resolve` also tries `mail`. Persisted conversation references keep inbound `from` fields in per-agent `conversations.json`; in group and channel chats with per-user sessions the session key can contain the sender's identifier.
  A failed runtime lookup resolves no object ID for that entry until a retry succeeds; the retry timing is under **Fixed** above.

## [0.9.9] — 2026-12-03

Copilot app reply fixes, allowlist guidance, and documentation updates.
Working text is no longer added to the start of a reply, long split
replies no longer lose text, ``allowlist resolve`` fails closed on
unexpected Graph JSON, test-VM leftover and tag checks are pinned to a
subscription, and the release runbook now publishes stable releases as
Latest with the approved notes.
Ships from ``main`` via PRs #384, #388, #389, #390, #391, #392, #393,
and #394.

### Known issues

- [#290](https://github.com/Satscryption/Hermes-A365/issues/290): in Microsoft 365 Copilot Chat on the web, the first reply in a brand-new conversation is sometimes not shown live, even though the agent sent the reply. The reply may appear later or after the conversation is reopened. Later replies in the same conversation were not affected in our testing. Default delivery is unchanged.

### Fixed

- **#386 — Copilot app: a long reply that is split into several messages no longer loses text when an earlier remark was held back (#392).**
  Overflow from a prefixed remark stays with the remaining reply, in order;
  each message stays within the 4000-character limit, and a retried message
  does not repeat an already delivered part. Refs
  [#386](https://github.com/Satscryption/Hermes-A365/issues/386),
  [#392](https://github.com/Satscryption/Hermes-A365/pull/392).
- **#383 — Copilot app: unscoped working text sent before or between tool calls is no longer added to the start of the reply; answer text is delivered unchanged (#389).**
  Remarks sent as part of the answer itself are not covered. Refs
  [#383](https://github.com/Satscryption/Hermes-A365/issues/383),
  [#389](https://github.com/Satscryption/Hermes-A365/pull/389).
- **#325 — ``allowlist resolve`` fails closed on unexpected Graph JSON.**
  A successful ``az rest`` response that is not a user object or a user list
  now exits 4 with the standard message instead of a traceback. Refs
  [#325](https://github.com/Satscryption/Hermes-A365/issues/325),
  [#388](https://github.com/Satscryption/Hermes-A365/pull/388).

### Changed

- **Test-VM leftover and tag checks are pinned to a subscription (#390).**
  ``check-leftovers.sh`` now requires ``--subscription`` or
  ``ARM_SUBSCRIPTION_ID`` and passes it to every ``az`` call. A read-only
  ``check-rg-tags.sh`` confirms the VM resource group's tags still include
  the expected keys after the bot step. Refs
  [#390](https://github.com/Satscryption/Hermes-A365/pull/390).

### Docs

- **#325 — Allowlist UPN/email guidance.** Recommends
  ``hermes-a365 allowlist resolve`` for converting UPN/email entries in
  ``A365_ALLOWED_USERS`` to object IDs, and documents runtime Graph resolution
  as optional. Corrects the permission it needs to User.Read.All
  (application, admin consent), the documented least-privileged permission
  for the user lookup. If only User.ReadBasic.All (application) was granted, grant
  User.Read.All, or use the offline ``hermes-a365 allowlist resolve`` instead.
  Refs
  [#325](https://github.com/Satscryption/Hermes-A365/issues/325).
- **#220 — Install docs: Hermes `web` extra FastAPI pin re-checked.**
  Current Hermes Agent GitHub release v0.23.6 still pins
  `fastapi==0.133.1` in `hermes-agent[web]` / `[all]`, below this
  package's `fastapi>=0.141.1` floor. Core-only installs of Hermes
  >= v0.22.3 still resolve without `overrides.txt`; combined dashboard
  plus bridge installs still use `overrides.txt` (`fastapi>=0.143`).
  Refs [#220](https://github.com/Satscryption/Hermes-A365/issues/220).
- **#338 — Walk-plan keep-alive rotation description (#384).**
  Aligns the keep-alive rotation text in ``docs/walk-live-plan.md`` with
  the adapter: the 120 s cap is the bridge's own timer, rotation at 115 s
  is not gated on kept answer segments, and after rotation the answer is
  sent as one plain message. Refs
  [#338](https://github.com/Satscryption/Hermes-A365/issues/338),
  [#384](https://github.com/Satscryption/Hermes-A365/pull/384).
- **Release runbook: stable releases are published as Latest (#393).**
  The release owner approves the preflight notes and title before the tag
  is created, the PyPI upload is a separate approval, and a readback step
  checks the published release and PyPI digests. Refs
  [#393](https://github.com/Satscryption/Hermes-A365/pull/393).

## [0.9.8] — 2026-11-30

Stricter inbound token validation on Path B, turn-buffer and coalesced-reply
fixes, Path B allowlist admission, doctor update notices, soak preparation,
Teams and Copilot delivery fixes, and an offline allowlist resolve command.
Ships from ``main`` via PRs #344, #345, #346, #347, #348, #349, #350,
#351, #352, #353, #354, #355, #360, #361, #362, #365, #367, #368, #375,
#376, #377, #378, #380, and #381, and commit
``e85a17ad``.

### Security

- **Stricter inbound token validation on Path B (``e85a17ad``).**
  Path B now applies stricter inbound token validation for the activity's
  claimed channel. Refs commit
  [e85a17ad](https://github.com/Satscryption/Hermes-A365/commit/e85a17ad1e54bfa089144dd5909829889f639a6e).

### Fixed

- **#300 — Forced-plain fallback uses the stored ``retry_exhausted`` reason (#344).**
  The turn buffer's forced-plain path logs and returns the stored
  ``plain_reason``, and uses the ``retry_exhausted`` token when that field is
  empty. Refs [#300](https://github.com/Satscryption/Hermes-A365/issues/300),
  [#344](https://github.com/Satscryption/Hermes-A365/pull/344).

- **#312 — Coalesced reply origins stay bound to their turn (#348, #349).**
  Reply-origin resolution keeps in-flight user authority from being replaced
  by reaction coalescing, and a run-agent turn frame can bind a synthetic
  ledger row by reply activity id. When turn authority is retired, matching
  coalesced reply-target entries are dropped, and the existing per-chat and
  global caps still apply. Refs
  [#312](https://github.com/Satscryption/Hermes-A365/issues/312),
  [#348](https://github.com/Satscryption/Hermes-A365/pull/348),
  [#349](https://github.com/Satscryption/Hermes-A365/pull/349).

- **#356 — Personal Teams stream finishes one reply when a stream edit is rejected (#360).**
  When a personal Teams stream edit is rejected with ``403 ContentStreamNotAllowed``,
  the adapter tries to close the open stream with a recovery ``streamType=final``
  using the latest text. If that close delivers the final, the reply is complete.
  Otherwise the terminal notify uses one plain ``send_reply`` instead of opening
  a second stream, after trying to remove the partial stream activity, and skips
  that plain copy when the accepted stream text already matches the full reply. Refs
  [#356](https://github.com/Satscryption/Hermes-A365/issues/356),
  [#360](https://github.com/Satscryption/Hermes-A365/pull/360).

- **#357 — Copilot long split replies leave no empty bubble or misleading keep-alive (#361).**
  Informative heartbeats prefer the latest tool progress or commentary.
  When neither is available, they use neutral status text unless stream
  rotation or plain delivery is active. Placeholder keep-alive bodies are
  skipped on an open informative stream after the first interval, and
  multi-chunk flushes block overlapping keep-alive posts that could insert
  an empty shell between capped content parts. Refs
  [#357](https://github.com/Satscryption/Hermes-A365/issues/357),
  [#361](https://github.com/Satscryption/Hermes-A365/pull/361).

- **#363 — Copilot long split replies omit undisplayed intent lead-ins (#378).**
  Copilot app: undisplayed intent lead-ins are no longer prefixed to long
  split replies; model remarks about a draft can still appear. Refs follow-up
  [#383](https://github.com/Satscryption/Hermes-A365/issues/383),
  [#363](https://github.com/Satscryption/Hermes-A365/issues/363),
  [#378](https://github.com/Satscryption/Hermes-A365/pull/378).

- **#358 — Teams uninstall retires only the uninstalled conversation record (#362).**
  A user-scoped ``installationUpdate`` remove on the personal Teams 1:1 evicts
  only that chat. A blank ``conversationType`` uses the cached conversation's type before that decision.
  Sibling Microsoft 365 Copilot app threads stay cached.
  Matched siblings still run lifecycle teardown so in-flight work is cancelled
  (#156), and proactive send can use the surviving ref. Refs
  [#358](https://github.com/Satscryption/Hermes-A365/issues/358),
  [#362](https://github.com/Satscryption/Hermes-A365/pull/362).

- **Long final replies are delivered in full instead of truncated (#367).**
  A turn-buffer body over the message limit is split on a paragraph, line,
  or whitespace boundary and posted in full. Characters are not dropped.
  An ``expect_edits`` segment may stay one oversized piece until flush, which
  splits it the same way. Refs
  [#367](https://github.com/Satscryption/Hermes-A365/pull/367).

- **#364 — Tool progress on the wire omits paths and commands (#376).**
  Informative posts replace Hermes tool-progress lines with fixed phrases
  that carry no targets or commands. A tool-progress send with no reply
  target is accepted and not posted, and a later edit of that id is a no-op.
  Non-answer stream finals that are tool progress use the same plain summary.
  Refs
  [#364](https://github.com/Satscryption/Hermes-A365/issues/364),
  [#376](https://github.com/Satscryption/Hermes-A365/pull/376).

### Changed

- **#336 — Path B allowlist admission during UPN object-ID refresh (#347).**
  A listed UPN sender remains admitted for a short window while a background
  object-ID refresh is in flight, instead of being denied until the refresh
  returns. Unlisted senders stay denied. Refs
  [#336](https://github.com/Satscryption/Hermes-A365/issues/336),
  [#347](https://github.com/Satscryption/Hermes-A365/pull/347).

- **#339 — Doctor reports an upstream CLI update notice separately from health warnings (#345).**
  An available update for the external a365 CLI is no longer treated as an
  overall doctor warning. Refs
  [#339](https://github.com/Satscryption/Hermes-A365/issues/339),
  [#345](https://github.com/Satscryption/Hermes-A365/pull/345).

- **#341, #342 — 0.9.x packaging classifiers and ``register --aiteammate`` refusal.**
  Keep the 0.9.x packaging classifiers and the ``register --aiteammate`` refusal as in
  0.9.6; the 1.0 changes return in 1.0.0. Refs
  [#341](https://github.com/Satscryption/Hermes-A365/issues/341),
  [#342](https://github.com/Satscryption/Hermes-A365/issues/342).

### Added

- **#84 — Path B soak diagnostics for token fill, JWT accept, and idempotency size (#351).**
  Adds DEBUG-level activity-bridge records for Path B token cache fills,
  inbound JWT acceptance, and idempotency cache occupancy during long soak
  runs. Refs
  [#84](https://github.com/Satscryption/Hermes-A365/issues/84),
  [#351](https://github.com/Satscryption/Hermes-A365/pull/351).

- **#84 — Operator soak driver for marker sends and prune probe (#353).**
  Adds an operator-only ``scripts/soak_driver.py`` harness for cron marker
  output, offline registry pin preparation, and an owned-adapter prune/send
  probe. Includes offline harness tests; this does not start a live soak.
  Refs
  [#84](https://github.com/Satscryption/Hermes-A365/issues/84),
  [#353](https://github.com/Satscryption/Hermes-A365/pull/353).

- **#325 — Offline ``allowlist resolve`` via ``az login`` (#381).**
  Adds ``hermes-a365 allowlist resolve``, an offline stdin command that prints
  ``A365_ALLOWED_USERS=<object-ids>`` via the operator's ``az login``. Refs
  [#325](https://github.com/Satscryption/Hermes-A365/issues/325),
  [#381](https://github.com/Satscryption/Hermes-A365/pull/381).

### Docs

- **#84 — Path B soak validation runbook (#350).**
  Adds ``docs/soak-validation.md``, the operator runbook for a multi-day
  Path B soak. Refs
  [#84](https://github.com/Satscryption/Hermes-A365/issues/84),
  [#350](https://github.com/Satscryption/Hermes-A365/pull/350).

- **#84 — Path B soak checklist (#354).**
  Adds ``docs/soak-checklist.md``, the operator checklist for Path B soak
  boundary evidence, verdict rules, and pending report rows. Refs
  [#84](https://github.com/Satscryption/Hermes-A365/issues/84),
  [#354](https://github.com/Satscryption/Hermes-A365/pull/354).

- **#84 — Path B soak report template (#355).**
  Adds ``reports/084-soak.md``, a pending operator report template for
  tracking Path B soak evidence and verdicts. Refs
  [#84](https://github.com/Satscryption/Hermes-A365/issues/84),
  [#355](https://github.com/Satscryption/Hermes-A365/pull/355).

- **#338 — Teams Stop control and streaming time limit (#377).**
  Document that Teams no longer offers a Stop control for streamed agent replies
  and that Stop in the Microsoft 365 Copilot app does not reach the agent.
  State the Bot Framework streamed-message limit as ten minutes in
  ``references/activity-protocol-shapes.md``. Refs
  [#338](https://github.com/Satscryption/Hermes-A365/issues/338),
  [#377](https://github.com/Satscryption/Hermes-A365/pull/377).

### Tests

- **#301 — Delivery cache reclaim of expired open records (#346).**
  A parametrized test covers ``claim`` reclaiming expired received,
  webhook_running, and inflight records, including body drop and a fresh
  replacement record, with no production change. Refs
  [#301](https://github.com/Satscryption/Hermes-A365/issues/301),
  [#346](https://github.com/Satscryption/Hermes-A365/pull/346).

- **Harness coverage for stream retry limits and delivery cache expiry (#380).**
  Adds harness coverage for stream retry limits and delivery cache expiry. Refs
  [#380](https://github.com/Satscryption/Hermes-A365/pull/380).

### Known issues

- [#290](https://github.com/Satscryption/Hermes-A365/issues/290): in Copilot Chat,
  the first reply in a new conversation is sometimes not shown until the
  conversation is reloaded.
- [#337](https://github.com/Satscryption/Hermes-A365/issues/337): Teams may show a
  long streamed reply all at once instead of progressively.
- [#338](https://github.com/Satscryption/Hermes-A365/issues/338): Teams does not show
  a Stop control for streamed replies.

## [0.9.7] — 2026-11-20

Client secret expiry (#191), turn authority (#278), reply delivery (#282), register
hardening, GA docs (#87), Path B fixes,
and status / ``doctor`` probes.
Ships from ``main`` via PRs #266, #275, #278, #282, #283, #284, #294, #295, #296, #297, #298, #299, #304, #305, #306, #307, #308, #310, #311, #313, #319, #322, #323, #324, #333, #334, #335, and the release bump.

### Added

- **#191 — Client secret expiry in `doctor` / `status` (#266).** Warn, fail, or
  degrade on secret ``endDateTime`` metadata; rotation runbook in
  ``references/client-secret-rotation.md``; Graph depth capped at 64. Refs
  [#191](https://github.com/Satscryption/Hermes-A365/issues/191),
  [#266](https://github.com/Satscryption/Hermes-A365/pull/266).

- **#321 — `status` in-process bridge PID (#323).** Writes ``bridge.pid`` after
  gateway connect. Refs [#321](https://github.com/Satscryption/Hermes-A365/issues/321),
  [#323](https://github.com/Satscryption/Hermes-A365/pull/323).

### Changed

- **#278 — Turn authority and card binding.** Origins bind approval cards and replies
  to their creating turn. Refs [#278](https://github.com/Satscryption/Hermes-A365/pull/278).

- **#291 — Plain-fallback log reason (#295).** The plain-fallback log names ``age_budget``, ``rotated``, or ``retry_exhausted``; age-budget and rotation log at info, and ``retry_exhausted`` logs at warning. Refs [#291](https://github.com/Satscryption/Hermes-A365/issues/291), [#295](https://github.com/Satscryption/Hermes-A365/pull/295).

- **#85 — SemVer and release integrity (#306, #308).** Refs
  [#85](https://github.com/Satscryption/Hermes-A365/issues/85),
  [#306](https://github.com/Satscryption/Hermes-A365/pull/306),
  [#308](https://github.com/Satscryption/Hermes-A365/pull/308).

### Fixed

- **#282 — Bounded bridge reply delivery.** One record per inbound activity with
  retry only when a reply is definitely unsent. Refs
  [#282](https://github.com/Satscryption/Hermes-A365/pull/282).

- **#289, #292 — `register` blueprint secret checks (#297, #294).** After blueprint
  setup, consult configured secret sources; on skipped blueprint, match blueprint ID
  to ``A365_APP_ID`` before checking another agent's config. Refs
  [#289](https://github.com/Satscryption/Hermes-A365/issues/289),
  [#292](https://github.com/Satscryption/Hermes-A365/issues/292),
  [#297](https://github.com/Satscryption/Hermes-A365/pull/297),
  [#294](https://github.com/Satscryption/Hermes-A365/pull/294).

- **#290 — Copilot first-turn marker timing (#298).** Record on conversation-add
  before persist; apply late markers to the current turn. Refs
  [#290](https://github.com/Satscryption/Hermes-A365/issues/290),
  [#298](https://github.com/Satscryption/Hermes-A365/pull/298).

- **#303 — Sticky `retry_exhausted` plain reason (#313).** Failed rotation close
  keeps `retry_exhausted` at warning. Refs
  [#303](https://github.com/Satscryption/Hermes-A365/issues/303),
  [#313](https://github.com/Satscryption/Hermes-A365/pull/313).

- **#284, #320, #283.** Bot-service create names sidecar read errors; ``doctor``
  skips keychain when plaintext secrets suffice (#324); subprocess overflow test
  tolerates slower runners; ruff-format ``tests/test_invoke.py`` (#296). Refs
  [#283](https://github.com/Satscryption/Hermes-A365/pull/283),
  [#284](https://github.com/Satscryption/Hermes-A365/pull/284),
  [#320](https://github.com/Satscryption/Hermes-A365/issues/320),
  [#324](https://github.com/Satscryption/Hermes-A365/pull/324).

- **#319, #333–#335 — Path B and personal-chat delivery.** Personal-chat stream
  completion and AI-generated labels; withhold home-channel setup notices, use plain
  first-contact replies, and resolve allowlist identities; refuse publish updates on
  manifest-id mismatch; retire personal streams and suppress cancel. Refs
  [#319](https://github.com/Satscryption/Hermes-A365/pull/319),
  [#333](https://github.com/Satscryption/Hermes-A365/pull/333),
  [#334](https://github.com/Satscryption/Hermes-A365/pull/334),
      [#335](https://github.com/Satscryption/Hermes-A365/pull/335).

### Docs

- **#87 — GA docs (#299, #304, #307, #310, #311, #322).** Path A and Path B
  quickstarts, ``docs/security-model.md``; #275 records Copilot Chat keep-alive timing notes. Refs [#87](https://github.com/Satscryption/Hermes-A365/issues/87), [#275](https://github.com/Satscryption/Hermes-A365/pull/275), [#299](https://github.com/Satscryption/Hermes-A365/pull/299), [#304](https://github.com/Satscryption/Hermes-A365/pull/304), [#307](https://github.com/Satscryption/Hermes-A365/pull/307), [#310](https://github.com/Satscryption/Hermes-A365/pull/310), [#311](https://github.com/Satscryption/Hermes-A365/pull/311), [#322](https://github.com/Satscryption/Hermes-A365/pull/322).

### Known issues

- [#290](https://github.com/Satscryption/Hermes-A365/issues/290): in Copilot Chat,
  the first reply in a new conversation is sometimes not shown until the
  conversation is reloaded.
- [#337](https://github.com/Satscryption/Hermes-A365/issues/337): Teams may show a
  long streamed reply all at once instead of progressively.
- [#338](https://github.com/Satscryption/Hermes-A365/issues/338): Teams does not show
  a Stop control for streamed replies.

## [0.9.6] — 2026-11-03

Copilot Chat streaming polish (#249, #251, #255), plain-flush retry follow-ups (#244),
per-kid JWKS refresh (#218), sensitive output handling for blueprint setup (#256),
Direct Line probe 401 attribution (#250), sidecar schema versioning and packaging
metadata (#193), inbound channel and sender identity defaults (#277), plugin and
auth surface changes (#273), sidecar, backup and subprocess handling (#274, #276),
consent cleanup and approval-card request binding (#86), and CI fixes (#259, #280).
Ships from ``main`` via PRs #257, #258, #260, #261, #262, #263, #264, #265, #267, #268, #269, and #272 (release bump).
Also ships PRs #273, #274, #276, #277, #279, #280, and #281, merged to ``main`` after the release bump.

### Removed

- **#189 — Unexported OTLP telemetry key, probe, and docs claim.**
  ``HERMES_OTLP_ENDPOINT`` is no longer written by ``instance create`` or required
  in ``~/.hermes/.env``. ``activity-bridge verify`` no longer runs the
  ``otlp_endpoint`` DNS probe and ``--json`` verify output no longer includes
  that probe name. A verify run that previously exited 1 or 2 only because of
  ``otlp_endpoint`` now exits with whatever the remaining probes produce (often
  0); scripts that assert on ``otlp_endpoint`` need updating. README / SKILL /
  runbook text no longer promise admin-centre spans from this skill. Legacy env
  files or parent configs that still set ``HERMES_OTLP_ENDPOINT`` (or pass the
  hidden ``--otlp-endpoint`` / ``--hermes-otlp-endpoint`` flags) emit a one-line
  stderr deprecation warning and are otherwise ignored. Refs
  [#189](https://github.com/Satscryption/Hermes-A365/issues/189).

### Fixed

- **#249 — Copilot empty bubble at preview-to-final swap.** When the final text
  matches the last visible keep-alive post, the ``streamType=final`` activity is
  rebuilt from that post's snapshot (only stream phase/type change), and
  answer-preview informative openers carry the same message chrome, so Copilot
  no longer clears the bubble for about a second. Refs
  [#249](https://github.com/Satscryption/Hermes-A365/issues/249).

- **#256 — ``register --apply`` blueprint setup output.** ``a365 setup blueprint``
  steps (including license retries and the repair path) run with sensitive
  output handling: child output is captured, and only the device-code sign-in
  prompt is passed through. Permission steps still stream as before. Refs
  [#256](https://github.com/Satscryption/Hermes-A365/issues/256).

- **#251, #255 — Keep-alive rotation follow-ups.** Rotation close retires to a
  plain post on non-retryable 4xx (400/401/404/non-terminal 403), keeps visible
  progress for informative/close text, and re-reads stream state after the
  answer-path gap sleep; real keep-alive sleeper tests cover 429 defer backoff.
  Refs [#251](https://github.com/Satscryption/Hermes-A365/issues/251),
  [#255](https://github.com/Satscryption/Hermes-A365/issues/255).

- **#244 — Plain-flush retry follow-ups (#238).** ``turn_buffer_flush`` carries
  segment ids; handoff link-alone posts pass their real segment ids so the
  post-backoff recheck runs; a completion during plain-flush backoff arms one
  deduped follow-up flush. Refs
  [#244](https://github.com/Satscryption/Hermes-A365/issues/244).

- **#218 — JWKS forced refresh (#208 follow-up).** The cache-wide 60s forced
  refresh gate is replaced by a bounded per-``kid`` negative cache (128 entries,
  60s each) and a 1s global floor between forced fetches, so an unknown ``kid``
  no longer blocks a different new key; adds coalescing tests for failed and
  hung fetches. Refs
  [#218](https://github.com/Satscryption/Hermes-A365/issues/218).

- **#250 — Direct Line probe HTTP 401 attribution.** ``runtime_auth`` **ERROR**
  on a live ``--directline-probe`` activity **401** reports a configured
  endpoint Path B BF Connector token rejection only when some JSON value is
  exactly ``invalid bearer token`` or ``missing bearer token`` (matching the
  gateway adapter); any other **401** body is Direct Line client authentication
  (channel secret or conversation token). Connector **502**/403 walk095 handling
  is unchanged. Refs
  [#250](https://github.com/Satscryption/Hermes-A365/issues/250).

- **``bot-service verify --directline-probe`` and gateway 401 log wording.**
  The Direct Line probe's 403 hints now name the gateway's
  ``reason=client-channel-disabled`` log line, say that Bot Framework client
  channels are off by default, and explain how to turn them on
  (``A365_ALLOW_CLIENT_BF_CHANNELS=1``) to probe through Direct Line. The
  gateway now logs ``reason=missing-bearer-token`` when the Authorization header
  is absent, instead of ``reason=invalid-bearer-token``. Probe results, HTTP
  status codes and responses are unchanged.

- **``register`` re-run with a missing blueprint client secret.** When a
  re-run skips ``a365 setup blueprint`` because the blueprint already exists,
  ``register`` now checks the configured secret sources (the generated config,
  ``A365_BLUEPRINT_CLIENT_SECRET`` in the environment or profile env, and the
  secrets provider) without printing the value. Only when none of them has the
  secret does it say so and point to ``a365 setup blueprint`` or
  ``--auto-recover-secret``; with ``--apply`` it then stops before making
  changes unless ``--auto-recover-secret`` is given. If the secrets provider is
  unreachable or the profile env file can't be read, it warns instead and
  continues.

- **``register --apply`` admin-consent wait.** When the ``a365`` blueprint step
  waits for admin consent, ``register --apply`` now prints a fixed one-line
  notice (complete consent, or run ``hermes a365 consent <agent-name>`` or
  ``hermes a365 consent --print-url-only``) instead of showing no output.
  Other blueprint-step output stays hidden as before.

### Added

- **#193 (slice 1) — Public-surface enumeration.**
  Reviewed snapshot ``docs/surface/public-surface.json``, rendered
  ``docs/SURFACE.md``, ``scripts/render_surface.py --check``/``--write``, and a
  snapshot test as a CI gate. No runtime behaviour changes. Refs
  [#193](https://github.com/Satscryption/Hermes-A365/issues/193).

- **#193 (slices 2–3) — Sidecar schema versioning and packaging metadata.**
  ``conversations.json`` and the Copilot Chat publish state now record a schema
  version (``schema`` and ``schemaVersion``). A sidecar written by a newer
  version is refused on load and on save rather than overwritten, and each
  migration first takes an owner-only backup under an exclusive lock. Package
  metadata uses PEP 639 (``license = "MIT"``, ``license-files``), with updated
  classifiers and a Changelog project URL. Refs
  [#193](https://github.com/Satscryption/Hermes-A365/issues/193).

### Changed

- **#189 — ``activity-bridge verify`` exit codes.** The ``otlp_endpoint`` probe is
  removed, so ``verify`` no longer reports or fails on it and its exit code can
  differ from 0.9.5. Scripts that check ``otlp_endpoint`` or assert on the old exit
  code need updating. Refs
  [#189](https://github.com/Satscryption/Hermes-A365/issues/189).

- **#259 — CI required ``test`` check.** The matrix job is renamed ``unit``; an
  aggregate ``test`` job gates on all test jobs; per-job and per-test timeouts,
  per-PR concurrency, and a ``merge_group`` trigger for merge queue. CI only.
  Refs [#259](https://github.com/Satscryption/Hermes-A365/issues/259).

- **#277 — Inbound channels and sender identity.** Microsoft 365 / Teams
  channels are admitted by default. Direct Line, Web Chat, and emulator traffic
  is not accepted unless the new ``A365_ALLOW_CLIENT_BF_CHANNELS=true`` setting
  is enabled (default off). Sender identity for allowlist matching and handoff
  comes only from platform-authenticated fields: body ``from`` aliases on
  Microsoft 365 channels, and a token user id only when the token is a
  delegated-user token. Deployments that use Direct Line or Web Chat need the
  new setting. Refs [#277](https://github.com/Satscryption/Hermes-A365/pull/277).

- **#273 — Plugin and auth surfaces.** The gateway and ``activity-bridge serve``
  apps no longer expose interactive API docs routes, and ``GET /healthz``
  returns only ``{"ok": true}``; scripts that read ``slug`` or
  ``blueprint_client_id`` from it need updating. Inbound token validation
  requires ``exp`` and ``nbf``, handoff identity is matched to the token user,
  and file-consent decline runs the same pending checks as accept. Refs
  [#273](https://github.com/Satscryption/Hermes-A365/pull/273).

- **#86 — Consent cleanup and approval-card request binding.** File-consent
  cleanup removes only the card the bot sent; approval cards are bound to one
  pending request, otherwise the text prompt is used. Refs
  [#86](https://github.com/Satscryption/Hermes-A365/issues/86),
  [#279](https://github.com/Satscryption/Hermes-A365/pull/279),
  [#281](https://github.com/Satscryption/Hermes-A365/pull/281).
  Exec-approval cards expire when their bound request is no longer pending.
  A failed approval-list read expires only the clicked card.
  A failed approval-card send no longer blocks a later card for the same request.

- **#274 — Sidecar and backup handling.** The conversations registry loads and
  saves as strict UTF-8, and an unreadable file is kept as a byte-identical
  owner-only quarantine copy. Bot-service create refuses to start when a sidecar
  already exists, before any Azure changes, and validates the schema and agent
  name more strictly. Backup failures are reported as ``SidecarBackupError``,
  and sidecar parse failures report a short error. Refs
  [#274](https://github.com/Satscryption/Hermes-A365/pull/274).

- **#276 — Mutator subprocess handling.** Child processes are reaped with a short
  terminate grace before a kill, captured output is size-capped, and error
  handling is simplified. ``register`` blueprint output is unchanged. Refs
  [#276](https://github.com/Satscryption/Hermes-A365/pull/276).

- **#280 — CI run selection.** Draft PRs run a reduced Ubuntu job, pushes to
  ``main`` run a slimmer set, and prose-only changes skip the test jobs; ready
  PRs, merge queue, and release runs keep the full suite. The required ``test``
  check still reports in every case. CI only.
  Refs [#280](https://github.com/Satscryption/Hermes-A365/pull/280).

## [0.9.5] — 2026-10-27

Copilot Chat streaming and keep-alive hardening (#214, #217, #212, #235, #247),
outbound 429 / Retry-After handling (#190), and Direct Line verify diagnostics (#215).
Ships from ``main`` (2026-10-27) via PRs #223, #231, #232, #233, #234, #236,
#240, #243, #245, #246, #248, #252 (release bump), #253, and #254.

### Fixed

- **G2 keep-alive rotation with kept pre-tool answer.** At the ~115s rotation
  age, post the rotation final and plain-route the answer even when a marked
  answer segment is already in the buffer; fix sleeper zero-sleep collapse and
  retire streams on terminal exceeded-streaming-time 403 instead of opening a
  second informative sequence.

- **#217 — Copilot first-turn min stream age (live walk follow-up).** First turn
  after ``membersAdded`` waits until stream age reaches
  ``HERMES_A365_COPILOT_FIRST_TURN_MIN_STREAM_AGE_SEC`` (default 10s, max 10s);
  short non-first turns still use ``HERMES_A365_COPILOT_MIN_STREAM_AGE_BEFORE_FINAL_SEC``
  (default 3s). Refs
  [#217](https://github.com/Satscryption/Hermes-A365/issues/217).

- **#237 — `doctor` az CLI version parser edge cases (#222 follow-up).** Treat PEP 440
  ``aN`` alphas and dotted ``-b.1`` / ``~b.1`` betas as prereleases at the floor;
  match ``dev`` only when followed by optional digits (not ``developer``). Refs
  [#237](https://github.com/Satscryption/Hermes-A365/issues/237).

- **#238 — Outbound retry timing (#190 follow-up).** Turn-buffer plain ``send_reply``
  retries release the buffer lock across backoff but hold
  ``plain_reply_flush_in_progress``, re-validate buffer ownership and segment ids
  before the next attempt, and block concurrent flush/keepalive until the retry
  finishes (items 1, 3, 4 were already on main). Refs
  [#238](https://github.com/Satscryption/Hermes-A365/issues/238).

- **#239 — `TokenFactory.for_graph` error wording (#225 follow-up).** Docstring and
  ``RuntimeError`` name ``validated_path`` instead of implying body-based
  classification. Refs
  [#239](https://github.com/Satscryption/Hermes-A365/issues/239).

- **#241 — Copilot pending release and informative gap tests (#212/#235 follow-up).**
  ``_release_copilot_member_added_for_turn`` only clears pending when the consumed
  stamp still matches; gap-sleep tests fail if the epoch leg or
  ``_informative_stream_gap_raced`` is removed. Refs
  [#241](https://github.com/Satscryption/Hermes-A365/issues/241).

- **#212 — Copilot keepalive commentary edge cases.** Keepalive merge checks
  partition segments on a copy so live kinds are not promoted during
  informative posts; a buffer-level answer-delivered epoch (and stream-id
  change) aborts informative posts that wake from a stream-gap sleep after an
  inner ``streamType=final`` on a nested turn buffer; keepalive sleeper 429
  tests exercise heartbeat continuation throttling. Refs
  [#212](https://github.com/Satscryption/Hermes-A365/issues/212).

- **#235 — #217 follow-ups (first-turn flag, config bounds, tests).** Clear
  ``copilot_post_member_added`` / pending state on uncertain, plain-fallback,
  and buffer teardown paths; expire stale pending entries; re-apply pending
  ``membersAdded`` at final delivery time; clamp non-finite Copilot stream-timing
  env values to defaults (max 10s) per adapter instance; min-stream-age tests
  advance a fake monotonic clock instead of busy-looping on mocked sleep. Refs
  [#235](https://github.com/Satscryption/Hermes-A365/issues/235).

- **#217 — Copilot Chat first-turn live render.** Path B turn-buffer delivery
  waits until the informative stream reaches a configurable minimum age before
  posting the answer final. First turns after ``membersAdded`` / install use
  ``HERMES_A365_COPILOT_FIRST_TURN_MIN_STREAM_AGE_SEC`` (default 10s, cap 10s;
  ``0`` disables the hold). Short later turns (default duration ≤3s) keep
  ``HERMES_A365_COPILOT_MIN_STREAM_AGE_BEFORE_FINAL_SEC`` (default 3s).
  Preserves informative lead-in and keep-alive rotation (#214); Teams 1:1
  personal streaming is unchanged. Also: ``HERMES_A365_COPILOT_SHORT_TURN_MAX_DURATION_SEC``.
  Refs [#217](https://github.com/Satscryption/Hermes-A365/issues/217).

- **#190 — Outbound 429 / Retry-After handling.** Shared
  ``hermes_a365.outbound_retry`` helper retries Bot Framework replies and
  proactive sends on HTTP 429 only (no 5xx replay on non-idempotent
  creates), typing on 429 only (at most one retry), stream edits with
  capped ``Retry-After`` (no retry when the remaining stream lifetime is
  below the streaming minimum gap), and OneDrive upload PUTs on 429 and
  transient 5xx off the invoke ack path. Serve ``/api/messages`` shares one
  absolute ~14s ack deadline across operator webhook forward, token mint,
  and BF reply; each outbound attempt clamps its HTTP timeout to the
  remaining budget with a per-call ceiling (15s Bot Framework by default,
  60s for OneDrive upload PUT) and skips starting a new attempt when too
  little time remains.   A 429 whose ``Retry-After`` exceeds the remainder, or whose backoff sleep
  would leave too little time for another attempt, fails fast instead of
  sleeping; an exhausted serve deadline surfaces as a clean webhook error
  instead of an internal failure. Plugin file-consent invoke handling returns
  the HTTP ack immediately and runs card removal, decline notices, and upload
  follow-up in retained background tasks. Post-ack adapter sends (send,
  proactive, typing, Copilot turn-buffer keep-alive POST) share a separate
  25s retry budget clamped to the Copilot stream soft cap; answer-final outer
  429 retries reuse one absolute outbound deadline so a fresh 25s window
  cannot start a POST after the stream expires. When the shared cap leaves
  too little time for an attempt, answer-final delivery plain-falls back
  when no prior attempt may have landed, otherwise stays uncertain
  instead of duplicating a bubble; skipped POSTs are not treated as
  maybe-landed. Refs
  [#190](https://github.com/Satscryption/Hermes-A365/issues/190).

- **#215 — Direct Line verify allowlist rejection is WARN, not ERROR.** After a
  live ``--directline-probe`` conversation starts, **WARN** only when the
  activity response body explicitly carries ``unauthorized-end-user`` or
  ``end user is not authorized``. When the Connector relays a bot **403** as
  HTTP **502** with ``BotError`` / ``Failed to send activity: bot returned an
  error`` and ``httpStatusCode`` **403** (walk095: detail text is not relayed;
  same envelope for JWT and allowlist failures), ``runtime_auth`` stays
  **ERROR** with remediation to read the gateway inbound log line. Direct Line
  **401**, connector **403**, and token failures stay **ERROR**.
  ``path_endpoint_parity`` **warns** when the generated config has no
  ``messagingEndpoint``, with remediation that does not recommend ``a365
  publish``.

- **#222 — `doctor` az CLI floor follow-ups (#221).** Parses common PEP 440 /
  Azure CLI prerelease spellings (``rcN``, ``bN``, ``-dev``, ``~rcN``, etc.).
  Warns on GA below **≥ 2.55.0**, prerelease at the floor, and prerelease below
  the floor; newer prereleases (for example ``2.60.0rc1``) do not warn.
  ``az account show`` timeout / OSError detail adds the floor sentence only when
  the installed version is below the floor. The v1 support matrix documents az
  and .NET prerelease warn behaviour.

- **#225 — `TokenFactory.for_graph` JWT path binding.** When
  ``validated_path`` is not ``A`` or ``B``, fail closed to ``unknown`` (raise)
  instead of re-deriving the path from the unauthenticated activity body — the
  same rule plugin invoke already uses. Refs
  [#225](https://github.com/Satscryption/Hermes-A365/issues/225).

- **Copilot fast-reply and informative sanitization (walk095).** Fast marked
  turns post the answer preview on the delivery informative opener again (no
  heartbeat before the keep-alive interval). Sanitize informative posts so
  answer body text cannot appear on ``streamType=informative`` updates; apply
  sanitization only after ``keepalive_first_interval_elapsed``. Refs
  [#246](https://github.com/Satscryption/Hermes-A365/pull/246).

- **#247 — Keep-alive rotation timing and plain answer after rotation.** Use a
  rotation-aware keep-alive sleeper (~115s close before the 120s cap), stop
  keep-alive after rotation with neutral status text (no bare typing), deliver
  the answer on the plain path after rotation, and post non-empty informative
  progress/status when the stream outlives the first interval. Refs
  [#247](https://github.com/Satscryption/Hermes-A365/issues/247),
  [#248](https://github.com/Satscryption/Hermes-A365/pull/248).

### Changed

- **#214 — Copilot streamed lead-in before tool progress.** Marked-answer
  segments (``reply_to`` / ``expect_edits``) that precede Hermes tool-progress on
  the same turn are reclassified as commentary: they post on the informative
  stream, drop from the answer final, and no longer block keep-alive stream
  rotation; the same rule is re-applied after ``edit_message`` refreshes
  segment kind. Refs
  [#214](https://github.com/Satscryption/Hermes-A365/issues/214),
  [#223](https://github.com/Satscryption/Hermes-A365/pull/223).

- **#226 — Copilot pre-tool answers vs intent lead-ins.** Marked segments before
  the last Hermes tool-progress line on a turn stay in the answer final unless
  the text is a short, intent-shaped preamble (English “I'll …” / “Let me …”
  cues, at most 200 characters). Genuine declarative facts before a tool are
  joined into the final with later marked answers; walk094-style lead-ins
  remain commentary. Pre-tool answer-like segments no longer block keep-alive
  stream rotation past 120s. Refs
  [#226](https://github.com/Satscryption/Hermes-A365/issues/226).

- **#228 — Edited preamble on the informative stream.** After
  ``edit_message`` changes commentary text, ``informative_displayed`` is cleared
  so an edited demoted lead-in can post again under ``expect_edits``. Refs
  [#228](https://github.com/Satscryption/Hermes-A365/issues/228).

## [0.9.4] — 2026-10-26

Inbound webhook JWKS fail-closed and admission hardening (#86, #205, #206),
Hermes v0.22.3+ PyJWT pin (#148), and v1 matrix review follow-ups (#209).
Ships merged work on `main@50e32745` (2026-10-26) via PRs #208, #219, and
#221.

### Changed

- **#209 — #126 review follow-ups.** CI Hermes source smoke adds the plugin
  floor tag `v2026.4.30`. `doctor` parses only the `azure-cli` field from
  `az version -o json` (no extension-field false greens) and **warns** when a
  signed-in `az` is below `≥ 2.55.0`, including signed-out detail when version
  is known; `az account show` timeouts are reported separately. Adds a
  `dotnet --list-runtimes` probe against Microsoft's **.NET 8.0+** prerequisite
  (GA runtimes only; prerelease/rc warns). Matrix “What CI proves” and plugin
  evidence rows describe AST-check + contract files. Runtime-guard quiet-host test
  patches `compatibility.sys.platform`; register tests stay within CI's 300s
  pytest ceiling. Refs
  [#209](https://github.com/Satscryption/Hermes-A365/issues/209).

- **#148 — Hermes v0.22.3+ PyJWT pin and install docs.** Upstream
  `PyJWT[crypto]==2.15.1` on Python 3.14 (from tag v0.22.3; v0.22.5
  recommended) satisfies `pyjwt[crypto]>=2.15.0` so core combined resolve on
  Hermes >= v0.22.3 can omit `overrides.txt`. `overrides.txt` keeps
  `pyjwt[crypto]>=2.15.0` (required for older supported refs; no-op on
  v0.22.3+) and `fastapi>=0.143` for `hermes-agent[web]`. Document PyPI has no
  0.22.x release. CI Hermes source smoke includes tag `v0.22.5` (dropped
  `v0.22.2` from `.github/workflows/test.yml`). Refs
  [#148](https://github.com/Satscryption/Hermes-A365/issues/148).

### Fixed

- **#86 — inbound webhook JWKS, admission, and JWT path binding (#205,
  #206).** JWKS caches fail closed after TTL when refresh fails, with a 300s
  grace window; unknown `kid` forces refresh on both AAD and Bot Framework
  validators (coalesced waiters, 60s forced-refresh throttle). `make_app`
  reuses `PreAuthAdmissionMiddleware` (32 in-flight POSTs, 15s body deadline)
  on `activity-bridge serve` alongside existing body/size limits; reverse-proxy
  guidance updated. `BoundedRequestBodyMiddleware` pre-parses `/api/messages`
  bodies via `parse_inbound_activity_payload` so deep nesting returns 400
  instead of 500. Plugin invoke context requires the JWT-validated path
  (``validated_path`` on handoff; otherwise ``unknown``). README records
  accepted M3 dedupe, BF JWKS endorsement, and per-process dedupe residuals.
  Refs [#86](https://github.com/Satscryption/Hermes-A365/issues/86),
  [#205](https://github.com/Satscryption/Hermes-A365/issues/205),
  [#206](https://github.com/Satscryption/Hermes-A365/issues/206).

## [0.9.3] — 2026-10-25

v1 compatibility matrix (#126), Copilot Chat turn-buffer fixes (#181, #182, #186, #199, #202–#204), Teams walk092 fixes (#183–#185), Copilot publish-state hardening (#171, #196, #200), and inbound activity gating (#180, #188).
Ships merged work on `main@f612899` (2026-10-24) via PRs #195–#201, #207, and PR #210.

### Added

- **#126 — v1 compatibility matrix.** Published
  [`references/v1-compatibility-matrix.md`](references/v1-compatibility-matrix.md)
  (Python `>=3.11` with 3.11–3.14 in CI; 3.15+ untested, macOS/Linux
  supported hosts, Hermes plugin/multiplex floors, Microsoft tooling
  snapshots, CEA manifest 1.27). `hermes_a365.compatibility` centralizes the
  constants; `doctor` probes Python, host OS, and Hermes version floors
  (including multiplex when `gateway.multiplex_profiles` is enabled). CI runs
  ruff and pytest on Ubuntu for Python 3.11–3.14, macOS for 3.14 only (live
  macOS keychain tests skipped on GitHub runners), Linux libsecret live
  keychain, wheel fresh-install smoke, Hermes source smoke for `v2026.6.19`
  and `v0.22.2`, and Windows as an unsupported-host negative probe only.
  Windows remains unsupported for the OS keychain layer (no Credential Manager
  backend). Standalone CLI startup warns via ``_runtime_guard`` on unsupported
  hosts or Python builds outside the CI matrix. CI pytest runs with a 300s
  per-test timeout (`pytest-timeout`); Hermes source smoke asserts multiplex
  ``false`` default and two-profile
  upstream tests. Refs [#126](https://github.com/Satscryption/Hermes-A365/issues/126).

- **`gateway.platforms.agent365.extra.reactions_dispatch_agent_turn`** (default
  `false`). When enabled, a stored Teams `messageReaction` on a bot reply also
  dispatches Hermes' `reaction:added:<type>` / `reaction:removed:<type>` agent
  turn (#80). When disabled (the default), reactions are recorded on the #73
  feedback map and logged without invoking the agent.

### Fixed

- **Copilot Chat turn-buffer delivery as one informative stream final (#182,
  #199).** Post the merged non-personal answer as ``streamType=final`` on the
  informative keep-alive stream (or a flush-time opener), with plain
  ``send_reply`` only for rejected opens, user cancel, cap expiry, and overflow
  chunks. Per-turn ``answer_delivery`` records classify POST outcomes
  (``NOT_SENT``, ``MAY_HAVE_LANDED``, ``DELIVERED``, ``ALREADY_COMPLETED``,
  ``REJECTED_TERMINAL``, ``RETRYABLE``); honour ``Retry-After`` and bounded
  backoff within the 120s stream cap, then plain-post once. Latch
  ``may_have_landed`` on ambiguous finals to block duplicate delivery; reuse
  abandoned keep-alive stream ids until cap expiry instead of opening a second
  informative stream.

- **Copilot Chat informative commentary (#202, #203, #204).** Route
  commentary and tool progress to informative streams live; defer placeholder
  informative openers without a stream id so Copilot never shows an empty agent
  bubble (#202/#204). Finalize orphan keep-alive stream ids on turn-buffer drop
  and disconnect (#203). Flush undisplayed commentary to informative before
  answer finals; on unmarked turns merge commentary into the final body instead
  of posting it on the keep-alive wire. Skip scheduling the keep-alive sleeper
  when ``FIRST_SEC>=3600`` (manual-emit test mode).

- **Copilot Chat turn-buffer keep-alive (Refs #181).** Once-per-turn INFO stage
  lines (`scheduled`, `first_interval`, mint, activity POST, `turn_end`) reach
  `agent.log` (`hermes_a365` stays at ``NOTSET`` and inherits root; register only
  relaxes an explicit child level stricter than root). First interim
  Hermes send (thread metadata) opens the informative stream as live progress;
  commentary-first plus queued resend delivers only the resend as the answer.
  Cancel `keepalive_prompt_task` on drop/disconnect. Opener stream ids adopt only
  onto the same `buf_identity`, otherwise `_orphan_keepalive`; flush never drops
  prose unless it was posted on the informative stream (`informative_displayed`).
  Last non-tool-progress segment is always the answer when no marked answer exists.
  Re-check `hermes_a365` log level on gateway connect and first inbound. Coalesce
  informative refresh while a post is in flight. At most one keep-alive revival per turn while `depth > 0` or
  `processing_active`.
  `processing_active` clears in a `finally` on `on_processing_complete`.
  Progress-only flush sets `skip_stream_open` so a closed informative stream is
  not reopened. Cancel in-flight `segment_informative_task` on buffer drop and
  disconnect.

- **Copilot Chat informative vs answer text (#186).** Flush-time segment roles:
  tool-progress shape → informative only; `reply_to` / `notify` / `expect_edits`
  → answer; unscoped sends are commentary only when the same turn also has a
  marked answer (else they stay the answer). `informative_update` metadata
  remains an extra commentary hook. Personal 1:1 streaming is unchanged.

- **Copilot Chat publish version and catalog id handling (#171).**
  `publish --copilot-chat --apply` fails closed when there is no matching
  `copilot-chat-publish.json` record for the target catalog `manifest.id` and
  no `--app-version` (first upload of a new auto-minted catalog id still
  stamps the CLI template). Apply refuses to overwrite state when the on-disk
  `manifestId` differs, except when you pass a new `--manifest-id` with
  `--app-version` or `--manifest-id auto` mints a fresh CEA id. Reuse writes
  preserve `ceaCatalogIdMinted` across consecutive auto applies. `--manifest-id
  auto` (and the combined `--aiteammate --copilot-chat` default) reuses only a
  prior **auto-minted** CEA id recorded for the same tenant and Hermes
  profile, never the AI Teammate / Path-B template catalog id (#26). Publish
  state schema v2 adds `tenantId`, `profile` (`publish --profile` or
  `HERMES_PROFILE` / `HERMES_GATEWAY_PROFILE`), and `ceaCatalogIdMinted`.
  Legacy schema v1 is unscoped: apply requires `--app-version` to seed v2
  state instead of implicitly claiming the current tenant/profile on read.
  Fresh-mint state replacement follows resolver `freshly_minted` (including
  combined `--aiteammate --copilot-chat` default).   Mismatch hints never steer
  operators toward reusing the AI Teammate catalog id on the CEA zip.

- **Copilot Chat publish state follow-up (#196, #200).** Schema v2
  `tenantId` scope now canonicalises GUID spelling (case, braces,
  hyphenation) on write and compare so it matches `tenant_ids_match`.
  Path-B-only `--manifest-id` mismatch hints keep the “pass the stored
  id” recovery instead of the combined-publish AI Teammate collision
  wording.

- **#180 — Teams reactions no longer start an agent turn by default.** Recording
  and #80 logging still run; only `reactions_dispatch_agent_turn` restores the
  synthetic turn. Empty-text `message` activities with no attachments are acked
  without dispatch so connector follow-ons cannot produce unprompted replies.
- **#188 — Non-message inbound types no longer open agent turns or hit the
  operator webhook.** The gateway allowlists user turns to `type=message` only
  (invoke, `messageReaction`, card submit, and lifecycle handlers are unchanged);
  `activity-bridge serve` still forwards only `message` and `invoke`, matching
  `references/webhook-contract.md`.
- **FileConsentCard removed after Allow/Decline (#183).** On
  ``fileConsent/invoke``, the adapter best-effort deletes the consent
  card activity (``replyToId``) via the Bot Framework DELETE endpoint,
  then posts the FileInfoCard on accept or a short decline confirmation
  on decline (once per ``consentId``, including BF invoke retries).
  Failed accepts remove the card too. Delete failures are logged and do
  not block the invoke ack.
- **Teams 1:1 stream overflow split at ~4k (#184).** Raise
  ``streaming_overflow_limit()`` only for Teams **personal** streaming
  session tasks via a ContextVar (32 768 UTF-16 code units, under
  Microsoft's ~80 KB text guidance with headroom). Copilot Chat,
  group/channel, and turn/coalesced buffers stay at ``MAX_MESSAGE_LENGTH``
  (4000). Length accounting uses UTF-16 code units via ``message_len_fn``.
- **Teams 1:1 typing indicator after a streamed final (#185).** On personal
  chats, ``send_typing`` is a no-op while a BF stream is open and for the
  rest of the turn after ``streamType=final`` lands, so Hermes'
  ``_keep_typing`` loop does not post late pulses once the answer bubble
  is complete. Suppression clears when the next personal turn starts and
  after ``on_processing_complete`` finishes the turn-end finalize (including
  failed finalize).

## [0.9.2] — 2026-10-19

Publish smoke installs hash-pinned packaging from the requirements file.
Tag `v0.9.1` exists (commit `680422a4`, merged PR #172, GitHub prerelease)
but that version never published to PyPI. Publish run
[39265071375](https://github.com/Satscryption/Hermes-A365/actions/runs/39265071375)
failed in the build job at Smoke-install the wheel: stock venv pip rejected
the CLI `--hash` flags (`no such option: --hash`). Integrity and the
Python 3.11 and 3.14 tests passed; publish and release were skipped.
PyPI latest remains 0.9.0. This 0.9.2 patch is the fix-forward. The
`v0.9.1` tag is not moved, deleted, or retargeted.

Entries for #80, #82, and #83/#161 were added after the fact: they shipped
in v0.9.2 (`f4d85bcd`) but had been listed under `[Unreleased]`.

### Added

- **Docs: user-delegated OBO on Path B is out of scope for 1.0 (#88, #174).**
  README, `SKILL.md`, and `references/m365-surface-coverage.md` state
  that Copilot Chat with downstream calls as the signed-in user reaches
  the same surfaces as Path B. That auth mode is deferred
  ([#174](https://github.com/satscryption/Hermes-A365/issues/174)).

- **#82 — Copilot→Teams session pin.** A continuation token stores the live
  Hermes session for the Copilot origin (`SessionDB.find_session_by_origin`).
  `handoff/action` consumes the token once, requires the same tenant and
  Entra user, and — only while that session is still live — dispatches an
  internal Teams `MessageEvent` with `metadata["gateway_session_id"]` after
  the invoke ack. Unknown, expired, cross-user, cross-tenant, missing, and
  ended sessions ack without rebinding. Explicitly ended conversations are
  not reopened. Hermes `v2026.7.20`
  (`75efd73961a88a531276d0e2e1cd30d1ec18019e`) is the safety floor: a
  missing `hermes_state_registry` fails closed and the pin is skipped.
  Resolving the origin session through `hermes_state_registry.acquire`
  requires `db339f0051e76733923d3d8c4e4319e3e45444a3`, first tagged in
  `v2026.9.7` (`references/hermes-runtime-compatibility.md`).
  A live Copilot→Teams 1:1 round trip remains residual for #116 / #89.

- **#80 — Teams `messageReaction` add/remove.** After the JWT, service URL,
  end-user, and replay gates, a reaction is stored on the #73 feedback
  record only when `replyToId` is a reply this process sent in the same
  conversation and tenant. The record keeps the latest add/remove and the
  normalized reaction type. Hermes' reaction convention emits
  `reaction:added:<type>` / `reaction:removed:<type>` (an agent turn) for
  each stored change. That turn's message id is the cached user activity,
  so the reply is not aimed at the reaction activity. A later thumbs
  submit merges into the same row and keeps `native_reactions`. Replayed,
  malformed, cross-tenant, and unrelated reactions do not change another
  feedback record. The correlation map is bounded and cleared with the
  feedback map, and a chat teardown drops that chat's reply ids. Edits
  and deletes stay in #122.
  A live Teams reaction round trip was not run here; it remains for the
  #116 / #89 walks before this is treated as production-validated.

### Fixed

- **Plugin and serve emit one invoke ack for failure and benign outcomes (#132).**
  A handler crash, a file-consent crash, a deduped invoke, a decline, an
  unknown file consent, and operator-webhook error are HTTP 200 with a
  JSON `{}` body on both runtimes. Teams reads that status as the invoke
  status, so these paths do not return a 5xx, and it rejects a JSON `null`
  invoke payload (`Payload cannot be null`). The plugin no longer answers
  a handler crash with `500` and `{"error": "invoke handler error"}`.
- **Copilot Chat turn-buffer replies use one informative stream final (#182).**
  Non-personal turn buffers now deliver the merged answer as
  `streamType=final` on the same `streamId` as informative keep-alive
  updates (or a flush-time informative opener when none exists), instead
  of a plain `send_reply` after a keep-alive-text final. Plain
  `send_reply` remains for rejected opens, user-cancelled streams,
  two-minute cap expiry, and overflow chunks after the final. Teams 1:1
  `streamType=streaming` edits are unchanged. Live Copilot Chat
  placeholder fill is still required before treating this as closed.

- **Teams 1:1 streaming edits log the connector failure, and a short reply sends `streamType=final` (#83, #161).**
  A personal edit that fails now logs `http_status`, `bf_error_code`, and
  `bf_error_body`. Transient failures on an already-open stream (transport
  errors, 429, and 500/502/503/504) are retried. A 403 still drops the
  stream, except a retried final whose message says the stream is already
  completed: that edit is success. The guard is that turn's reply
  anchor, so a later final for the same anchor does not open another
  bubble. A follow-up whose reply_to is a different activity still
  posts, including when the 403 is accepted after the nested start.
  User cancel stays a failure. Any other intermediate
  failure keeps the stream so a later final can close the bubble. A failed
  opening edit does not keep an id-less entry; a later 201 is captured and
  a finalize posts `streamType=final`. Personal chats do not fall over to
  the Copilot Chat coalesce buffer. A final personal send (`notify`, no
  `expect_edits`) — the short/single-chunk shape — posts
  `streamType=streaming` and then `streamType=final`, and success requires
  the final activity to be accepted. If that open fails and the plain
  reply is delivered, the returned id is tombstoned so the follow-up
  finalize does not open a second stream. A personal stream still open at
  the outer turn end is closed the same way. A nested follow-up complete
  does not close the outer 1:1 stream. While that outer stream is open,
  nested previews are held and one plain reply is posted for the
  follow-up final, so a later edit is not stuck on the first chunk.
  `content_delivered` is not used as
  a success signal. A live failure-rate walk is still required before
  calling streaming reliable.

- **The publish smoke installs hash-pinned packaging from a requirements file.**
  pip accepts `--hash` only inside a requirements file, which is how
  "Install pinned build toolchain" already installs
  `.github/workflows/publish-requirements.txt`. The smoke step copies
  that file's `packaging==26.2` pin (both sha256 lines) into a temporary
  requirements file and installs it with `--require-hashes --no-deps -r`.
  The fresh venv still installs the built wheel first, then runs
  `scripts/release_integrity.py smoke`. Hash pinning stays.

## [0.9.1] — 2026-10-19

Operator walk and release integrity (#124). The §1–§3 walk passed on
`main@24126496` (2026-10-19): Path A blueprint + Path B Azure Bot Service,
three CEA manifest generations (auto patch-bump #109), MAC upload and
"Update in store" updates, Teams + Copilot Chat smoke replies; §5 teardown
complete. Ships merged work from #98, #109, #117, #127, #155, #158, #159,
#160 and related PRs (#168, #170). Tag / PyPI / GitHub Release remain for a
human after merge.

### Added

- **Docs: CEA provisioning contract (#117).** §11.0 in
  `references/live-tenant-test.md` and the Path B quick start in
  `README.md` document the Azure Bot Service prerequisite for
  `publish --copilot-chat` (`bot-service create --appid` +
  `publish --bot-id`), separate MCP endpoint registration from
  `register --m365`, and CEA `version` bump semantics on re-upload
  (state keyed by stable `manifest.id`; `--app-version` when MAC is ahead
  of local state).
- **Docs: `register --apply` Entra reconcile (#127).** `SKILL.md` now
  spells out the MCP vs bot permission-marker resume rules, unowned-app
  abort, and the conflict-resolution table matches marker-based no-op
  (not "grants already exist").
- **Docs: #124 operator walk runbook updates.** `references/live-tenant-test.md`
  and `README.md` now document copying the blueprint client secret into
  profile `.env` (or keychain) immediately after `a365 setup blueprint`
  before `setup permissions` (D24); `gateway.standalone: true` when Hermes
  Agent refuses a per-profile `hermes gateway run` (D28); MAC **Update in
  store** for same-agent package updates (D34/D36); first-contact Teams
  home-channel notice (D32); CEA zip path `<cwd>/manifest/manifest.zip`
  (D25); manifestVersion **1.27** and Path-B publish examples without
  `--manifest-id auto` (D8/D9); `--app-version` when MAC already holds an
  equal or higher version (`manifest-schema-currency.md`, D7).

### Breaking

- **A sender allowlist that exists only in the process environment is refused (#160).**
  `A365_ALLOWED_USERS` and `A365_ALLOW_ALL_USERS` are read from
  `~/.hermes/.env`. A value set only in the process environment, with that
  file missing or silent, no longer opens the gateway or `activity-bridge
  serve`. To keep the previous allowlist: put `A365_ALLOWED_USERS` or
  `A365_ALLOW_ALL_USERS` in `~/.hermes/.env`, run `chmod 600 ~/.hermes/.env`,
  and remove the process-env value or set it to the same policy. A process
  value that disagrees with the file is refused. A silent process adopts
  the file.

### Security

- **The gateway and the activity bridge share one sender allowlist (#160).**
  Both enforce `A365_ALLOWED_USERS` / `A365_ALLOW_ALL_USERS` from the profile
  `~/.hermes/.env`. A silent process adopts that file. A policy that exists
  only in the process environment is refused by both runtimes, whether the
  profile file is missing or present and silent. Startup also refuses when
  the file and the process disagree, when the per-agent file sets a policy
  the profile does not, or when the two files differ. An unscoped gateway
  (no slug) still refuses if any per-agent env states a conflicting policy,
  including when that agent directory is a symlink. A directory name that
  fails the slug check does not count as that path, so a sibling symlink
  whose name contains a backslash cannot hide the real agent.
  If neither file sets a policy, both runtimes deny every end user. An empty
  allowlist is not allow-all. A Hermes allow does not widen the shared policy,
  and a Hermes deny does not reject a sender the list admits. When Hermes
  authorizes opaque `from.id` and the list names that sender's AAD object id
  or UPN, the gateway and `serve` both admit them.
- **`activity-bridge serve` refuses a group- or world-readable profile `.env`.**
  Startup exits before bind when `~/.hermes/.env` is readable by group or
  other. The error names the mode and the path and tells the operator to
  run `chmod 600` on that file. It does not print allowlist values or any
  other file contents. The gateway already rejected this mode.

### Fixed

- **`register` reads Entra before it provisions, and a re-run is idempotent.**
  The command GETs the blueprint (and the derived identity name) before any
  `a365` call. An agent-identity blueprint whose appId is the per-agent
  `A365_APP_ID`, whose display name matches, and which already has
  MCP and bot permission-step markers is left unchanged: no second
  application, no consent grant, and no new client secret. A same-name
  application without that anchor, more than one match, a tier or slug
  mismatch, audience drift, a missing service principal, or a
  paged/unreadable Graph result fails closed with an error that says what
  to fix. `--update-permissions` is required to re-grant on an owned
  blueprint and does not override an ownership, tier, or name refusal.
  Microsoft Graph admin consent, which `a365 setup blueprint` writes, is
  not treated as finished MCP or bot permission setup: a re-run executes
  only the permission step whose marker is missing and does not re-run
  `setup blueprint`. Reads are GET-only with a tight `$select` (no
  credentials or tokens). The generated-config GUID is not an ownership
  anchor. A dangling per-agent env symlink fails closed. When the
  blueprint cast returns `uniqueName`, that value is the slug and a
  different value fails closed; a missing `uniqueName` is not invented
  from the display name (`a365 setup blueprint` does not set it).
  Registration Graph GETs are captured as sensitive commands so an error
  body is not streamed before redaction.
  Refs #127, #159.
- **GitHub Release `SHA256SUMS` lists basenames.** The wheel, sdist, and
  checksum file sit side by side, and `sha256sum --check SHA256SUMS` in
  that folder verifies them.
- **Prerelease distributions compare as PEP 440 versions.** Tag
  `v1.2.3-rc.1` accepts wheel and sdist metadata, filenames, and the
  installed version `1.2.3rc1`. The tag, changelog heading, and source
  version strings stay SemVer, and a different version still fails.
- **Copilot Chat publish auto-increments the Teams app `version`.** Each
  successful `publish --copilot-chat --apply` now stamps a strictly higher
  manifest `version` than the last upload for the same catalog `manifest.id`,
  so Microsoft Admin Center accepts update packages without zip surgery. The
  source of truth is
  `$HERMES_HOME/agents/<slug>/copilot-chat-publish.json` (override the slug
  with `--slug`; override the version with `--app-version`). Closes #109.

- **Orphan agentic-user ownership accepts the real owner again.** When
  `agentRegistry` no longer lists an instance for a typed orphan user id,
  cleanup now follows `users/{id}.identityParentId` to
  `servicePrincipals/{id}/microsoft.graph.agentIdentity` for the parent
  blueprint proof (instead of treating the user object id as a service
  principal). Live `az rest` Graph 403s surface the same permission hint as
  in-body error JSON (`AgentRegistry.Read.All`, `User.Read.All`,
  `AgentIdentity.Read.All`, or broader directory read). Wrong-blueprint and
  unproven lookups are still refused.
- #155: a buffered Copilot Chat turn that is still open inside the ~45s
  idle window posts a Bot Framework streaming informative update from
  a background task, then a `streamType=final` activity immediately
  before the merged `send_reply`. Later updates reuse the `streamId`
  from the opening 201. The sequence rotates when another interval
  would leave that final outside the two-minute cap. A final that
  fails or is skipped keeps the stream id and the buffered segments;
  the reply is posted only after the stream is closed. An opening
  response that does not yield an id, including an httpx read or write
  timeout on the opening POST, does not start a second stream. A
  connect or pool timeout does not. The id-less wait does not send
  typing: that activity swallows the later reply, and there is no
  stream id to continue. The reply waits out the two-minute cap.
  A user-cancelled stream is not replaced. Uninstall sends one
  best-effort final for a stream that already returned an id. The
  informative text is a keep-alive, not the answer. Short turns send
  nothing. Personal chats are unchanged. `send` does not await the
  keep-alive POST.
- **#158:** ``installationUpdate`` remove hard-interrupts the in-flight Hermes
  model turn (the same ``request_hard_interrupt`` path as the inactivity
  watchdog) on every matched conversation, not only the asyncio session
  waiter. The interrupt runs on a worker thread inside a 5s bound so a
  blocked commit fence cannot stall the gateway loop; on timeout uninstall
  logs and continues. Sibling turns are interrupted together only after the
  cancellable outbound phase returns, and still before personal teardown
  waits, so one session cannot serialise the rest. The commit stays
  shielded until every matched turn is signalled, including a second
  cancel. A second cancel before that commit leaves the sibling turn
  running. If a turn was already interrupted, rollback drops its deferred
  turn-buffer retry so that retry cannot post. A retired session cannot
  open another buffer or flush one through the reply post. A failed
  keep-alive close does not schedule a deferred flush retry once that
  chat is retiring. The fallback
  interrupt calls the bound ``agent.hard_interrupt``. The session-key mapping stays until that turn has finished
  or the interrupt succeeded with no worker left, including when
  ``_active_sessions`` was already released, and is not dropped when cancel
  fails or a drain task replaced the slot. Live session tasks count toward
  the active-turn cap.

### Added

- **#98: release-integrity preflight and GitHub Release finalization.**
  A `v*` tag is published only when it is strict semver, the tagged commit
  is reachable from `origin/main`, and that version is exactly
  `project.version`, `hermes_a365.__version__`, and one
  `## [X.Y.Z] — YYYY-MM-DD` section in this file. The check runs in a
  credential-free job, before the protected `pypi` environment, and the
  worktree must be that commit. The same workflow runs the hermetic 3.11
  and 3.14 suite, builds with the hash-pinned toolchain and
  `SOURCE_DATE_EPOCH` taken from the commit, validates core metadata
  (including `Requires-Python` covering 3.14), and smoke-installs the
  wheel. After PyPI accepts those artifacts, the workflow rewrites the
  single GitHub Release for the tag: changelog notes, title
  `vX.Y.Z — <theme>`, semver Latest/prerelease classification, and the
  wheel, sdist, and checksums. Assets are uploaded only when their sha256
  matches the files PyPI has for that version, and only when the tag
  resolves to the workflow commit. An approval-test dispatch does not
  rewrite the release. The workflow does not create tags. The
  `Protect release tags` ruleset has no bypass, so the operator mints the
  tag by publishing a GitHub Release. See
  [`references/releasing.md`](references/releasing.md). A rerun edits that
  release and skips files already on PyPI. `pyjwt[crypto]>=2.15.0` is
  unchanged.

## [0.9.0] — 2026-10-16

Security + reliability hardening (the first rung of the 0.9.x → 1.0 ladder).
Gated by the #123 focused hardening walk, which passed every row on
`main@ff020c7` (2026-10-16, both paths, production tenant, dev resources torn
down afterwards).

### Merged for the walk (PRs #149–#157)

- #149: unanswered approval chats are kept out of registry eviction (#130).
- #150: Python 3.14 support; documents the Hermes PyJWT override. The
  `pyjwt[crypto]>=2.15.0` floor is kept (refs #148, still open upstream).
- #151: `register` no longer claims it auto-detects a tenant.
- #152: Teams instance agent identities can mint outbound tokens.
- #153: walk fixes for orphan ownership (cleanup refuses unproven orphan
  owners) and verify error reporting.
- #154: Copilot Chat typing is limited to personal chats.
- #156: uninstall retires every cached chat for the same user and bot,
  matched on the exact aadObjectId and app GUID.
- #157: non-personal (Copilot groupChat) turns are buffered into one reply,
  with a deferred retry, no re-post after an ambiguous POST timeout, and
  token-mint timeouts treated as definite failures.

### Known follow-ups (not blocking)

- #155: keep Copilot Chat alive for buffered turns longer than ~45s.
- #158: fixed in 0.9.1 (see [0.9.1] above).
- #159: the orphan-cleanup Graph ownership check also refused the real
  owner (fixed in 0.9.1).
- #160: the bridge allowlist was read only from the per-agent env (fixed in 0.9.1).
- #161: Teams 1:1 replies can stay greyed with a Stop button.

### Uninstall scope (walk row 2b)

- **An ``installationUpdate`` remove retires every cached conversation for
  that user and bot, not only the chat named on the activity.** Copilot
  Chat uninstall arrives on the personal ``a:…`` conversation while the
  in-flight turn lives on the sibling ``19:…`` groupChat. The adapter now
  drops the buffered or pending reply and posts nothing, clears their
  buffers, and blocks a late post through the existing ``_retiring_chats``
  teardown. The in-flight model turn is not cancelled (follow-up #158).
  Matching fails closed: both
  sides must carry the same ``aadObjectId`` (a shared ``from.id`` never
  selects a sibling, and disagreeing object ids do not fan out) and the
  same normalized app GUID (``28:`` / ``28:orgid:``). A non-GUID app id or
  a JWT ``aud`` cannot by itself retire another conversation. In-flight
  outbound posts on every matched chat are cancelled together before
  per-chat teardown. If that handling is cancelled after siblings are
  armed, teardown finishes or the arming is rolled back so those chats do
  not stay in ``_retiring_chats``. A different user or a different bot is
  left in place. Removing the bot from a single chat
  (``conversationUpdate`` / ``membersRemoved``) still evicts only that chat.

### Walk findings (#102, #123)

- **Orphan deletion requires a Graph ownership proof.** `cleanup` (including
  its bot-service step) no longer plans deletion of an agent instance, agent
  identity, or agentic user just because the object id was typed twice.
  The only local anchor is per-agent `A365_APP_ID`. A sidecar `msaAppId`
  counts only when it is that same id. Object and identity GUIDs in the
  cwd `a365.generated.config.json` are not anchors. Graph is asked for the
  application object id of `A365_APP_ID`, and a record matches only when
  its `agentIdentityBlueprintId` or `managedBy` is that app id or object
  id. `agentIdentityId` is not proof. The returned instance `id`, each
  filtered instance's `agentUserId`, and a service principal `id` must
  equal the typed id. A live user of a different agent is refused, and a
  lookup that cannot prove ownership is refused. Double entry remains a
  second gate after that proof.
- **Direct Line verify distinguishes an allowlist 403.** After the bot token
  check succeeds, HTTP 403 is reported as "auth OK, probe user
  `hermes-a365-verify` is not allowlisted", with guidance to set
  `A365_ALLOWED_USERS` or `A365_ALLOW_ALL_USERS`. It is not reported as a
  Bot Framework credential rejection. The gateway logs that case as
  `403 reason=unauthorized-end-user`.
- **`publish --apply` names a missing `a365` CLI.** When the a365 binary is
  not on PATH, the command says so instead of "could not verify the active
  Azure tenant". The runner rejects every invocation, including
  `az account show`, until the CLI is installed.

### Path A instance identities

- **Teams Create-instance agents can mint under their own Entra
  agentIdentity.** A live 0.9.0 walk showed `recipient.agenticAppId` is the
  instance app id, while `recipient.agenticAppBlueprintId` names the
  blueprint. Graph `servicePrincipals(appId=<instance>)` returns
  `#microsoft.graph.agentIdentity` with `agentIdentityBlueprintId` equal to
  that blueprint, and a T1 → T2 → user_fic chain succeeds under the instance
  identity once it is allowlisted. The H1 guard required
  `agenticAppId == blueprint`, so every reply from such an instance was
  refused. Operators set `A365_AGENT_IDENTITY_IDS` (comma-separated; gateway
  `extra.agent_identity_ids` is the fallback when the env var is unset).
  `parse_agent_identity_ids` fills `BridgeConfig.agent_identity_ids` from
  `load_bridge_config` and from the adapter bridge-config builder. The guard
  stays deny-by-default: it accepts the configured blueprint id or an
  allowlisted instance id, and it refuses when the body carries an
  `agenticAppBlueprintId` that differs from the configured blueprint. The
  mint identity is the accepted `agenticAppId`. It is never taken from the
  body blueprint field. `hermes a365 doctor` warns when a listed agent
  identity of the configured blueprint is absent from that allowlist.
  Refs #107, #123.

### Secrets at rest (#19)

- **A `SecretsProvider` seam now backs both client secrets.** New
  `hermes_a365.secrets_provider` defines a `resolve(tenant, app_id)`
  interface, ships a keychain-backed default (`KeychainSecretsProvider`,
  wrapping the existing macOS `security` / Linux `secret-tool` module), and
  exposes `set_default_provider(...)` so an embedding application can plug in
  Vault / AWS Secrets Manager / Azure Key Vault / 1Password without this
  package depending on any of them. It is wired into **every** secret read
  that resolves a credential: the gateway adapter (both identities at
  connect), the standalone `serve` bridge
  (both identities in `load_bridge_config`), and `activity-bridge verify` —
  the docs-designated bridge preflight / CI gate, which must agree with what
  the runtime will actually use or it fails a healthy deployment. Its probe
  now also reports which tier answered (`secret loaded from provider:
  os-keychain` vs `from generated config`).
- **Precedence: the existing plaintext source wins; the provider fills only a
  miss.** Deliberate, and the reason this can land without a walk-gated
  behaviour change: every operator today resolves secrets from
  env / `~/.hermes/.env` / the per-agent `.env` / `a365.generated.config.json`,
  and those values keep winning byte-for-byte. It is also rotation-safe — a
  secret freshly written by `register --apply` can never be shadowed by a
  stale keychain entry, which a keychain-primary ordering would have allowed.
  An unavailable backend, a timeout, or an unusable key (Path-A-only operators
  have `bf_app_id=""`, which the keychain's `account_name` rejects) degrades to
  a miss rather than raising; a misbehaving third-party provider — one that
  raises, or returns a non-`str` that would otherwise be carried into an OAuth
  POST body — is caught and logged (never the value) rather than taking down a
  credential read. Every keychain subprocess is now time-bounded, and timeout
  failures are converted at the backend boundary to a sanitized
  `KeychainTimeoutError` so macOS's secret-bearing `security ... -w <secret>`
  argv cannot escape through `TimeoutExpired`. Gateway provider reads are
  deferred until connect and run in a worker thread, keeping a locked
  `security`/`secret-tool` process off the shared asyncio loop. The gateway's
  Path A read caches a provider **hit** only: a
  failed lookup is indistinguishable from a genuine miss (both `""`), so
  caching one would pin a transient outage for the life of the adapter.
  Both Path A and Path B cache provider hits only; a miss is re-consulted on
  the next connect, and reconnect clears successful provider hits so a
  provider-only rotation is observed without replacing the adapter object.
  Generated-config secrets are re-read rather than copied into the
  environment-owned field, so file rotations are observed on the next
  connection too.
  Re-consulting costs one keychain lookup per identity per connect attempt,
  not per turn.
- **Profile isolation now covers every A365 gateway credential.** On Hermes
  releases with `gateway.multiplex_profiles`, tenant/app ids, both client
  secrets, authorization settings, and profile-local tuning resolve through
  Hermes' context-local secret scope. A scoped miss never borrows the default
  profile's process environment. Conversation state, bridge logs/PIDs, and
  media caches are rooted under the active profile's `HERMES_HOME`; setup
  drift and slug discovery use that same profile home. Single-profile and
  unscoped default-profile behavior remains compatible. The active profile's
  `.env` must be mode `0600` before any scoped value is consumed.
- **Credential failures are early and value-free.** `activity-bridge verify`
  now reports the Path B secret's source/reachability without returning the
  value, and both runtimes reject a half-configured BF identity before the
  first Microsoft request. `BridgeConfig.__repr__` omits both secrets,
  generated config and per-agent `.env` files must be mode `0600` regardless
  of their final parsed values (so duplicate keys cannot hide earlier secret
  material), and keychain store failures discard untrusted backend output that
  could reflect the supplied secret. Production keychain backends execute the
  absolute binary discovered during probing, closing the discovery/execution
  PATH race. Path A verify/startup errors distinguish an unreachable provider
  from an empty one, avoiding advice to rotate a credential that may still
  exist in a locked store.
- **This closes the gap where the keychain was write-only.** `keychain.py` has
  shipped a store since v0.1 but **nothing ever read from it** — an operator
  who stored a secret there got no benefit. The README claimed the wrapper
  "mirrors the secret into the OS keychain"; that was never true and is now
  corrected, along with the stale "per-agent `.env` never carries the secret"
  bullet (it does carry `A365_BF_CLIENT_SECRET` on Path B deployments). A new
  "Secrets at rest" section documents the store/remove/restore flow the #123
  walk §5 exercises.
- **The setup wizard no longer misdiagnoses the flow it now documents.**
  `agentBlueprintClientSecret: null` in the generated config used to mean one
  thing — the Microsoft#408 persistence regression — so the wizard printed that
  diagnosis and told the operator to re-run
  `register --apply --auto-recover-secret`. With a secret held at rest that null
  is the *expected* state, and following that advice mints a **new** secret,
  orphaning the stored one. The wizard now consults the provider first and
  reports one of three things: a secret resolves at rest (noting that its
  *validity* was not checked); the provider could not be consulted at all — a
  locked or unavailable keychain, which is **not** evidence of an empty store
  and so deliberately withholds the `--auto-recover-secret` advice; or the
  store answered and is genuinely empty, which is when #408 is the right call.
  Keychain reachability comes from the target lookup itself, never an unrelated
  sentinel key that could succeed after a target-specific access denial.
  The paste prompt remains available when the store answers (found or empty),
  but is suppressed while the provider is unreachable so a replacement cannot
  silently shadow a credential in a temporarily locked store.
- **A provider written to the documented interface can't break the preflight.**
  `activity-bridge verify` interpolated `default_provider().name` unguarded, so
  a third-party provider implementing only the `resolve(tenant, app_id)`
  contract the README specified took the bridge preflight down with an
  `AttributeError` — on precisely the keychain-only deployment the seam exists
  to support, and unwrapped, so it escaped as a raw traceback rather than a
  probe result. All four call sites now share one `provider_label()` helper
  that falls back to the class name; `name` is documented as part of the
  interface. `hermes a365 doctor`'s `--auto-recover-secret` advice is unaffected
  — it keys off the detected `a365` CLI *version*, not off a null secret.
- Post-1.0 stretch scope, explicitly **not** in this slice: making the
  provider the *primary* store (routing `register --apply` rotation and the
  setup wizard's plaintext writes through it) and shipping non-keychain
  backends.

### Security / docs

- **#121 adds reviewer-gated PyPI publishing.** The `publish` job now targets
  the protected `pypi` GitHub environment, whose required-reviewer rule gates
  the job before its OIDC permission or PyPI action is available. A typed,
  manual `approval_test` path enters that same job and environment from a
  branch build, verifies the built artefact, and independently skips the PyPI
  action so approval and rejection can be exercised without creating a
  package or GitHub Release.
- **#125 establishes the pre-v1 repository security baseline.** The public
  security policy now defines supported versions, a private disclosure route,
  response expectations, and coordinated disclosure guidance. Test and
  dependency-review workflows run with explicit read-only permissions, and
  every action is pinned to a full commit SHA. GitHub repository controls add
  protected source/release refs, private vulnerability reporting, dependency
  alerts and security updates, secret scanning with push protection, CodeQL
  default setup, and dependency review for pull requests. The initial
  Dependabot scan identified 15 advisories in the bridge lock; the lock and
  package security floors now require fixed releases of Cryptography, PyJWT,
  Starlette, and IDNA (with the compatible FastAPI floor). Initial CodeQL
  triage also removed exception text and upstream response excerpts from the
  externally visible `reply_failed` response; sanitized diagnostics remain in
  server logs.
- **#148: ship 0.9.0 on Python 3.14 and keep the security floors.**
  `requires-python` stays `>=3.11` (which includes 3.14) and CI now runs
  ruff and pytest on 3.11 and 3.14, the Hermes gateway runtime. Floors stay
  at `pyjwt[crypto]>=2.15.0` and the other #125 minimums, including
  `fastapi>=0.141.1` and `idna>=3.15`. Hermes `main` still pins
  `PyJWT[crypto]==2.13.0` on Python 3.14.
  [NousResearch/hermes-agent#134394](https://github.com/NousResearch/hermes-agent/issues/134394)
  tracks the PyJWT pin only and is not the FastAPI exit. Separately,
  `hermes-agent[web]` pins `fastapi==0.133.1`, which does not meet
  `fastapi>=0.141.1`. Until each of those pins moves, install with the
  repo's `overrides.txt`:

  ```text
  pyjwt[crypto]>=2.15.0
  fastapi>=0.143
  ```

  ```bash
  uv pip install --override overrides.txt 'hermes-a365[bridge]'
  ```

  `fastapi>=0.143` covers the web extra and is above our floor. refs #148.
  #148 stays open. `--no-deps` is not the install path.
  [`references/hermes-runtime-compatibility.md`](references/hermes-runtime-compatibility.md).
- **v0.9.0 hardening migration notes.** Inbound bearer headers are bounded and
  structurally validated before issuer routing; callers receive fixed auth
  failures while bounded diagnostics remain server-side. End-user allowlists
  apply to user messages, invokes, reactions, and card submissions, while
  JWT-authenticated lifecycle/control traffic is acknowledged as platform
  traffic. Bot Framework conversation types and sender aliases are normalized
  into the same Hermes authorization identity used for dispatch. Operator
  webhooks now require HTTPS except for explicit loopback development mode, and
  Azure mutations require the canonical tenant/subscription pins described
  below. Existing schema-v1 Bot Service sidecars remain usable: live tenant,
  ARM id, and app id are verified first; successful mutating rewrites back up
  and bind them as schema v2 only after
  `--confirm-legacy-binding=<agent-name>`, while cleanup backs them up before
  removal under its existing `--confirm=<agent-name>` gate. On
  macOS, keychain reads/deletes and runtime miss-fill work by default; only the
  secret-bearing `security add-generic-password` write path requires
  `HERMES_A365_ALLOW_INSECURE_MACOS_KEYCHAIN_CLI=1`.
- **#100 regression locks / #107 client-side characterization.** The
  #100 hardening (H1/H1-tenant/M1/M2/L4) shipped in v0.8.2; a scoping deep-read
  confirmed it live at the v0.8.5 tip. **#107** — no currently validated inbound
  claim is documented as `recipient.agenticUserId`; `sub`/`oid`, when present on
  app-only tokens, identify the authenticated caller/subject rather than the
  agentic user. The mint-site documentation and tests now characterize the body-
  driven `user_fic` request and verify token-endpoint rejection fails closed.
  Live positive/negative Entra validation remains required by #107/#123.
  **#100 M3** (dedupe pre-seed) was recorded as an accepted residual in v0.9.4
  ([#208](https://github.com/Satscryption/Hermes-A365/issues/208)); a signed-token
  route test records the current suppress-on-pre-seed behavior. Also corrected a
  stale module docstring that still advertised the
  pre-M2 `serviceUrl` allowlist.

### Destructive-CLI hardening (#102, WP1–WP3)

- **H3/L5 — every `bot-service` az call pins its subscription.** Provisioning
  resolves the subscription (`--subscription-id` or the account default) and
  passes `--subscription <resolved>` on every ARM read/mutate — provider
  registration, group create, bot create/update, Teams channel calls — so
  resources can no longer land in the CLI's ambient default subscription while
  config/ARM ids reference the resolved one (orphaned cross-subscription
  resources). Cleanup and verify pin the sidecar's **persisted**
  `subscriptionId` the same way, so deletes and probes target the subscription
  the resources actually live in. The paste-ready app-id-drift recovery
  commands carry the pin too. A subscription-specific account readback now
  proves its tenant matches the resolved tenant before the first mutation.
  The initial ambient `az account show` (which supplies defaults) and the
  `az rest` Teams-terms PATCH (pinned via its absolute management URL) are the
  deliberate exceptions.
- **M5 — managed resource-group deletion is inventory-gated and manual.**
  Azure offers no conditional group delete, so a safe inventory read cannot be
  made atomic with `az group delete`. `--purge-resource-group` therefore
  enumerates and classifies the group, but never auto-deletes it. A clean
  inventory prints a subscription-pinned manual command; foreign, malformed,
  or unreadable contents remain explicit blockers. The run returns partial and
  preserves the sidecar until a later cleanup reads the group back as absent.
- **M6 — the cleanup sidecar is bound to its agent.** `bot-service create`
  now stamps `agentName` into a v2 sidecar. The reader still accepts pre-M6 v1
  sidecars with a warning, while older binaries reject v2 rather than silently
  ignoring the binding. Cleanup **refuses before any deletion** when the
  sidecar names a different agent than
  `--agent-name`/`--confirm` — the run-cleanup-in-the-wrong-directory footgun.
  Every sidecar-driven Azure mutation (`cleanup`, `enable-channel`, and
  `update-endpoint`) also requires exact `--confirm-bot-target <ARM-ID>`
  double entry and a stable plan/apply sidecar fingerprint. A legacy sidecar
  requires the additional exact
  `--confirm-legacy-binding <agent-name>` acknowledgement. The sidecar is
  restricted to strict field types, a regular non-symlink file, and one
  fingerprinted revision across plan/apply. The plan and pre-`--apply` summary
  surface the full deletion target (bot, resource group, subscription, and which agent the
  sidecar was provisioned for) at the moment the operator is told what to
  type. This binding also applies when the top-level `cleanup` orchestrator
  drives the bot-service step; its plan and confirmation summary show the same
  sidecar-selected target that apply uses. Because the orchestrator now parses
  the sidecar at plan time, a **dry-run requires a loadable bot-service
  sidecar** whenever `bot-service` is in `--kinds` (the default): a corrupt
  sidecar fails the dry-run with its specific load error instead of rendering
  a plan the apply could never execute. Preview the other kinds around a
  broken sidecar with `--kinds azure,instance,blueprint`.
  Cleanup backs up the exact bound snapshot but preserves the live sidecar as
  post-cleanup provenance; this avoids unlinking a newer revision published
  between the final binding check and pathname removal.
  Create, update, enable, and cleanup now hold one exclusive per-sidecar lock
  from apply validation through Azure mutation and local write; a competing
  operation fails before making an Azure call instead of leaving cloud and
  sidecar state divergent.

- **M7 — teardown and provisioning are tenant-pinned.** `cleanup --apply` and
  `register --apply` no longer trust whatever tenant the ambient az/a365
  session happens to be logged into. Both resolve the expected tenant
  (explicit `--tenant-id`, else the operator env's `A365_TENANT_ID` — the same
  precedence `status` uses) and **refuse before any destructive/provisioning
  step** when the active az session's tenant differs or cannot be verified.
  This is enforced up-front because the two az orphan paths (`az ad user
  delete`, the `az rest` Graph DELETE) have no per-call tenant flag at all;
  the a365 subcommands additionally carry an explicit `--tenant-id`
  (visible in the plan) instead of auto-detecting. With no pin available
  anywhere, `--apply` refuses. Ambient `az account show` is not accepted
  as the pin.
  An existing but unreadable operator env now fails closed instead of silently
  downgrading to that warning path; this applies to the dry-run as well as
  `--apply`, because the plan must not advertise a tenant it could not safely
  resolve. Tenant pins are compared as canonical GUIDs; legacy domain aliases
  receive a migration instruction because `az account show` cannot prove their
  equivalence from its GUID-only output.
  Bot Service now verifies the tenant through a subscription-specific account
  readback rather than relying on that relationship transitively.
- **M8 — scoped cleanups only remove the artefacts they own.** The agent
  `.env` is a cross-kind identity file (instance id, blueprint app id, and
  the Path B bot ids), so a `--kinds=blueprint` run no longer wipes it — or
  the agent directory — while other kinds' infra is still live and billing.
  `.env` and the runtime bridge files leave only with a full teardown;
  `blueprint.json` (single-owner) leaves with the blueprint kind. The
  agent-dir reaper now requires **every** kind to have actually completed in
  the run (keyed on succeeded steps, not requested ones). Dry-run listings
  name only the artefacts the scoped run may touch. A missing Bot Service
  sidecar is no longer counted as completed teardown, and shared recovery
  state is preserved when any requested cloud kind remains unproven. Note for scripted
  workflows: a scoped run that previously removed the whole agent dir now
  leaves `.env` behind by design — run a full (default-kinds) cleanup to
  reap it.
- **L6 — purging any orphan instance id requires double entry.**
  `--orphan-instance-id <GUID>` + `--purge-orphans` issues a Graph DELETE on
  `agentRegistry/agentInstances/<GUID>`; a typo'd GUID would delete an
  **unrelated** instance, and the wrapper has no validated Graph *read* of
  that resource with which to verify ownership (the CLI creates instances
  server-side; nothing in-tree has ever fetched one). Every id must therefore
  be re-typed via the new repeatable `--confirm-orphan <GUID>` to be deleted;
  unconfirmed ids are surfaced and left remaining. Snapshot-derived ids are
  included because `a365.generated.config.json` is selected by working
  directory and carries no binding to `--agent-name`. The dry-run plan captures
  and prints those ids before the a365 cleanup can remove that file, together
  with the exact `--confirm-orphan` flag needed on the first apply. A recovery
  run after the file has gone must provide both `--orphan-instance-id <GUID>`
  and `--confirm-orphan <GUID>`; unmatched confirmations now fail before any
  cleanup step instead of silently succeeding without deleting the orphan.
  All instance ids are parsed and canonicalized as UUIDs before they can enter
  a Graph URL. Orphaned agentic-user deletion now has the same explicit gate:
  repeatable `--orphan-user-id <GUID>` and `--confirm-orphan-user <GUID>` must
  match the id surfaced by the prior cleanup output before `az ad user delete`
  can run. Unmatched confirmations fail before mutation.

  (M15 is split out to #127.)
- **Tenant pins are not `az account show`.** `register`, `cleanup`, and
  `publish` `--apply` already refuse when no canonical tenant pin was
  resolved (`--tenant-id`, else `A365_TENANT_ID`). Dry-run text and
  `--help` still said the default was to auto-detect from the ambient az
  account, which is the check target, not the pin. The plan now says
  `--apply` will refuse, and the help text matches. An operator who sees
  a tenant in `az account show` still has to pass it explicitly or set
  `A365_TENANT_ID` before the first register.
- **`register --m365` does not register the messaging endpoint.** The flag
  is still forwarded to `a365 setup blueprint`. Current a365 CLI builds
  report that `--m365` has no effect on that command by itself. The plan
  and help text say to run `activity-bridge update-endpoint` after the
  tunnel exists. Wiring `reconcile_app` / `reconcile_blueprint` remains
  #127 and is not in this change.

### Reliability (#105)

- **Copilot Chat typing is limited to personal chats.** Copilot Chat
  arrives as `groupChat`. A typing activity is accepted, but the reply
  that follows is never rendered and the client times out at 45s.
  `send_typing` is a no-op unless the cached `conversationType` is
  exactly `personal`. Teams 1:1 chats still get the indicator. With
  typing suppressed, live walk row 2a rendered the reply in about 16s
  (3 segments, 166 characters, one activity).
- **Copilot Chat posts one reply per non-personal turn.** A live retest
  on main posted the interim line `Checking the current time now.`, ran
  a tool, then lost the final reply with `agent365 send send_reply
  failed: agent365 outbound operation cancelled`. Copilot kept only the
  interim line. Copilot accepts one reply per turn, so a non-personal
  chat that has seen an inbound this gateway lifetime now opens
  `_turn_buffers[chat_id]` in `on_processing_start`. The buffer has a
  depth and a turn id. `send` appends a segment and returns without a
  network await. `edit_message` on `turnbuf:<n>` replaces that segment.
  A nested complete flushes only the finished turn, using the inbound
  snapshotted at that turn's start. Personal chats are not buffered.
  A segment that is only a registered Hermes tool-progress line (emoji,
  verb, and connector, such as ``💻 Running date``) is left out. A
  one-line answer that only shares that shape is kept. Each chunk is
  posted once, and its segment ids are removed only after the post
  returns success. A failed flush does not retry inside that call.
  When no turn is open and segments remain, a deferred retry posts
  them, so one reply is not stranded until the next user turn. A chunk
  whose activity POST timed out after the request was sent is treated
  as possibly delivered and is not posted again. A timeout or failure
  while acquiring the reply token happens before that POST, so the
  segments stay and the deferred retry runs. Operational notices default to
  `config.extra["notice_delivery"] = "private"` and are withheld on
  non-personal chats. A caller cancellation of `_await_outbound`
  propagates unless the adapter is tearing the chat down, so turn-end
  typing cleanup can reach `on_processing_complete`.
- **H4 — sequential coalesced reply segments are no longer swallowed.**
  Non-personal chats now assign a fresh synthetic message id to every newly
  opened coalesced segment. Multiple segments for the same inbound activity
  therefore remain distinct, while a duplicate or late finalization for an
  already-delivered segment still no-ops through the existing five-minute
  recently-finalized guard. Each inbound's bounded reply target and JWT-validated
  Path A/B tag are captured under its exact `(chat_id, activity_id)` before the
  durable registry can advance to another user. Generations keep that ownership
  immutable: concurrent users in one group cannot overwrite each other's
  `replyToId`, identity, or token path; unrelated turns deliver independently;
  and sequential generations for one turn retain ordered delivery across retry.
  A target absent after expiry/eviction, or present only in a pre-restart durable
  registry, fails closed instead of falling through to the latest chat activity.
  Finalization is claimed exactly once across explicit and watchdog paths, and
  in-flight work is cancelled on uninstall/disconnect.
- **H4 state is bounded under authenticated concurrency.** Coalesced content is
  capped at the adapter's 4,000-character wire limit (including the optional
  handoff affordance); pending targets are TTL- and count-bounded (64 per chat,
  2,048 globally); and live generations are capped at 32 per chat / 1,024
  globally. Admission and active-generation cleanup use constant-time counters
  and per-chat sets, cap rejection is non-mutating on every send/edit path, and
  duplicate teardown cannot undercount or release another chat's state. The
  late-finalization cache is also chat-bound, TTL-pruned, and capped at 4,096:
  watchdog-only traffic cannot grow it indefinitely, and a finalized ID from
  one chat is never accepted as a retry in another.
- **Lifecycle retirement now covers every asynchronous transport surface.**
  Disconnect and uninstall establish their barrier before canceling reply,
  stream, status, card, file, token-mint, upload, inbound-request, and
  inbound-media work. Cancellation-resistant tasks remain counted as survivors;
  replacement traffic stays blocked until they terminate. The lifecycle epoch
  table is hard-bounded, reclaims only quiescent epochs, and returns a retryable
  teardown-backlog response when every epoch is still live. An ASGI admission
  gate caps every POST at 32 concurrent owners before body buffering or JWT
  validation, and expires incomplete bodies after 15 seconds. Authenticated
  chat identity is associated with that owner before any JWT network wait so
  a stalled request keeps its lifecycle epoch live; and a
  bounded, shielded uninstall owner carries teardown through durable registry
  eviction even if its HTTP request is cancelled. Distinct agent turns also
  reserve a bounded admission slot before registry or media growth. Hermes
  background turns inherit a retirement guard, so cancellation-resistant work
  cannot emit after the conversation is reinstalled. Stream state and
  finalization tombstones use
  their authoritative chat-scoped key, so equal Bot Framework ids in two
  conversations cannot collide, while teardown removes every detached stream
  owned by only the retiring chat. Foreign stream identifiers are rejected
  before active-stream substitution, preventing cross-chat content replay.
  Successful lifecycle controls remain delivery-deduped so stale retries cannot
  cross a later reinstall/uninstall; only a retryable teardown-backlog 503
  forgets its key so Bot Framework can retry the deferred operation.
- **Status and inbound-media buffering have hard resource and lifetime bounds.**
  Status lines are capped by line length, count, aggregate message size, and a
  hard buffer age that sustained updates cannot postpone. Inbound attachment
  token/download work captures its client and lifecycle generation, aborts the
  whole inbound turn on retirement, and removes partial files even when
  cancellation lands during asynchronous HTTP stream cleanup. Cache-path-wide
  byte and file-count reservations keep concurrent and replacement adapters
  inside the media quota without evicting files still being written. Completed
  files stay leased to the real Hermes turn owner until it finishes, so another
  chat cannot evict an attachment before the active turn consumes it.
- **Registry persistence is ordered across adapter replacement.** Save owners
  are admitted and retained under a hard bound, drained during disconnect, and
  receive a process-wide per-path sequence with their snapshot. Contention for
  one path waits asynchronously rather than occupying executor threads. An
  older shielded write can no longer overwrite a newer replacement-adapter
  snapshot, even when the old caller was cancelled. A replacement claim is
  two-phase: the previous owner remains writable while startup is tentative,
  and every newly admitted save extends the handoff barrier. Ownership flips
  atomically only after those saves reach a terminal state, then the replacement
  reloads under the path lock; even an uninstall queued behind an older write
  cannot be suppressed or resurrected during handoff. Registry upserts, prune,
  and uninstall reserve a handoff-visible mutation lease before changing
  memory; uninstall carries that lease across asynchronous teardown through its
  durable eviction, so a replacement cannot overtake an accepted revocation.
  The lease converts atomically to a fresh write sequence only after mutation,
  preventing an unrelated later snapshot from making a delayed revocation look
  stale.
  A successful connect commits the new owner and clears its rollback token,
  while startup
  cancellation, timeout, early server death, or activation failure stops
  uvicorn, closes the client, and restores the prior live owner before connect
  returns. Mutation paths activate committed ownership before changing the
  registry. The handoff task is retained and shielded, so caller cancellation
  cannot publish ownership before its drain/reload barrier completes. Ingress
  admitted after bind waits for the connect attempt to commit; a failed attempt
  establishes the lifecycle barrier and drains that work before reconnect. The
  gate runs before persistence activation. Overlapping failed replacements
  compress and preserve their rollback chain through an in-progress successor
  handoff, so out-of-order cleanup cannot restore a dead owner. Tentative
  cancellation releases its claim immediately, and a 10-second handoff
  deadline restores the live owner under sustained writes instead of blocking
  every later replacement indefinitely.
- **M10 — a corrupt conversation registry no longer permanently breaks a chat.**
  `ConversationRef.from_dict` now coerces a non-dict `raw` (from a
  hand-edited/corrupted `conversations.json`) to `{}`, so the next
  send/edit/proactive path can't `AttributeError` on `raw.get(...)`.
- **L3 — lifecycle evict tears down live stream/coalesced state.** On uninstall,
  the adapter now drops the chat's stream, coalesced-reply, and coalesced-status
  slots and **cancels their debounce watchdog tasks** — so a watchdog can no
  longer fire a doomed POST into a conversation the tenant removed the agent
  from. Unrelated chats are untouched.
- **L2 — the per-lifetime "seen this chat" set is bounded** (`_MAX_SEEN_INBOUNDS`),
  so a long-running gateway can't grow it without limit (the bound never evicts
  the chat just received, preserving its reply-vs-proactive routing).
- **M11 — the durable conversation registry is bounded, trimmed, and saved off
  the event loop.** Three parts: (1) `ConversationRegistry.enforce_cap` bounds it
  (`_MAX_REGISTRY_ENTRIES = 10000`) with LRU eviction that skips pinned entries,
  the current turn's reply target, and any conversation whose Hermes turn is in
  flight — **including a turn suspended awaiting a human approval/clarify**,
  since the base runs the turn in a background task whose `_active_sessions`
  guard spans the whole turn. That guard is session-key-keyed, so it's bridged
  into the registry's conversation-id space via `_session_key_to_conv`
  (`_active_conversation_ids()`); the previous bare-id comparison never matched
  and was a no-op, corrected here for both cap and `prune`. Wired in after
  **both** the message-dispatch upsert and the lifecycle-capture upsert, so a
  gateway spammed with install/bot-added lifecycle events (which never reach the
  agent loop) can't grow the registry without bound either. (2) the cached `raw`
  is now an **allowlist with a byte ceiling**, not a denylist: it keeps only the
  small identity/routing keys the outbound/mint paths read
  (`conversation`/`serviceUrl`/`recipient`/`from`/`id`/`channelId`/`type`) and
  drops everything else — so an unknown or future oversized field can't bloat a
  cache entry the way a fixed strip-list would miss. If even the kept projection
  exceeds `_RAW_MAX_BYTES` (16 KiB), it falls back to a minimal per-key subset,
  bounding an oversized nested blob under an otherwise-retained object; and if
  even that can't fit — any retained identity field (a routing id/URL such as
  `id`/`serviceUrl`/`conversation.id`, *or* a retained display name such as
  `conversation.name`/`from.name`) is itself unreasonably large — `from_activity`
  rejects the whole activity as unroutable rather than truncate (the minimal
  projection is all-or-nothing; trimming an id/URL would silently retarget a
  reply or token). The authenticated webhook acknowledges that permanent
  rejection and exits before media extraction or agent dispatch, so a new chat
  cannot start a turn without an outbound target and an existing chat cannot
  reply against its previously cached activity. Dispatchable messages with a
  missing or non-string activity id follow the same acknowledgement path;
  lifecycle/control activities may still omit ids because they exit earlier and
  never require a reply target. The size gate measures the
  projection under the same serialization flags `write_payload` uses
  (`indent=2, sort_keys=True`) — not a compact dump — so a deeply-nested kept
  sub-object, cheap compact but quadratically expensive indented, can't slip
  past the ceiling; such a payload falls back to the flat minimal projection.
  Every accepted `ConversationRef` carries a projection whose standalone
  serialized size is `<= _RAW_MAX_BYTES`; nested in the file and with its
  routing scalars duplicated into the top-level fields, the whole on-disk entry
  is bounded to a small constant multiple (~2x) of that — bounded, not
  unbounded (down from the pre-M11 ~MB entries). The registry load path is
  hardened to match: a `raw` read from disk (a pre-M11 untrimmed entry or a
  corrupted/hand-edited one) is re-projected through the same bounded allowlist
  — preserving its identity/routing keys while dropping oversized/deeply-nested
  bloat, so `to_payload()`/save can't later `RecursionError` — extending the M10
  non-dict coercion; and a parse that exceeds the recursion limit yields an
  empty registry rather than crashing adapter construction. This cuts per-entry
  size from ~MB to bytes. The inbound retry cache is hardened at the same trust
  boundary: it stores fixed-size SHA-256 delivery-key digests instead of raw
  caller-controlled conversation/activity ids and enforces a 10,000-entry cap
  in addition to its TTL. The cap is explicit in `BridgeConfig`; effective
  retry retention is the configured TTL or capacity, whichever is reached
  first, rather than an unbounded promise under sustained volume. Plugin
  deployments can tune the same cap through platform `extra` as
  `idempotency_max_entries` — note it is a **cap, not an "unlimited" knob**: a
  non-positive value *disables* dedupe (every connector retry re-delivers), an
  oversized one is clamped, and a non-integer one falls back to the default —
  each logged as a startup warning rather than applied silently. The dedupe
  check itself is amortized **O(1)** (front-expiry + front-eviction on an
  insertion-ordered dict): it runs on the inbound request coroutine in both
  runtimes, so the previous rebuild-the-dict-per-call plus `min()` scan made
  filling the cache quadratic (~10s for 20k entries) and put a per-request
  scan on the hot path. The serve runtime also no longer fails open on an
  activity it cannot build a delivery key for (missing/non-string ids): such an
  activity is un-dedupable *and* un-repliable, so it is acked without
  forwarding instead of re-firing the non-idempotent operator webhook on every
  retry. **Invokes are exempt**, as a deliberate trade-off: an invoke's response
  is the HTTP body of the same POST, so acking one here would hand Teams a blank
  invokeResponse and break the interaction — worse than not deduping it. The
  cost is real (serve's invoke "handler" is the operator webhook, which may be
  non-idempotent, so a retry of an id-less invoke re-forwards) but unreachable
  for well-formed traffic, since BF stamps `id` on every real invoke. The plugin
  also routes invokes ahead of its dedupe, though there the exemption is free
  rather than a trade-off, because its invoke registry is local and idempotent.
  Surfaced while
  making that exemption load-bearing, a **pre-existing** serve defect is fixed
  alongside it (present before this branch, not a regression from it): the
  webhook-error handler called `send_reply` for invokes too, which for an
  id-less invoke raised and returned **HTTP 502** — read by Teams as the
  invokeResponse status ("unable to reach app") — with the `serviceUrl` echoed
  in the body, and for an invoke *with* ids POSTed an unsolicited error card
  into the chat and returned the `{"status": …}` wrapper marker as the
  invokeResponse body (the shape #96/#97 exist to avoid). Invokes now degrade
  to the benign empty ack. The plugin also no longer pre-coerces the `extra`
  cap: `int(True)` is `1`, which would have silently set a cap of one —
  near-destroying dedupe — and bypassed the shared normalization; the operator
  value is passed through untouched for the cache to validate. Lifecycle
  uninstall cleanup is also independent
  of full reference projection: once the authenticated activity supplies a
  string conversation id, registry/live-state eviction still runs even if an
  unrelated oversized field makes the activity unsuitable for persistence;
  (3)
  `_persist_conversations` snapshots the
  payload on the loop then runs the blocking serialize+fsync+replace in an
  executor, so a large save no longer stalls inbound processing. The shielded
  write is sequenced under a process-wide per-path lock, so cancelling an
  in-flight older save (e.g. on shutdown) cannot let it `os.replace` a stale
  snapshot over a newer replacement-adapter save.
- **#130 — an unanswered approval or clarify is not evicted while the human
  is still deciding.** The registry cap and prune already skip pinned entries
  and conversations whose Hermes turn is still in `_active_sessions`. That
  in-flight set does not cover a card whose turn has returned. Cap and prune
  now also skip a conversation with a live approval, slash-confirm, or clarify
  card, and a free-text clarify wait, for the same 15-minute card TTL.
  Choosing "Something else" consumes the choice card and arms that same
  wait, so the typed-answer window stays protected until the answer arrives.
  An expired card or wait is evictable again. The answering inbound clears the
  free-text mark; uninstall and disconnect clear it with the card state.
### Tests

- **#118 — test suite is hermetic under randomized order.** An autouse
  `conftest` fixture gives every test a fresh `$HOME`/`$HERMES_HOME`, so adapter
  tests that use the default conversations path no longer read/write the real
  `~/.hermes` or leak registry state across tests. Fixes the order-dependent
  `TestPruneConversations` flake and stops the suite polluting the developer's
  home dir. `pytest-randomly` is now a declared `dev` dependency, so the guard
  is **live** — CI's plain `uv run pytest` auto-shuffles order on every run, and
  a future order-dependent test fails instead of passing by luck.

## [0.8.5] — 2026-07-16

Security point release — no new surfaces, no walk. Closes the eight
confirmed local-hardening findings from the 2026-07-11 Codex Security deep
scan (CS-002…CS-007) and the multi-model adversarial red-team (M9/M4/L7/L8,
M12/M13/M14) that were small-diff, unit-testable with fake material, and
walk-free. All secret material in tests is fake; no live Azure/tenant calls.

### Security

- **#111 (CS-003) — recovery no longer streams the minted secret to stdout.**
  `az ad app credential reset` now runs through a captured, secret-aware
  subprocess path (`Mutator.run(..., sensitive=True)`) whose merged
  stdout/stderr never touches the parent's stdout — so the freshly minted
  client secret can't land in terminals, CI logs, or transcripts. A non-zero
  sensitive run raises with the raw output suppressed (AADSTS detection still
  works); a timeout drops the captured partial.
- **#112 (CS-004) — secret-bearing files are owner-only from birth.** A new
  `write_owner_only_text_atomic` helper creates the temp file with
  `O_CREAT|O_EXCL` at the target mode *before* any secret bytes are written
  and `os.replace`s it into place, so under a permissive umask neither the
  temp nor the final file is ever group/world-readable. `O_EXCL` +
  pre-unlink also refuses a pre-planted temp/symlink. Every atomic writer in
  the package now routes through it — the recovery-path generated config,
  the per-agent `.env` (which carries `A365_BF_CLIENT_SECRET` under Path B;
  the agent dir is tightened to 0700 too), and the bot-service config — so
  the old write-then-chmod window is closed everywhere, not just on the
  recovery path.
- **#113 (CS-005) — manual recovery no longer puts the secret in argv.** The
  by-hand patch hint reads the secret from a hidden `getpass` prompt (never a
  command-line argument → no shell history / process-list exposure) and writes
  it with the same exclusive-create 0600 ordering.
- **#110 (CS-002) — the setup wizard won't add the blueprint secret to a
  permissive parent `.env`.** Before saving `A365_BLUEPRINT_CLIENT_SECRET`
  (both the generated-secret and manual-paste branches) it checks the `.env`
  mode; a group/world-readable file is offered a chmod-600 repair, and
  declining requires an explicit second confirmation that names the current
  mode and the risk. Stat/chmod failure fails closed.
- **#115 (CS-007) — reference responder log is owner-only.** `log_event`
  chmods the per-agent dir to 0700 and opens the log with
  `O_APPEND|O_CREAT` at 0600 + `fchmod` (repairs a pre-existing loose file
  before the write), so M365 message text isn't persisted world-readable.
- **#114 (CS-006) — debug history endpoint requires a diagnostic token.**
  With `--debug-endpoints`, `GET /history/{id}` now needs an
  `X-Hermes-History-Token` header (`secrets.compare_digest`; missing → 401,
  wrong → 403). The token comes from `HERMES_RESPONDER_HISTORY_TOKEN` or is
  auto-generated and printed once to stderr (never via argv). Flag-on but no
  token ⇒ the route is not registered (fail-closed).
- **#103 (M9) — agent-slug path traversal closed.** A `validate_slug` gate
  rejects `..`, separators, and NUL on every slug that feeds an
  `~/.hermes/agents/<slug>/` path join (instance-create, cleanup, bridge,
  responder, plugin adapter, status); the destructive cleanup unlink/rmdir
  and instance-create write are additionally `ensure_contained` under the
  agents root before touching disk.
- **#103 (M4/L8) — outbound BF URL path segments are percent-encoded.** Every
  `…/v3/conversations/{id}/activities` build in the bridge and plugin adapter,
  plus the Direct Line probe URL, now `quote(seg, safe="")`s the id so a `/`,
  `?`, `#`, or `../` inside an inbound-derived conversation/activity id can't
  shift the request target while the bearer stays attached.
- **#103 (L7) — dedupe key made non-injectable.** The idempotency key is now a
  length-prefixed join, so a Teams conversation id containing `:` can no longer
  collide with another `(conv, activity)` pair.
- **#104 (M12/M13/M14) — `publish.yml` supply-chain hardening.** Build and
  publish are split so the build toolchain never runs while the PyPI OIDC
  credential is in scope; the publish job is guarded by an
  `if: startsWith(github.ref, 'refs/tags/v')` so `workflow_dispatch` from a
  branch can't publish; every action is pinned to a full commit SHA; and the
  build toolchain (`build`/`hatchling` + deps) is installed hash-pinned via
  `--require-hashes` with `--no-isolation`.

## [0.8.4] — 2026-07-16

Milestone v0.8.4 — **rich Teams / Copilot Chat surfaces on the #18 invoke
foundation**: file transfer both directions (#76), interactive approval/clarify
cards (#77), outbound AI-content entities (#73), and a Copilot→Teams handoff
**foundation** (#82). The terminal arc walk (#89) exercised these on the live
tenant and **validated the load-bearing card/entity paths on Copilot Chat**;
three personal-Teams-1:1-only lanes (#76c FileConsent accept, personal
streaming, #73c reaction round-trip) were blocked by an environmental
personal-1:1 delivery gap and are carried to **#116**. **#89 stays open** until
that lane completes; **#82 stays open** pending a Hermes-core session-import
hook.

### Added

- **#76 — Teams file/media both directions.** Inbound: image + file attachments
  download into the platform media cache (`{HERMES_HOME}/platforms/agent365/
  media`) and their local paths flow into `MessageEvent.media_urls` for the
  gateway's auto-vision / document path (25 MiB cap, path-traversal-safe names,
  best-effort). Outbound: `send_document` / `send_image_file` deliver a local
  file to a Teams 1:1 via a **FileConsentCard → OneDrive upload** — on Accept the
  `fileConsent/invoke` carries a pre-authenticated `uploadUrl` we PUT the bytes
  to, then confirm with a FileInfoCard (pending offer popped before upload →
  at-most-once). Non-personal chats (Copilot Chat / group / channel) degrade to a
  text fallback; group/channel file transfer needs Graph and is deferred. Manifest
  `supportsFiles` → **true**.
- **#77 — interactive-UI cards.** `send_exec_approval`, `send_slash_confirm`, and
  `send_clarify` render Adaptive Cards with **`Action.Submit`** buttons (documented
  Copilot-Chat-supported; both surfaces). A click returns a message-with-`value`
  tagged `hermes_kind`; the route intercepts it ahead of the agent loop and
  resolves back through the gateway's module resolvers (`tools.approval` /
  `tools.slash_confirm` / `tools.clarify_gateway`). Open-ended clarify sends the
  question as text and arms the gateway text-intercept. `send_model_picker`
  deferred (optional / lowest priority).
- **#73(b) — citations.** `metadata["citations"]` maps to a `citation` array on
  the root `https://schema.org/Message` entity (1-based `position` matching the
  agent's in-text `[N]` markers; capped at 20; malformed entries skipped).
- **#73(c) — feedback loop.** `channelData.feedbackLoop:{type:"default"}` on agent
  replies (plain + streaming-final), env-gated **`A365_FEEDBACK_LOOP`** (default
  on). `message/submitAction` + `message/fetchTask` land as per-name invoke
  children; the reaction is recorded keyed by the replied message id (Teams stores
  nothing).
- **#82 — Copilot→Teams handoff (foundation only).** A `handoff/action` invoke
  child mints/validates/consumes continuation tokens (in-memory map), and a
  policy-gated **"continue in Teams"** deep link (env **`A365_HANDOFF_LINK`**,
  default off) is appended to degraded coalesced-from-stream Copilot Chat replies.
  It does **not** yet import the Copilot session into the Teams turn — that needs
  a Hermes-core conversation-import hook, so **#82 remains open** tracking that
  dependency (this release ships the token lifecycle + deep link only).

### Security hardening (PR #119 review, rounds 1–2)

- **File-transfer hosts are pinned to the deployment's own tenant**, sourced from
  the **profile config** `extra.file_host_allowlist` (list or comma-separated) so
  multiplexed profiles each pin their OWN tenant rather than sharing a process-env
  union; `A365_FILE_HOST_ALLOWLIST` is the single-profile fallback. Exact
  hostnames only (e.g. `contoso.sharepoint.com,contoso-my.sharepoint.com`) — a
  `*.sharepoint.com` suffix is **not** trusted (customer-registrable zone → an
  attacker-owned tenant's session would match). **Empty ⇒ fail-closed:** outbound
  files degrade to a **text notice** *before* a FileConsentCard is offered (never
  a consent flow that can't complete), and inbound file downloads are refused.
  `doctor` reports whether a host is pinned.
- **Inbound download URLs validated before any fetch** (same #100 body-field
  threat model). Image `contentUrl` (which receives the reply bearer) is pinned
  to the Bot Framework connector allowlist; https-only, IP-literal / private /
  link-local hosts rejected, redirects not followed — closing a bearer-exfil /
  SSRF path.
- **Inbound download is streamed + hard-bounded** — an oversized `Content-Length`
  is refused up front and the body is aborted after `MAX+1` bytes rather than
  buffered whole, so an allowed endpoint can't exhaust memory.
- **Outbound `fileConsent/invoke` is a capability flow, honestly scoped.** The
  security boundary is the JWT-validated platform caller plus the unguessable
  single-use `consentId` (uuid4, minted by us, sent only in the card, popped
  once); conversation / user / serviceUrl are checked as consistency
  defence-in-depth (BF service tokens carry no end-user claim, so this is **not**
  authenticated-user verification). The `uploadUrl` is pinned to the configured
  tenant host, and the offered bytes are read once through a bounded descriptor
  and bound by **SHA-256** — a file that grew, shrank, or was swapped for
  same-size different content since the offer is rejected (closes the
  stat-then-read TOCTOU). `_pending_file_uploads` is capped, TTL-expired, and
  cleared on disconnect.

### Changed

- Invoke dispatch now uses a **per-instance registry** (the module
  `INVOKE_REGISTRY` plus adapter-bound children for feedback + handoff) passed to
  `dispatch_invoke`, keeping `invoke.py` free of any `plugin/` import.
- `render_reply_activity` gained `build_ai_message_entity` (shared by both
  runtimes) and optional `citations` / `feedback` handling; existing serve callers
  are unaffected unless they opt in.

### Validated (#89 walk, 2026-07-16 — Copilot Chat / Path B)

- **#77 interactive cards — the load-bearing check:** an Adaptive Card
  `Action.Submit` **renders and resolves on Copilot Chat** end-to-end
  (`/reset` → slash-confirm card → click → `tools.slash_confirm.resolve` →
  follow-up posted; the submit is intercepted by the route, never dispatched to
  the agent loop).
- **#73b citations** render as numbered clickable references (validated by
  bench-posting the real `build_ai_message_entity` wire format).
- **#73c feedbackLoop** renders (thumbs + form). **#82** continuation deep link
  renders on degraded CC replies. Plain text turns round-trip on Path B.
- **#82 fix (walk-caught):** `_handoff_deep_link` now targets the Teams-routable
  BF/messaging bot id (`bf_app_id or blueprint_app_id`), not the CEA blueprint —
  the walk caught the blueprint variant opening the wrong bot in Teams.

### Not yet live-validated (tracked in #116)

- **#76c FileConsent→OneDrive accept**, **personal BF streaming**, and the
  **#73c feedback reaction round-trip** are personal-Teams-1:1-only and were
  blocked by an environmental personal-1:1 message-delivery gap on the fresh walk
  bot (channel + Copilot delivered fine; personal DM did not). All three remain
  unit-tested + wire-format-sound. The Copilot Chat feedback caveat (reaction not
  surfaced to the developer) was **confirmed live**. Provisioning finding: the CEA
  `bots` block requires an Azure Bot Service (#117).

### Notes

- **#82 and #89 are NOT closed by this release.** #82 ships the handoff
  foundation only (token lifecycle + deep link); full session import needs a
  Hermes-core conversation-import hook. #89's terminal-walk acceptance (both paths
  × all three surfaces) is incomplete — the three personal-1:1 lanes are tracked
  in #116, and #89 stays open until they are validated.
- Provisioning finding: the CEA `bots` block requires an Azure Bot Service
  resource; the Path A blueprint alone yields "Invalid bot" in Teams (#117).

## [0.8.3] — 2026-07-06

Milestone v0.8.3 — **Copilot Chat prompt starters + manifest 1.27 bump** (#74).
Walk-validated live on the satscryption tenant (see *Validated* below).

### Added

- **#74:** the Custom Engine Agent manifest now emits **`type:"prompt"` prompt
  starters** as the Copilot Chat zero-state UX, replacing the single generic
  `title`/`description` command. Each starter is `{title, description, type:
  "prompt", prompt}`; `title` is the card label, `prompt` is the text sent on
  tap, and `description` (= the prompt) drives the card's subtitle. A sensible
  **default set of 3** ships out of the box, and operators can override them with
  a repeatable **`--prompt-starter "Title|Prompt text"`** flag (capped at 10).
  Scoped to `copilot` + `personal` (the zero-state surfaces); `team` is the
  @mention command menu and is deliberately excluded.

### Changed

- **#74:** `_COPILOT_CHAT_MANIFEST_VERSION` bumped **`1.21` → `1.27`** — the
  minimum manifest version that carries the command `type`/`prompt` fields
  (verified against Microsoft's live v1.27 schema, May 2026). The rest of the CEA
  shape (`bots` + `copilotAgents`) is unchanged and remains valid at 1.27.

### Validated (v0.8.3 walk, 2026-07-06)

- **1.27 manifest accepted** by the Microsoft Admin Center on upload — the
  load-bearing check for the version bump + `type:"prompt"` schema.
- **Prompt starters render** in the Copilot Chat zero-state (3 cards, tappable
  → prompt drops into the composer) against a throwaway `Hermes Inbox Helper R9`
  blueprint. The walk surfaced (and this release fixes) that omitting
  `description` makes Copilot repeat the title on the card's subtitle line.

### Notes

- The walk also surfaced that `publish --copilot-chat` re-stamps the *same* app
  `version` each run, so an operator can't re-upload an updated package without
  hand-bumping it — filed as a v0.8.x follow-up (auto-increment / `--app-version`).

## [0.8.2] — 2026-07-02

Milestone v0.8.2 — **inbound trust-boundary & secret-handling hardening**. The
verified subset of the multi-model security red-team (#100 / #101). Every finding
was independently re-verified against the code (two diverse-lens verifiers each)
before fixing, which downgraded one "critical" to defense-in-depth, promoted a
"PLAUSIBLE" to the top live finding, and rejected two proposed fixes as wrong. A
follow-up multi-model review of the PR (#106) then caught the first-cut L4 fix
wiring only the serve reference runtime; the entries below are the post-review
versions. No walk — all unit-tested.

### Security

- **#100 H1 — body-supplied identity no longer steers token minting (app-id +
  tenant axes).** `recipient.agenticAppId` and `tenantId` are unauthenticated body
  fields, yet they named the identity/tenant every FMI stage minted under
  (`fmi_path`, T2 / user_fic `client_id`, the tenant token endpoint).
  `acquire_outbound_token` now asserts `agenticAppId == blueprint_client_id` (the
  round-3-confirmed A365 invariant that the blueprint Entra app *is* the agent
  identity) **and** `tenantId == cfg.tenant_id`, refusing to mint under a
  body-named identity or tenant. Entra's FIC grant backstops this server-side;
  this is fail-fast local defense-in-depth. The *user* axis (`agenticUserId`) has
  no JWT claim to bind to — the A365 inbound token is a service token (`azp` = the
  platform SP, no end-user claim), so the agentic user is asserted by the
  azp-allowlisted platform and gated by Entra's `user_fic` grant, not a local
  check. *(The #106 review's "bind agenticUserId to the JWT" was verified
  infeasible for this reason.)*
- **#100 M2 — the outbound `serviceUrl` allowlist is tightened to non-registrable
  hosts.** `.trafficmanager.net` and `.azure.com` are customer-registrable (any
  tenant can stand up `<label>.trafficmanager.net` and receive our freshly-minted
  user bearer — token exfil). The allowlist now pins the exact Teams host
  `smba.trafficmanager.net` and keeps only non-registrable Microsoft zones
  (`.botframework.com` / `.us`, `.cloud.microsoft`) as suffixes: a bare entry is
  an exact-host match, a leading-dot entry a subdomain-suffix match.
- **#100 M1 — the per-user token cache is keyed on the full identity tuple**
  `(tenant_id, agent_app_instance_id, agentic_user_id, scope)` (matching
  `_FmiCache`) instead of `(agentic_user_id, scope)`, closing a latent
  cross-identity handout. The agentic ids are also `str`-coerced so a non-string
  value (`True` vs `1`, which are equal and hash-equal in Python) can't collide in
  the key (#106 review).
- **#100 L4 — the outbound mint path is bound to the validated JWT path, in both
  runtimes.** The path is captured at inbound-validation time (which validator
  passed), stored on the `ConversationRef`, and threaded into every mint site: the
  serve route *and* all plugin-adapter sends (proactive / stream / status / edit /
  reply), including the decoupled agent-loop sends that reply off a cached ref.
  `acquire_reply_token` and `send_reply` **require** `validated_path` (fail-closed:
  an un-plumbed caller is a `TypeError`, never a silent body-derived fallback), so
  a BF-validated (Path B) inbound carrying injected agentic ids can no longer be
  minted through the Path A user-FIC chain. *(The #106 review caught the first cut
  wiring only the serve reference runtime, leaving the production plugin exposed.)*
- **#101 H2 — secrets are redacted from `hermes a365 status` output.**
  `gather_local_config` masks secret-valued keys — matched on a normalized key
  (uppercased, non-alphanumerics stripped) so `CLIENT_SECRET`, camelCase
  `clientSecret`, glued `APIKEY`, connection strings, `CREDENTIAL`, and `*_KEY` /
  `*_PAT` names are all caught (#106 review — the first-cut `_KEY` substring missed
  `APIKEY` / camelCase) — in the per-agent `.env` before storing them in the
  component `data`, so the default JSON output no longer emits
  `A365_BF_CLIENT_SECRET` verbatim into shell history / CI logs / support tickets.
  (`doctor.py` only counts keys, so it needs no change.) The `serviceUrl` allowlist
  check (M2) also now fails closed on a malformed URL and tolerates a trailing-dot
  FQDN (#106 review).

### Deferred / accepted

- **#100 M3** (dedupe pre-seed) → **v0.9.0**: real but low, and the proposed fix
  is a no-op on Path A — `azp` is the shared platform SP, so scoping dedupe "per
  authenticated sender" does not distinguish senders. Needs a different signal;
  deferred rather than shipped ineffective.
- **#101 L1** (Keychain secret on argv) → **accepted risk**: a same-UID attacker
  can already read the secret from the Keychain directly (`security
  find-generic-password -w`), so argv exposure adds no capability; the `security`
  CLI has no stdin mode, and the trade-off is already documented in `keychain.py`.

## [0.8.1] — 2026-07-02

Milestone v0.8.1 — **invoke-foundation hardening**. The three follow-ups the
#94 review surfaced against the v0.8.0 invoke foundation. No walk — all
unit-tested; the rich-surface invoke children split forward to v0.8.2–v0.8.5.

### Fixed

- **#96:** a Bot Framework retry of an `invoke` (same
  `conversationId:activityId` within the idempotency TTL) no longer returns the
  `{"status": "duplicate"}` dedupe marker as its body. Teams reads an invoke's
  HTTP body as the invokeResponse body, and the marker is not a valid
  taskInfo/result envelope, so the task module failed to render on the retry.
  The two runtimes are fixed differently by design:
  - **Plugin:** the invoke branch is now intercepted *before* the idempotency
    dedupe. Today's names (`task/fetch`) are local + idempotent, so a retry
    safely re-renders; invokes never enter the agent loop, so bypassing the
    message dedupe cannot double-fire it.
  - **Serve:** the operator webhook may be non-idempotent (the reason serve
    dedupes at all), so a deduped invoke does *not* re-forward — it returns a
    benign empty `200` invoke ack instead of the marker.

  Full per-name response replay (caching the original invokeResponse to replay
  on retry, for future *side-effectful* names) remains deferred to 19w-g.
- **#97:** the `serve` invoke pass-through now coerces the operator-supplied
  invokeResponse defensively — a non-`dict` envelope, or a `status` that is
  non-numeric / `Infinity` / `NaN` / wrong-type, degrades to a `200` ack
  instead of raising an `AttributeError` / `ValueError` / `OverflowError` /
  `TypeError` that surfaced as an unhandled HTTP 500. (The #99 red-team caught
  the non-dict-envelope and `Infinity` gaps in the first-cut fix.)

### Documentation

- **#95:** the `invoke.py` module docstring no longer re-teaches the removed
  `{"status", "body"}` wire wrapper (the shape the v0.8.0 walk fix corrected);
  it now describes the actual wire — HTTP status = the invoke status, HTTP body
  = the taskInfo / result payload — matching the `InvokeResponse` class
  docstring below it.

## [0.8.0] — 2026-07-01

Milestone v0.8.0 — the **BF invoke-activity foundation** (#18 / slice 19w),
the floor the 0.8 arc builds on. Ships on unit tests; a coordinated live
invoke walk (the #18 closure criterion) runs after the foundation lands as
an early v0.8.0 gate.

### Added

- **#18 (19w-a):** typed, synchronous invoke dispatch. Invoke activities are
  a request/response wire — the reply must return in the *same* HTTP turn as
  a `{status, body}` invokeResponse, not via the async `send()` path.
  Previously the plugin adapter let invokes fall through to `handle_message`
  (fire-and-forget), so Microsoft logged a 200 and the user saw no response.
  New shared `hermes_a365/invoke.py` — `InvokeResponse` / `InvokeContext`, a
  per-`name` dispatch registry with a total 501 default (unknown names never
  500 the endpoint), `classify_chat_type` (distinguishes Copilot Chat from a
  genuine Teams group via the inbound path tag), and response builders that
  build `card.invoke.response` envelopes **directly** — never through
  `render_reply_activity`, so an invoke response never inherits the #73a
  "AI generated" content-label entity. The plugin route intercepts `invoke`
  after auth + dedupe + lifecycle, before `_should_dispatch`, and returns the
  synchronous body; the JWT validators' claims (previously discarded) now
  feed `InvokeContext` identity.
- **#18 (19w-a): `task/fetch`** is the first end-to-end invoke name —
  user-action-triggered (so live-walk-able on demand), a self-contained
  `taskInfo` card echo needing no tool token. The parent wire shape for the
  v0.8.1 children (#73 `message/*`, #77 `adaptiveCard/action`, …).
- **#18 (19w-b): `TokenFactory`** — the seam for minting outbound *tool*
  tokens (Graph/app) a per-name handler needs, reusing the existing
  `_inbound_path_tag` Path-A/B dispatch (not re-deriving the chain).
  `for_graph` is implemented (Graph works on both paths); `for_app` /
  `for_workiq` (#21) are hooks their consuming v0.8.1 slices implement. No
  v0.8.0 handler needs a tool token, so this is a landed foundation seam.

### Fixed

- **#18 (review finding 3):** the standalone `serve` runtime now dual-
  dispatches inbound JWTs — BF-issuer tokens through `validate_inbound_jwt_bf`,
  A365/AAD-v2 through `validate_inbound_jwt` — matching the plugin adapter.
  Previously `serve` validated only the AAD-v2 shape and would reject
  legitimate Path B Bot Framework Connector tokens (Direct Line / Teams via
  Bot Service / Copilot fabric).
- **#18 (walk-caught):** the invokeResponse was serialised as a
  `{"status", "body"}` wrapper; the BF wire wants the `body` (the taskInfo /
  result) as the **HTTP body** with the **HTTP status** = the invoke status.
  Teams rejected the wrapper with "Unable to reach app". Both runtimes now
  serialise as `JSONResponse(resp.body, status_code=resp.status)`; the
  misleading `InvokeResponse.as_dict()` was removed. (Neither the unit tests
  nor the red-team caught this — both deferred to the never-live-validated
  pre-existing `serve` shape; the walk broke it.)

### Validated (v0.8.0 walk, 2026-07-01)

- **`task/fetch` end-to-end on Teams 1:1** against the satscryption tenant:
  a real `task/fetch` invoke arrives → Path B auth → typed dispatch →
  synchronous taskInfo → Teams renders the task module ("Request received").
  #18's live-walkthrough closure criterion is met.
- **Copilot Chat does not surface `task/fetch`** — it renders the Adaptive
  Card body but strips the `Action.Submit` task button (Copilot is an
  `Action.Execute` / `adaptiveCard/action` surface). So `task/fetch` is a
  Teams-surface invoke; the Copilot-native invoke (`adaptiveCard/action`) is
  the v0.8.1 child for that surface. Real shapes captured in
  [`references/activity-protocol-shapes.md`](references/activity-protocol-shapes.md).

### Deferred (→ v0.8.1)

- All other per-name invoke handlers (#73 `message/submitAction`+`message/fetchTask`,
  #76 `fileConsent/invoke`, #82 `handoff/action`, #77 `adaptiveCard/action`,
  `search`, `signin/*`); `composeExtension/*` moves to the sibling Teams
  adapter. 19w-g invoke idempotency replay (`task/fetch` is idempotent).
  Typed invoke dispatch on `serve` (its operator webhook owns invoke
  responses). The agent-loop→invoke bridge (the plugin's `handle_message` is
  fire-and-forget); `task/fetch` synthesizes its first card locally.

## [0.7.6] — 2026-06-30

Milestone v0.7.6 — collapsed pre-0.8 polish + manifest currency (absorbed
the former v0.7.7/v0.7.8). All items ship on unit tests; live Copilot
Chat / Teams validation of #78's mention behaviour is pooled into the #89
v0.8.1 walk. **#74 (prompt starters) was deferred to v0.8.1** — a red-team
pass (verified against Microsoft's v1.21 schema) found `type:"prompt"`
command fields require manifest **1.27**, and per #75 the manifest version
is not bumped without walk validation, so #74 lands together with that
bump at the #89 walk.

### Added

- **#71:** `bot-service create` / `update-endpoint` now defensively
  validate the operator-supplied endpoint via `urlparse`: a non-HTTPS URL
  on a remote host is refused (BF Bot Service requires TLS), and a
  `localhost` / `127.0.0.1` / `::1` host is refused unless the new
  `--allow-local` flag is passed (which then also permits `http://` for
  that loopback dev-tunnel case). Remote `http://` stays refused even with
  `--allow-local`. Mirrors the Path A `activity-bridge update-endpoint`
  HTTPS guard. The `/api/messages` normalization tail is unchanged.
  *(`--probe-reachability` HEAD check deferred to a follow-up.)*
- **#73:** outbound message activities now carry the BF/Teams
  **"AI generated" content label** (`https://schema.org/Message` with
  `additionalType: ["AIGeneratedContent"]`) — on text replies, the Copilot
  Chat coalesced flush, card sends, the streaming-final activity, and
  proactive sends. Inert on channels that don't render it; never attached
  to typing / intermediate-streaming chunks. *(Part (b) citations and (c)
  feedback-loop deferred: there is no citation data source today, and the
  feedback loop depends on #18 invoke activities — splits forward to v0.8.1.)*

### Documentation

- **#75:** added [`references/manifest-schema-currency.md`](references/manifest-schema-currency.md)
  — investigation of the `1.21` CEA manifest pin vs `1.25 agenticUserTemplates`
  / `1.27 agentConnectors`. Records that Path A (`devPreview`) and Path B
  (`1.21`) are *separate* manifest tracks, and that the concrete capability
  motivating a future bump is **prompt starters (#74)**: `type:"prompt"`
  command fields were introduced in manifest **1.27** (the `1.21` command
  schema is `additionalProperties:false` — `title`/`description` only), so
  #74 must land with a `1.27` bump, walk-validated at #89. **The default
  manifest version stays `1.21`** in v0.7.6 — no schema change, no opt-in flag.

### Fixed

- **#78:** inbound recipient `@mention` markup (`<at>AgentName</at>`) is now
  stripped from the text handed to the agent in group/channel surfaces —
  entity-driven, matched on `mentioned.id == recipient.id` so user-to-user
  mentions are preserved. Whitespace is tidied only when a mention was
  actually removed (multi-line bodies are not reflowed). `raw_message` and
  the `entities` list are left untouched. Verified no-op on Copilot Chat
  (which pre-strips). *(Outbound mention-entity support deferred — demand-gated.)*

## [0.7.5] — 2026-06-30

Milestone v0.7.5. Headline is #79 (BF lifecycle capture/evict); the live
walk that validated it also caught two real regressions in the *shipped*
v0.7.4 (`connect()` + `publish`), both fixed here.

### Added

- **#79:** BF lifecycle activities (`installationUpdate` add/remove,
  `conversationUpdate` membersAdded/membersRemoved) are now routed through
  the conversation registry instead of being dropped (`conversationUpdate`)
  or wasting an agent turn (`installationUpdate` fell through to
  `handle_message`). On a bot add → capture the conversation reference so
  proactive delivery (#33/#67) can reach a chat the operator installed the
  agent into; on a bot remove → evict so we stop POSTing into a removed
  conversation rather than waiting out the 30-day prune. A pure
  `_lifecycle_registry_action` classifier gates capture/evict strictly on
  the *bot itself* being the added/removed member (`recipient.id`), screens
  synthetic `agents`-channel probes, and uses **capture-if-missing** so a
  lifecycle activity never clobbers a richer captured user-message ref.
  Lifecycle capture deliberately does not mark the chat seen-this-lifetime
  (a lifecycle activity has no replyToActivity-able id, so `send()` routes
  proactively). New `ConversationRegistry.evict`.
  *Live-walk-validated:* capture fires correctly against real Microsoft
  payloads on Copilot Chat, Teams 1:1, and Teams channel; evict is
  unit-validated (its live trigger was blocked by Teams admin policy).
- **Request-level inbound logging** (closes the finding-5 observability
  gap): every inbound activity's shape (`type`/`action`/`channelId`/`from`/
  `conversationType`/`conv`/`membersAdded`/`membersRemoved`) is logged at
  the top of `/api/messages`, before any gate — so the log shows whether a
  given activity (e.g. an `installationUpdate`) even reached the endpoint.

### Fixed

- **`Agent365Adapter.connect()` gateway-contract drift:** the base contract
  is `connect(self, *, is_reconnect: bool = False)` and the gateway's
  reconnection watcher always calls `adapter.connect(is_reconnect=...)`. Our
  override had drifted to `connect(self)`, so against the current
  hermes-agent core the platform failed to connect
  (`unexpected keyword argument 'is_reconnect'`) and never bound its port —
  affecting **shipped v0.7.4 and `main`**, not just this branch. Surfaced by
  the live walk (unit tests mock `connect`, so the drift was invisible).
- **`publish --copilot-chat` broke against Microsoft a365 CLI ≥ 1.1.181:**
  the wrapper post-processed the `.zip` the CLI used to emit, but 1.1.181
  changed to extract a manifest *template* and stop for customisation
  (emitting no zip), so `--copilot-chat` silently produced only the raw
  blueprint template (no `bots`/`copilotAgents`). Now the wrapper detects
  the extracted directory and packages it itself, then the existing CEA
  transform runs unchanged → valid 1.21 Custom Engine Agent zip. Also
  affected **shipped v0.7.4**.

### Validated (v0.7.5 live walk)

- **#67:** Path B proactive `sendToConversation` round-trip — token mint →
  POST → **visibly rendered** in Copilot Chat (not just a 2xx). Closes the
  separately-tracked live-validation.
- **#53** (shipped v0.7.4): both halves re-confirmed on the live CC surface
  — per-turn fallback noise is invisible, and the terminal-failure flush
  renders as **one** coalesced bubble (A/B: 3 separate bubbles vs 1).

## [0.7.4] — 2026-06-20

### Fixed

- **#53:** Hermes' internal status/lifecycle notifications (retry/fallback
  traces, the terminal-failure summary) no longer spray Copilot Chat with
  a separate bubble per line. The adapter now implements the gateway's
  optional `send_or_update_status` hook (the same seam Telegram uses to
  edit one status bubble in place, hermes-agent issue #30045). Copilot
  Chat arrives as a `groupChat` and does not render a Bot Framework edit
  (the v0.7.0 walk finding), so instead of editing we **coalesce**: a
  burst of same-key status lines buffers under one synthetic id and
  flushes as a single combined bubble once the burst settles. Status that
  would interleave into an active streaming/coalesced reply is suppressed
  (Custom-Engine-Agent message-ordering rule). Teams 1:1 (`personal`)
  status is passed straight through to `send` unchanged — Path A
  behaviour is preserved, no filtering. This is permanent, upstream-
  sanctioned adapter surface, not a temporary content filter.

  Note: the *per-turn* fallback noise that originally motivated this issue
  (two status bubbles before every reply, from the xai-oauth 403 fallback)
  was already eliminated upstream by hermes-agent#33816, which buffers
  retry/fallback status and drops it on a successful turn; that fix is in
  the running gateway. This change addresses the remaining Copilot Chat
  residual — the terminal-failure flush rendering as N raw bubbles. The
  one-shot `/sethome` onboarding notice is a separate path with no clean
  private surface in Bot Framework/Copilot Chat and is left as a
  follow-up.

  Pre-release hardening (adversarial red-team): the flush now guards two
  races — a same-key line appended while the consolidated bubble is
  mid-send is re-armed into a trailing bubble instead of being dropped,
  and a turn that opens *during* the debounce no longer lets a stray
  status bubble interleave into it. Substantive `warn` notices bypass
  coalescing (they post immediately), and a status for a chat not seen
  this gateway lifetime falls back to the proactive send path rather than
  a possibly-stale `replyToActivity`.

  Tests: 915 → 926 (+11 `TestSendOrUpdateStatus`: personal/unknown
  pass-through, groupChat burst coalescing, exact-repeat dedup,
  suppress-while-turn-active, buffered-then-turn-opens suppression,
  append-during-flush re-arm, `warn` pass-through, registry-only
  fallback, empty no-op, disconnected flush drops state).

## [0.7.3] — 2026-06-02

Cleanup + correctness release on top of v0.7.2. `register --aiteammate`
becomes an explicit unsupported surface with a redirect at the real AI
Teammate flow (was a misleading no-op). Slice 20's Bot Service cleanup
and diagnostics seams tightened — structured `blueprint_preserved` flag
instead of substring matching, single source of truth for sidecar
required-field validation. The new non-personal coalesced reply buffer
gains a liveness watchdog so a missing `edit_message(finalize=True)` no
longer leaves a silent pending reply. Plus a comprehensive
documentation sweep across `README.md` and all reference docs capturing
the post-v0.6.0 Path B GA state and the Copilot Chat `groupChat` shape
finding.

### Changed

- **#37:** `hermes a365 register --aiteammate` is now an explicit
  unsupported/deprecated surface — accepted for backward compatibility
  but rejected before any plan or apply work with exit code `2` and a
  pointer at the real AI Teammate flow (`publish --aiteammate` →
  M365 Admin Centre upload → per-user activation). README + SKILL.md +
  `references/a365-cli-reference.md` no longer claim `register
  --aiteammate` creates the agentic Entra user.
- **#48:** Slice 21b internal cleanup tightened Bot Service cleanup and
  diagnostics maintenance seams: generated-config help now documents
  the cwd default, cleanup uses a structured blueprint-preserved flag
  instead of message substring matching, bot-service cleanup argv is
  explicitly render-only, and diagnostics reuses the sidecar dataclass
  required-field validation.

### Fixed

- **#65:** Non-personal coalesced reply buffers now have a liveness
  fallback. If Hermes' stream consumer never calls
  `edit_message(finalize=True)`, a watchdog flushes the latest
  buffered content as one normal `send_reply()` after the stale-stream
  threshold; failed timeout flushes are logged and dropped instead of
  remaining silently buffered forever.

### Documentation

- Documented the Path B Copilot Chat reply-delivery model in
  `references/activity-protocol-shapes.md` (new *Streaming and reply
  delivery* section): Copilot Chat arrives as `groupChat` and does not
  render BF streaming, so non-personal turns coalesce into one
  `send_reply` (#54 / #55), while personal chats stream with
  single-stream-per-turn + a stale-stream liveness guard (#62);
  `content_delivered` is unreliable and must be confirmed visually.
- Refreshed the stale Path B bullet in `SKILL.md` — Copilot Chat is GA
  since v0.6.0 (provisioned via the `bot-service` wrappers against a
  separate non-agentic Entra app), not "deferred pending #16".
- Added §11.9 / §11.10 runbook notes that `bot-service cleanup` does not
  remove the Managed App Catalog entry (remove it manually via MAC →
  Agents) and that `az bot delete` propagates immediately.
- Swept `README.md` and all reference docs for Path B GA drift: most
  predated v0.6.0 and still framed Copilot Chat as "deferred pending
  #16". Corrected version/status (`README` v0.5.1 → v0.7.2, Path B
  surface rows 🟡/⏸ → ✅), documented that Copilot Chat arrives as
  `groupChat` (`m365-surface-coverage.md`), the separate non-agentic
  Path B Entra app + `AADSTS82001` (`entra-blueprint-properties.md`,
  `error-codes.md`), and that §11 is the GA Path B runbook
  (`live-tenant-test.md`). Removed the v0.1-era "skill doesn't drive the
  CLI" note and clarified there is no Microsoft#408 fix-floor
  (`a365-cli-reference.md`). Path B *replies* are GA; Path B *proactive*
  code is shipped and unit-covered via #33 (BF S2S +
  `sendToConversation`) but remains described as not separately
  live-walked until #67 validates the round trip.
- Reconciled `_send_proactive` / `send()` docstrings with the shipped
  #33 Path B proactive path: only `path == "unknown"` is refused; Path B
  targets use the BF S2S dispatcher branch and `sendToConversation`
  rather than a stale "#16 deferred" guard.

## [0.7.2] — 2026-05-29

Copilot Chat reply-quality release. Custom Engine Agent (Copilot
Chat) replies that previously fragmented into multiple bubbles per
turn now arrive as a single message, and the duplicated agent-name
lines are gone. Path B streaming also gained a stale-stream liveness
guard, side-by-side AI Teammate + Copilot Chat publishing landed, and
non-2xx Bot Framework reply POSTs are now treated as failures.
Validated end-to-end against the live tenant via a pre-merge branch
walk — Copilot Chat rendered one bubble per turn across 7+ turns
(including multi-tool replies) while Teams 1:1 streaming was preserved.

### Fixed

- **#54:** Path B streaming now enforces one active Custom Engine
  Agent stream per chat turn. Streams opened via `edit_message()`
  register as the chat's active stream, fresh message ids continue
  that stream instead of starting a second bubble, one-shot
  progress/fallback sends are suppressed while streaming, separate
  image activities are blocked mid-stream, and stale-stream
  finalization must succeed before a replacement stream can start
  unless bounded retry/age guards identify the stale stream as dead
  and force-drop it to preserve chat liveness. After the #54 branch
  walk showed Copilot Chat `groupChat` accepts but does not render BF
  streaming activities, non-personal stream-consumer chunks are now
  buffered locally and emitted as one normal `send_reply()` only on
  `edit_message(finalize=True)`.
- **#55:** Copilot Chat replies no longer repeat the agent
  display-name line. With non-personal turns coalesced into one
  `send_reply()` (see #54), the duplicate name-lines produced by the
  old multi-activity stream-consumer fallback no longer appear —
  confirmed in the #54 branch walk.
- **#62:** Path B streaming gained a stale-stream liveness guard. A
  stream whose finalization repeatedly fails, or that exceeds a
  bounded age, is force-dropped so a fresh turn can start — preventing
  a stuck stream from silencing the chat.
- **#26:** `publish --copilot-chat` now supports
  `--manifest-id auto|<guid>` so operators can publish AI Teammate
  and Custom Engine Agent zips side-by-side without Teams App Catalog
  duplicate-id rejection. In both-surface mode the Copilot Chat zip
  auto-generates a fresh catalog id, keeps `bots[0].botId` on the
  bot identity, applies a `name.short` `CC` suffix within the 30-char
  cap, parses emitted zip paths that contain spaces, and omits
  AI-Teammate template sidecars from CEA packages. Copilot Chat
  post-apply guidance now points at Microsoft Admin Portal → Agents.
- **#38:** `activity-bridge` reply POSTs now treat non-2xx Bot
  Framework connector responses as failures instead of reporting
  success. The shared `send_reply()` path raises a typed error with
  HTTP status and a bounded response-body excerpt; serve mode returns
  `reply_failed`, and plugin `send()` / `send_image()` surface
  `SendResult(success=False, error=...)`.

## [0.7.1] — 2026-05-26

Slice 21a operator-visible polish + docs corrections — the first
patch after v0.7.0. `bot-service create --region` now defaults
from `az config get defaults.location` before falling back to
`westeurope`. App-id drift refusal prints paste-ready
delete/recreate recovery commands. Path B `doctor`/`status` probes
no longer cascade Azure resource/channel errors after `az account
show` fails. The §11 runbook surfaces `bot-service create --apply`
as the canonical Path B command with raw `az` demoted to detail.
SKILL.md no longer frames CLI 1.1.178 as the Microsoft#408 fix
floor — no build is currently live-verified clean (1.1.181 still
reproduced the secret-persistence regression in the R9 walk).

### Fixed

- **#47:** operator-visible slice 20 polish. `bot-service create`
  now defaults `--region` from `az config defaults.location` before
  falling back to `westeurope`, app-id drift refusal includes
  paste-ready delete/recreate recovery commands, Path B doctor/status
  diagnostics stop cascading Azure resource/channel errors after
  `az account show` fails, and the §11 runbook presents
  `bot-service create --apply` as the canonical provisioning command
  with raw `az` calls demoted to implementation/debug detail.
- **#51:** `SKILL.md` no longer frames A365 CLI 1.1.178 as the
  Microsoft#408 fix floor. The docs now match the conservative
  `doctor` probe and the 2026-05-15 R9 finding: no CLI build is
  live-verified clean yet, 1.1.181 still reproduced the
  secret-persistence regression, and operators should keep
  `--auto-recover-secret` enabled until a later build is walked clean.

## [0.7.0] — 2026-05-26

Slice 20 wrapper family graduates to general availability:
operators can now run `hermes-a365 bot-service enable-channel`,
`update-endpoint`, and `cleanup` (slice 20a `create` shipped in
v0.6.0) instead of raw `az bot` commands plus the acceptedTerms
ARM PATCH. `doctor` and `status` gained read-only Path B Bot
Service diagnostics. Three bug fixes surfaced during the v0.7.0
release walk against the satscryption tenant (see §11 of
`references/live-tenant-test.md` for the full walk record):
`bot-service verify --directline-probe` JSON-path drift (#49),
`bot-service cleanup` invalid `az bot delete --yes` flag (#50),
and `publish --apply` 180 s timeout truncating device-code auth
(#52).

### Fixed

- **#52:** `hermes-a365 publish --apply` no longer truncates the
  underlying `a365 publish` device-code auth flow at 180 s. The
  publish step is the only interactive call in the wrapper chain;
  when MSAL cannot silent-token (fresh shell, stale cache), `a365`
  falls back to device-code auth (browser open → sign-in → optional
  MFA → return), and Microsoft's device-code lifetime is 15 min =
  900 s. The previous 180 s override was *tighter* than the
  mutator's 900 s default and killed valid auth flows mid-handshake
  on every fresh-tenant walk. Surfaced by the v0.7.0 release walk
  Step 3d against the satscryption tenant. The timeout is now a
  named module constant `_PUBLISH_APPLY_TIMEOUT_SECONDS = 900.0`;
  regression tests pin the call site to the constant and assert the
  constant is generous enough (≥ 600 s) to survive accidental
  tightening.
- **#50:** `hermes-a365 bot-service cleanup --apply` no longer
  invokes `az bot delete --yes`. The `--yes` argument is rejected by
  `az bot delete` (which is non-interactive by default), so cleanup
  failed mid-flight against every live install after `az bot msteams
  delete` had already succeeded — leaving the operator with the
  msteams channel gone but the bot resource and sidecar still
  present and drifted. The previous regression test sliced calls to
  the first three argv elements so `--yes` was invisible; the new
  test asserts `--yes` does not appear in the full `az bot delete`
  arg list.
- **#49:** `hermes-a365 bot-service verify --directline-probe` now
  finds the Direct Line channel secret in real `az bot directline
  show --with-secrets` output. The probe walked
  `properties.sites[]`; live az returns the channel at
  `properties.properties.sites[]` (and a sibling
  `resource.properties.sites[]` copy), so the prior code raised
  `BotServiceError` against every real install. Surfaced by the
  v0.7.0 release walk against the satscryption tenant. Regression
  tests now feed a realistic az response shape through
  `_extract_directline_secret`.

### Added

- **Slice 20d (#32):** `hermes-a365 doctor` and
  `hermes-a365 status` now include read-only Path B Bot Service
  diagnostics. Doctor only fires these probes when
  `a365.bot-service.config.json` is present, so Path-A-only installs
  keep their existing exit-code behaviour. Status adds a `bot_service`
  row between `instance_scopes` and `activity_bridge`, skipped when
  the sidecar is absent and escalated to warn/error for MSA app-id
  drift, disabled Teams channel state, or incomplete BF-token runtime
  auth wiring.
- **Slice 20c (#31):** `hermes-a365 bot-service cleanup`
  deletes the Path B Azure Bot resource, backs up then removes
  `a365.bot-service.config.json`, preserves the Path A blueprint
  Entra app/service principal, and only purges the resource group
  when `--purge-resource-group` is set and the sidecar marks the
  group as wrapper-managed. Top-level `hermes-a365 cleanup` now
  has a `bot-service` kind and runs it before `azure → instance →
  blueprint` so Bot Service teardown happens before Path A identity
  teardown.
- **Slice 20b (#30):** `hermes-a365 bot-service enable-channel`
  and `bot-service update-endpoint`. `enable-channel --apply`
  idempotently enables the Microsoft Teams channel from the sidecar
  and reapplies the accepted-terms ARM PATCH when needed.
  `update-endpoint --apply` updates Azure Bot Service's Path B
  messaging endpoint, preserves sidecar channel state, and leaves
  Path A's independent `activity-bridge update-endpoint` flow alone.
  `bot-service verify` now warns when Path A's generated-config
  endpoint and Path B's Bot Service endpoint drift apart.

## [0.6.0] — 2026-05-18

Path B (Custom Engine Agent + Azure Bot Service) Copilot Chat
surfacing closes the headline value-prop gap vs. v0.5.x's Path A-only
shape. Agents now reach M365 Copilot Chat, Word/Excel/PowerPoint/Outlook
side-panels, and classic Teams via the same `/api/messages` route
that already handles AI Teammate traffic. First initial-walkthrough
operator wrapper (`bot-service create + verify`) ships alongside.

Live-validated end-to-end against the satscryption Azure GA tenant
on 2026-05-18 — M365 Copilot Chat round-trip + Teams round-trip +
WebChat API round-trip all green.

### Added

- **Path B inbound (#34)** — `validate_inbound_jwt_bf` in
  `activity_bridge.py` accepts classic Bot Framework S2S tokens
  (`iss=https://api.botframework.com`) alongside the slice 19f A365
  AAD-v2 path. Route handler at `plugin/adapter.py:419` peeks the
  unverified `iss` claim and dispatches to the right validator.
  BF JWKS via `https://login.botframework.com/v1/.well-known/openidconfiguration`,
  RS256, 5-min skew, audience matches the bot's `--appid`.
  `serviceUrl` claim match is validated when present but treated as
  optional after the 2026-05-15 walk showed real BF Connector→Bot
  tokens don't carry the claim despite Microsoft's docs (requirement
  7) saying they must.
- **Path B outbound (#33)** — `acquire_bf_s2s_token` mints classic
  BF `client_credentials` bearers against the bot's tenant token
  endpoint, scope `https://api.botframework.com/.default`. Cached
  per `(tenant_id, scope)` in a new `_BfTokenCache`. Dispatched via
  a new `acquire_reply_token` that routes Path A → user-FIC chain
  (existing) and Path B → BF S2S, raises on unknown. All five
  outbound surfaces (`send_reply`, `_send_proactive`,
  `_send_stream_start`, `_post_activity`, `edit_message`) funnel
  through the dispatcher. AADSTS82001 is detected specifically and
  re-raised as a `TokenAcquisitionError` whose message points
  operators at `A365_BF_APP_ID` / `A365_BF_CLIENT_SECRET` for the
  non-agentic identity fix (#36).
- **Path B Entra identity threading (#36)** — `BridgeConfig` gains
  optional `bf_app_id` + `bf_client_secret` fields; `load_bridge_config`
  reads `A365_BF_APP_ID` / `A365_BF_CLIENT_SECRET` from the per-agent
  `.env`. When set, both the inbound `expected_app_id` audience check
  and the outbound BF S2S mint use the separate non-agentic Path B
  identity. Empty defaults fall back to the blueprint app for
  backwards compat with Path A-only operators. Half-configured
  (only one of the two fields set) falls back defensively.
- **`hermes-a365 bot-service` verb (#29, slice 20a)** — new CLI
  surface with `create` and `verify` subcommands wraps every step
  of §11.3 + §11.4 + parts of §11.2.5:
  - auto-registers `Microsoft.BotService` resource provider on the
    sub (deterministic blocker on fresh subs)
  - ensures the resource group at a regional `--location <region>`
  - creates the Azure Bot resource with
    `--app-type SingleTenant --appid <A365_BF_APP_ID> --location global`
  - refuses unsafe in-place fix when an existing bot's `msaAppId`
    drifts from the configured Path B app id (Azure can't change
    `--appid` post-creation; forces deliberate delete+recreate)
  - updates the bot endpoint in-place via `az bot update --endpoint`
    when only the tunnel URL drifted
  - enables the Microsoft Teams channel
  - applies the load-bearing `acceptedTerms` ARM PATCH that
    `az bot msteams create` alone leaves un-set (silent
    traffic-drop without it)
  - writes `a365.bot-service.config.json` at mode 0600 as a
    gitignored sidecar
  - `verify --directline-probe` mints a real Direct Line conversation
    + posts an activity, watching for the Path B 403 / BotError
    failure shape. Collapses §11.10's multi-step Direct Line recipe
    into a single CLI flag.
- **Custom Engine Agent manifest scope expansion** — `publish
  --copilot-chat` now emits `scopes: ["copilot", "personal", "team"]`
  (was `["personal"]`) and includes an `isNotificationOnly: false`
  flag plus a `commandLists` entry. Required for the agent to
  actually surface in M365 Copilot Chat (the 2026-05-18 walk
  uncovered that `personal`-only `scopes` produced an `Oops!
  Something happened. Can you try again?` error in Copilot Chat).
- **`publish --bot-id <bf-app-id>` flag for Path B** — emits CEA
  zips whose `bots[]` block references the separate non-agentic
  Path B app id rather than the default-extracted blueprint app id.
- **`doctor a365_cli` probe (#35)** — version-floor check for the
  Microsoft#408 secret-persistence regression. CLI ≤ 1.1.181
  triggers a `WARN` with an upgrade hint; > 1.1.181 also `WARN`s
  (not yet live-verified clean); unparseable `WARN`s with a
  diagnostic message. The `OK` state is deliberately unreachable
  until a future CLI build is live-walked and confirmed clean —
  observed reality (CLI 1.1.181 still reproduces #408 against
  macOS, despite Microsoft's reported fix) takes precedence over
  the published release notes.

### Changed

- **`instance create --apply` propagates Path B env vars (#40)** —
  `A365_BF_APP_ID` / `A365_BF_CLIENT_SECRET` set in the operator
  `~/.hermes/.env` now flow into the per-agent `.env` rendered by
  `instance create`. Existing user-managed env keys outside the
  renderer's managed set are preserved across re-runs (so e.g.
  `A365_ALLOW_ALL_USERS=true` set by hand for testing survives an
  `instance create --apply`).

### Documented

- **`references/live-tenant-test.md` §11** — Path B end-to-end runbook
  drafted from Microsoft docs (Phase 1, 2026-05-14) + walked live
  against the satscryption Azure GA sub (Phase 2, 2026-05-14 + 2026-05-18).
  New §11.2.5 covers the operator-side Entra app registration for
  Path B, `Bot.Connector` admin consent, env-var write, and the
  bot-resource migration recipe (because `az bot update` can't change
  `--appid`). §11.4 documents the load-bearing `acceptedTerms` ARM
  PATCH (no CLI flag exposes it; channel creation silently leaves
  it `false` and Microsoft drops traffic). §11.6 references
  `--bot-id <bf-app-id>` for Path B publish. §11.7 resolved the
  upload destination uncertainty to MAC → Agents → Upload custom
  agent. §11.10 logs every walking finding for future maintainers.

### Closed issues

- **#16** Slice 19u: M365 Copilot Chat surfacing — validated
  end-to-end against the satscryption tenant.
- **#28** Slice 20-pre Path B runbook — Phase 1 + Phase 2 walked.
- **#29** Slice 20a `bot-service create + verify + sidecar`.
- **#33** Slice 20e Path B outbound dispatcher + BF S2S mint.
- **#34** Slice 20 inbound Path B JWT validator branch.
- **#36** Slice 20e follow-up: non-agentic Entra app for Path B
  outbound (wrapper-side; operator walk closed it).
- **#40** `instance create` propagates Path B BF env vars.
- **#35** doctor probe for Microsoft#408 (still upstream-open as of
  2026-05-18 against CLI 1.1.181 — probe stays conservative).

### Operator notes

Operators on Path A can ignore most of this release — the dispatcher
falls back to the existing user-FIC chain by default. Path B Copilot
Chat surfacing requires the operator-side §11.2.5 walk (register a
separate non-agentic Entra app + grant `Bot.Connector` admin consent
+ set `A365_BF_APP_ID` / `A365_BF_CLIENT_SECRET` in `~/.hermes/.env`).
Once the env vars are set, `hermes-a365 bot-service create --apply`
handles the Azure side end-to-end including the `acceptedTerms`
ARM PATCH that `az bot msteams create` alone leaves un-set.

The `--auto-recover-secret` flag on `register --apply` stays opt-in
and remains the recommended workaround for the Microsoft#408
regression on CLI 1.1.181 and earlier.

## [0.5.2] — 2026-05-13

Patch release: documentation accuracy pass for v0.5.0 + v0.5.1.
No code changes.

### Documented

- **`README.md`** — §Status rewritten around v0.5.1 (proactive
  long-running reply pattern shipped, #4 + #27 closed). §What
  works today matrix marks "Cron / proactive sends (Path A)" as
  ✅ shipped. §Known limitations dropped the "Proactive replies
  are not implemented" bullet; replaced with the Path B-only
  proactive deferred-error note. Repo-layout test count 720 →
  773. §Open work tree: "Ready to work" section retired (Path A
  active-development front is currently empty); #4 + #27 added
  to recent closures.
- **`SKILL.md`** — Surfaces-that-work-today gained a "Path A
  cron-driven proactive sends" bullet (slice 19x-a..e, v0.5.0 +
  v0.5.1) with the live-soak validation date. Path B proactive
  noted as gated on #16 alongside the surfacing test.
- **`references/m365-surface-coverage.md`** — Path A status row
  in the positioning table now lists the v0.5.0/v0.5.1 proactive
  soak. "Cron / proactive sends" coverage row flipped from 🟡
  pending to ✅ shipped (Path A) with the gating note for Path
  B. Backlog impact updates #4 + #27 as closed and #25 as
  closed. Validation status table gained a row for the v0.5.0
  proactive soak.
- **`references/live-tenant-test.md`** — Title bumped v0.4 →
  v0.5. §9d.5 acceptance gates reframed: cron-driven proactive
  uses `sendToConversation` (v0.5.1 gate fix) rather than being
  "out of scope". §9d.6 restart-durability runbook gained an
  explicit "send to a chat before any inbound this lifetime"
  proactive-path checkbox.
- **`references/webhook-contract.md`** — long-running responder
  note rewritten: streaming via `edit_message` (slices 19s +
  19s-bis, #3 closed) handles in-turn waits; proactive via
  `sendToConversation` (slices 19x-a..e, #4 + #27 closed)
  handles cron-driven outbound. No more "not yet implemented".

## [0.5.1] — 2026-05-13

Patch release: fix the v0.5.0 proactive-path production gate (closes
#27).

### Fixed

- **Slice 19x-e (#27):** `Agent365Adapter.send()`'s decision to use
  `replyToActivity` vs `sendToConversation` now keys on
  **whether this gateway lifetime has captured an inbound for
  `chat_id`**, not on whether the registry's `raw` field is
  populated. Surfaced during the v0.5.0 soak (2026-05-13): the
  registry persists `raw` to disk (slice 19o), so on every gateway
  restart `_cached_inbound_for` returned the persisted value and
  `send()` never fell through to `_send_proactive`. The proactive
  path I shipped was wire-correct (validated against the live
  satscryption tenant) but production-unreachable.

  Fix is a per-lifetime `set[str]` of chat_ids — populated by the
  `/api/messages` inbound capture point, consulted by `send()`'s
  gate, not persisted (every gateway boot starts empty). When the
  set has `chat_id`, `send()` mints a `replyToActivity` against
  the cached inbound's activity_id. When the set doesn't, `send()`
  routes through `_send_proactive` (sendToConversation — no stale
  `replyToId` risk).

  Behavioural changes: in-flight reply flow unchanged; cron-driven
  send after gateway restart now correctly uses `sendToConversation`
  (was using `replyToActivity` with a potentially stale
  `activity_id`). No new public API.

### Test count

769 → 773 (+4 new gate tests covering the four state-combinations
of seen/not-seen × registry-has-raw/not). Eight existing tests
that bypass `/api/messages` and call `adapter.send()` directly
updated to populate `_seen_inbounds_this_lifetime` after their
`upsert` — production flow already does this automatically.

## [0.5.0] — 2026-05-13

Feature release: proactive long-running reply pattern for Path A
(closes #4). Four slices: 19x-a (target-spec read), 19x-b (send
fall-through), 19x-c (registry pruning + pin/mark_used), 19x-d
(adapter lifecycle wiring).

Path A users with the registry hydrated can now send to chats the
gateway hasn't seen an inbound for this lifetime — cron-driven
flows, scheduled reminders, and proactive nudges all unblock from
this release. Path B proactive remains deferred behind #16
(Azure Bot Service registration); the adapter refuses Path B
target specs with a clear deferred-error referencing #16 rather
than 401-ing with the wrong token chain.

### Added

- **Slice 19x-a (#4):** `Agent365Adapter._build_proactive_target_spec(chat_id) → dict | None`
  — pure-function read over `ConversationRegistry`. Builds the
  minimal spec (`service_url`, `conversation_id`, `channel_id`,
  `chat_type`, `tenant_id`, `agentic_app_id`, `agentic_user_id`,
  `from`, `recipient`, `path`) needed to construct an outbound
  Activity + mint the outbound token chain. Path-tags entries as
  `"A"` only when the cached inbound's recipient carries both
  `agenticAppId` and `agenticUserId`; `"unknown"` otherwise.
- **Slice 19x-b (#4):** `Agent365Adapter.send()` falls through to
  `_send_proactive(chat_id, content)` when `_cached_inbound_for`
  returns `None`. Mints the agentic user-FIC chain against a
  synthetic activity-shape and POSTs to
  `<serviceUrl>/v3/conversations/<conv_id>/activities` (the
  `sendToConversation` BF endpoint — no `replyToId`, no
  `/activities/<id>` suffix). Path B target specs surface a clear
  "Path B proactive not yet implemented — gated on #16" error.
- **Slice 19x-c (#4):** `ConversationRegistry.prune_old_entries(max_age_days, *, active_session_keys, now) → int`
  mirrors `gateway/session.py:1031`'s
  `SessionStore.prune_old_entries` shape. Three skip conditions:
  active, pinned, no-stamp. Adds `last_used_at: float | None` and
  `pinned: bool` fields to `ConversationRef` with
  backward-compatible read of older payloads. New explicit
  mutators on `ConversationRegistry`: `pin(id)`, `unpin(id)`,
  `mark_used(id, *, now=None)`. `upsert(ref, *, now=None)`
  auto-stamps `last_used_at` and preserves `pinned` across
  merges.
- **Slice 19x-d (#4):** `Agent365Adapter.prune_conversations() → int`
  — reads `self._active_sessions.keys()` for the skip set, calls
  the registry's `prune_old_entries` with
  `extra.conversations_prune_max_age_days` (default 30 days),
  persists when anything drops, logs the count. One-shot;
  operators wire from cron via Hermes' `cronjob_tools`.
  `mark_used` calls added to every outbound path (`send`,
  `_send_proactive`, `send_typing`, `send_image`, `edit_message`)
  so conversations with outbound-only traffic resist prune
  correctly.

### Test count

720 → 769 (+49 across the four slices). Ruff clean throughout.

### Deferred (separately tracked)

- **Path B proactive send** (BF S2S outbound via Azure Bot
  Service) — gated on #16.
- **Built-in periodic prune loop** — explicitly out of scope
  per #4's "less moving machinery" framing. Operators run
  `await adapter.prune_conversations()` from cron at their
  preferred cadence.

## [0.4.1] — 2026-05-12

Patch release: documentation accuracy pass for v0.4.0 + CI workflow
modernisation. No code changes.

### Documented

- **README.md** refreshed for v0.4.0 across §Status, §Known
  limitations, §Repo layout, §Operator setup (wizard description
  + XDG-symlink drift item), and §Open work (restructured around
  the new `priority:next|ready|conditional|blocked` labels; #3,
  #13, #17, #22, #24, #25 moved to closures).
- **SKILL.md** — `hermes a365 publish` core procedure updated to
  document `--copilot-chat` + `--bot-id` flags (slice 19u-a),
  the dual-emit mode (`--aiteammate --copilot-chat`), the
  `botId` extraction fallback order (v0.4.0), and the Azure Bot
  Service prerequisite for live Copilot Chat surfacing.
- **references/live-tenant-test.md** — v0.2 → v0.4.0 label
  refresh; §6 publish gained a Path B / `--copilot-chat`
  cross-link; §9d.5 acceptance gates split streaming round-trip
  (slices 19s + 19s-bis, #3 closed) from proactive pattern
  (#4 still open), with an "incremental bubble growth" checkbox.

### Changed

- `.github/workflows/test.yml` and `publish.yml` bumped to
  Node.js 24-compatible action versions per a GitHub deprecation
  notice on the v0.4.0 publish run:
  - `actions/checkout` v4 → v6
  - `astral-sh/setup-uv` v5 → **v8.1.0** (pinned — upstream
    stopped maintaining a moving v8 tag)
  - `actions/setup-python` v5 → v6
  - `pypa/gh-action-pypi-publish@release/v1` unchanged (Docker
    action, unaffected by the Node runtime deprecation).

## [0.4.0] — 2026-05-12

Feature release: Custom Engine Agent publish path for M365 Copilot
Chat + M365 ecosystem positioning reframe + setup wizard hardening
pass. **Slices:** 19u-a (#24), 19r-bis (#25), 19r-a-bis (#22).

### Added

- **Slice 19u-a (#24):** `hermes a365 publish --copilot-chat` emits a
  **Custom Engine Agent** manifest zip for M365 Copilot Chat. The
  flag post-processes the GA CLI's AI Teammate zip into a
  `manifestVersion: "1.21"` shape with `bots` (referencing the
  blueprint Entra app id) and `copilotAgents.customEngineAgents`
  blocks; AI Teammate-specific `agenticUserTemplates` is stripped.
  Combine with `--aiteammate` to emit both zips side-by-side (the
  Copilot Chat zip lands at `<original>.copilot-chat.zip`); the
  `name.short` 30-char truncation (slice 19r-c) applies to both.
  `--bot-id` overrides botId extraction (default falls through
  `webApplicationInfo.id` → `bots[0].botId` → top-level `id` from
  the emitted manifest; the GA CLI 1.1.174+ AI Teammate emit only
  populates top-level `id`, surfaced during the 2026-05-12 live
  walkthrough). Unblocks the emitter for #16 (Copilot Chat live
  walkthrough).

- **Slice 19r-bis (#25):** Setup wizard now creates / repairs the
  XDG symlink at `~/.config/a365/a365.generated.config.json`
  pointing at the operator's chosen
  `A365_GENERATED_CONFIG_PATH`. The GA `a365` CLI hard-codes the
  XDG path and does not honour the env var; without the symlink,
  `a365 publish` fails with `agentBlueprintId missing`. The
  helper is idempotent: it creates when missing, repairs when
  pointing at a wrong target, no-ops when correct, and refuses
  to clobber a non-symlink file at the XDG path. `_detect_drift`
  surfaces `xdg_symlink_missing` and `xdg_symlink_wrong_target`
  with an auto-fixer attached. Surfaced during the 2026-05-12
  live walkthrough.

- **Slice 19r-a-bis (#22):** Setup wizard polish.
  - Slug prompt: when there are multiple per-agent dirs and no
    `AGENT_IDENTITY` env, use `prompt_choice` instead of a
    freeform prompt that could silently drop the slug on Enter.
    When there are no per-agent dirs, re-prompt on blank up to
    3 times before giving up — previously dropped slug silently.
  - `~/.hermes/config.yaml` write now skipped when the stanza
    hasn't changed (previously emitted ~270-line YAML
    normalisation diffs per wizard run from `hermes_cli.config.save_config`
    expanding implicit-default keys).

### Changed

- **Positioning reframe (commit `e33dd7f`, 2026-05-12):**
  Hermes-A365 now positions explicitly as the **M365 Copilot
  ecosystem path** for Hermes agents, distinct from Hermes'
  sibling classic-Bot-Framework Teams adapter
  (`plugins/platforms/teams/`, shipped Hermes v2026.4.30; PRs
  `NousResearch/hermes-agent#10037` and `#13767`). Two value
  props:
  - **Path A (AI Teammate / M365 agentic user):** agent appears
    in the M365 tenant directory + "Built for your org" picker
    + agentic-user audit trails. Teams 1:1 with M365-native
    identity. No Azure subscription required. Already validated
    end-to-end through round-8 (2026-05-11) with streaming.
  - **Path B (Custom Engine Agent + Azure Bot Service):**
    agent appears in M365 Copilot Chat's agents picker + Word /
    Excel / PowerPoint / Outlook Copilot side-panels. Requires
    Azure subscription for Bot Service registration. Emitter
    shipped in this release; live surfacing test deferred
    (#16).

  Reframe updates `README.md`, `SKILL.md`,
  `references/m365-surface-coverage.md`, and
  `references/live-tenant-test.md`. Upstream check-in
  `NousResearch/hermes-agent#20133` updated with the
  non-overlap clarification. `#17` (Teams group + channel
  walkthrough) closed as sibling-plugin lane. `#18` scope
  narrowed via comment to Path B-relevant invokes only.

### Documented

- **Custom Engine Agent surfacing prerequisite (slice 19u-a, live
  walkthrough finding 2026-05-12):** the Copilot Chat surface
  additionally requires an **Azure subscription** so the blueprint
  Entra app can be registered as an Azure Bot Service resource with
  the Microsoft Teams channel enabled. Without Bot Service
  registration the 1.21 manifest uploads to the Teams App Catalog
  successfully but Microsoft's routing layer doesn't forward
  Copilot Chat activities to our `/api/messages` endpoint — the
  agent stays AI-Teammate-shaped (instance creation → Teams
  notification only). The AI Teammate path bypasses this because
  M365's agentic user infrastructure routes Teams 1:1 traffic
  without Azure. #16 deferred pending Azure subscription.

- **Playbook scope callout** (commit `1772729`): clear Path A vs
  Path B framing at the top of `references/live-tenant-test.md`.
  Existing AZ operations untouched (all Path A; remain correct).
  Path B-specific Azure Bot Service registration steps deferred
  until #16 walks green.

## [0.3.0] — 2026-05-11

Feature release: Bot Framework streaming-response protocol. Closes
#3. Validated live in Microsoft Teams 1:1 chat against the
`satscryption.io` tenant over multiple long prompts.

### Added

- **Slice 19s:** `Agent365Adapter.edit_message` implements the BF
  streaming-response wire protocol — `typing` activity with
  `streaminfo` entity, monotonic `streamSequence` (omitted on
  final), `type=message` swap on the close, captured `streamId`
  from the first 201. `REQUIRES_EDIT_FINALIZE = True` so Hermes'
  stream consumer routes the final `endStream()` through. 1.5 s
  pacing (Microsoft's recommended), DM-only refusal, full error-code
  mapping (`ContentStreamNotAllowed`, sequence-order failures, rate
  limits).
- **Slice 19s-bis:** `send()` participates in the same BF stream
  as `edit_message` so each Hermes segment renders as a single
  growing bubble (no more separate send-bubble + stream-bubble
  per segment). Three live-test fixes:
  - Stream-aware `send()`: when `reply_to is not None` AND chat is
    personal AND no active stream, `send()` POSTs the streaming-start
    activity and captures the BF stream id as the message_id.
  - `_strip_streaming_cursor`: removes Hermes' cursor character
    (` ▉`) before POSTing — BF's "chunk N+1 must start with chunk N"
    rule was failing because of the trailing cursor.
  - `_auto_finalize_stale_stream` + recently-finalized no-op:
    handles two Hermes stream-consumer quirks (segment break without
    finalize, double-finalize after the legitimate close) that left
    stuck "thinking" bubbles.

### Tests

- 14 new tests in `TestEditMessage` (slice 19s) covering each wire-
  shape branch + every error code in the mapping.
- 8 new tests in `TestSendStreamStart` (slice 19s-bis) covering
  stream-start happy path, reply_to=None fallback, group/channel
  refusal, stream-start failure fallback, auto-finalize on stale
  stream, no-op for post-finalize calls.
- 673 total tests pass. ruff clean.

### Known scope

- **M365 Copilot Chat surface** (#16) is gated on **#24** (Custom
  Engine Agent publish path), not on streaming. Copilot Chat
  surfaces Custom Engine Agents (`manifestVersion: 1.21+`, `bots`
  + `copilotAgents` blocks, Teams App Catalog upload) which are a
  different manifest type from AI Teammates (current
  `--aiteammate` publish flow). The streaming work in this
  release applies to either surface; only the registration
  manifest needs to change.
- **Tool progress mid-stream** can theoretically conflict with
  the "one streaming sequence per user turn" rule. Auto-finalize
  closes the prior stream first; subsequent UX may show two
  consecutive bubbles per turn (tool progress → content stream).
  Acceptable for now; if a future operator wants tool progress
  suppressed on the agent365 platform, set
  `display.platforms.agent365.tool_progress: off` in config.yaml.

## [0.2.0] — 2026-05-11

First feature release after the v0.1 PyPI series. Closes #13 (setup
wizard) end-to-end. Operators on a fresh tenant can now go from
`pip install hermes-a365` to a running gateway-connected bot with no
hand-edits to `~/.hermes/config.yaml` or `~/.hermes/.env`, and the
emitted manifest zip is always Admin-Centre-upload-ready.

### Added — `hermes gateway setup --platform agent365` wizard

- **Slice 19r-a:** `interactive_setup()` in
  `hermes_a365.plugin.adapter`, wired via `setup_fn=` in
  `ctx.register_platform(...)`. Walks the operator through generated
  config path → tenant id → blueprint app id → slug → bridge port →
  client-secret bootstrap → allow-all toggle, then patches
  `~/.hermes/.env` and `~/.hermes/config.yaml`. Idempotent —
  re-running detects existing values and offers update-vs-keep.
  Available out of the box once the plugin is installed (Hermes
  v0.13.0+ required for the `register_cli_command` wiring).
- **Slice 19r-b:** `_detect_drift()` runs first when the wizard is
  invoked. Surfaces four scenarios from the round-8 walkthrough:
  - `app_id_stale` — operator `.env::A365_APP_ID` diverges from
    `agentBlueprintId` in the generated config.
  - `slug_orphan` — config.yaml stanza references a slug that
    doesn't exist under `~/.hermes/agents/`.
  - `a365_config_empty` — `~/a365.config.json` exists with empty
    `tenantId` / `clientAppId`; auto-fixer reseeds with the
    well-known `Agent 365 CLI` GUID + `az account show` tenant.
  - `generated_config_missing` / `generated_config_blank` —
    config.yaml's `generated_config_path` is unreachable or has an
    empty `agentBlueprintId`.

### Fixed — manifest emission

- **Slice 19r-c:** `hermes a365 publish --apply` now auto-truncates
  `manifest.json::name.short` to ≤30 chars before re-zipping.
  Strategy: drop trailing " Blueprint" if present; else truncate at
  the last word boundary that fits. GA CLI 1.1.174 emits 32-char
  `name.short` whenever the agent-name has the " Blueprint" suffix —
  Admin Centre rejected the upload at validation time, surfacing a
  generic "Upload failed" toast that round-8 spent two retries
  diagnosing. The wrapper now emits a `[applied] truncated
  name.short: 'X' (32) → 'Y' (22)` line when a patch was applied.

### Changed — documentation

- **Slice 19r-d:** `references/live-tenant-test.md` §9d.2 + §9d.3
  collapse to a single `hermes gateway setup --platform agent365`
  callout. README "Operator setup" section rewritten to lead with
  the wizard; manual-edit YAML preserved as a hand-edit fallback for
  CI / automation use cases.

### Tested

- 650 tests pass against both editable install and built wheel.
- Live-validated against `satscryption.io` (round-8 install): wizard
  fires from `hermes gateway setup`, detects 0 drift on a clean R8
  setup, correctly flags synthetic drift; publish auto-truncates the
  R8 manifest from 32 to 22 chars; Teams round-trip continues to
  work end-to-end.

### Upstream

- Filed NousResearch/hermes-agent#23802 — `hermes plugins
  enable/list` filters out entry-point-discovered plugins. The
  wizard works around this via the internal
  `hermes_cli.plugins_cmd._save_enabled_set` helper; the slice
  comment in `adapter.py` points at the upstream fix.

## [0.1.2] — 2026-05-11

Cosmetic patch surfaced by the first round-7 read-only walkthrough
against `satscryption.io` from a real PyPI install.

### Fixed

- `hermes-a365 license`'s "Next step" footer recommended `python
  scripts/doctor.py`; now correctly points at `hermes-a365 doctor`
  (`src/hermes_a365/license.py:170`).
- Module docstring "CLI use" examples across `activity_bridge.py`,
  `consent.py`, `hermes_responder.py`, `license.py`, and the plugin
  README/`adapter.py` doc-comments now reference `hermes-a365 <verb>`
  / `python -m hermes_a365.<x>` / `hermes_a365.activity_bridge` instead
  of the retired `python scripts/<x>.py` / `scripts/activity_bridge.py`
  paths. No behavioural change.

## [0.1.1] — 2026-05-11

Repackaging-only release: `hermes-a365` is now `pip install`-able from
PyPI. No behavioural changes; the apply paths, read paths, and Bot
Framework activity bridge are identical to `v0.1.0`.

### Changed

- **Distribution.** Source tree moved to a real `src/hermes_a365/`
  layout. `[tool.uv] package = false` is gone; the wheel is built via
  `hatchling` and published to PyPI. Two install paths now supported:
  - **Standalone CLI:** `pipx install 'hermes-a365[bridge]'` exposes a
    `hermes-a365 <verb>` console script for operators who drive the
    wrappers without spinning up a Hermes gateway.
  - **Gateway plugin:** `~/.hermes/hermes-agent/venv/bin/pip install
    'hermes-a365[bridge]'`. The Hermes plugin loader auto-discovers
    `agent365` via the `hermes_agent.plugins` entry point — no
    `~/.hermes/plugins/agent365/` directory, no symlink.
- **Imports.** Every module is now `hermes_a365.<x>`. The
  symlink-walking `Path(__file__).resolve().parent.parent.parent /
  "scripts"` trick in the plugin (`plugins/agent365/{adapter,cli}.py`)
  is retired; the plugin imports `from hermes_a365 import
  activity_bridge` directly.
- **Templates.** `templates/` is now packaged as `hermes_a365._data/
  templates/` and resolved via `importlib.resources` so lookups work
  for both editable installs and wheels.
- **Tests.** Bare imports (`from a365_config import …`) rewritten to
  `from hermes_a365.a365_config import …`. `tests/conftest.py` no
  longer pokes `scripts/` onto `sys.path`. 624 tests still passing.
- **Docs.** README, SKILL.md, and the `references/` runbooks updated
  to drop the symlink instructions and the `uv run python scripts/<x>.py`
  invocation style in favour of `pipx install` + `hermes-a365 <verb>`
  (or `python -m hermes_a365.<x>` for the modules that aren't surfaced
  as CLI subcommands).

## [0.1.0] — 2026-05-08

First operator-targeted release. Validated end-to-end against
Microsoft.Agents.A365.DevTools.Cli **1.1.171** (round-5 walkthrough,
2026-05-06) and the secret-null regression-recovery path on **1.1.174**
(round-6, 2026-05-07).

### Added — apply path (operator-side wrappers)

- `hermes a365 register` — orchestrates `a365 setup blueprint` +
  `setup permissions mcp` + `setup permissions bot` with AADSTS-aware
  retry, layer-1 client-secret regression detection, and opt-in
  `--auto-recover-secret` (handles Microsoft#408 on macOS / Linux).
- `hermes a365 consent` — render admin-consent URL, optionally launch a
  browser, poll `query-entra blueprint-scopes` until consent is granted.
- `hermes a365 instance create <slug>` — write the per-agent runtime
  `~/.hermes/agents/<slug>/.env` (no cloud step).
- `hermes a365 publish` — package the AI Teammate manifest zip for
  Microsoft 365 Admin Centre upload.
- `hermes a365 cleanup` — destructive teardown with `--purge-orphans`
  for blueprint-flow agentic users + agentRegistry instances. AI
  Teammate-flow store-managed instances always 403 on delete (Microsoft
  platform limitation, documented in `references/live-tenant-test.md`).
- `hermes a365 license` — recommends an A365 license tier given a user
  + agent count and plan.

### Added — read path

- `hermes a365 doctor` — read-only environment probe (CLI version, az
  signed-in, pwsh on PATH, network reachability, OS keychain backend).
- `hermes a365 status [<slug>]` — per-component status report against
  `query-entra` (local config, blueprint scopes, instance scopes, local
  bridge PID).

### Added — runtime

- **`agent365` Hermes platform adapter** (`plugins/agent365/`).
  Validated end-to-end against a Frontier-Preview tenant on Microsoft
  Teams 1:1 chat (rounds 3 → 5). Inbound activities go through AAD-v2
  JWT validation, BF idempotency dedupe, and `serviceUrl` host-suffix
  allowlist before reaching the agent loop.
- **`hermes a365 activity-bridge`** — Bot Framework adapter daemon.
  - `verify` — one-shot diagnostic (config + auth + reachability).
  - `serve` — long-running `/api/messages` webhook (FastAPI + uvicorn
    via the optional `bridge` extras).
  - `update-endpoint` — re-points the agent's messaging endpoint at a
    public tunnel URL.
- **Three-stage user-FIC token chain** for outbound replies (BF S2S →
  agent FMI delegation → user FIC), plus per-conversation
  durable registry that survives gateway restarts
  (`~/.hermes/agents/<slug>/conversations.json`).
- **`agents`-channel synthetic-event filter** — drops M365 onboarding
  probes + email-template render activities so they don't waste an
  agent turn (round-5 walkthrough finding).

### Added — CLI surface

- `hermes a365 <verb>` is wired via the supported Hermes plugin
  `register_cli_command` API (slice 19x-a, this release). Each verb
  delegates to the matching `scripts/<x>.py` module; running
  `python scripts/<x>.py` continues to work for development.

### Added — references / runbooks

- `references/live-tenant-test.md` — end-to-end runbook for a
  Frontier-Preview tenant; flags macOS 26 device-code prompt-volume
  failure mode (~10–12 prompts per `register --apply --m365`).
- `references/m365-surface-coverage.md` — per-surface coverage matrix.
- `references/exposing-the-bot-endpoint.md` — operator-side options
  (cloudflared, devtunnels, ngrok, reverse-proxy) — non-prescriptive.
- `references/a365-cli-reference.md`, `webhook-contract.md`,
  `activity-protocol-shapes.md`, `error-codes.md`,
  `entra-blueprint-properties.md`, `opentelemetry-config.md`,
  `license-cost-table.md`.

### Filed upstream

- **microsoft/Agent365-devTools#402** — cosmetic logging fixes when
  Observability-only S2S app-role assignment is the intended state.
  Microsoft confirmed intent + shipped fixes in CLI 1.1.174.
- **microsoft/Agent365-devTools#408** — `agentBlueprintClientSecret`
  null-on-disk regression on macOS (DPAPI unavailable). Layer 1
  detection + auto-recovery shipped in this release; Layer 2 is the
  upstream fix.

### Known limitations

- **M365 Copilot streaming** ([#3](https://github.com/satscryption/Hermes-A365/issues/3))
  not yet implemented — `Agent365Adapter.edit_message` is a no-op and
  `REQUIRES_EDIT_FINALIZE` is unset. Required for Copilot Chat surface.
- **Proactive replies for >10 s agent thinking**
  ([#4](https://github.com/satscryption/Hermes-A365/issues/4)) — `send()`
  still requires a cached inbound; cron-driven sends do not work yet.
- **`hermes gateway setup` wizard**
  ([#13](https://github.com/satscryption/Hermes-A365/issues/13)) not yet
  shipped — operators must hand-edit `~/.hermes/config.yaml` and
  `~/.hermes/.env` per the README quickstart.
- **Invoke activities** (Outlook compose-action, Teams compose
  extensions, search, signin) tracked under
  [#18](https://github.com/satscryption/Hermes-A365/issues/18); umbrella
  not yet implemented.
- **Plaintext on-disk secret on macOS / Linux.** DPAPI is Windows-only;
  the keychain shim in `scripts/keychain.py` writes the agent blueprint
  client secret to `a365.generated.config.json` with mode `0600`. See
  README "Security model".
- **AI Teammate-flow agentRegistry entries cannot be deleted** by
  operators (only "blocked" via the M365 Admin Centre). Microsoft
  platform limitation; not a wrapper bug.

[Unreleased]: https://github.com/satscryption/Hermes-A365/compare/v1.0.1...HEAD
[1.0.1]: https://github.com/satscryption/Hermes-A365/compare/v1.0.0...v1.0.1
[1.0.0]: https://github.com/satscryption/Hermes-A365/compare/v0.9.9...v1.0.0
[0.9.9]: https://github.com/satscryption/Hermes-A365/compare/v0.9.8...v0.9.9
[0.9.8]: https://github.com/satscryption/Hermes-A365/compare/v0.9.7...v0.9.8
[0.9.7]: https://github.com/satscryption/Hermes-A365/compare/v0.9.6...v0.9.7
[0.9.6]: https://github.com/satscryption/Hermes-A365/compare/v0.9.5...v0.9.6
[0.9.5]: https://github.com/satscryption/Hermes-A365/compare/v0.9.4...v0.9.5
[0.9.4]: https://github.com/satscryption/Hermes-A365/compare/v0.9.3...v0.9.4
[0.1.0]: https://github.com/satscryption/Hermes-A365/releases/tag/v0.1.0
