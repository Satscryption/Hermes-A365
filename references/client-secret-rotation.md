# Client secret rotation (blueprint and Bot Framework)

Snapshot date: 2026-10-29

Hermes-A365 reads **only** ``passwordCredentials`` ``startDateTime`` / ``endDateTime``
from Microsoft Graph during ``hermes-a365 doctor`` and ``hermes-a365 status``. Secret
values, key ids, and hints are never fetched or printed. The commands monitor the
**last still-valid** password credential (``start <= now < end`` with the latest
``endDateTime``). **Warn** when that date is within **30 days** by default
(``--secret-expiry-warn-days N``); **fail** only when every password credential has
expired. Apps with no password credentials (certificate or federated only) report
*no client secret to monitor* — not a failure.

## Blueprint (agent identity) client secret

### Mint or rotate in Entra

```bash
az login
az ad app credential reset \
  --id <blueprint-app-id> \
  --append \
  --display-name "Hermes blueprint $(date +%Y-%m-%d)" \
  --years 2 \
  -o json
```

Without ``--append``, Entra **replaces** existing password credentials — plan a
overlap window before removing old secrets.

The command prints the new password **once** on stdout. Capture it through the
skill's hidden prompt path (gateway and standalone procedures below differ).

``register --apply --auto-recover-secret`` is only for the case where
``agentBlueprintClientSecret`` is **null on disk** and the operator deliberately
opts in to minting a new secret — it is not a general rotation path.

### Gateway (Hermes plugin)

1. Write ``A365_BLUEPRINT_CLIENT_SECRET`` to the active Hermes profile ``.env``
   (the gateway reads only this scoped credential).
2. Restart the Hermes gateway plugin.

Generated ``a365.generated.config.json``, YAML ``gateway.platforms.agent365.extra``
secret fields, and OS keychain entries do **not** feed the gateway adapter.

### Standalone ``activity-bridge serve`` / ``verify``

1. Update ``agentBlueprintClientSecret`` in ``a365.generated.config.json``. If
   you keep this secret in the #19 secrets provider instead, store the new value
   there and leave the generated-config value empty.
2. Restart ``activity-bridge serve`` or re-run ``verify``.

For either procedure, remove superseded Entra password entries after traffic succeeds.

## Path B Bot Framework client secret

### Mint or rotate in Entra

```bash
az ad app credential reset \
  --id <bf-app-id> \
  --append \
  --display-name "Hermes BF $(date +%Y-%m-%d)" \
  --years 2 \
  -o json
```

### Gateway (Hermes plugin)

1. Write ``A365_BF_CLIENT_SECRET`` to the active Hermes profile ``.env``
   together with ``A365_BF_APP_ID`` when Path B is enabled.
2. Restart the Hermes gateway plugin.

YAML ``extra`` BF secrets and keychain do not feed the gateway.

### Standalone ``activity-bridge serve`` / ``verify``

1. Write ``A365_BF_CLIENT_SECRET`` to the per-agent
   ``~/.hermes/agents/<slug>/.env``. If you keep this secret in the #19 secrets
   provider instead, store the new value there and leave the per-agent value empty.
2. Restart ``activity-bridge serve`` or re-run ``verify``.

A later ``hermes a365 instance create --apply`` copies ``A365_BF_CLIENT_SECRET``
from the profile ``.env`` into the per-agent file, so keep both in step if you
re-run it.

For either procedure, remove superseded Entra password entries after traffic succeeds.

## Verification

```bash
hermes-a365 doctor --human --agent-name <slug>
hermes-a365 status --human --agent-name <slug>
```

JSON output includes ``end_date_time`` and ``days_remaining`` for monitored apps.
On Linux hosts without ``secret-tool``, doctor judges gateway credential coverage
using only secrets in the active Hermes profile ``.env`` (not generated config,
YAML ``extra`` secrets, or keychain). Tenant, app and BF app IDs may still come from ``extra``.

## Related issues

- #191 — expiry warnings in doctor/status
- #85 — v1 surface freeze (``--secret-expiry-warn-days`` flag)
- #87 — documentation sweep
