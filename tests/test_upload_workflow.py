from __future__ import annotations

import csv
import datetime as dt
import io
import json
import unittest
from contextlib import redirect_stdout
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from empower.client import EmpowerClient
from empower.models import CsvTransaction, EmpowerAccount, EmpowerCategory
from empower.upload_journal import reconciliation_metadata, transaction_identity
from empower.upload_transactions import read_transactions, run_workflow
from utils.errors import EmpowerConfirmedFailure, EmpowerError


class FakeResponse:
    status_code = 200
    text = "ok"

    def json(self) -> dict[str, object]:
        return {"spHeader": {"errors": []}, "spData": {}}


class RecordingSession:
    def __init__(self, status_code: int = 200) -> None:
        self.amounts: list[str] = []
        self.status_code = status_code

    def request(self, **kwargs: object) -> FakeResponse:
        payload = kwargs["data"]
        assert isinstance(payload, dict)
        amount = payload["amount"]
        assert isinstance(amount, str)
        self.amounts.append(amount)
        response = FakeResponse()
        response.status_code = self.status_code
        return response


class FakeEmpowerClient:
    def __init__(
        self,
        fail_merchants: set[str] | None = None,
        ambiguous_merchants: set[str] | None = None,
        accounts: list[EmpowerAccount] | None = None,
    ) -> None:
        self.categories_created = 0
        self.account_calls = 0
        self.category_calls = 0
        self.deleted = 0
        self.fail_merchants = fail_merchants or set()
        self.ambiguous_merchants = ambiguous_merchants or set()
        self.accounts = accounts or [
            EmpowerAccount("account-1", "Bilt 2.0", "Empower", "CREDIT_CARD", Decimal("0"))
        ]
        self.session = RecordingSession()
        self.transaction_client = EmpowerClient("fake-session", "fake-csrf")
        self.transaction_client.session = self.session  # type: ignore[assignment]

    @property
    def created(self) -> int:
        return len(self.session.amounts)

    def get_accounts(self) -> list[EmpowerAccount]:
        self.account_calls += 1
        return self.accounts

    def choose_account(self, accounts: list[EmpowerAccount]) -> EmpowerAccount:
        return accounts[0]

    def get_categories(self) -> list[EmpowerCategory]:
        self.category_calls += 1
        return [EmpowerCategory(1, "Groceries", "Expense", False)]

    def create_transaction(self, account_id: str, transaction: CsvTransaction) -> dict[str, object]:
        if transaction.merchant in self.fail_merchants:
            raise EmpowerConfirmedFailure("confirmed failure")
        if transaction.merchant in self.ambiguous_merchants:
            raise EmpowerError("ambiguous response")
        return self.transaction_client.create_transaction(account_id, transaction)

    def delete_transaction(self, *_args: object) -> dict[str, object]:
        self.deleted += 1
        return {}

    def add_category(self, name: str) -> EmpowerCategory:
        self.categories_created += 1
        return EmpowerCategory(2, name, "Expense", True)


