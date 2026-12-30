# Bot Framework activity shapes

Snapshot date: 2026-05-04 (SPEC §10 Q1 framing); content additions
through 2026-05-07. Path B streaming + reply-delivery section added
2026-05-29 (v0.7.2).

The activity bridge has shipped — slice 19a `verify`, 19b–19c `serve`
+ reference responder, 19e outbound user-FIC chain, 19m–19o Hermes
gateway plugin path. SPEC §10 Q1 was resolved by slice 19l (the
plugin contract was already documented in the upstream Hermes
harness). This file documents Bot Framework activity shapes for the gateway
plugin and secondary `serve` runtime, including `hermes_a365.invoke`.

## Connector endpoint (inbound)

- **`POST /api/messages`** — inbound activities; `invoke` replies on the same HTTP turn (body = invoke payload, status = invoke status).
- **`GET /healthz`** — liveness (`{"ok": true}`).

Bot Service / tunnel registration must reach this HTTPS listener on the gateway
plugin or `activity-bridge serve` (no instance subscription transport).

## Inbound activity types (consumed)

| Type | Source channels | Routed to | Notes |
|---|---|---|---|
| `message` | Teams / Outlook / Copilot | Local Hermes agent (request/response) | Reply MUST be posted as `message` with the same `conversation.id`. |
| `invoke` (per `name`) | Teams / Copilot | Gateway: `invoke.dispatch_invoke` via `invoke.INVOKE_REGISTRY` + adapter handlers; secondary `serve`: operator webhook | Synchronous HTTP turn — see *Invoke dispatch* below. |
| `conversationUpdate` | Teams (members added/removed) | Bridge bookkeeping only | No agent invocation. |
| `messageReaction` | Teams | #73 feedback record (optional agent turn) | Add/remove only, after JWT, serviceUrl, tenant, and replay gates. Stored when `replyToId` is a reply this bot sent. With `reactions_dispatch_agent_turn` (default off), no agent turn. When enabled, emits `reaction:added:<type>` / `reaction:removed:<type>`. Edits and deletes are #122. |
| `messageUpdate` / `messageDelete` | Teams | Acknowledged only | Not user turns; edit/delete semantics remain #122. |
| `event` | M365 Copilot agent picker | Acknowledged unless `type=message` | Non-`message` events are not dispatched to the agent loop. |

## Outbound activity types (emitted by bridge)

