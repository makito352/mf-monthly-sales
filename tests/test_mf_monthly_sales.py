import sys
import unittest
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from mf_monthly_sales import (  # noqa: E402
    AppError,
    Config,
    Masters,
    MonthPlan,
    build_payload,
    classify_month,
    get_api_key,
    iter_months,
    month_end,
    parse_ym,
    plan_months,
)

MASTERS = Masters(
    debit_account={"id": "debit-id", "name": "売掛金"},
    credit_account={"id": "credit-id", "name": "売上高"},
    debit_sub_account=None,
    credit_sub_account=None,
    tax={"id": "tax-id", "name": "課税売上 10%"},
)
CONFIG = Config(office_code="1234-5678", monthly_amount_tax_included=660000)


def journal(memo="", tags=None, remark="", value=660000, debit="debit-id", credit="credit-id", tx_date="2026-04-30"):
    return {
        "id": "j1",
        "transaction_date": tx_date,
        "memo": memo,
        "tags": tags or [],
        "branches": [
            {
                "debitor": {"account_id": debit, "value": value},
                "creditor": {"account_id": credit, "value": value},
                "remark": remark,
            }
        ],
    }


class TestMonths(unittest.TestCase):
    def test_parse_ym(self):
        self.assertEqual(parse_ym("2026-04"), (2026, 4))
        with self.assertRaises(AppError):
            parse_ym("2026-13")
        with self.assertRaises(AppError):
            parse_ym("2026/04")

    def test_iter_months_across_year(self):
        self.assertEqual(
            iter_months((2026, 11), (2027, 2)),
            [(2026, 11), (2026, 12), (2027, 1), (2027, 2)],
        )
        with self.assertRaises(AppError):
            iter_months((2027, 1), (2026, 12))

    def test_month_end_leap_year(self):
        self.assertEqual(month_end(2028, 2), date(2028, 2, 29))
        self.assertEqual(month_end(2026, 4), date(2026, 4, 30))


class TestClassify(unittest.TestCase):
    def test_missing(self):
        plan = classify_month(2026, 4, 660000, [], MASTERS, CONFIG)
        self.assertEqual(plan.status, "missing")

    def test_registered_by_key(self):
        existing = [journal(memo="2026年4月分 売上 [mf-monthly-sales:2026-04]")]
        plan = classify_month(2026, 4, 660000, existing, MASTERS, CONFIG)
        self.assertEqual(plan.status, "registered")

    def test_registered_by_tag(self):
        existing = [journal(tags=["sales-2026-04"])]
        plan = classify_month(2026, 4, 660000, existing, MASTERS, CONFIG)
        self.assertEqual(plan.status, "registered")

    def test_registered_manual_by_remark(self):
        existing = [journal(remark="2026年4月分", value=500000)]
        plan = classify_month(2026, 4, 660000, existing, MASTERS, CONFIG)
        self.assertEqual(plan.status, "registered")

    def test_registered_manual_by_amount_tax_excluded(self):
        # 税抜展開後の 600,000 円でも一致とみなす
        existing = [journal(value=600000)]
        plan = classify_month(2026, 4, 660000, existing, MASTERS, CONFIG)
        self.assertEqual(plan.status, "registered")

    def test_review_when_sales_journal_differs(self):
        existing = [journal(remark="スポット案件", value=110000)]
        plan = classify_month(2026, 4, 660000, existing, MASTERS, CONFIG)
        self.assertEqual(plan.status, "review")

    def test_other_account_is_ignored(self):
        existing = [journal(credit="other-id", remark="2026年4月分")]
        plan = classify_month(2026, 4, 660000, existing, MASTERS, CONFIG)
        self.assertEqual(plan.status, "missing")


class TestPayloadAndConfig(unittest.TestCase):
    def test_payload(self):
        plan = MonthPlan(2026, 4, 660000, "missing")
        payload = build_payload(plan, MASTERS, CONFIG)["journal"]
        self.assertEqual(payload["transaction_date"], "2026-04-30")
        self.assertEqual(payload["journal_type"], "journal_entry")
        self.assertIn("mf-monthly-sales:2026-04", payload["memo"])
        self.assertEqual(payload["tags"], ["sales-2026-04"])
        branch = payload["branches"][0]
        self.assertEqual(branch["debitor"], {"account_id": "debit-id", "value": 660000})
        self.assertEqual(
            branch["creditor"],
            {"account_id": "credit-id", "value": 660000, "tax_id": "tax-id"},
        )
        self.assertEqual(branch["remark"], "2026年4月分 売上")

    def test_amount_override(self):
        config = Config(
            monthly_amount_tax_included=660000,
            amount_overrides_tax_included={"2027-04": 715000},
        )
        self.assertEqual(config.amount_for(2027, 3), 660000)
        self.assertEqual(config.amount_for(2027, 4), 715000)

    def test_amount_missing(self):
        with self.assertRaises(AppError):
            Config().amount_for(2026, 4)


class FakeClient:
    def __init__(self, journals_by_month):
        self.journals_by_month = journals_by_month
        self.calls = []

    def list_journals(self, start, end):
        self.calls.append((start, end))
        return self.journals_by_month.get((start.year, start.month), [])


class TestPlanMonths(unittest.TestCase):
    def test_queries_each_month_separately(self):
        client = FakeClient({(2026, 12): [journal(memo="[mf-monthly-sales:2026-12]", tx_date="2026-12-31")]})
        plans = plan_months(client, CONFIG, MASTERS, [(2026, 12), (2027, 1)])
        self.assertEqual([p.status for p in plans], ["registered", "missing"])
        self.assertEqual(
            client.calls,
            [(date(2026, 12, 1), date(2026, 12, 31)), (date(2027, 1, 1), date(2027, 1, 31))],
        )


class FakeBackend:
    pass


class PlaintextKeyring(FakeBackend):
    pass


class FakeKeyring:
    def __init__(self, password=None, backend=None):
        self.password = password
        self.backend = backend or FakeBackend()
        self.calls = []

    def get_keyring(self):
        return self.backend

    def get_password(self, service, username):
        self.calls.append((service, username))
        return self.password


class TestGetApiKey(unittest.TestCase):
    def test_env_takes_precedence(self):
        fake = FakeKeyring(password="from-store")
        self.assertEqual(get_api_key({"MF_API_KEY": " from-env "}, fake), "from-env")
        self.assertEqual(fake.calls, [])

    def test_from_credential_store(self):
        fake = FakeKeyring(password="from-store")
        self.assertEqual(get_api_key({}, fake), "from-store")
        self.assertEqual(fake.calls, [("mf-monthly-sales", "MF_API_KEY")])

    def test_missing_everywhere(self):
        self.assertEqual(get_api_key({}, FakeKeyring(password=None)), "")

    def test_plaintext_backend_is_rejected(self):
        fake = FakeKeyring(password="secret", backend=PlaintextKeyring())
        with self.assertRaises(AppError):
            get_api_key({}, fake)


if __name__ == "__main__":
    unittest.main()