class UploadWorkflowTest(unittest.TestCase):
    def test_cancelled_category_creation_can_skip_and_report_without_writes(self) -> None:
        transaction = CsvTransaction(
            row_number=2,
            transaction_date=dt.date(2026, 8, 25),
            merchant="Unmapped",
            bilt_category="Unmapped",
            amount=Decimal("1.00"),
            currency="USD",
            status="SETTLED",
            transaction_type="PURCHASE",
            subtype="",
            card_id="card-1",
            created_at="2026-08-25T12:00:00Z",
        )
        client = FakeEmpowerClient()
        output = io.StringIO()

        with (
            TemporaryDirectory() as temporary_directory,
            patch("builtins.input", side_effect=["c", "New Category", "n", "s"]) as prompt,
            redirect_stdout(output),
        ):
            self.assertEqual(
                0,
                run_workflow(
                    [transaction],
                    Path(temporary_directory) / "category_mappings.json",
                    client,
                    state_dir=Path(temporary_directory) / "state",
                ),
            )

        self.assertIn("Eligible candidates:  0 | total 0.00", output.getvalue())
        self.assertIn("Skipped:              1 | total 1.00", output.getvalue())
        self.assertIn("Upload summary:", output.getvalue())
        self.assertIn("Skipped:  1", output.getvalue())
        self.assertTrue(
            any("Create Empower category 'New Category' now?" in call.args[0] for call in prompt.call_args_list)
        )
        self.assertEqual(0, client.categories_created)
        self.assertEqual(0, client.created)
        self.assertEqual(0, client.deleted)

    def test_confirmation_follows_complete_preview_and_cancel_prevents_writes(self) -> None:
        transaction = CsvTransaction(
            row_number=2,
            transaction_date=dt.date(2026, 8, 25),
            merchant="Confirm guard",
            bilt_category="Groceries",
            amount=Decimal("1.00"),
            currency="USD",
            status="SETTLED",
            transaction_type="PURCHASE",
            subtype="",
            card_id="card-1",
            created_at="2026-08-25T12:00:00Z",
        )
        second_transaction = CsvTransaction(
            row_number=3,
            transaction_date=dt.date(2026, 8, 25),
            merchant="Still included",
            bilt_category="Groceries",
            amount=Decimal("2.00"),
            currency="USD",
            status="SETTLED",
            transaction_type="PURCHASE",
            subtype="",
            card_id="card-1",
            created_at="2026-08-25T13:00:00Z",
        )
        client = FakeEmpowerClient()
        output = io.StringIO()
        answers = iter(["e", "1", "s", "q"])

        def cancel_after_preview(prompt: str) -> str:
            self.assertIn("Batch classification:", output.getvalue())
            self.assertIn("Batch review:", output.getvalue())
            answer = next(answers)
            if answer == "q":
                self.assertIn("Eligible candidates:  1 | total 2.00", output.getvalue())
                self.assertIn("Skipped:              1 | total 1.00", output.getvalue())
            return answer

        with (
            TemporaryDirectory() as temporary_directory,
            patch("builtins.input", side_effect=cancel_after_preview),
            redirect_stdout(output),
            self.assertRaisesRegex(EmpowerError, "cancelled before confirmation"),
        ):
            run_workflow(
                [transaction, second_transaction],
                Path(temporary_directory) / "category_mappings.json",
                client,
                state_dir=Path(temporary_directory) / "state",
            )

        self.assertEqual(0, client.created)
        self.assertEqual(0, client.deleted)

    def test_preview_classifies_every_row_once_with_signed_totals(self) -> None:
        def transaction(row: int, merchant: str, amount: str, transaction_type: str = "PURCHASE") -> CsvTransaction:
            return CsvTransaction(
                row_number=row,
                transaction_date=dt.date(2026, 8, 25),
                merchant=merchant,
                bilt_category="Groceries",
                amount=Decimal(amount),
                currency="USD",
                status="SETTLED",
                transaction_type=transaction_type,
                subtype="",
                card_id="card-1",
                created_at=f"2026-08-25T{row:02}:00:00Z",
            )

        candidate = transaction(2, "Candidate", "10.00")
        rejected = transaction(3, "Payment", "20.00", "PAYMENT")
        uploaded = transaction(4, "Uploaded", "-3.00")
        ambiguous = transaction(5, "Ambiguous", "4.00")
        retryable = transaction(6, "Retryable", "-5.00")
        journal = {"version": 1, "entries": {}}
        for item, state in ((uploaded, "uploaded"), (ambiguous, "pending"), (retryable, "failed")):
            identity = transaction_identity(item)
            journal["entries"][identity] = {
                "identity": identity,
                "metadata": reconciliation_metadata(item),
                "state": state,
                "transitions": [],
            }

        output = io.StringIO()
        with TemporaryDirectory() as temporary_directory, redirect_stdout(output):
            with self.assertRaisesRegex(EmpowerError, "ambiguous pending"):
                run_workflow(
                    [candidate, rejected, uploaded, ambiguous, retryable],
                    Path(temporary_directory) / "category_mappings.json",
                    FakeEmpowerClient(),
                    dry_run=True,
                    state_dir=Path(temporary_directory) / "state",
                    journal=journal,
                )

        preview = output.getvalue()
        self.assertIn("Eligible candidates:  1 | total 10.00", preview)
        self.assertIn("Rejected:             1 | total 20.00", preview)
        self.assertIn("Uploaded duplicates:  1 | total -3.00", preview)
        self.assertIn("Ambiguous pending:    1 | total 4.00", preview)
        self.assertIn("Retryable failures:   1 | total -5.00", preview)
        self.assertIn("type 'PAYMENT' is not PURCHASE or REFUND: 1 | total 20.00", preview)

    def test_account_ambiguity_stops_before_category_or_transaction_writes(self) -> None:
        transaction = CsvTransaction(
            row_number=2,
            transaction_date=dt.date(2026, 8, 25),
            merchant="Account guard",
            bilt_category="Groceries",
            amount=Decimal("1.00"),
            currency="USD",
            status="SETTLED",
            transaction_type="PURCHASE",
            subtype="",
            card_id="card-1",
            created_at="2026-08-25T12:00:00Z",
        )
        cases = {
            "missing": [EmpowerAccount("other", "Other", "Empower", "CREDIT_CARD", Decimal("0"))],
            "duplicate": [
                EmpowerAccount("bilt-1", "Bilt 2.0", "Empower", "CREDIT_CARD", Decimal("0")),
                EmpowerAccount("bilt-2", "Bilt 2.0", "Empower", "CREDIT_CARD", Decimal("0")),
            ],
        }

        with TemporaryDirectory() as temporary_directory:
            for name, accounts in cases.items():
                with self.subTest(name=name):
                    client = FakeEmpowerClient(accounts=accounts)
                    with self.assertRaisesRegex(EmpowerError, "exactly one Empower account named 'Bilt 2.0'"):
                        run_workflow(
                            [transaction],
                            Path(temporary_directory) / "category_mappings.json",
                            client,
                            dry_run=True,
                            state_dir=Path(temporary_directory) / name,
                        )
                    self.assertEqual(0, client.category_calls)
                    self.assertEqual(0, client.created)
                    self.assertEqual(0, client.deleted)

    def test_empower_4xx_is_confirmed_but_5xx_is_ambiguous(self) -> None:
        transaction = CsvTransaction(
            row_number=2,
            transaction_date=dt.date(2026, 8, 25),
            merchant="Response classification",
            bilt_category="Groceries",
            amount=Decimal("1.00"),
            currency="USD",
            status="SETTLED",
            transaction_type="PURCHASE",
            subtype="",
            empower_category=EmpowerCategory(1, "Groceries", "Expense", False),
        )

        for status_code, expected_type in [(400, EmpowerConfirmedFailure), (500, EmpowerError)]:
            with self.subTest(status_code=status_code):
                client = EmpowerClient("fake-session", "fake-csrf")
                client.session = RecordingSession(status_code)  # type: ignore[assignment]
                with self.assertRaises(expected_type) as raised:
                    client.create_transaction("account-1", transaction)
                self.assertIs(type(raised.exception), expected_type)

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
                state_dir=Path(temporary_directory) / "state",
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
                card_id="card-1",
                created_at="2026-08-25T12:00:00Z",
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
                card_id="card-1",
                created_at="2026-08-25T13:00:00Z",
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
                state_dir=Path(temporary_directory) / "state",
            )

        self.assertEqual(0, exit_code)
        self.assertEqual(["-12.34", "5.67"], client.session.amounts)
        self.assertIn("Card Payment", output.getvalue())
        self.assertIn("type 'PAYMENT' is not PURCHASE or REFUND", output.getvalue())
        self.assertIn("update the Bilt 2.0 manual liability balance", output.getvalue())

    def test_dry_run_previews_exported_rows_without_writes(self) -> None:
        with TemporaryDirectory() as temporary_directory:
            state_dir = Path(temporary_directory) / "state"
            csv_path = Path(temporary_directory) / "transactions.csv"
            with csv_path.open("w", encoding="utf-8", newline="") as file_handle:
                writer = csv.DictWriter(
                    file_handle,
                    fieldnames=[
                        "cardId",
                        "status",
                        "type",
                        "amount",
                        "currency",
                        "createdAt",
                        "merchant",
                        "category",
                    ],
                )
                writer.writeheader()
                writer.writerow(
                    {
                        "cardId": "card-1",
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
                        "cardId": "card-1",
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

            with patch("builtins.input", return_value="s"), redirect_stdout(output):
                exit_code = run_workflow(
                    read_transactions(csv_path),
                    state_dir / "category_mappings.json",
                    client,
                    dry_run=True,
                    state_dir=state_dir,
                )

            self.assertEqual(0, exit_code)
            self.assertIn("Batch review:", output.getvalue())
            self.assertIn("Neighborhood Market", output.getvalue())
            self.assertIn("Dry run: no transactions uploaded.", output.getvalue())
            self.assertIn("Eligible candidates:  1 | total 12.34", output.getvalue())
            self.assertIn("Skipped:              1 | total 5.67", output.getvalue())
            self.assertIn("Not attempted: 1", output.getvalue())
            self.assertIn("Skipped:  1", output.getvalue())
            self.assertEqual(0, client.created)
            self.assertEqual(0, client.deleted)
            self.assertEqual(0, client.categories_created)
            self.assertFalse(state_dir.exists())

    def test_partial_failure_is_restartable_without_duplicate_uploads(self) -> None:
        transactions = [
            CsvTransaction(
                row_number=2,
                transaction_date=dt.date(2026, 8, 25),
                merchant="First",
                bilt_category="Groceries",
                amount=Decimal("12.34"),
                currency="USD",
                status="SETTLED",
                transaction_type="PURCHASE",
                subtype="",
                card_id="card-1",
                created_at="2026-08-25T12:00:00Z",
            ),
            CsvTransaction(
                row_number=3,
                transaction_date=dt.date(2026, 8, 25),
                merchant="Second",
                bilt_category="Groceries",
                amount=Decimal("5.67"),
                currency="USD",
                status="SETTLED",
                transaction_type="PURCHASE",
                subtype="",
                card_id="card-1",
                created_at="2026-08-25T13:00:00Z",
            ),
        ]

        with TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            mapping_file = root / "category_mappings.json"
            state_dir = root / "state"

            first_client = FakeEmpowerClient({"Second"})
            with patch("builtins.input", return_value="a"):
                self.assertEqual(
                    1,
                    run_workflow(
                        transactions,
                        mapping_file,
                        first_client,
                        state_dir=state_dir,
                    ),
                )
            self.assertEqual(["-12.34"], first_client.session.amounts)

            journal = json.loads((state_dir / "upload_journal.json").read_text(encoding="utf-8"))
            entries_by_merchant = {
                entry["metadata"]["merchant"]: (identity, entry)
                for identity, entry in journal["entries"].items()
            }
            self.assertEqual("uploaded", entries_by_merchant["First"][1]["state"])
            failed_identity = entries_by_merchant["Second"][0]
            self.assertTrue(failed_identity.startswith("fallback:v1:"))
            self.assertEqual("failed", entries_by_merchant["Second"][1]["state"])

            before_dry_run = (state_dir / "upload_journal.json").read_bytes()
            dry_run_client = FakeEmpowerClient()
            with redirect_stdout(io.StringIO()):
                self.assertEqual(
                    0,
                    run_workflow(
                        transactions,
                        mapping_file,
                        dry_run_client,
                        state_dir=state_dir,
                        retry_failed=True,
                        dry_run=True,
                    ),
                )
            self.assertEqual(0, dry_run_client.created)
            self.assertEqual(before_dry_run, (state_dir / "upload_journal.json").read_bytes())

            second_client = FakeEmpowerClient()
            with patch("builtins.input", return_value="a"):
                self.assertEqual(
                    0,
                    run_workflow(
                        transactions,
                        mapping_file,
                        second_client,
                        state_dir=state_dir,
                        retry_failed=True,
                    ),
                )
            self.assertEqual(["-5.67"], second_client.session.amounts)

            journal = json.loads((state_dir / "upload_journal.json").read_text(encoding="utf-8"))
            self.assertEqual("uploaded", journal["entries"][failed_identity]["state"])
            self.assertEqual(
                ["pending", "failed", "pending", "uploaded"],
                [item["state"] for item in journal["entries"][failed_identity]["transitions"]],
            )

    def test_ambiguous_response_stops_and_reports_unattempted_rows(self) -> None:
        transactions = [
            CsvTransaction(
                row_number=row,
                transaction_date=dt.date(2026, 8, 25),
                merchant=merchant,
                bilt_category="Groceries",
                amount=Decimal("1.00"),
                currency="USD",
                status="SETTLED",
                transaction_type="PURCHASE",
                subtype="",
                card_id="card-1",
                created_at=f"2026-08-25T{row:02}:00:00Z",
            )
            for row, merchant in ((2, "Ambiguous"), (3, "Not attempted"))
        ]
        client = FakeEmpowerClient(ambiguous_merchants={"Ambiguous"})
        output = io.StringIO()

        with (
            TemporaryDirectory() as temporary_directory,
            patch("builtins.input", return_value="a"),
            redirect_stdout(output),
        ):
            state_dir = Path(temporary_directory) / "state"
            self.assertEqual(
                1,
                run_workflow(
                    transactions,
                    Path(temporary_directory) / "category_mappings.json",
                    client,
                    state_dir=state_dir,
                ),
            )

            journal = json.loads((state_dir / "upload_journal.json").read_text(encoding="utf-8"))
            entry = next(iter(journal["entries"].values()))
            self.assertEqual("pending", entry["state"])
            self.assertEqual(["pending"], [item["state"] for item in entry["transitions"]])
        self.assertEqual(0, client.created)
        self.assertIn("Ambiguous:     1", output.getvalue())
        self.assertIn("Not attempted: 1", output.getvalue())
        self.assertNotIn("update the Bilt 2.0 manual liability balance", output.getvalue())

    def test_pending_identity_stops_before_empower_calls(self) -> None:
        transaction = CsvTransaction(
            row_number=2,
            transaction_date=dt.date(2026, 8, 25),
            merchant="Pending retry",
            bilt_category="Groceries",
            amount=Decimal("1.00"),
            currency="USD",
            status="SETTLED",
            transaction_type="PURCHASE",
            subtype="",
            card_id="card-1",
            created_at="2026-08-25T12:00:00Z",
        )
        client = FakeEmpowerClient()

        with TemporaryDirectory() as temporary_directory:
            state_dir = Path(temporary_directory) / "state"
            state_dir.mkdir()
            (state_dir / "state.json").write_text('{"version": 1}', encoding="utf-8")
            identity = "fallback:v1:2e20a59c4a26087dbea209c6638f1dced0802f8969fc7e9fd5694ca60d4d06e3"
            (state_dir / "upload_journal.json").write_text(
                json.dumps(
                    {
                        "version": 1,
                        "entries": {
                            identity: {
                                "identity": identity,
                                "metadata": {
                                    "card_id": "card-1",
                                    "created_at": "2026-08-25T12:00:00Z",
                                    "merchant": "Pending retry",
                                    "amount": "1",
                                    "currency": "USD",
                                    "type": "PURCHASE",
                                },
                                "state": "pending",
                                "transitions": [{"state": "pending", "at": "2026-08-25T12:00:00+00:00"}],
                            }
                        },
                    }
                ),
                encoding="utf-8",
            )

            output = io.StringIO()
            with redirect_stdout(output), self.assertRaisesRegex(EmpowerError, "ambiguous pending"):
                run_workflow(
                    [transaction],
                    Path(temporary_directory) / "category_mappings.json",
                    client,
                    state_dir=state_dir,
                )

        self.assertEqual(0, client.account_calls)
        self.assertEqual(0, client.category_calls)
        self.assertEqual(0, client.created)
        self.assertIn("Upload summary:", output.getvalue())
        self.assertIn("Ambiguous:     1", output.getvalue())

    def test_invalid_established_state_fails_closed(self) -> None:
        transaction = CsvTransaction(
            row_number=2,
            transaction_date=dt.date(2026, 8, 25),
            merchant="State check",
            bilt_category="Groceries",
            amount=Decimal("1.00"),
            currency="USD",
            status="SETTLED",
            transaction_type="PURCHASE",
            subtype="",
            card_id="card-1",
            created_at="2026-08-25T12:00:00Z",
        )

        cases = {
            "missing required": ({"version": 1}, None),
            "malformed": ({"version": 1}, "{"),
            "duplicate keys": (
                {"version": 1},
                '{"version":1,"entries":{"conflict":{}},"entries":{}}',
            ),
            "unknown version": ({"version": 1}, {"version": 2, "entries": {}}),
            "conflicting": (
                {"version": 1},
                {
                    "version": 1,
                    "entries": {
                        "fallback:v1:wrong": {
                            "identity": "fallback:v1:different",
                            "metadata": {},
                            "state": "pending",
                            "transitions": [{"state": "pending", "at": "2026-08-25T12:00:00+00:00"}],
                        }
                    },
                },
            ),
            "invalid transition": (
                {"version": 1},
                {
                    "version": 1,
                    "entries": {
                        "bilt:bad": {
                            "identity": "bilt:bad",
                            "metadata": {},
                            "state": "uploaded",
                            "transitions": [{"state": "uploaded", "at": "2026-08-25T12:00:00+00:00"}],
                        }
                    },
                },
            ),
        }

        with TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            for name, (metadata, journal) in cases.items():
                with self.subTest(name=name):
                    state_dir = root / name
                    state_dir.mkdir()
                    (state_dir / "state.json").write_text(json.dumps(metadata), encoding="utf-8")
                    if isinstance(journal, str):
                        (state_dir / "upload_journal.json").write_text(journal, encoding="utf-8")
                    elif journal is not None:
                        (state_dir / "upload_journal.json").write_text(json.dumps(journal), encoding="utf-8")

                    with self.assertRaises(EmpowerError):
                        run_workflow(
                            [transaction],
                            root / "category_mappings.json",
                            FakeEmpowerClient(),
                            state_dir=state_dir,
                        )


if __name__ == "__main__":
    unittest.main()
