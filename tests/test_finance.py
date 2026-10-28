from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from pydantic import ValidationError

from fundamentals.finance import (
    DCFInputs,
    FinancialDataset,
    FinancialRecord,
    analyze_financials,
    decumulate_ytd,
    parse_financial_upload,
    run_dcf_model,
)


def record(metric, value, year=2024, scale=1, **changes):
    flow = metric in {
        "revenue",
        "gross_profit",
        "cost_of_revenue",
        "net_income",
        "ebitda",
        "operating_cash_flow",
        "capex",
    }
    data = dict(
        metric=metric,
        value=str(value),
        currency="CNY",
        scale=scale,
        period_start=f"{year}-01-01" if flow else None,
        period_end=f"{year}-12-31",
        available_at=f"{year + 1}-03-31",
        basis="annual" if flow else "instant",
        scope="consolidated",
        source_id=f"annual-report-{year}",
        source_locator=f"page 12: {metric}",
    )
    return FinancialRecord.model_validate({**data, **changes})


def dataset(records):
    return FinancialDataset(company_id="TEST", company_name="Synthetic test", synthetic=True, records=records)


def metric(report, name, period_end="2024-12-31"):
    return next(m for m in report["metrics"] if m["metric"] == name and m["period_end"] == period_end)


def dcf_input(**changes):
    value = dict(
        cash_flow_type="FCFF",
        base_cash_flow="100",
        currency="CNY",
        growth_rates=["0", "0"],
        discount_rate="0.10",
        discount_rate_type="WACC",
        terminal_growth="0",
        net_debt="200",
        shares_outstanding="100",
        source_id="analyst-model",
        source_locator="DCF inputs",
        available_at="2025-04-01",
        cash_flow_period_end="2024-12-31",
    )
    return DCFInputs.model_validate({**value, **changes})


def test_units_are_normalized_before_division_without_display_rounding():
    report = analyze_financials(
        dataset([record("revenue", "2", scale=1_000_000), record("gross_profit", "800", scale=1_000)]),
        date(2025, 5, 1),
    )
    assert metric(report, "gross_margin")["value"] == "0.4"
    assert report["sources"][0]["value"] == "2"
    assert report["sources"][0]["normalized_value"] == "2000000"
    assert metric(report, "gross_margin")["input_refs"] == [r["id"] for r in report["sources"]]


def test_omitted_statement_scope_stays_unknown_and_blocks_calculation():
    raw = record("revenue", "100").model_dump(mode="json")
    raw.pop("scope")
    fact = FinancialRecord.model_validate(raw)
    assert fact.scope == "unknown"
    report = analyze_financials(dataset([fact]), date(2025, 5, 1))
    assert report["status"] == "blocked"
    assert report["metrics"] == []
    conflict = next(item for item in report["conflicts"] if item["code"] == "unknown_scope")
    assert conflict["input_refs"] == [fact.record_id]
    assert report["sources"][0]["scope"] == "unknown"


def test_mixed_known_and_unknown_scope_blocks_all_metrics_and_dcf():
    facts = [record("revenue", "100"), record("gross_profit", "40"), record("net_income", "20", scope="unknown")]
    report = analyze_financials(dataset(facts), date(2025, 5, 1), dcf_input())
    assert report["status"] == report["valuation"]["status"] == "blocked"
    assert report["metrics"] == report["anomalies"] == []
    assert "enterprise_value" not in report["valuation"]
    assert {item["scope"] for item in report["sources"]} == {"consolidated", "unknown"}
    source_ids = {item["id"] for item in report["sources"]}
    assert all(set(item["input_refs"]) <= source_ids for item in report["conflicts"])
    assert not any("Parent-company" in warning for warning in report["warnings"])


def test_future_unknown_scope_does_not_leak_into_historical_gate():
    report = analyze_financials(dataset([
        record("revenue", "100"), record("gross_profit", "40"),
        record("net_income", "20", scope="unknown", available_at="2026-01-01"),
    ]), date(2025, 5, 1))
    assert report["status"] == "passed"
    assert metric(report, "gross_margin")["value"] == "0.4"
    assert report["coverage"]["excluded_future_records"] == 1
    assert all(item["scope"] == "consolidated" for item in report["sources"])


