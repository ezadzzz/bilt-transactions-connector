#!/usr/bin/env python3
"""Upload exported Bilt transactions into Empower."""

from __future__ import annotations

import argparse
import csv
import logging
from decimal import Decimal
from difflib import get_close_matches
from pathlib import Path
from typing import Any, Callable

from .auth import ensure_empower_auth
from .client import EmpowerClient
from .upload_journal import classify_journal, load_journal, pending_identities, record_transition
from utils.helpers import (
    ask_non_empty,
    format_decimal,
    load_mapping_file,
    normalize_text,
    parse_created_at,
    parse_decimal,
    save_json_file,
)
from utils.errors import EmpowerConfirmedFailure, EmpowerError, EmpowerLoginError
from utils.protected_state import application_dir
from .models import CsvTransaction, EmpowerAccount, EmpowerCategory

DEFAULT_TIMEOUT_SECONDS = 30
DEFAULT_MAPPING_FILE = application_dir() / "category_mappings.json"
LOG_FORMAT = "[%(levelname)s] %(message)s"

logger = logging.getLogger(__name__)
RejectedTransaction = tuple[CsvTransaction, str]


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Upload Bilt transactions CSV rows into Empower.")
    parser.add_argument("csv_path", help="Path to a Bilt-exported CSV file.")
    parser.add_argument(
        "--force-login",
        action="store_true",
        help="Ignore the cached session and re-authenticate.",
    )
    parser.add_argument(
        "--mapping-file",
        default=str(DEFAULT_MAPPING_FILE),
        help=f"Path to the local Bilt-to-Empower category mapping file (default: {DEFAULT_MAPPING_FILE}).",
    )
    parser.add_argument(
        "--timeout",
        type=int,
        default=DEFAULT_TIMEOUT_SECONDS,
        help=f"HTTP timeout in seconds (default: {DEFAULT_TIMEOUT_SECONDS}).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview the complete batch without creating Empower transactions or saving state.",
    )
    parser.add_argument(
        "--retry-failed",
        action="store_true",
        help="Explicitly retry identities whose previous Empower request was confirmed failed.",
    )
    return parser.parse_args()


def read_transactions(csv_path: Path) -> list[CsvTransaction]:
    required_columns = {"cardId", "amount", "createdAt", "merchant", "category", "currency", "status", "type"}
    try:
        with csv_path.open("r", encoding="utf-8", newline="") as file_handle:
            reader = csv.DictReader(file_handle)
            fieldnames = set(reader.fieldnames or [])
            missing = sorted(required_columns - fieldnames)
            if missing:
                raise EmpowerError(
                    f"CSV is missing required columns: {', '.join(missing)}"
                )

            rows: list[CsvTransaction] = []
            for index, row in enumerate(reader, start=2):
                if row is None:
                    continue
                created_at = row.get("createdAt") or ""
                rows.append(
                    CsvTransaction(
                        row_number=index,
                        transaction_date=parse_created_at(created_at),
                        merchant=row.get("merchant") or "",
                        bilt_category=(row.get("category") or "UNCATEGORIZED").strip() or "UNCATEGORIZED",
                        amount=parse_decimal(row.get("amount", ""), field_name="amount"),
                        currency=(row.get("currency") or "").strip(),
                        status=(row.get("status") or "").strip(),
                        transaction_type=(row.get("type") or "").strip(),
                        subtype=(row.get("subtype") or "").strip(),
                        card_id=(row.get("cardId") or "").strip(),
                        created_at=created_at,
                    )
                )
    except OSError as exc:
        raise EmpowerError(f"Could not read CSV file {csv_path}: {exc}") from exc

    if not rows:
        raise EmpowerError("The CSV file does not contain any transaction rows.")
    return rows


