"""hermes a365 license — license-model recommendation.

Read-only; never purchases. Inputs are user count, agent count, current
M365 plan, and (optionally) whether the operator
wants the bundled Copilot+Defender+Purview offering. Output is a
recommendation (``per_agent`` means per user), monthly and annual list prices,
and manual checks for Path A. Existing E7 includes GA coverage.

Programmatic use::

    from hermes_a365.license import LicenseInputs, recommend, render_human
    rec = recommend(LicenseInputs(users=12, agents=3, plan="E5"))

CLI use::

    python -m hermes_a365.license --users 12 --agents 3 --plan E5
    python -m hermes_a365.license --users 250 --agents 40 --plan E5 --bundled-security
"""

from __future__ import annotations

import argparse
import sys
from dataclasses import dataclass
from typing import Literal

PRICE_ADDON_PER_USER_MONTHLY = 15  # USD
PRICE_E7_PER_USER_MONTHLY = 99  # USD
ADDON_THRESHOLD_USERS = 25
ADMIN_CENTER_CATALOG_URL = "https://admin.microsoft.com/Adminportal/Home#/catalog"

# Microsoft Graph `subscribedSkus` partNumbers. Slice 18o (bug #6)
# surfaces these alongside the marketing names so operators can match
# the recommendation against `az rest --url
# https://graph.microsoft.com/v1.0/subscribedSkus` output. Per-user GA
# add-on skuId 796a6fb4-740b-4d36-bf56-9c12ca7fa069 maps to partNumber
# ``AGENT_365``. The 2026-05-05 walkthrough tenant did not establish the
# E7 part number; ``MICROSOFT_365_E7`` is the most likely shape.
SKU_PART_NUMBERS: dict[str, str] = {
    "per_agent": "AGENT_365",
    "e7": "MICROSOFT_365_E7",  # unverified; see references/license-cost-table.md
}

LicenseModel = Literal["per_agent", "e7"]

# M365 plan tier ordering. Spec only references E3 / E5 / E7 explicitly.
PLAN_TIERS: dict[str, int] = {"E3": 3, "E5": 5, "E7": 7}


# ---------------------------------------------------------------------------
# Inputs / outputs
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class LicenseInputs:
    users: int
    agents: int
    plan: str  # M365 plan: E3 / E5 / E7
    bundled_security_wanted: bool = False  # E7 bundles Copilot+Defender+Purview


@dataclass(frozen=True)
class LicenseRecommendation:
    model: LicenseModel
    monthly_cost: int  # total $/month
    annual_cost: int  # total $/year
    rationale: str
    alternative_annual_cost: int


# ---------------------------------------------------------------------------
# Recommendation engine
# ---------------------------------------------------------------------------


def recommend(inputs: LicenseInputs) -> LicenseRecommendation:
    """Apply the §6.1 decision rule and return a typed recommendation."""
    if inputs.users < 0 or inputs.agents < 0:
        raise ValueError("users and agents must be non-negative")
    if inputs.plan not in PLAN_TIERS:
        raise ValueError(f"unknown plan {inputs.plan!r}; expected one of {sorted(PLAN_TIERS)}")

    plan_tier = PLAN_TIERS[inputs.plan]
    below_user_threshold = inputs.users < ADDON_THRESHOLD_USERS
    below_e5 = plan_tier < PLAN_TIERS["E5"]

    if inputs.plan == "E7":
        model = "e7"
        rationale = "E7 already includes Agent 365 GA. No add-on is needed."
    elif below_user_threshold or below_e5:
        model = "per_agent"
        # Slice 18o (bug #4): only report the predicate(s) that
        # actually fired. Used to render nonsensical "plan=E5 < E5".
        reasons: list[str] = []
        if below_user_threshold:
            reasons.append(f"users={inputs.users} < {ADDON_THRESHOLD_USERS}")
        if below_e5:
            reasons.append(f"plan={inputs.plan} below E5")
        rationale = " and ".join(reasons)
    elif inputs.bundled_security_wanted:
        model = "e7"
        rationale = (
            f"users={inputs.users} >= {ADDON_THRESHOLD_USERS}, plan={inputs.plan}, "
            "and bundled Copilot+Defender+Purview wanted"
        )
    else:
        model = "per_agent"
        rationale = (
            f"users={inputs.users} >= {ADDON_THRESHOLD_USERS}, plan={inputs.plan}, "
            "no bundled-security need — add-on is cheaper"
        )

    addon_monthly = inputs.users * PRICE_ADDON_PER_USER_MONTHLY
    e7_monthly = inputs.users * PRICE_E7_PER_USER_MONTHLY

    if model == "per_agent":
        return LicenseRecommendation(
            model=model,
            monthly_cost=addon_monthly,
            annual_cost=addon_monthly * 12,
            rationale=rationale,
            alternative_annual_cost=e7_monthly * 12,
        )
    return LicenseRecommendation(
        model=model,
        monthly_cost=e7_monthly,
        annual_cost=e7_monthly * 12,
        rationale=rationale,
        alternative_annual_cost=addon_monthly * 12,
    )


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------