def test_explicit_parent_scope_remains_excluded_without_blocking_consolidated_facts():
    report = analyze_financials(dataset([
        record("revenue", "100"), record("gross_profit", "40"),
        record("revenue", "999", scope="parent"),
    ]), date(2025, 5, 1))
    assert report["status"] == "passed"
    assert metric(report, "gross_margin")["value"] == "0.4"
    assert any("Parent-company" in warning for warning in report["warnings"])


def test_ytd_subtraction_cannot_derive_values_from_unknown_scope():
    current = record("revenue", "200", period_end="2024-06-30", basis="ytd", scope="unknown")
    previous = record("revenue", "100", period_end="2024-03-31", basis="ytd", scope="unknown")
    with pytest.raises(ValueError, match="known statement scope"):
        decumulate_ytd(current, previous)


def test_roe_and_roa_require_exact_opening_stocks():
    facts = [
        record("net_income", "30"),
        record("revenue", "300"),
        record("equity", "100", year=2023),
        record("equity", "200"),
        record("total_assets", "300", year=2023),
        record("total_assets", "600"),
    ]
    report = analyze_financials(dataset(facts), date(2025, 5, 1))
    assert metric(report, "roe")["value"] == "0.2"
    assert abs(Decimal(metric(report, "roa")["value"]) - Decimal("0.06666666666666666667")) < Decimal("1e-20")
    no_opening = analyze_financials(dataset(facts[:2] + [facts[3], facts[5]]), date(2025, 5, 1))
    assert metric(no_opening, "roe")["status"] == "unavailable"


def test_quarter_returns_are_not_annualized_or_matched_to_annual_income():
    facts = [
        record(
            "net_income",
            "10",
            period_start="2024-01-01",
            period_end="2024-03-31",
            basis="quarter",
            available_at="2024-04-30",
        ),
        record("equity", "100", year=2023),
        record("equity", "100", period_end="2024-03-31", available_at="2024-04-30"),
    ]
    report = analyze_financials(dataset(facts), date(2024, 5, 1))
    roe = metric(report, "roe", "2024-03-31")
    assert roe["value"] == "0.1"
    assert "未年化" in roe["label"]
    assert roe["basis"] == "quarter"


def test_pit_excludes_future_restatement_before_duplicate_validation():
    old = record("revenue", "100")
    future = record("revenue", "999", available_at="2026-01-01", source_id="restatement")
    report = analyze_financials(dataset([old, future]), date(2025, 5, 1))
    assert report["status"] == "passed"
    assert report["coverage"]["excluded_future_records"] == 1
    assert len(report["sources"]) == 1
    blocked = analyze_financials(dataset([old, future]), date(2026, 5, 1))
    assert blocked["status"] == "blocked"
    assert blocked["metrics"] == []
    assert blocked["conflicts"][0]["code"] == "conflicting_facts"


def test_currency_and_parent_scope_are_never_silently_mixed():
    report = analyze_financials(
        dataset([record("revenue", "100"), record("gross_profit", "40", currency="USD")]), date(2025, 5, 1)
    )
    assert report["status"] == "blocked"
    report = analyze_financials(
        dataset([record("revenue", "100"), record("gross_profit", "40", scope="parent")]), date(2025, 5, 1)
    )
    assert metric(report, "gross_margin")["status"] == "unavailable"
    assert any("Parent" in warning for warning in report["warnings"])


def test_ytd_is_not_quarter_and_decumulation_requires_same_fiscal_start():
    q1 = record("revenue", "20", period_end="2024-03-31", basis="ytd", available_at="2024-04-30")
    h1 = record("revenue", "55", period_end="2024-06-30", basis="ytd", available_at="2024-08-30")
    q2 = decumulate_ytd(h1, q1)
    assert q2.value == Decimal("35")
    assert q2.basis == "quarter"
    assert q2.period_start == date(2024, 4, 1)
    assert q2.available_at == date(2024, 8, 30)
    wrong = record(
        "revenue", "20", year=2023, period_end="2023-03-31", basis="ytd", available_at="2023-04-30"
    )
    with pytest.raises(ValueError, match="fiscal-year"):
        decumulate_ytd(h1, wrong)
    report = analyze_financials(dataset([h1]), date(2024, 9, 1))
    assert metric(report, "gross_margin", "2024-06-30")["basis"] == "ytd"