| Type | Triggered by | Payload |
|---|---|---|
| `message` | `agent.responded` | Plain text or Adaptive Card (`emit_card.py` templates). |
| `invoke` (HTTP on same `POST`) | Inbound `invoke` | Gateway: direct HTTP status + JSON body (no nested `{"status","body"}` on the wire). Secondary `serve`: maps webhook `invokeResponse` the same way. |
| `typing` | Long-running tool calls | Optional; emit at most every 1 s. On personal chats, suppressed while a BF stream is open and after ``streamType=final`` until turn end (#185). |
| `message` (file consent) | Outbound ``MEDIA:`` / ``send_document`` (#76c) | FileConsentCard; on Accept/Decline the card activity is deleted and accept posts a FileInfoCard (#183). |

## Channel-specific quirks

| Channel | Quirk | Handling |
|---|---|---|
| Teams | Stored `conversationReference` can expire | Re-check `~/.hermes/agents/<slug>/conversations.json` and wait for a fresh inbound activity before proactive posts — no automatic re-resolution on `NotFound`. |
| Teams | Agent message payload ~100 KB (~80 KB text recommended); interactive sends still capped at 4 000 in the adapter | Long non-stream replies are split or rendered as Adaptive Card; personal BF streaming uses a higher ``streaming_overflow_limit`` (#184). |
| Outlook | `attachments` may include voice transcripts (preview) | Treat unknown attachment kinds as opaque; do not block reply. |
| M365 Copilot | `replyToId` semantics differ — Copilot expects threaded replies | Bridge sets `replyToId` from the inbound activity. |
| M365 Copilot Chat (Custom Engine Agent, Path B) | Arrives as `conversationType=groupChat` with `channelId=msteams` and a `19:…@thread.v2` id — **shape-indistinguishable from a real Teams group chat**. Accepts informative streaming activities (HTTP 2xx). `streamType=streaming` chunk edits are accepted but not rendered (#54). A bare `typing` activity (no `streaminfo`) swallows the following reply. A silent turn is dropped after about 45 seconds between activities. A stream must be finished within ten minutes (`Content stream finished due to exceeded streaming time`); informative updates do not extend that cap. | Buffer chunks locally; deliver the merged body as `streamType=final` on one informative stream (`typing` + `streamType=informative`, then `message` + `streamType=final` on the same `streamId`). Plain `send_reply` only when the stream is rejected, streams the client has closed (for example a 403 user cancel), the bridge keep-alive cap expires (`_TURN_BUFFER_KEEPALIVE_STREAM_CAP_SEC` **120.0** s), with rotation or close at `_keepalive_rotation_age_sec()` (**115.0** s = cap minus `_ANSWER_FINAL_STREAM_CAP_MARGIN_SEC` **5.0** s)—deliberately shorter than Microsoft's ten-minute service timeout—or for overflow after the final. Long turns may get informative keep-alive updates from a background task (#155); the answer is still the stream final, not a separate plain message. See *Streaming and reply delivery* below. |

## Streaming and reply delivery (Path B)

Hermes' gateway stream-consumer produces a reply as a sequence of
growing chunks. How the bridge puts those on the wire depends on
whether the conversation actually renders Bot Framework streaming:

- **Personal chats (Teams 1:1, `conversationType=personal`)** render BF
  streaming. The bridge opens **one** streaming sequence per user turn —
  a `typing` activity plus `streamType=streaming` / `streamSequence`
  entities, finalized with `streamType=final` (`Agent365Adapter`'s
  `REQUIRES_EDIT_FINALIZE` path). A short or single-chunk reply is a
  final send (`notify`, no `expect_edits`): the bridge posts the
  streaming open and then `streamType=final` on that `streamId` before
  `send()` returns, and the send succeeds only when the final activity
  is accepted. A final send that arrives while a stream is already open
  closes that stream instead of starting another. If the stream is still
  open when the turn ends, `on_processing_complete` posts the same
  final. Fresh chunk message-ids continue that one sequence instead of
  starting a second bubble; one-shot progress/fallback sends and
  separate image activities are suppressed mid-stream (#54). A failed
  edit logs `http_status`, `bf_error_code`, and `bf_error_body`.
  Transient failures on an open stream (transport errors, 429, and
  500/502/503/504) are retried. A non-terminal intermediate failure
  keeps the stream so a later final can close it. A failed opening edit
  drops the id-less entry so a later 201 can still be named and closed.
  A failed stream open that already delivered the plain final reply does
  not let the follow-up finalize open a second stream. A nested
  follow-up complete does not close the outer personal stream; the outer
  complete does. Nested previews while that stream is open are held, and
  one plain reply is posted for the follow-up final. A 403 drops the
  stream. A retried final that receives 403 "already completed" is
  success for that reply anchor, so a later final for the same anchor
  does not open another bubble. A follow-up whose reply_to is a different
  activity still posts, including when the 403 is accepted after the
  nested start. User cancel stays a failure. Personal chats do not use
  the non-personal coalesce buffer. A **stale-stream liveness guard**
  force-drops a sequence whose
  finalization repeatedly fails or that exceeds a bounded age, so a
  stuck stream can't silence the chat (#62, #83, #161). While a stream
  is open, and for the rest of the turn after ``streamType=final``,
  ``send_typing`` is suppressed on personal chats so late gateway
  typing pulses do not keep the dots alive (#185); suppression clears
  after turn-end finalize in ``on_processing_complete`` and when the next
  personal turn starts.   Long **personal** streamed replies bind a per-task
  ``streaming_overflow_limit()`` (32 768 UTF-16 code units) so the Hermes
  stream consumer does not split a single final near the 4 000-character
  interactive send cap; concurrent non-personal session tasks keep the
  4 000 limit (#184).

> **Stop control.** Microsoft's Teams streaming documentation no longer
> describes a Stop control for agent streams, and the Teams SDKs
> deprecated stream cancellation in November 2026. Teams does not send the
> agent a cancel activity. Where a client offers Stop (for example the
> Microsoft 365 Copilot app), it only affects that client: the agent keeps
> generating and its final reply is still delivered. If Teams ever answers a
> stream update with HTTP 403 `ContentStreamNotAllowed` "Content stream was
> canceled by user", the bridge treats the stream as closed for the rest of
> that turn and the next turn works normally. See [Stream agent
> messages](https://learn.microsoft.com/en-us/microsoftteams/platform/bots/streaming-ux).

- **Copilot Chat and other non-`personal` turns** do **not** render BF
  `streamType=streaming` chunk edits (#54): Bot Framework returns 2xx and
  the client stays blank. The bridge buffers the stream-consumer's chunks
  for that turn and delivers the merged body as **`streamType=final` on
  one informative stream** from `on_processing_complete` (#182). That path
  uses the same `streamId` as the optional keep-alive (#155): informative
  `typing` activities (keep-alive text, not the answer), then a final
  `message` whose `text` is the merged reply. Plain `send_reply` is used
  only for rejected opens, streams the client has closed (for example a 403
  user cancel), bridge keep-alive cap expiry, and overflow chunks after the
  final. Copilot drops a turn that stays silent for about 45 seconds, so a
  buffer that is still open at 25 seconds may post informative updates from a
  background task — not from `send()`, which Hermes cancels at turn end. Short
  turns open the informative sequence at flush when no `streamId` exists yet.
  The sequence rotates when another interval would leave a closing final
  outside the bridge keep-alive cap (`_TURN_BUFFER_KEEPALIVE_STREAM_CAP_SEC`
  **120.0** s); the adapter rotates or closes at `_keepalive_rotation_age_sec()`
  (**115.0** s). That cap is deliberately shorter than Microsoft's ten-minute
  streamed-message limit. An opening read or write timeout is treated as a
  stream that may already exist, so the process does not start another until
  the keep-alive cap elapses.
  That wait does not send a bare `typing` activity, because that activity
  swallows the reply that follows. Personal chats still stream with
  `streamType=streaming` and do not use the buffer (#155).

> **`content_delivered` is not ground truth.** It has been observed both
> false-but-delivered and true-but-not-rendered; validate Path B reply
> rendering visually in the target client, never from the gateway log
> alone.

**Liveness fallback (#65):** the coalesce buffer normally flushes on
`edit_message(finalize=True)`. If finalize never fires (consumer error,
dropped final chunk, crash mid-turn), a watchdog flushes the latest
buffered text as one normal `send_reply` after the stale-stream
threshold. If that timeout flush fails, the adapter logs a warning and
drops the buffer so the failure is observable instead of silently
wedging the conversation.

## Adaptive Card targets

Version follows the **producer**, not a single fleet-wide pin:

- `emit_card.py` templates ship **1.6**.
- Frozen `task/fetch` placeholder: **1.5** (`invoke._handle_task_fetch`, D3 —
  title `Hermes` / `Request received.`).
- Adapter Adaptive Card producers (`plugin/adapter.py`): inline image cards
  (`send_image`) at **1.6**; interactive `#77` cards with `Action.Submit`
  (`_action_submit_card`) at **1.5**.
- Outbound file transfer is **FileConsentCard** / **FileInfoCard** (Teams card
  content types), not Adaptive Cards (#76c).

`handoff/action` is not an Adaptive Card — it always returns HTTP **200** +
JSON `{}` on the invoke turn (refusal and success alike; Teams treats non-200
as a failed handoff). After that acknowledgement, a scheduled continuation is
refused without changing conversation routing when the origin or destination
conversation is busy, the destination session cannot be resolved, or the host
cannot admit the pin; the user can message the bot in Teams instead.

Host renderers still cap features per channel (Outlook ~1.5, Teams/Copilot
~1.6, Copilot `Action.Execute` / `adaptiveCard/action`).

## Conversation reference shape

Every reply needs a `conversationReference` block reconstructed from the
inbound activity:

```json
{
  "channelId": "msteams",
  "conversation": { "id": "19:abc..." },
  "user": { "aadObjectId": "<oid>" },
  "serviceUrl": "https://smba.trafficmanager.net/teams/"
}
```

The bridge persists the reference for proactive messages (e.g. agent
reaches out first) at `~/.hermes/agents/<slug>/conversations.json`,
mode 0600. Implemented in slice 19o (`ConversationRegistry`); see
`hermes_a365.plugin.conversations` for the schema.

## Invoke dispatch

Gateway: `invoke.dispatch_invoke` over `invoke.INVOKE_REGISTRY` plus adapter
handlers (`task/fetch` → frozen **1.5** card; `handoff/action`,
`message/fetchTask`, `message/submitAction`; `fileConsent/invoke` is
pre-registry). Unknown names → HTTP **501** (`default_invoke_handler`); handler
exceptions → HTTP **200** + JSON `{}` (`empty_invoke_ack`). Secondary `serve`
forwards invokes to the operator webhook: an optional `invokeResponse` object
is mapped to HTTP status/body without nesting another wrapper on the BF wire;
`hermes_responder` demo acks remain distinguishable (`Action '<name>' received.`);
deduped invokes replay `{}` (#132).

## Invoke activities — `task/fetch` (v0.8.0 walk-validated, 2026-07-01)

End-to-end `task/fetch` wire evidence from the v0.8.0 walk (#18 / slice 19w).

**`task/fetch` request** — triggered on **Teams 1:1** by an Adaptive Card
`Action.Submit` carrying `data.msteams.type = "task/fetch"`:
`type: "invoke"`, `name: "task/fetch"`, `channelId: "msteams"`,
`conversation.conversationType: "personal"`, Path B (inbound token
`iss = https://api.botframework.com`). `value` carries the invoking action's
`data`.

**`task/fetch` response** — the HTTP body **IS** the taskInfo, and the HTTP
status = the invoke status. Do **NOT** wrap it in `{"status", "body"}` (that
is an SDK abstraction the transport unwraps; sending it makes Teams reject
the response as *"Unable to reach app"*):

```json
{ "task": { "type": "continue",
            "value": { "title": "...",
                       "card": { "contentType": "application/vnd.microsoft.card.adaptive",
                                 "content": { "type": "AdaptiveCard", "version": "1.5", "body": [] } } } } }
```

(`type: "message"` with a string `value` is the close-with-message variant.)

**Surface behaviour (decisive finding):**

- **Teams** delivers `task/fetch` to the CEA endpoint and renders the returned
  task module. ✅
- **Copilot Chat** renders the Adaptive Card *body* but **strips the
  `Action.Submit` task button** — it is an `Action.Execute` /
  `adaptiveCard/action` surface, so `task/fetch` is not triggerable there. The
  Copilot-native invoke is `adaptiveCard/action` (a v0.8.1 child).

## Open snapshots

Forward-looking documentation gaps; capture during the next live walk:

- The exact inbound `value` payload of a `task/fetch` invoke (not logged on
  the v0.8.0 walk) and the BF error envelope for a malformed invoke response.
- Catalogue the actual error envelopes BF returns on bad activity
  (round-N walkthroughs have only validated happy paths).
- Remaining invoke names (`task/submit`, `composeExtension/*`, `signin/*`,
  `search`, Copilot-native `adaptiveCard/action`) are not registered in
  `INVOKE_REGISTRY` today — they fall through to HTTP 501 or the operator
  webhook on secondary `serve`. Track additional shapes under
  [#18](../../issues/18).
