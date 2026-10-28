"""Deterministic financial calculations. Monetary values use Decimal, never an LLM.

The upload contract is intentionally long-form: every fact carries its own unit,
period and publication date. A file is an analyst-selected snapshot; contradictory
restatements are blocked rather than silently choosing a convenient figure.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
from datetime import date, timedelta
from decimal import Decimal, localcontext
from pathlib import PurePath
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

MetricName = Literal[
    "revenue",
    "cost_of_revenue",
    "gross_profit",
    "net_income",
    "ebit",
    "ebitda",
    "operating_cash_flow",
    "capex",
    "total_assets",
    "total_liabilities",
    "equity",
    "cash",
    "total_debt",
    "market_cap",
    "current_assets",
    "current_liabilities",
    "retained_earnings",
]
FLOW_METRICS = {
    "revenue",
    "cost_of_revenue",
    "gross_profit",
    "net_income",
    "ebit",
    "ebitda",
    "operating_cash_flow",
    "capex",
}
NONNEGATIVE = {
    "revenue",
    "cost_of_revenue",
    "capex",
    "total_assets",
    "total_liabilities",
    "cash",
    "total_debt",
    "market_cap",
    "current_assets",
    "current_liabilities",
}
ZERO = Decimal("0")
ONE = Decimal("1")


def decimal_text(value: Decimal) -> str:
    """No display rounding or automatic million/billion conversion."""
    return format(value, "f")


def _decimal_input(value):
    if isinstance(value, (bool, float)):
        raise ValueError("Use exact decimal strings or integers, not JSON floats or booleans")
    return value


class FinancialRecord(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)
    metric: MetricName
    value: Decimal = Field(max_digits=30, decimal_places=12)
    currency: str = Field(pattern=r"^[A-Z]{3}$")
    scale: int = Field(default=1, ge=1, le=1_000_000_000_000)
    period_start: date | None = None
    period_end: date
    available_at: date
    basis: Literal["annual", "quarter", "ytd", "instant"]
    scope: Literal["consolidated", "parent", "unknown"] = "unknown"
    source_id: str = Field(min_length=1, max_length=160)
    source_locator: str = Field(min_length=1, max_length=240)

    _exact = field_validator("value", mode="before")(_decimal_input)

    @field_validator("scale", mode="before")
    @classmethod
    def exact_scale(cls, value):
        if isinstance(value, (float, bool)):
            raise ValueError("scale must be an integer power of ten")
        return value

    @model_validator(mode="after")
    def validate_context(self):
        if self.scale not in {10**i for i in range(13)}:
            raise ValueError("scale must be an integer power of ten")
        if self.available_at < self.period_end:
            raise ValueError("Historical actuals cannot be available before period_end")
        if self.metric in FLOW_METRICS:
            if self.basis == "instant" or self.period_start is None:
                raise ValueError("Flow facts require a duration and a non-instant basis")
            days = (self.period_end - self.period_start).days + 1
            bounds = {"annual": (330, 380), "quarter": (70, 105), "ytd": (70, 380)}
            low, high = bounds[self.basis]
            if not low <= days <= high:
                raise ValueError(f"Duration {days} days is incompatible with {self.basis}")
        elif self.basis != "instant" or self.period_start is not None:
            raise ValueError("Balance-sheet/market facts require instant basis and null period_start")
        if self.metric in NONNEGATIVE and self.value < 0:
            raise ValueError(f"{self.metric} uses positive magnitudes; capex is a positive outflow")
        return self

    @property
    def normalized_value(self) -> Decimal:
        with localcontext() as ctx:
            ctx.prec = 50
            return self.value * self.scale

    @property
    def record_id(self) -> str:
        raw = self.model_dump_json().encode("utf-8")
        return "fact_" + hashlib.sha256(raw).hexdigest()[:20]


class FinancialDataset(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    company_id: str = Field(min_length=1, max_length=80, pattern=r"^[\w.:-]+$")
    company_name: str = Field(min_length=1, max_length=160)
    reporting_currency: str = Field(default="CNY", pattern=r"^[A-Z]{3}$")
    industry: Literal["general", "manufacturing", "financial", "software"] = "general"
    synthetic: bool = False
    records: list[FinancialRecord] = Field(min_length=1, max_length=4_000)

    @model_validator(mode="after")
    def bound_period_count(self):
        periods = {(r.basis, r.period_start, r.period_end) for r in self.records}
        if len(periods) > 160:
            raise ValueError(
                "A research snapshot accepts at most 160 distinct periods; narrow the research horizon"
            )
        return self


class DCFInputs(BaseModel):
    """Explicit analyst assumptions in base currency units, end-year discounting.

    For FCFF net_debt is debt minus excess cash and may be negative. Additional
    claims (e.g. minority interest/preferred stock) use equity_adjustment, added to
    equity value, so non-equity claims must be entered as negative numbers.
    For FCFE, net_debt and equity_adjustment must both be zero (no double bridge).
    """

    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)
    cash_flow_type: Literal["FCFF", "FCFE"]
    base_cash_flow: Decimal = Field(gt=0, le=Decimal("1e24"))
    currency: str = Field(pattern=r"^[A-Z]{3}$")
    growth_rates: list[Decimal] = Field(min_length=1, max_length=10)
    discount_rate: Decimal = Field(gt=0, le=1)
    discount_rate_type: Literal["WACC", "cost_of_equity"]
    terminal_growth: Decimal = Field(ge=Decimal("-0.05"), le=Decimal("0.10"))
    net_debt: Decimal = Field(default=ZERO, ge=Decimal("-1e24"), le=Decimal("1e24"))
    equity_adjustment: Decimal = Field(default=ZERO, ge=Decimal("-1e24"), le=Decimal("1e24"))
    shares_outstanding: Decimal = Field(gt=0, le=Decimal("1e24"))
    source_id: str = Field(min_length=1, max_length=160)
    source_locator: str = Field(min_length=1, max_length=240)
    available_at: date
    cash_flow_period_end: date
    # Both axes are explicit user assumptions, never inferred by the model.
    sensitivity_discount_rates: list[Decimal] = Field(default_factory=list, max_length=7)
    sensitivity_terminal_growth_rates: list[Decimal] = Field(default_factory=list, max_length=7)

    _exact = field_validator(
        "base_cash_flow",
        "discount_rate",
        "terminal_growth",
        "net_debt",
        "equity_adjustment",
        "shares_outstanding",
        mode="before",
    )(_decimal_input)

    @field_validator(
        "growth_rates", "sensitivity_discount_rates", "sensitivity_terminal_growth_rates", mode="before"
    )
    @classmethod
    def exact_list(cls, values):
        if not isinstance(values, list):
            raise ValueError("Rates must be an explicit array of decimal strings")
        return [_decimal_input(value) for value in values]

    @model_validator(mode="after")
    def matching_cashflows(self):
        expected = "WACC" if self.cash_flow_type == "FCFF" else "cost_of_equity"
        if self.discount_rate_type != expected:
            raise ValueError(f"{self.cash_flow_type} must be discounted with {expected}")
        if self.cash_flow_type == "FCFE" and (self.net_debt != 0 or self.equity_adjustment != 0):
            raise ValueError("FCFE already values equity; debt/equity bridges must be zero")
        if self.discount_rate <= self.terminal_growth:
            raise ValueError("discount_rate must exceed terminal_growth")
        if any(not Decimal("-0.99") <= rate <= Decimal("2") for rate in self.growth_rates):
            raise ValueError("Each forecast growth rate must lie between -0.99 and 2")
        if self.available_at < self.cash_flow_period_end:
            raise ValueError("Historical base cash flow must be available after its period ends")
        if bool(self.sensitivity_discount_rates) != bool(self.sensitivity_terminal_growth_rates):
            raise ValueError("Supply both sensitivity axes or neither")
        if any(not ZERO < r <= ONE for r in self.sensitivity_discount_rates):
            raise ValueError("Sensitivity discount rates must lie in (0, 1]")
        if any(not Decimal("-0.05") <= g <= Decimal("0.10") for g in self.sensitivity_terminal_growth_rates):
            raise ValueError("Sensitivity terminal growth must lie between -0.05 and 0.10")
        if any(
            r <= g for r in self.sensitivity_discount_rates for g in self.sensitivity_terminal_growth_rates
        ):
            raise ValueError("Every sensitivity discount rate must exceed every terminal growth rate")
        return self


def run_dcf_model(inputs: DCFInputs) -> dict:
    """Positive normalized annual FCFF/FCFE only; declining/loss cases need explicit models."""
    with localcontext() as ctx:
        ctx.prec = 40

        def evaluate(rate: Decimal, terminal_growth: Decimal):
            cash_flow = inputs.base_cash_flow
            forecast = []
            present_value = ZERO
            for year, growth in enumerate(inputs.growth_rates, 1):
                cash_flow *= ONE + growth
                discounted = cash_flow / (ONE + rate) ** year
                present_value += discounted
                forecast.append(
                    {
                        "year": year,
                        "growth_rate": decimal_text(growth),
                        "cash_flow": decimal_text(cash_flow),
                        "present_value": decimal_text(discounted),
                    }
                )
            terminal_value = cash_flow * (ONE + terminal_growth) / (rate - terminal_growth)
            terminal_pv = terminal_value / (ONE + rate) ** len(inputs.growth_rates)
            business_value = present_value + terminal_pv
            equity_value = (
                business_value - inputs.net_debt + inputs.equity_adjustment
                if inputs.cash_flow_type == "FCFF"
                else business_value
            )
            return {
                "forecast": forecast,
                "terminal_value": decimal_text(terminal_value),
                "terminal_present_value": decimal_text(terminal_pv),
                "enterprise_value": decimal_text(business_value) if inputs.cash_flow_type == "FCFF" else None,
                "equity_value": decimal_text(equity_value),
                "value_per_share": decimal_text(equity_value / inputs.shares_outstanding),
                "terminal_value_share": decimal_text(terminal_pv / business_value),
            }

        result = evaluate(inputs.discount_rate, inputs.terminal_growth)
        sensitivity = []
        for rate in inputs.sensitivity_discount_rates:
            for growth in inputs.sensitivity_terminal_growth_rates:
                scenario = evaluate(rate, growth)
                sensitivity.append(
                    {
                        "discount_rate": decimal_text(rate),
                        "terminal_growth": decimal_text(growth),
                        "value_per_share": scenario["value_per_share"],
                    }
                )
        values = [Decimal(s["value_per_share"]) for s in sensitivity] + [Decimal(result["value_per_share"])]
        return {
            "status": "available",
            "reason": None,
            "method": "end_of_year_dcf",
            "cash_flow_type": inputs.cash_flow_type,
            "currency": inputs.currency,
            "assumptions": inputs.model_dump(mode="json"),
            **result,
            "sensitivity": sensitivity,
            "valuation_range": {
                "low": decimal_text(min(values)),
                "high": decimal_text(max(values)),
                "basis": "explicit_sensitivity_grid" if sensitivity else "single_scenario_only",
            },
            "limitations": [
                "Analyst-supplied normalized annual cash flow and assumptions; not independently verified.",
                "No price comparison or trading recommendation is inferred.",
            ],
        }


def _period_key(record: FinancialRecord):
    return record.basis, record.period_start, record.period_end


def _fact_key(record: FinancialRecord):
    return record.metric, *_period_key(record), record.scope, record.currency


def _same_year_prior(record: FinancialRecord, candidates: list[FinancialRecord]) -> FinancialRecord | None:
    """Match fiscal period shifted one year, tolerating 52/53-week calendars only."""
    matches = [
        old
        for old in candidates
        if old.metric == record.metric
        and old.basis == record.basis
        and 350 <= (record.period_end - old.period_end).days <= 380
        and old.period_start is not None
        and record.period_start is not None
        and 350 <= (record.period_start - old.period_start).days <= 380
        and abs((record.period_end - record.period_start).days - (old.period_end - old.period_start).days)
        <= 7
    ]
    return matches[0] if len(matches) == 1 else None


def analyze_financials(dataset: FinancialDataset, as_of: date, dcf: DCFInputs | None = None) -> dict:
    """Evaluate an as-of snapshot. Hard conflicts suppress every derived number."""
    with localcontext() as ctx:
        ctx.prec = 40
        return _analyze_financials(dataset, as_of, dcf)


def _analyze_financials(dataset: FinancialDataset, as_of: date, dcf: DCFInputs | None) -> dict:
    future = [r for r in dataset.records if r.available_at > as_of or r.period_end > as_of]
    unknown_scope = [
        r for r in dataset.records
        if r.available_at <= as_of and r.period_end <= as_of and r.scope == "unknown"
    ]
    eligible = [
        r
        for r in dataset.records
        if r.available_at <= as_of and r.period_end <= as_of and r.scope == "consolidated"
    ]
    warnings = [
        "Financial facts are uploaded structured inputs; source-to-filing verification is not automated"
    ]
    conflicts = []
    if future:
        warnings.append(f"PIT excluded {len(future)} facts unavailable on {as_of.isoformat()}")
    if any(r.scope == "parent" for r in dataset.records):
        warnings.append("Parent-company facts excluded; this run uses consolidated financials only")
    if dataset.synthetic:
        warnings.append("SYNTHETIC DEMONSTRATION DATA: not company research or investment advice")
    if unknown_scope:
        conflicts.append(
            {
                "code": "unknown_scope",
                "message": "Statement scope is unknown; verify consolidated or parent scope in the original source before calculation",
                "input_refs": [record.record_id for record in unknown_scope],
            }
        )
    if not eligible:
        conflicts.append(
            {
                "code": "no_eligible_facts",
                "message": "No consolidated facts are available as of the requested date",
                "input_refs": [],
            }
        )
    for record in eligible:
        if record.currency != dataset.reporting_currency:
            conflicts.append(
                {
                    "code": "mixed_currency",
                    "message": "Currency differs from dataset reporting currency; no implicit FX conversion",
                    "input_refs": [record.record_id],
                }
            )
    all_eligible = list(eligible)
    facts = {}
    for record in eligible:
        key = _fact_key(record)
        previous = facts.get(key)
        if previous and previous.normalized_value != record.normalized_value:
            conflicts.append(
                {
                    "code": "conflicting_facts",
                    "message": f"Conflicting values for {record.metric} / {record.period_end}",
                    "input_refs": [previous.record_id, record.record_id],
                }
            )
        elif previous is None:
            facts[key] = record
    eligible = list(facts.values())
    sources = [
        {"id": r.record_id, **r.model_dump(mode="json"), "normalized_value": decimal_text(r.normalized_value)}
        for r in [*all_eligible, *unknown_scope]
    ]
    result = {
        "status": "passed",
        "company_id": dataset.company_id,
        "company_name": dataset.company_name,
        "as_of": as_of.isoformat(),
        "synthetic": dataset.synthetic,
        "reporting_currency": dataset.reporting_currency,
        "metrics": [],
        "warnings": warnings,
        "conflicts": conflicts,
        "anomalies": [],
        "valuation": {
            "status": "unavailable",
            "reason": "Explicit annual FCFF/FCFE assumptions required; CFO minus capex is not FCFF",
        },
        "sources": sources,
        "coverage": {
            "eligible_records": len(eligible),
            "excluded_future_records": len(future),
            "available_metrics": 0,
            "total_metrics": 0,
        },
    }
    if unknown_scope:
        result["status"] = "blocked"
        result["valuation"] = {"status": "blocked", "reason": "Statement scope requires source verification"}
        return result
    # Reconcile only complete sets with identical currency, scope and instant.
    instant_dates = sorted({r.period_end for r in eligible if r.basis == "instant"})
    for end in instant_dates:
        block = {r.metric: r for r in eligible if r.basis == "instant" and r.period_end == end}
        if all(name in block for name in ("total_assets", "total_liabilities", "equity")):
            assets, liabilities, equity = [block[n] for n in ("total_assets", "total_liabilities", "equity")]
            difference = assets.normalized_value - liabilities.normalized_value - equity.normalized_value
            # No invented tolerance: exact uploaded numbers must reconcile. A rounded
            # source should provide an explicitly reconciled selected snapshot.
            if difference != ZERO:
                conflicts.append(
                    {
                        "code": "balance_sheet_unbalanced",
                        "message": f"Assets minus liabilities minus equity = {decimal_text(difference)} {dataset.reporting_currency}",
                        "input_refs": [assets.record_id, liabilities.record_id, equity.record_id],
                    }
                )
    if conflicts:
        result["status"] = "blocked"
        result["valuation"] = {"status": "blocked", "reason": "Financial fact gate failed"}
        return result

    metrics = result["metrics"]

    def append(name, label, value, period, formula, inputs=(), reason=None, unit="ratio"):
        basis, start, end = period
        metrics.append(
            {
                "metric": name,
                "label": label,
                "status": "available" if value is not None else "unavailable",
                "value": decimal_text(value) if value is not None else None,
                "unit": unit,
                "currency": dataset.reporting_currency if unit == "currency" else None,
                "period_start": start.isoformat() if start else None,
                "period_end": end.isoformat(),
                "basis": basis,
                "formula": formula,
                "input_refs": list(dict.fromkeys(r.record_id for r in inputs)),
                "reason": reason,
            }
        )

    periods = sorted({_period_key(r) for r in eligible if r.basis != "instant"}, key=lambda p: (p[2], p[0]))
    if periods:
        latest_basis, _, latest_end = periods[-1]
        if (as_of - latest_end).days > (550 if latest_basis == "annual" else 190):
            warnings.append(
                f"Latest financial period ends {latest_end}; obtain more recent disclosures before forming a current conclusion"
            )
    for period in periods:
        basis, start, end = period
        block = {r.metric: r for r in eligible if _period_key(r) == period}
        revenue = block.get("revenue")
        gross = block.get("gross_profit")
        cost = block.get("cost_of_revenue")
        income = block.get("net_income")
        cfo = block.get("operating_cash_flow")
        capex = block.get("capex")
        gross_value = (
            gross.normalized_value
            if gross
            else (revenue.normalized_value - cost.normalized_value if revenue and cost else None)
        )
        gross_inputs = [r for r in (revenue, gross) if r] if gross else [r for r in (revenue, cost) if r]
        if (
            gross
            and revenue
            and cost
            and gross.normalized_value != revenue.normalized_value - cost.normalized_value
        ):
            conflicts.append(
                {
                    "code": "gross_profit_unreconciled",
                    "message": "Gross profit differs from revenue minus cost_of_revenue",
                    "input_refs": [gross.record_id, revenue.record_id, cost.record_id],
                }
            )
        valid_revenue = revenue is not None and revenue.normalized_value > 0
        append(
            "gross_margin",
            "毛利率",
            gross_value / revenue.normalized_value if valid_revenue and gross_value is not None else None,
            period,
            "gross_profit / revenue (or (revenue - cost_of_revenue) / revenue)",
            gross_inputs,
            None
            if valid_revenue and gross_value is not None
            else "Missing matching revenue/gross profit, or nonpositive revenue",
        )
        append(
            "net_margin",
            "净利率",
            income.normalized_value / revenue.normalized_value if valid_revenue and income else None,
            period,
            "net_income / revenue",
            [r for r in (income, revenue) if r],
            None
            if valid_revenue and income
            else "Missing same-period income/revenue, or nonpositive revenue",
        )
        fcf = cfo.normalized_value - capex.normalized_value if cfo and capex else None
        append(
            "fcf_proxy",
            "经营现金流减资本开支（非 FCFF）",
            fcf,
            period,
            "operating_cash_flow - positive_capex_outflow",
            [r for r in (cfo, capex) if r],
            None if fcf is not None else "Missing same-period CFO/capex",
            "currency",
        )
        prior_revenue = _same_year_prior(revenue, eligible) if revenue else None
        growth = (
            (revenue.normalized_value / prior_revenue.normalized_value) - ONE
            if revenue and prior_revenue and prior_revenue.normalized_value > 0
            else None
        )
        append(
            "revenue_growth_yoy",
            "营收同比",
            growth,
            period,
            "revenue / comparable_prior_year_revenue - 1",
            [r for r in (revenue, prior_revenue) if r],
            None
            if growth is not None
            else "No unambiguous comparable prior-year period with positive revenue",
        )
        if basis == "ytd":
            warnings.append(
                f"{start}/{end}: cumulative YTD facts remain YTD; not treated as a single quarter"
            )
        for name, stock, label in (
            ("roe", "equity", "ROE（期间，未年化）"),
            ("roa", "total_assets", "ROA（期间，未年化）"),
        ):
            opening = next(
                (r for r in eligible if r.metric == stock and r.period_end == start - timedelta(days=1)), None
            )
            closing = next((r for r in eligible if r.metric == stock and r.period_end == end), None)
            average = (
                (opening.normalized_value + closing.normalized_value) / 2 if opening and closing else None
            )
            value = (
                income.normalized_value / average if income and average is not None and average > 0 else None
            )
            append(
                name,
                label,
                value,
                period,
                f"net_income / ((opening_{stock} + closing_{stock}) / 2)",
                [r for r in (income, opening, closing) if r],
                None
                if value is not None
                else "Requires exact beginning/end stocks and positive average; no period substitution",
            )
        if dataset.industry == "software":
            rule40 = (
                growth + fcf / revenue.normalized_value
                if growth is not None and fcf is not None and valid_revenue and basis == "annual"
                else None
            )
            append(
                "rule_of_40_fcf",
                "Rule of 40（营收增长 + CFO减资本开支率）",
                rule40,
                period,
                "annual_revenue_growth_yoy + annual_fcf_proxy / annual_revenue",
                [r for r in (revenue, prior_revenue, cfo, capex) if r],
                None
                if rule40 is not None
                else "Requires comparable annual software revenue and annual FCF proxy",
            )
        if growth is not None and growth < ZERO:
            result["anomalies"].append(
                {
                    "metric": "revenue_growth_yoy",
                    "period_end": end.isoformat(),
                    "signal": "negative_revenue_growth",
                    "severity": "review",
                    "query": "营收下降 订单需求 客户流失 收入确认",
                    "input_refs": [revenue.record_id, prior_revenue.record_id],
                }
            )
        if income and cfo and income.normalized_value > 0 and cfo.normalized_value < income.normalized_value:
            result["anomalies"].append(
                {
                    "metric": "cash_conversion",
                    "period_end": end.isoformat(),
                    "signal": "cfo_below_positive_net_income",
                    "severity": "review",
                    "query": "经营现金流 应收账款 存货 回款 收入确认",
                    "input_refs": [income.record_id, cfo.record_id],
                }
            )
        # Annual EBITDA multiple explicitly uses same-date equity and debt facts.
        if basis == "annual":
            endfacts = {r.metric: r for r in eligible if r.basis == "instant" and r.period_end == end}
            ev_names = ("market_cap", "total_debt", "cash")
            ebitda = block.get("ebitda")
            ev_inputs = [endfacts[n] for n in ev_names if n in endfacts] + ([ebitda] if ebitda else [])
            ev_multiple = None
            if dataset.industry != "financial" and len(ev_inputs) == 4 and ebitda.normalized_value > ZERO:
                ev = (
                    endfacts["market_cap"].normalized_value
                    + endfacts["total_debt"].normalized_value
                    - endfacts["cash"].normalized_value
                )
                ev_multiple = ev / ebitda.normalized_value if ev > ZERO else None
            append(
                "ev_ebitda",
                "简化 EV/EBITDA（财年末）",
                ev_multiple,
                period,
                "(same_date_market_cap + total_debt - cash) / annual_ebitda; excludes other claims",
                ev_inputs,
                "Generic EV/EBITDA is not applicable to financial companies"
                if dataset.industry == "financial"
                else None
                if ev_multiple is not None
                else "Requires positive annual EBITDA/EV and same-date market cap, debt and cash",
                "multiple",
            )

    for end in instant_dates:
        block = {r.metric: r for r in eligible if r.basis == "instant" and r.period_end == end}
        assets, liabilities = block.get("total_assets"), block.get("total_liabilities")
        ratio = (
            liabilities.normalized_value / assets.normalized_value
            if assets and liabilities and assets.normalized_value > ZERO
            else None
        )
        append(
            "liabilities_to_assets",
            "资产负债率",
            ratio,
            ("instant", None, end),
            "total_liabilities / total_assets",
            [r for r in (assets, liabilities) if r],
            None if ratio is not None else "Missing same-date liabilities/assets or nonpositive assets",
        )
    # A gross-margin swing is a trigger for investigation, never a causal claim.
    margins = [m for m in metrics if m["metric"] == "gross_margin" and m["value"] is not None]
    for current in margins:
        previous = [
            m
            for m in margins
            if m["basis"] == current["basis"]
            and 350
            <= (date.fromisoformat(current["period_end"]) - date.fromisoformat(m["period_end"])).days
            <= 380
            and abs(
                (date.fromisoformat(current["period_end"]) - date.fromisoformat(current["period_start"])).days
                - (date.fromisoformat(m["period_end"]) - date.fromisoformat(m["period_start"])).days
            )
            <= 7
        ]
        if len(previous) == 1 and abs(Decimal(current["value"]) - Decimal(previous[0]["value"])) >= Decimal(
            "0.05"
        ):
            result["anomalies"].append(
                {
                    "metric": "gross_margin",
                    "period_end": current["period_end"],
                    "signal": "gross_margin_yoy_change_at_least_5pp",
                    "severity": "review",
                    "query": "毛利率变动 产品结构 原材料价格 会计政策",
                    "input_refs": current["input_refs"] + previous[0]["input_refs"],
                }
            )
    if conflicts:
        result["status"] = "blocked"
        result["metrics"] = []
        result["anomalies"] = []
        result["valuation"] = {"status": "blocked", "reason": "Financial reconciliation gate failed"}
    elif dcf is not None:
        if dcf.available_at > as_of or dcf.cash_flow_period_end > as_of:
            result["valuation"] = {
                "status": "blocked",
                "reason": "DCF inputs were not available at the requested as-of date",
            }
            result["status"] = "blocked"
            conflicts.append(
                {
                    "code": "dcf_not_available_as_of",
                    "message": result["valuation"]["reason"],
                    "input_refs": [],
                }
            )
            warnings.append(result["valuation"]["reason"])
        elif dcf.currency != dataset.reporting_currency:
            result["valuation"] = {
                "status": "blocked",
                "reason": "DCF currency does not match reporting currency; no implicit FX conversion",
            }
            result["status"] = "blocked"
            conflicts.append(
                {"code": "dcf_currency_mismatch", "message": result["valuation"]["reason"], "input_refs": []}
            )
            warnings.append(result["valuation"]["reason"])
        else:
            result["valuation"] = run_dcf_model(dcf)
    result["coverage"]["total_metrics"] = len(result["metrics"])
    result["coverage"]["available_metrics"] = sum(m["status"] == "available" for m in result["metrics"])
    result["warnings"] = list(dict.fromkeys(warnings))
    return result


def decumulate_ytd(current: FinancialRecord, previous: FinancialRecord) -> FinancialRecord:
    """Explicit same-fiscal-year YTD subtraction; never infer Q1 or mix FYs."""
    if current.basis != "ytd" or previous.basis != "ytd":
        raise ValueError("Both inputs must explicitly have YTD basis")
    if current.scope == "unknown" or previous.scope == "unknown":
        raise ValueError("YTD subtraction requires explicitly known statement scope")
    if (current.metric, current.currency, current.scope, current.period_start) != (
        previous.metric,
        previous.currency,
        previous.scope,
        previous.period_start,
    ):
        raise ValueError("YTD facts must have identical metric, currency, scope and fiscal-year start")
    start = previous.period_end + timedelta(days=1)
    if not 70 <= (current.period_end - start).days + 1 <= 105:
        raise ValueError("YTD subtraction must yield exactly one quarter")
    with localcontext() as ctx:
        ctx.prec = 50
        value = current.normalized_value - previous.normalized_value
    return FinancialRecord(
        metric=current.metric,
        value=value,
        currency=current.currency,
        scale=1,
        period_start=start,
        period_end=current.period_end,
        available_at=max(current.available_at, previous.available_at),
        basis="quarter",
        scope=current.scope,
        source_id=f"derived:{hashlib.sha256((current.record_id + previous.record_id).encode()).hexdigest()[:20]}",
        source_locator=f"{current.record_id} minus {previous.record_id}",
    )


def parse_financial_upload(content: bytes, filename: str) -> FinancialDataset:
    """Read JSON or UTF-8 CSV long-form facts, refusing implicit schema guessing.

    CSV repeats company_id/company_name/reporting_currency/industry/synthetic on
    every row, then one FinancialRecord's fields. XLSX is deliberately not guessed
    from arbitrary analyst models: export the template's long-form CSV first.
    """
    if len(content) > 8 * 1024 * 1024:
        raise ValueError("Financial upload exceeds 8 MiB")
    suffix = PurePath(filename).suffix.lower()
    text = content.decode("utf-8-sig")
    if suffix == ".json":
        # Parse JSON decimal tokens as Decimal, while prohibiting nonstandard NaN.
        def invalid_constant(value):
            raise ValueError(f"Non-finite JSON number: {value}")

        return FinancialDataset.model_validate(
            json.loads(text, parse_float=Decimal, parse_constant=invalid_constant)
        )
    if suffix != ".csv":
        raise ValueError(
            "Use .json or UTF-8 .csv long-form financial facts; arbitrary workbook extraction is not supported"
        )
    reader = csv.DictReader(io.StringIO(text))
    if reader.fieldnames is None or len(set(reader.fieldnames)) != len(reader.fieldnames):
        raise ValueError("CSV requires a unique header row")
    metadata_fields = ("company_id", "company_name", "reporting_currency", "industry", "synthetic")
    required = {
        "company_id",
        "company_name",
        "metric",
        "value",
        "currency",
        "period_end",
        "available_at",
        "basis",
        "source_id",
        "source_locator",
    }
    if not required.issubset(reader.fieldnames):
        raise ValueError("Missing CSV columns: " + ", ".join(sorted(required - set(reader.fieldnames))))
    metadata = None
    records = []
    for row in reader:
        if None in row:
            raise ValueError("CSV row has more values than headers")
        current = {key: row.get(key, "") for key in metadata_fields}
        if metadata is not None and current != metadata:
            raise ValueError("CSV rows must belong to one company, currency and dataset snapshot")
        metadata = current
        record = {
            key: value for key, value in row.items() if key not in metadata_fields and value not in ("", None)
        }
        records.append(FinancialRecord.model_validate(record))
        if len(records) > 4_000:
            raise ValueError("Financial upload exceeds 4000 records")
    if metadata is None:
        raise ValueError("CSV contains no financial facts")
    clean = {key: value for key, value in metadata.items() if value != ""}
    return FinancialDataset.model_validate({**clean, "records": records})