def classify_transactions(
    transactions: list[CsvTransaction],
) -> tuple[list[CsvTransaction], list[RejectedTransaction]]:
    eligible: list[CsvTransaction] = []
    rejected: list[RejectedTransaction] = []
    for transaction in transactions:
        status = transaction.status.strip()
        transaction_type = transaction.transaction_type.strip()
        currency = transaction.currency.strip()
        if not status:
            reason = "status is missing"
        elif status != "SETTLED":
            reason = f"status {status!r} is not SETTLED"
        elif not transaction_type:
            reason = "type is missing"
        elif transaction_type not in {"PURCHASE", "REFUND"}:
            reason = f"type {transaction_type!r} is not PURCHASE or REFUND"
        elif not currency:
            reason = "currency is missing"
        elif currency != "USD":
            reason = f"currency {currency!r} is not USD"
        else:
            eligible.append(transaction)
            continue
        rejected.append((transaction, reason))
    return eligible, rejected


def build_category_indexes(categories: list[EmpowerCategory]) -> tuple[dict[int, EmpowerCategory], dict[str, list[EmpowerCategory]]]:
    by_id = {category.category_id: category for category in categories}
    by_normalized_name: dict[str, list[EmpowerCategory]] = {}
    for category in categories:
        by_normalized_name.setdefault(normalize_text(category.name), []).append(category)
    return by_id, by_normalized_name


def match_exact_category(bilt_category: str, categories: list[EmpowerCategory]) -> EmpowerCategory | None:
    category_lower = bilt_category.casefold()
    for category in categories:
        if category.name.casefold() == category_lower:
            return category
    return None


def match_normalized_category(
    bilt_category: str,
    by_normalized_name: dict[str, list[EmpowerCategory]],
) -> EmpowerCategory | None:
    matches = by_normalized_name.get(normalize_text(bilt_category), [])
    if len(matches) == 1:
        return matches[0]
    return None


def find_mapping_category(
    bilt_category: str,
    mapping_store: dict[str, dict[str, Any]],
    categories: list[EmpowerCategory],
    category_by_id: dict[int, EmpowerCategory],
) -> EmpowerCategory | None:
    entry = mapping_store.get(bilt_category)
    if entry is None:
        normalized = normalize_text(bilt_category)
        for key, value in mapping_store.items():
            if normalize_text(key) == normalized:
                entry = value
                break

    if not isinstance(entry, dict):
        return None

    category_id = entry.get("empower_category_id")
    if isinstance(category_id, int) and category_id in category_by_id:
        return category_by_id[category_id]

    category_name = entry.get("empower_category_name")
    if isinstance(category_name, str):
        category_lower = category_name.casefold()
        for category in categories:
            if category.name.casefold() == category_lower:
                return category

    return None


def collect_fuzzy_suggestions(bilt_category: str, categories: list[EmpowerCategory], limit: int = 5) -> list[EmpowerCategory]:
    names = [category.name for category in categories]
    suggestion_names = get_close_matches(bilt_category, names, n=limit, cutoff=0.35)
    suggestions: list[EmpowerCategory] = []
    for name in suggestion_names:
        for category in categories:
            if category.name == name:
                suggestions.append(category)
                break
    return suggestions


def preview_categories(categories: list[EmpowerCategory], query: str | None = None, limit: int = 10) -> list[EmpowerCategory]:
    ordered = sorted(categories, key=lambda item: item.name.casefold())
    if query:
        normalized_query = normalize_text(query)
        filtered = [
            category
            for category in ordered
            if normalized_query in normalize_text(category.name)
        ]
        return filtered[:limit]
    return ordered[:limit]


