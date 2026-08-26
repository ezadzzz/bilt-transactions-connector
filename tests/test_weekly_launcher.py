from __future__ import annotations

import datetime as dt
import os
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory


ROOT = Path(__file__).resolve().parents[1]
LAUNCHER = ROOT / "run_weekly.ps1"


@unittest.skipUnless(sys.platform == "win32", "The weekly launcher is Windows-only")
class WeeklyLauncherTest(unittest.TestCase):
    def test_exporter_help_exposes_noninteractive_date_range(self) -> None:
        result = subprocess.run(
            [sys.executable, "-m", "bilt.retrieve_transactions", "--help"],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=False,
        )

        self.assertEqual(0, result.returncode, result.stderr)
        self.assertIn("--start-date START_DATE", result.stdout)
        self.assertIn("--end-date END_DATE", result.stdout)

    def run_launcher(
        self,
        temporary_directory: str,
        *arguments: str,
        fail_module: str = "",
        python_available: bool = True,
    ) -> tuple[subprocess.CompletedProcess[str], list[str]]:
        root = Path(temporary_directory)
        log_path = root / "calls.txt"
        fake_python = root / "python.cmd"
        if python_available:
            fake_python.write_text(
                "@echo %*>>\"%FAKE_PYTHON_LOG%\"\n"
                "@echo %*| findstr /C:\"%FAIL_MODULE%\" >nul\n"
                "@if not errorlevel 1 exit /b 9\n"
                "@exit /b 0\n",
                encoding="utf-8",
            )
        environment = os.environ.copy()
        environment.update(
            {
                "FAKE_PYTHON_LOG": str(log_path),
                "FAIL_MODULE": fail_module,
                "LOCALAPPDATA": str(root / "LocalAppData"),
                "PATH": f"{root}{os.pathsep}{environment['PATH']}" if python_available else str(root),
            }
        )
        result = subprocess.run(
            [
                "powershell.exe",
                "-NoProfile",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(LAUNCHER),
                *arguments,
            ],
            cwd=ROOT,
            env=environment,
            capture_output=True,
            text=True,
            check=False,
        )
        calls = log_path.read_text(encoding="utf-8").splitlines() if log_path.exists() else []
        return result, calls

    def test_dry_run_builds_rolling_range_without_live_writes(self) -> None:
        with TemporaryDirectory() as temporary_directory:
            result, calls = self.run_launcher(temporary_directory, "-DryRun")

            today = dt.date.today()
            start = today - dt.timedelta(days=29)
            export_path = (
                Path(temporary_directory)
                / "LocalAppData"
                / "BiltEmpowerConnector"
                / "exports"
                / f"transactions_{start.isoformat()}_{today.isoformat()}.csv"
            )
            self.assertEqual(0, result.returncode, result.stderr)
            self.assertEqual(
                [
                    f"-m bilt.retrieve_transactions --start-date {start} --end-date {today} --output {export_path}",
                    f"-m empower.upload_transactions {export_path} --dry-run",
                ],
                calls,
            )

    def test_explicit_backfill_range_and_export_failure_stop_the_run(self) -> None:
        with TemporaryDirectory() as temporary_directory:
            result, calls = self.run_launcher(
                temporary_directory,
                "-StartDate",
                "2026-07-01",
                "-EndDate",
                "2026-07-31",
                fail_module="bilt.retrieve_transactions",
            )

            self.assertEqual(9, result.returncode)
            self.assertEqual(1, len(calls))
            self.assertIn("--start-date 2026-07-01 --end-date 2026-07-31", calls[0])

    def test_uploader_failure_is_returned(self) -> None:
        with TemporaryDirectory() as temporary_directory:
            result, calls = self.run_launcher(
                temporary_directory,
                "-DryRun",
                fail_module="empower.upload_transactions",
            )

            self.assertEqual(9, result.returncode)
            self.assertEqual(2, len(calls))

    def test_missing_python_and_partial_date_ranges_fail_before_work(self) -> None:
        with TemporaryDirectory() as temporary_directory:
            missing_python, calls = self.run_launcher(
                temporary_directory,
                python_available=False,
            )
            self.assertNotEqual(0, missing_python.returncode)
            self.assertEqual([], calls)

        for arguments in [
            ("-StartDate", "2026-07-01"),
            ("-EndDate", "2026-07-31"),
        ]:
            with self.subTest(arguments=arguments), TemporaryDirectory() as temporary_directory:
                result, calls = self.run_launcher(temporary_directory, *arguments)
                self.assertNotEqual(0, result.returncode)
                self.assertEqual([], calls)


if __name__ == "__main__":
    unittest.main()
