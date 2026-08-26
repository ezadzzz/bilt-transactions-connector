# Bilt Transaction Connector

The Bilt platform has undergone plenty of changes after their shift to Bilt 2.0 which has brought on some pain points for their customers. One of which is the ability to connect with certain financial aggregators (e.g. Empower) to have a better picture of financial health. These scripts allow a user to download all their transactions (including spending category, which is still a missing feature) and upload them to financial aggregators missing connections with Plaid/biltrewards.

This repository contains three CLI entry points:

- `python -m bilt.retrieve_transactions`: export Bilt card transactions to CSV
- `python -m empower.upload_transactions`: upload eligible Bilt purchases and refunds into Empower
- `python -m empower.delete_transactions`: review and delete manual Empower transactions

Use module execution (`python -m ...`) from the repository root. That keeps imports consistent across the `bilt`, `empower`, and `utils` packages.

## Setup

1. Create and activate a Python virtual environment.
2. Install dependencies:

```bash
pip install -r requirements.txt
```

3. Run commands from the repository root:

```bash
cd /path/to/bilt-transactions
```

## Scripts

### Bilt Export

Run:

```bash
python -m bilt.retrieve_transactions
```

Help:

```bash
python -m bilt.retrieve_transactions --help
```

What it does:

1. Authenticates with Bilt using the cached JWT, then the cached refresh token, then SMS OTP if needed.
2. Fetches your Bilt wallet and shows a numbered card-selection menu.
3. Prompts for a start and end date unless both are supplied as flags.
4. Retrieves paginated transactions for the selected card.
5. Writes the result to CSV.

Common flags:

- `--output <path>`: write the CSV to a custom location
- `--start-date <YYYY-MM-DD>` and `--end-date <YYYY-MM-DD>`: supply a noninteractive date range
- `--page-size <n>`: override the Bilt transactions page size
- `--force-otp`: ignore the cache and force a new OTP login

Default output filename:

```text
%LOCALAPPDATA%\BiltEmpowerConnector\exports\transactions_<start-date>_<end-date>.csv
```

CSV columns:

- `cardId`
- `status`
- `type`
- `amount`
- `currency`
- `createdAt`
- `merchant`
- `category`

Until the exact native Bilt transaction identifier is confirmed from a redacted payload, the uploader derives a versioned identity from `cardId` and the transaction's original economic fields.

Protected-state behavior:

- Default protected cache: `%LOCALAPPDATA%\BiltEmpowerConnector\bilt_auth.bin`
- The refresh token and JWT are encrypted with Windows DPAPI for the current user; passwords and OTPs are never stored
- Legacy plaintext `bilt/.bilt_token_cache.json` files are refused and must be removed manually
- If a protected Bilt endpoint returns `401`, the exporter re-runs the auth chain and retries once

### Empower Upload

See [empower/README.md](./empower/README.md) for the full upload workflow.

Quick start:

```bash
python -m empower.upload_transactions transactions_2026-03-01_2026-03-31.csv
```

Before account or category lookup, the uploader accepts only rows whose trimmed values are exactly `SETTLED`, `PURCHASE` or `REFUND`, and `USD`. Every other row is excluded with one explicit reason in the preview summary.

Each sequential upload is journaled under `%LOCALAPPDATA%\BiltEmpowerConnector` before and after the Empower request. Uploaded identities are skipped on later overlapping runs, pending identities stop the run for reconciliation, and `--retry-failed` explicitly retries confirmed failures.

### Weekly Workflow

From PowerShell, run:

```powershell
.\run_weekly.ps1
```

The launcher exports activity from today through 29 days earlier, then runs the guarded uploader. The uploader still prints the complete classification and requires confirmation immediately before writes.

Preview the same workflow without Empower writes or journal transitions:

```powershell
.\run_weekly.ps1 -DryRun
```

Use an explicit calendar month for a later, approved backfill:

```powershell
.\run_weekly.ps1 -StartDate 2026-07-01 -EndDate 2026-07-31
```

Any exporter or uploader failure stops the launcher and is returned as a nonzero exit code. The launcher does not install dependencies or schedule itself.

### Live Smoke-Test Gate

Do not perform this procedure without separate explicit approval for credentials, MFA, and the live create/delete actions.

1. Run `.\run_weekly.ps1 -DryRun` and verify the preview reports no Empower creates or deletes.
2. Create a one-row test CSV under `%LOCALAPPDATA%\BiltEmpowerConnector\exports`, not in this repository. Include the required `cardId,status,type,amount,currency,createdAt,merchant,category` header and one row with a disposable card ID, current ISO timestamp, unique merchant such as `Bilt connector smoke test`, category, `SETTLED`, `PURCHASE`, `0.01`, and `USD`.
3. Run `python -m empower.upload_transactions <smoke-test-csv>` and accept only after the preview shows the exact `Bilt 2.0` account and one test row.
4. In Empower, visually verify the account, date, merchant, category, and `-0.01` amount.
5. Run `python -m empower.delete_transactions`, select only that manual test row, review it, and confirm deletion.
6. Visually verify the row is gone, then rerun `python -m empower.upload_transactions <smoke-test-csv> --dry-run` and verify it is classified as an uploaded duplicate with no write.

Historical backfill and the weekly routine remain gated until this smoke test passes.

### Empower Delete

See [empower/README.md](./empower/README.md) for the full delete workflow.

Quick start:

```bash
python -m empower.delete_transactions
```

## Notes

- Phone numbers for Bilt OTP must include country code, for example `+11234567890`
- The Bilt OTP step is manual: the script prompts you to enter the SMS code
