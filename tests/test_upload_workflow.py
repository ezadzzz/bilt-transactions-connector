from __future__ import annotations

import csv
import datetime as dt
import io
import unittest
from contextlib import redirect_stdout
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from empower.client import EmpowerClient
from empower.models import CsvTransaction, EmpowerAccount, EmpowerCategory
from empower.upload_transactions import read_transactions, run_workflow


class FakeResponse:
    status_code = 200
    text = "ok"

    def json(self) -> dict[str, object]:
        return {"spHeader": {"errors": []}, "spData": {}}


class RecordingSession:
    def __init__(self) -> None:
        self.amounts: list[str] = []

    def request(self, **kwargs: object) -> FakeResponse:
        payload = kwargs["data"]
        assert isinstance(payload, dict)
        amount = payload["amount"]
        assert isinstance(amount, str)
        self.amounts.append(amount)
        return FakeResponse()


class FakeEmpowerClient:
    def __init__(self) -> None:
        self.categories_created = 0
        self.account_calls = 0
        self.category_calls = 0
        self.session = RecordingSession()
        self.transaction_client = EmpowerClient("fake-session", "fake-csrf")
        self.transaction_client.session = self.session  # type: ignore[assignment]

    @property
    def created(self) -> int:
        return len(self.session.amounts)

    def get_accounts(self) -> list[EmpowerAccount]:
        self.account_calls += 1
        return [EmpowerAccount("account-1", "Bilt 2.0", "Empower", "CREDIT_CARD", Decimal("0"))]

    def choose_account(self, accounts: list[EmpowerAccount]) -> EmpowerAccount:
        return accounts[0]

    def get_categories(self) -> list[EmpowerCategory]:
        self.category_calls += 1
        return [EmpowerCategory(1, "Groceries", "Expense", False)]

    def create_transaction(self, account_id: str, transaction: CsvTransaction) -> dict[str, object]:
        return self.transaction_client.create_transaction(account_id, transaction)

    def add_category(self, name: str) -> EmpowerCategory:
        self.categories_created += 1
        return EmpowerCategory(2, name, "Expense", True)


