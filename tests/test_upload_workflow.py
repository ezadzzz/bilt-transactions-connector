from __future__ import annotations

import csv
import io
import unittest
from contextlib import redirect_stdout
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from empower.models import EmpowerAccount, EmpowerCategory
from empower.upload_transactions import read_transactions, run_workflow


class FakeEmpowerClient:
    def __init__(self) -> None:
        self.created = 0
        self.categories_created = 0

    def get_accounts(self) -> list[EmpowerAccount]:
        return [EmpowerAccount("account-1", "Bilt 2.0", "Empower", "CREDIT_CARD", Decimal("0"))]

    def choose_account(self, accounts: list[EmpowerAccount]) -> EmpowerAccount:
        return accounts[0]

    def get_categories(self) -> list[EmpowerCategory]:
        return [EmpowerCategory(1, "Groceries", "Expense", False)]

    def create_transaction(self, account_id: str, transaction: object) -> dict[str, object]:
        self.created += 1
        return {}

    def add_category(self, name: str) -> EmpowerCategory:
        self.categories_created += 1
        return EmpowerCategory(2, name, "Expense", True)


class UploadWorkflowTest(unittest.TestCase):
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