def choose_existing_category(categories: list[EmpowerCategory], initial_query: str) -> EmpowerCategory:
    query = initial_query
    while True:
        matches = preview_categories(categories, query=query)
        if not matches:
            logger.warning("No categories matched that search. Try another term.")
        else:
            print("\nMatching Empower categories:")
            for index, category in enumerate(matches, start=1):
                print(f"  {index}. {category.name} [{category.category_type}] (id={category.category_id})")

        raw = input(
            "Choose a category number, type a new search term, 'list' for the first categories, or 'cancel': "
        ).strip()
        if raw.lower() == "cancel":
            raise EmpowerError("Category selection cancelled.")
        if raw.lower() == "list":
            query = ""
            continue
        if raw.isdigit() and matches:
            selection = int(raw) - 1
            if 0 <= selection < len(matches):
                return matches[selection]
            logger.warning("Choice out of range.")
            continue
        if raw:
            query = raw
            continue
        logger.warning("Please choose a category number or enter a search term.")


def prompt_resolution_action(
    transaction: CsvTransaction,
    suggestions: list[EmpowerCategory],
    *,
    allow_create: bool = True,
) -> str:
    print(
        "\nUnmatched category for row "
        f"{transaction.row_number}: {transaction.merchant} | amount {format_decimal(transaction.amount)} "
        f"| Bilt category '{transaction.bilt_category}'"
    )
    if suggestions:
        print("Suggested Empower categories:")
        for index, category in enumerate(suggestions, start=1):
            print(f"  {index}. {category.name} [{category.category_type}] (id={category.category_id})")
    options = "[m]ap existing category, [s]kip transaction"
    if allow_create:
        options = "[m]ap existing category, [c]reate new category, [s]kip transaction"
    print(f"Options: {options}")

    while True:
        choices = {"m", "s"} | ({"c"} if allow_create else set())
        choice = input(f"Choose an option ({'/'.join(sorted(choices))}): ").strip().lower()
        if choice in choices:
            return choice
        logger.warning("Please enter one of: %s.", ", ".join(sorted(choices)))


def create_new_category_flow(client: EmpowerClient, categories: list[EmpowerCategory]) -> EmpowerCategory:
    while True:
        name = ask_non_empty("New Empower category name")
        if input(f"Create Empower category '{name}' now? [y/N]: ").strip().lower() != "y":
            raise EmpowerError("Category creation cancelled before confirmation.")
        try:
            category = client.add_category(name)
        except EmpowerError as exc:
            logger.warning("%s", exc)
            retry = input("Try a different category name? [y/N]: ").strip().lower()
            if retry != "y":
                raise
            continue
        categories.append(category)
        logger.info("Created Empower category '%s' with id %s.", category.name, category.category_id)
        return category


def assign_transaction_category(transaction: CsvTransaction, category: EmpowerCategory) -> None:
    transaction.empower_category = category
    transaction.skipped = False


def skip_transaction(transaction: CsvTransaction) -> None:
    transaction.empower_category = None
    transaction.skipped = True


def remember_mapping(
    mapping_store: dict[str, dict[str, Any]],
    bilt_category: str,
    category: EmpowerCategory,
) -> None:
    mapping_store[bilt_category] = {
        "empower_category_id": category.category_id,
        "empower_category_name": category.name,
        "empower_category_type": category.category_type,
    }