class UploadWorkflowTest(unittest.TestCase):
    def test_rejects_ineligible_rows_before_empower_calls(self) -> None:
        rejected_fields = [
            ("Pending", "PENDING", "PURCHASE", "USD", "status 'PENDING' is not SETTLED"),
            ("Payment", "SETTLED", "PAYMENT", "USD", "type 'PAYMENT' is not PURCHASE or REFUND"),
            ("Foreign", "SETTLED", "PURCHASE", "EUR", "currency 'EUR' is not USD"),
            ("Unknown status", "POSTED", "PURCHASE", "USD", "status 'POSTED' is not SETTLED"),
            ("Lowercase status", "settled", "PURCHASE", "USD", "status 'settled' is not SETTLED"),
            ("Missing status", "", "PURCHASE", "USD", "status is missing"),
            ("Unknown type", "SETTLED", "CHARGEBACK", "USD", "type 'CHARGEBACK' is not PURCHASE or REFUND"),
            ("Lowercase type", "SETTLED", "purchase", "USD", "type 'purchase' is not PURCHASE or REFUND"),
            ("Missing type", "SETTLED", "", "USD", "type is missing"),
            ("Unknown currency", "SETTLED", "PURCHASE", "USDT", "currency 'USDT' is not USD"),
            ("Lowercase currency", "SETTLED", "PURCHASE", "usd", "currency 'usd' is not USD"),
            ("Missing currency", "SETTLED", "PURCHASE", "", "currency is missing"),
        ]
        transactions = [
            CsvTransaction(
                row_number=index,
                transaction_date=dt.date(2026, 8, 25),
                merchant=merchant,
                bilt_category="Groceries",
                amount=Decimal("1.00"),
                currency=currency,
                status=status,
                transaction_type=transaction_type,
                subtype="",
            )
            for index, (merchant, status, transaction_type, currency, _) in enumerate(rejected_fields, start=2)
        ]
        client = FakeEmpowerClient()
        output = io.StringIO()

        with TemporaryDirectory() as temporary_directory, redirect_stdout(output):
            exit_code = run_workflow(
                transactions,
                Path(temporary_directory) / "category_mappings.json",
                client,
                dry_run=True,
            )

        self.assertEqual(0, exit_code)
        self.assertEqual(0, client.account_calls)
        self.assertEqual(0, client.category_calls)
        self.assertEqual(0, client.created)
        self.assertIn("Rejected transactions (12):", output.getvalue())
        for merchant, _, _, _, reason in rejected_fields:
            self.assertEqual(1, output.getvalue().count(merchant))
            self.assertIn(reason, output.getvalue())

    def test_uploads_trimmed_eligible_purchase_and_refund_with_empower_signs(self) -> None:
        transactions = [
            CsvTransaction(
                row_number=2,
                transaction_date=dt.date(2026, 8, 25),
                merchant="Purchase",
                bilt_category="Groceries",
                amount=Decimal("12.34"),
                currency=" USD ",
                status=" SETTLED ",
                transaction_type=" PURCHASE ",
                subtype="",
            ),
            CsvTransaction(
                row_number=3,
                transaction_date=dt.date(2026, 8, 25),
                merchant="Refund",
                bilt_category="Groceries",
                amount=Decimal("-5.67"),
                currency="USD",
                status="SETTLED",
                transaction_type="REFUND",
                subtype="",
            ),
            CsvTransaction(
                row_number=4,
                transaction_date=dt.date(2026, 8, 25),
                merchant="Card Payment",
                bilt_category="Groceries",
                amount=Decimal("-100.00"),
                currency="USD",
                status="SETTLED",
                transaction_type="PAYMENT",
                subtype="",
            ),
        ]
        client = FakeEmpowerClient()
        output = io.StringIO()

        with (
            TemporaryDirectory() as temporary_directory,
            patch("builtins.input", return_value="a"),
            redirect_stdout(output),
        ):
            exit_code = run_workflow(
                transactions,
                Path(temporary_directory) / "category_mappings.json",
                client,
            )

        self.assertEqual(0, exit_code)
        self.assertEqual(["-12.34", "5.67"], client.session.amounts)
        self.assertIn("Card Payment", output.getvalue())
        self.assertIn("type 'PAYMENT' is not PURCHASE or REFUND", output.getvalue())

    def test_dry_run_previews_exported_rows_without_writes(self) -> None:
        with TemporaryDirectory() as temporary_directory:
            state_dir = Path(temporary_directory) / "state"
            csv_path = Path(temporary_directory) / "transactions.csv"
            with csv_path.open("w", encoding="utf-8", newline="") as file_handle:
                writer = csv.DictWriter(
                    file_handle,
                    fieldnames=["status", "type", "amount", "currency", "createdAt", "merchant", "category"],
                )
                writer.writeheader()
                writer.writerow(
                    {
                        "status": "SETTLED",
                        "type": "PURCHASE",
                        "amount": "12.34",
                        "currency": "USD",
                        "createdAt": "2026-08-25T12:00:00Z",
                        "merchant": "Neighborhood Market",
                        "category": "Groceries",
                    }
                )
                writer.writerow(
                    {
                        "status": "SETTLED",
                        "type": "PURCHASE",
                        "amount": "5.67",
                        "currency": "USD",
                        "createdAt": "2026-08-25T13:00:00Z",
                        "merchant": "Unmapped Shop",
                        "category": "Unmapped",
                    }
                )

            client = FakeEmpowerClient()
            output = io.StringIO()

            with patch("builtins.input", side_effect=["c", "s"]), redirect_stdout(output):
                exit_code = run_workflow(
                    read_transactions(csv_path),
                    state_dir / "category_mappings.json",
                    client,
                    dry_run=True,
                )

            self.assertEqual(0, exit_code)
            self.assertIn("Batch review:", output.getvalue())
            self.assertIn("Neighborhood Market", output.getvalue())
            self.assertIn("Dry run: no transactions uploaded.", output.getvalue())
            self.assertEqual(0, client.created)
            self.assertEqual(0, client.categories_created)
            self.assertFalse(state_dir.exists())


if __name__ == "__main__":
    unittest.main()