def test_same_year_previous_quarter_is_not_yoy_comparison():
    q1 = record("revenue", "100", period_end="2024-03-31", basis="quarter", available_at="2024-04-30")
    q2 = record(
        "revenue",
        "200",
        period_start="2024-04-01",
        period_end="2024-06-30",
        basis="quarter",
        available_at="2024-08-31",
    )
    report = analyze_financials(dataset([q1, q2]), date(2025, 1, 1))
    assert metric(report, "revenue_growth_yoy", "2024-06-30")["value"] is None


def test_reconciliation_conflicts_suppress_derived_numbers():
    facts = [record("revenue", "100"), record("cost_of_revenue", "60"), record("gross_profit", "45")]
    report = analyze_financials(dataset(facts), date(2025, 5, 1))
    assert report["status"] == "blocked"
    assert report["metrics"] == []
    assert report["conflicts"][0]["code"] == "gross_profit_unreconciled"
    facts = [record("total_assets", "100"), record("total_liabilities", "70"), record("equity", "40")]
    assert analyze_financials(dataset(facts), date(2025, 5, 1))["status"] == "blocked"


def test_fcf_proxy_is_not_automatically_valued_as_fcff():
    facts = [record("operating_cash_flow", "100"), record("capex", "30")]
    report = analyze_financials(dataset(facts), date(2025, 5, 1))
    assert metric(report, "fcf_proxy")["value"] == "70"
    assert "非 FCFF" in metric(report, "fcf_proxy")["label"]
    assert report["valuation"]["status"] == "unavailable"


def test_constant_perpetuity_dcf_with_enterprise_to_equity_bridge():
    result = run_dcf_model(dcf_input())
    assert Decimal(result["enterprise_value"]) == Decimal("1000")
    assert Decimal(result["equity_value"]) == Decimal("800")
    assert Decimal(result["value_per_share"]) == Decimal("8")
    assert result["assumptions"]["discount_rate_type"] == "WACC"


def test_fcfe_is_discounted_at_cost_of_equity_without_debt_bridge():
    result = run_dcf_model(
        dcf_input(cash_flow_type="FCFE", discount_rate_type="cost_of_equity", net_debt="0")
    )
    assert result["enterprise_value"] is None
    assert Decimal(result["value_per_share"]) == Decimal("10")
    with pytest.raises(ValidationError, match="WACC"):
        dcf_input(discount_rate_type="cost_of_equity")
    with pytest.raises(ValidationError, match="bridges"):
        dcf_input(cash_flow_type="FCFE", discount_rate_type="cost_of_equity")


@pytest.mark.parametrize(
    "changes",
    [
        {"terminal_growth": "0.10"},
        {"base_cash_flow": "0"},
        {"shares_outstanding": "0"},
        {"growth_rates": ["-1"]},
        {"sensitivity_discount_rates": ["0.10"]},
        {"sensitivity_discount_rates": ["0.03"], "sensitivity_terminal_growth_rates": ["0.04"]},
    ],
)
def test_invalid_dcf_inputs_are_rejected(changes):
    with pytest.raises(ValidationError):
        dcf_input(**changes)


def test_explicit_sensitivity_grid_includes_base_and_has_no_silent_assumptions():
    result = run_dcf_model(
        dcf_input(
            sensitivity_discount_rates=["0.08", "0.12"], sensitivity_terminal_growth_rates=["0", "0.02"]
        )
    )
    assert len(result["sensitivity"]) == 4
    assert (
        Decimal(result["valuation_range"]["low"]) < Decimal("8") < Decimal(result["valuation_range"]["high"])
    )
    assert run_dcf_model(dcf_input())["valuation_range"]["basis"] == "single_scenario_only"


def test_dcf_pit_and_currency_gate():
    facts = dataset([record("revenue", "100")])
    unavailable = analyze_financials(facts, date(2025, 3, 31), dcf_input())
    currency = analyze_financials(facts, date(2025, 5, 1), dcf_input(currency="USD"))
    assert unavailable["valuation"]["status"] == unavailable["status"] == "blocked"
    assert currency["valuation"]["status"] == currency["status"] == "blocked"
    assert unavailable["conflicts"][0]["code"] == "dcf_not_available_as_of"
    assert currency["conflicts"][0]["code"] == "dcf_currency_mismatch"