def apply_resolution_action(
    transaction: CsvTransaction,
    client: EmpowerClient,
    categories: list[EmpowerCategory],
    suggestions: list[EmpowerCategory],
    *,
    save_mapping: bool,
    mapping_store: dict[str, dict[str, Any]] | None,
    allow_create: bool = True,
) -> bool:
    while True:
        action = prompt_resolution_action(transaction, suggestions, allow_create=allow_create)
        if action == "m":
            try:
                chosen_category = choose_existing_category(categories, transaction.bilt_category)
            except EmpowerError as exc:
                logger.warning("%s", exc)
                continue
            assign_transaction_category(transaction, chosen_category)
            if save_mapping and mapping_store is not None:
                remember_mapping(mapping_store, transaction.bilt_category, chosen_category)
                logger.info(
                    "Saved mapping for Bilt category '%s' -> '%s'.",
                    transaction.bilt_category,
                    chosen_category.name,
                )
            else:
                logger.info(
                    "Updated row %s to Empower category '%s'.",
                    transaction.row_number,
                    chosen_category.name,
                )
            return False

        if action == "c":
            try:
                chosen_category = create_new_category_flow(client, categories)
            except EmpowerError as exc:
                logger.warning("%s", exc)
                continue
            assign_transaction_category(transaction, chosen_category)
            if save_mapping and mapping_store is not None:
                remember_mapping(mapping_store, transaction.bilt_category, chosen_category)
                logger.info(
                    "Saved mapping for Bilt category '%s' -> '%s'.",
                    transaction.bilt_category,
                    chosen_category.name,
                )
            else:
                logger.info(
                    "Updated row %s to new Empower category '%s'.",
                    transaction.row_number,
                    chosen_category.name,
                )
            return True

        skip_transaction(transaction)
        if save_mapping:
            logger.info("Skipping row %s.", transaction.row_number)
        else:
            logger.info("Row %s will be skipped from upload.", transaction.row_number)
        return False


def resolve_categories(
    transactions: list[CsvTransaction],
    client: EmpowerClient,
    categories: list[EmpowerCategory],
    mapping_store: dict[str, dict[str, Any]],
    *,
    allow_create: bool = True,
) -> None:
    category_by_id, by_normalized_name = build_category_indexes(categories)

    for transaction in transactions:
        mapped_category = find_mapping_category(
            transaction.bilt_category,
            mapping_store,
            categories,
            category_by_id,
        )
        if mapped_category is not None:
            assign_transaction_category(transaction, mapped_category)
            logger.info(
                "Used saved mapping for Bilt category '%s' -> '%s'.",
                transaction.bilt_category,
                mapped_category.name,
            )
            continue

        exact_match = match_exact_category(transaction.bilt_category, categories)
        if exact_match is not None:
            assign_transaction_category(transaction, exact_match)
            continue

        normalized_match = match_normalized_category(transaction.bilt_category, by_normalized_name)
        if normalized_match is not None:
            assign_transaction_category(transaction, normalized_match)
            continue

        suggestions = collect_fuzzy_suggestions(transaction.bilt_category, categories)
        created_category = apply_resolution_action(
            transaction,
            client,
            categories,
            suggestions,
            save_mapping=True,
            mapping_store=mapping_store,
            allow_create=allow_create,
        )
        if created_category:
            category_by_id, by_normalized_name = build_category_indexes(categories)


def print_review(transactions: list[CsvTransaction]) -> list[CsvTransaction]:
    included = [transaction for transaction in transactions if not transaction.skipped]
    skipped = [transaction for transaction in transactions if transaction.skipped]

    if not included:
        print("\nBatch review:\n  No transactions are available to upload after category resolution.")
        return []

    print("\nBatch review:")
    header = (
        f"{'No.':<4} {'Row':<4} {'Date':<10} {'Amount':>10} {'Bilt Category':<20} "
        f"{'Empower Category':<24} Merchant"
    )
    print(header)
    print("-" * len(header))
    for index, transaction in enumerate(included, start=1):
        merchant = transaction.merchant
        if len(merchant) > 40:
            merchant = f"{merchant[:37]}..."
        bilt_category = transaction.bilt_category[:20]
        empower_category = transaction.empower_category.name[:24] if transaction.empower_category else ""
        print(
            f"{index:<4} {transaction.row_number:<4} {transaction.transaction_date.isoformat():<10} "
            f"{format_decimal(transaction.amount):>10} {bilt_category:<20} {empower_category:<24} {merchant}"
        )

    logger.info(
        "Review contains %s upload candidates and %s skipped transactions.",
        len(included),
        len(skipped),
    )
    return included