def _model_label(model: LicenseModel) -> str:
    sku = SKU_PART_NUMBERS[model]
    if model == "per_agent":
        return f"Agent 365 add-on — `{sku}` (${PRICE_ADDON_PER_USER_MONTHLY}/user/mo)"
    return f"Microsoft 365 E7 — `{sku}` (unverified SKU, ${PRICE_E7_PER_USER_MONTHLY}/user/mo)"


def render_human(inputs: LicenseInputs, rec: LicenseRecommendation) -> str:
    """Render a markdown-aligned recommendation block to stdout-friendly text."""
    title = "A365 license recommendation"
    lines = [
        title,
        "=" * len(title),
        f"Users:    {inputs.users}",
        f"Agents:   {inputs.agents}",
        f"M365:     {inputs.plan}",
    ]
    if inputs.bundled_security_wanted:
        lines.append("Bundled:  Copilot+Defender+Purview wanted")
    lines.append("")

    label = "Current plan (list price)" if inputs.plan == "E7" else "Recommendation"
    lines.append(f"{label}: {_model_label(rec.model)}")
    lines.append(f"  Reason:      {rec.rationale}")
    per_user = (
        PRICE_ADDON_PER_USER_MONTHLY if rec.model == "per_agent" else PRICE_E7_PER_USER_MONTHLY
    )
    lines.append(f"  Monthly:     ${rec.monthly_cost:,} ({inputs.users} x ${per_user})")
    lines.append(f"  Annual:      ${rec.annual_cost:,}")

    if inputs.plan != "E7":
        alt_label = "E7" if rec.model == "per_agent" else "Agent 365 add-on"
        lines.append(f"  Alternative: {alt_label} → ${rec.alternative_annual_cost:,}/yr")
    lines.append("")
    if inputs.plan != "E7":
        lines.append(f"Catalog:     {ADMIN_CENTER_CATALOG_URL}")
        lines.append("")
    lines.append("Offline estimate only. This command never purchases or verifies activation.")
    lines.append("Agent 365 GA is per user and included in E7.")
    lines.append("Path A (Microsoft 365 Frontier for AI Teammates / Autopilots):")
    lines.append("  Check enrollment in Microsoft 365 admin center > Agents > Overview > Try now.")
    lines.append("  Check Billing > Licenses for one available Frontier seat per new instance.")
    lines.append("  Standalone GA trial seats alone cannot enable Add instance.")
    lines.append("Path B skips Path A cloud activation.")
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def build_parser(parser: argparse.ArgumentParser | None = None) -> argparse.ArgumentParser:
    if parser is None:
        parser = argparse.ArgumentParser(
            description="Recommend an A365 license model. Read-only; never purchases.",
        )
    parser.add_argument("--users", type=int, required=True)
    parser.add_argument("--agents", type=int, required=True)
    parser.add_argument("--plan", required=True, choices=sorted(PLAN_TIERS))
    parser.add_argument(
        "--bundled-security",
        action="store_true",
        help="user wants Copilot+Defender+Purview bundled (favours E7)",
    )
    return parser


def run(args: argparse.Namespace) -> int:
    try:
        inputs = LicenseInputs(
            users=args.users,
            agents=args.agents,
            plan=args.plan,
            bundled_security_wanted=args.bundled_security,
        )
        rec = recommend(inputs)
    except ValueError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 2

    sys.stdout.write(render_human(inputs, rec))
    return 0


def main(argv: list[str] | None = None) -> int:
    return run(build_parser().parse_args(argv))


if __name__ == "__main__":
    raise SystemExit(main())
