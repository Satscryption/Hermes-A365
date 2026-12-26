# A365 license decision matrix

Snapshot date: 2026-05-05 (verified against live tenant during the
walkthrough; refreshed in slice 18o for SKU naming corrections).
**2026-12-26 (#418):** per-user GA (`AGENT_365` / E7) is separate from
per-instance Microsoft 365 Frontier for AI Teammates / Autopilots capacity.

Pricing source: Microsoft public list prices as of GA (2026-05-01).
Update this file when Microsoft publishes new pricing tiers; the
`hermes a365 license` command (SPEC §6.1) is read-only and surfaces a
recommendation without ever purchasing.

## SKUs

| Marketing name | `subscribedSkus` partNumber | List price | Bundles | Notes |
|---|---|---|---|---|
| Agent 365 GA add-on | `AGENT_365` (`skuId 796a6fb4-740b-4d36-bf56-9c12ca7fa069`) | $15 / user / month | A365 governance + identity | Per-user GA; does not supply Teams/Exchange/SharePoint or `AGENT_365_TOOLS`. |
| Microsoft 365 E7 | `MICROSOFT_365_E7` (unverified) | $99 / user / month | M365 + A365 + Copilot + Defender + Purview | Full enterprise bundle; existing E7 tenants already include GA coverage. |
| Microsoft 365 Frontier for AI Teammates / Autopilots | `MICROSOFT_AGENT_365_TIER_3` (observed preview pool) | (capacity SKU) | Per-instance Frontier pool | Distinct from per-user GA; gates **Add instance** in MAC. |

## Decision rule (encoded in `hermes_a365.license`)

| Users | M365 plan | Recommendation |
|---|---|---|
| any | E7 | Already covered |
| < 25 | any (not E7) | Agent 365 GA add-on |
| ≥ 25 | < E5 | Agent 365 GA add-on |
| ≥ 25 | E5 + Copilot/Defender/Purview wanted | M365 E7 |
| ≥ 25 | E5 + add-on already covers needs | Agent 365 GA add-on |

The rule favours the add-on at small scale because E7 only pays off when
Copilot/Defender/Purview are also adopted. At 250 seats:
- Add-on: 250 × $15 × 12 = **$45,000 / yr**
- E7: 250 × $99 × 12 = **$297,000 / yr**

E7 is rarely cost-justified on A365 alone; flag with FinOps before
recommending it.

## Verifying assigned licences

`hermes a365 license` is read-only — it never writes to
`~/.hermes/.env`. To check what's actually assigned to a user:

```bash
az rest --method GET \
    --url "https://graph.microsoft.com/v1.0/users/<upn>/licenseDetails" \
    --query "value[].skuPartNumber" -o json
```

For tenant-wide seat utilisation:

```bash
az rest --method GET --url "https://graph.microsoft.com/v1.0/subscribedSkus" \
    --query "value[].{sku:skuPartNumber, prepaid:prepaidUnits.enabled, consumed:consumedUnits}" \
    -o table
```

## Path A instance capacity

Per-user `AGENT_365` (or E7) covers GA governance; **Add instance** for a
new AI Teammate still requires Microsoft 365 Frontier for AI Teammates /
Autopilots pool capacity. Check the live template and rollout in MAC:
**Agents > Overview > Try now** (enrollment) and **Billing > Licenses**
(one available Frontier seat per new instance). A banner showing **25
licenses** is an enrollment check, not a universal tenant limit.
Standalone GA trial seats or E7 alone do not establish Frontier capacity.
Do not routinely disable Office service plans when assigning `AGENT_365`.
Path B skips Path A cloud activation.

## Admin centre purchase URLs

- Agent 365 GA add-on: <https://admin.microsoft.com/Adminportal/Home#/catalog>
- Microsoft 365 E7: <https://admin.microsoft.com/Adminportal/Home#/catalog/category/E7>

The skill prints catalog URLs with add-on recommendations only. E7 tenants
already include GA coverage — neither `license` nor `doctor` verifies cloud
activation. After purchase (when needed), re-run `hermes a365 doctor` once
propagation completes (~5–30 min; SPEC §6.2 handles `AADSTS500011`
retry-with-backoff).