def review_and_confirm(
    transactions: list[CsvTransaction],
    client: EmpowerClient,
    categories: list[EmpowerCategory],
    print_preview: Callable[[], None],
) -> list[CsvTransaction]:
    while True:
        print_preview()
        included = print_review(transactions)
        if not included:
            return []
        print("Options: [a]ccept batch, [e]dit one transaction, [q]uit without uploading")
        choice = input("Choose an option (a/e/q): ").strip().lower()
        if choice == "a":
            return included
        if choice == "q":
            raise EmpowerError("Upload cancelled before confirmation.")
        if choice != "e":
            logger.warning("Please enter 'a', 'e', or 'q'.")
            continue

        raw = input("Enter the review number of the transaction to edit: ").strip()
        if not raw.isdigit():
            logger.warning("Please enter a numeric review number.")
            continue
        selection = int(raw) - 1
        if not (0 <= selection < len(included)):
            logger.warning("Review number out of range.")
            continue

        transaction = included[selection]
        suggestions = collect_fuzzy_suggestions(transaction.bilt_category, categories)
        apply_resolution_action(
            transaction,
            client,
            categories,
            suggestions,
            save_mapping=False,
            mapping_store=None,
            allow_create=True,
        )


def upload_transactions(
    client: EmpowerClient,
    account: EmpowerAccount,
    transactions: list[CsvTransaction],
    state_dir: Path,
    journal: dict[str, Any],
) -> tuple[
    list[dict[str, Any]],
    list[tuple[CsvTransaction, str]],
    list[tuple[CsvTransaction, str]],
    list[CsvTransaction],
]:
    successes: list[dict[str, Any]] = []
    failures: list[tuple[CsvTransaction, str]] = []
    ambiguous: list[tuple[CsvTransaction, str]] = []
    unattempted: list[CsvTransaction] = []
    for index, transaction in enumerate(transactions):
        record_transition(state_dir, journal, transaction, "pending")
        try:
            response = client.create_transaction(account.account_id, transaction)
        except EmpowerConfirmedFailure as exc:
            record_transition(state_dir, journal, transaction, "failed")
            failures.append((transaction, str(exc)))
            continue
        except EmpowerError as exc:
            ambiguous.append((transaction, str(exc)))
            unattempted = transactions[index + 1 :]
            break
        record_transition(state_dir, journal, transaction, "uploaded")
        successes.append(response)
    return successes, failures, ambiguous, unattempted


def print_summary(
    uploaded: list[dict[str, Any]],
    failed: list[tuple[CsvTransaction, str]],
    skipped: list[CsvTransaction],
    rejected: list[RejectedTransaction],
    *,
    duplicate_count: int = 0,
    retryable_count: int = 0,
    ambiguous: list[tuple[CsvTransaction, str]] | None = None,
    unattempted: list[CsvTransaction] | None = None,
) -> None:
    ambiguous = ambiguous or []
    unattempted = unattempted or []
    print("\nUpload summary:")
    print(f"  Uploaded: {len(uploaded)}")
    print(f"  Failed:   {len(failed)}")
    print(f"  Ambiguous:     {len(ambiguous)}")
    print(f"  Not attempted: {len(unattempted)}")
    print(f"  Skipped:  {len(skipped)}")
    print(f"  Rejected: {len(rejected)}")
    print(f"  Duplicate: {duplicate_count}")
    print(f"  Retryable failures: {retryable_count}")

    if failed:
        print("\nFailures:")
        for transaction, message in failed:
            print(
                f"  Row {transaction.row_number} | {transaction.merchant} | "
                f"{format_decimal(transaction.amount)} | {message}"
            )
    if ambiguous:
        print("\nAmbiguous outcomes:")
        for transaction, message in ambiguous:
            print(
                f"  Row {transaction.row_number} | {transaction.merchant} | "
                f"{format_decimal(transaction.amount)} | {message}"
            )