@pytest.mark.parametrize(
    "changes",
    [
        {"value": float("nan")},
        {"value": 0.1},
        {"value": True},
        {"metric": "capex", "value": "-100"},
        {"scale": 3},
        {"basis": "quarter"},
        {"available_at": "2023-01-01"},
    ],
)
def test_bad_schema_values_and_context_are_rejected(changes):
    with pytest.raises(ValidationError):
        FinancialRecord.model_validate({**record("revenue", "100").model_dump(), **changes})


def test_financial_upload_json_and_csv_preserve_decimal_text():
    payload = dataset([record("revenue", "123456789.123456789")]).model_dump_json().encode()
    assert parse_financial_upload(payload, "financials.json").records[0].value == Decimal(
        "123456789.123456789"
    )
    csv = (
        "company_id,company_name,metric,value,currency,period_start,period_end,available_at,basis,source_id,source_locator\n"
        "TEST,Synthetic,revenue,123456789.123456789,CNY,2024-01-01,2024-12-31,2025-03-31,annual,report,p12\n"
    )
    imported = parse_financial_upload(csv.encode(), "facts.csv")
    assert imported.records[0].value == Decimal("123456789.123456789")
    assert imported.records[0].scope == "unknown"
    assert analyze_financials(imported, date(2025, 5, 1))["status"] == "blocked"
    with pytest.raises(ValueError, match="unique"):
        parse_financial_upload(b"metric,metric\na,b", "facts.csv")


def test_example_is_labelled_synthetic_and_produces_traceable_anomalies():
    content = (Path(__file__).parents[1] / "examples" / "financials.json").read_bytes()
    example = parse_financial_upload(content, "financials.json")
    result = analyze_financials(example, date(2026, 10, 28))
    assert result["status"] == "passed"
    assert result["synthetic"] is True
    assert result["anomalies"]
    source_ids = {s["id"] for s in result["sources"]}
    assert all(set(m["input_refs"]) <= source_ids for m in result["metrics"])
    assert all(set(m["input_refs"]) <= source_ids for m in result["anomalies"])


def test_research_snapshot_limits_facts_and_distinct_periods():
    with pytest.raises(ValidationError, match="4000"):
        dataset([record("revenue", "100")] * 4001)
    facts = [
        record("total_assets", "100", period_end=date(2020, 1, 1) + timedelta(days=day)) for day in range(161)
    ]
    with pytest.raises(ValidationError, match="160 distinct"):
        dataset(facts)


def test_financial_industry_does_not_get_generic_ev_ebitda():
    facts = [
        record("ebitda", "100"),
        record("market_cap", "1000"),
        record("total_debt", "200"),
        record("cash", "100"),
    ]
    financial = FinancialDataset(
        company_id="BANK", company_name="Synthetic bank", industry="financial", records=facts
    )
    assert metric(analyze_financials(financial, date(2025, 5, 1)), "ev_ebitda")["status"] == "unavailable"


def test_all_duplicate_conflict_references_resolve_to_preserved_source_records():
    report = analyze_financials(
        dataset([record("revenue", "100"), record("revenue", "101", source_id="restatement")]),
        date(2025, 5, 1),
    )
    source_ids = {item["id"] for item in report["sources"]}
    assert report["status"] == "blocked"
    assert all(set(item["input_refs"]) <= source_ids for item in report["conflicts"])


def test_dcf_and_document_examples_match_demo_company_and_as_of():
    import json
    from fundamentals.retrieval import SourceDocument

    folder = Path(__file__).parents[1] / "examples"
    dcf = DCFInputs.model_validate_json(folder.joinpath("dcf.json").read_text(encoding="utf-8"))
    docs = [
        SourceDocument.model_validate(item)
        for item in json.loads(folder.joinpath("docs.json").read_text(encoding="utf-8"))
    ]
    financials = parse_financial_upload(folder.joinpath("financials.json").read_bytes(), "financials.json")
    report = analyze_financials(financials, date(2026, 10, 28), dcf)
    assert report["status"] == "passed"
    assert report["valuation"]["status"] == "available"
    assert len(report["valuation"]["sensitivity"]) == 9
    assert all(doc.company_id == financials.company_id and doc.synthetic for doc in docs)
    assert any(doc.available_at > date(2026, 10, 28) for doc in docs)