def print_rejections(rejected: list[RejectedTransaction]) -> None:
    if not rejected:
        return
    print(f"\nRejected transactions ({len(rejected)}):")
    by_reason: dict[str, list[CsvTransaction]] = {}
    for transaction, reason in rejected:
        by_reason.setdefault(reason, []).append(transaction)
    for reason, transactions in by_reason.items():
        total = sum((transaction.amount for transaction in transactions), Decimal())
        print(f"  {reason}: {len(transactions)} | total {format_decimal(total)}")
        for transaction in transactions:
            print(
                f"    Row {transaction.row_number} | {transaction.merchant} | "
                f"{format_decimal(transaction.amount)}"
            )


def print_classification(
    candidates: list[CsvTransaction],
    rejected: list[RejectedTransaction],
    duplicates: list[CsvTransaction],
    ambiguous: list[CsvTransaction],
    retryable: list[CsvTransaction],
    skipped: list[CsvTransaction] | None = None,
) -> None:
    skipped = skipped or []

    def total(transactions: list[CsvTransaction]) -> str:
        return format_decimal(sum((transaction.amount for transaction in transactions), Decimal()))

    print("\nBatch classification:")
    print(f"  Eligible candidates:  {len(candidates)} | total {total(candidates)}")
    print(f"  Rejected:             {len(rejected)} | total {total([item[0] for item in rejected])}")
    print(f"  Uploaded duplicates:  {len(duplicates)} | total {total(duplicates)}")
    print(f"  Ambiguous pending:    {len(ambiguous)} | total {total(ambiguous)}")
    print(f"  Retryable failures:   {len(retryable)} | total {total(retryable)}")
    print(f"  Skipped:              {len(skipped)} | total {total(skipped)}")
    print_rejections(rejected)


def run_workflow(
    transactions: list[CsvTransaction],
    mapping_file: Path,
    client: EmpowerClient,
    *,
    dry_run: bool = False,
    state_dir: Path | None = None,
    retry_failed: bool = False,
    journal: dict[str, Any] | None = None,
) -> int:
    transactions, rejected = classify_transactions(transactions)
    if not transactions:
        print_classification([], rejected, [], [], [])
        print("\nNo eligible transactions.")
        if dry_run:
            print("\nDry run: no transactions uploaded.")
        print_summary([], [], [], rejected)
        return 0

    journal_dir = state_dir or application_dir()
    journal = journal if journal is not None else load_journal(journal_dir)
    classified_transactions = transactions
    candidates, duplicates, retryable, ambiguous = classify_journal(transactions, journal)
    selected_object_ids = {id(transaction) for transaction in candidates}
    if retry_failed:
        selected_object_ids.update(id(transaction) for transaction in retryable)
    transactions = [
        transaction
        for transaction in classified_transactions
        if id(transaction) in selected_object_ids
    ]
    pending = pending_identities(journal)
    if pending:
        print_classification(candidates, rejected, duplicates, ambiguous, retryable)
        print("\nAmbiguous pending identities:")
        for identity in pending:
            print(f"  {identity}")
        print_summary(
            [],
            [],
            [],
            rejected,
            duplicate_count=len(duplicates),
            retryable_count=0 if retry_failed else len(retryable),
            ambiguous=[(transaction, "pending journal state") for transaction in ambiguous],
            unattempted=transactions,
        )
        raise EmpowerError(
            "Journal contains an ambiguous pending upload; reconcile it before starting new writes: "
            + ", ".join(pending)
        )
    if not transactions:
        print_classification(candidates, rejected, duplicates, [], retryable)
        print("\nNo new transactions available to upload.")
        if dry_run:
            print("\nDry run: no transactions uploaded.")
        print_summary(
            [],
            [],
            [],
            rejected,
            duplicate_count=len(duplicates),
            retryable_count=len(retryable),
        )
        return 0

    mapping_store = load_mapping_file(mapping_file)

    logger.info("Fetching Empower accounts.")
    accounts = client.get_accounts()
    matching_accounts = [account for account in accounts if account.name == "Bilt 2.0"]
    if len(matching_accounts) != 1:
        raise EmpowerError(
            f"Expected exactly one Empower account named 'Bilt 2.0'; found {len(matching_accounts)}."
        )
    account = matching_accounts[0]

    logger.info("Fetching Empower categories.")
    categories = client.get_categories()
    candidate_ids = {id(transaction) for transaction in candidates}

    def print_current_classification() -> None:
        skipped = [transaction for transaction in transactions if transaction.skipped]
        preview_candidates = [
            transaction
            for transaction in transactions
            if not transaction.skipped and id(transaction) in candidate_ids
        ]
        preview_retryable = [
            transaction
            for transaction in retryable
            if not retry_failed or not transaction.skipped
        ]
        print_classification(
            preview_candidates,
            rejected,
            duplicates,
            [],
            preview_retryable,
            skipped,
        )

    if not dry_run:
        print_current_classification()
    resolve_categories(
        transactions,
        client,
        categories,
        mapping_store,
        allow_create=not dry_run,
    )

    if dry_run:
        print_current_classification()
        skipped_transactions = [transaction for transaction in transactions if transaction.skipped]
        reviewed_transactions = print_review(transactions)
        print("\nDry run: no transactions uploaded.")
        print_summary(
            [],
            [],
            skipped_transactions,
            rejected,
            duplicate_count=len(duplicates),
            retryable_count=0 if retry_failed else len(retryable),
            unattempted=reviewed_transactions,
        )
        return 0

    confirmed_transactions = review_and_confirm(
        transactions,
        client,
        categories,
        print_current_classification,
    )
    skipped_transactions = [transaction for transaction in transactions if transaction.skipped]
    if not confirmed_transactions:
        print_summary(
            [],
            [],
            skipped_transactions,
            rejected,
            duplicate_count=len(duplicates),
            retryable_count=0 if retry_failed else len(retryable),
        )
        return 0
    logger.info("Uploading %s transactions to %s.", len(confirmed_transactions), account.name)
    uploaded, failed, ambiguous_uploads, unattempted = upload_transactions(
        client,
        account,
        confirmed_transactions,
        journal_dir,
        journal,
    )
    save_json_file(mapping_file, mapping_store)
    logger.info("Saved category mappings to %s.", mapping_file)
    print_summary(
        uploaded,
        failed,
        skipped_transactions,
        rejected,
        duplicate_count=len(duplicates),
        retryable_count=0 if retry_failed else len(retryable),
        ambiguous=ambiguous_uploads,
        unattempted=unattempted,
    )
    if uploaded:
        print("\nReminder: update the Bilt 2.0 manual liability balance separately in Empower.")
    return 0 if not failed and not ambiguous_uploads else 1


def main() -> int:
    logging.basicConfig(level=logging.INFO, format=LOG_FORMAT)

    args = parse_args()
    csv_path = Path(args.csv_path)
    if not csv_path.exists():
        raise EmpowerError(f"CSV file does not exist: {csv_path}")
    if args.timeout <= 0:
        raise EmpowerError("--timeout must be greater than 0.")

    journal_dir = application_dir()
    journal = load_journal(journal_dir)
    csrf, jsessionid, extra_cookies = ensure_empower_auth(force=args.force_login)
    transactions = read_transactions(csv_path)
    client = EmpowerClient(jsessionid=jsessionid, csrf=csrf, timeout=args.timeout, extra_cookies=extra_cookies)
    mapping_file = Path(args.mapping_file)
    return run_workflow(
        transactions,
        mapping_file,
        client,
        dry_run=args.dry_run,
        retry_failed=args.retry_failed,
        state_dir=journal_dir,
        journal=journal,
    )


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        logger.error("Interrupted by user.")
        raise SystemExit(130)
    except EmpowerLoginError as exc:
        logger.error("Login failed: %s", exc)
        raise SystemExit(1)
    except EmpowerError as exc:
        logger.error("%s", exc)
        raise SystemExit(1)
