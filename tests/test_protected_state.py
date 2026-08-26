from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from bilt.retrieve_transactions import load_cache as load_bilt_cache
from bilt.retrieve_transactions import DEFAULT_CACHE_FILE as BILT_AUTH_FILE
from bilt.retrieve_transactions import DEFAULT_EXPORT_DIR
from bilt.retrieve_transactions import parse_args as parse_bilt_args
from bilt.retrieve_transactions import request_json
from bilt.retrieve_transactions import save_cache as save_bilt_cache
from empower.auth import DEFAULT_AUTH_CACHE as EMPOWER_AUTH_FILE
from empower.auth import load_auth_cache, save_auth_cache
from empower.client import EmpowerClient
from empower.delete_transactions import parse_args as parse_delete_args
from empower.upload_transactions import parse_args as parse_upload_args
from empower.upload_transactions import DEFAULT_MAPPING_FILE
from utils.errors import BiltError, EmpowerError, ProtectedStateError
from utils.protected_state import application_dir, refuse_legacy_cache


@unittest.skipUnless(sys.platform == "win32", "Windows DPAPI is required")
class ProtectedStateTest(unittest.TestCase):
    def test_dpapi_round_trip_keeps_bilt_and_empower_secrets_out_of_files(self) -> None:
        caches = [
            (save_bilt_cache, load_bilt_cache, {"access_token": "bilt-access-sentinel", "refresh_token": "bilt-refresh-sentinel"}),
            (save_auth_cache, load_auth_cache, {"csrf": "csrf-sentinel", "jsessionid": "cookie-sentinel"}),
        ]
        with TemporaryDirectory() as temporary_directory:
            for index, (save, load, payload) in enumerate(caches):
                path = Path(temporary_directory) / f"cache-{index}.bin"
                save(path, payload)
                stored = path.read_bytes()
                for secret in payload.values():
                    self.assertNotIn(secret.encode(), stored)
                self.assertEqual(payload, load(path))

    def test_application_state_defaults_under_local_app_data(self) -> None:
        with TemporaryDirectory() as temporary_directory, patch.dict(
            os.environ, {"LOCALAPPDATA": temporary_directory}
        ):
            self.assertEqual(
                Path(temporary_directory) / "BiltEmpowerConnector",
                application_dir(),
            )

        app_dir = application_dir()
        self.assertEqual(app_dir, BILT_AUTH_FILE.parent)
        self.assertEqual(app_dir, EMPOWER_AUTH_FILE.parent)
        self.assertEqual(app_dir, DEFAULT_EXPORT_DIR.parent)
        self.assertEqual(app_dir, DEFAULT_MAPPING_FILE.parent)

    def test_legacy_plaintext_cache_is_refused_without_deletion(self) -> None:
        with TemporaryDirectory() as temporary_directory:
            legacy = Path(temporary_directory) / ".bilt_token_cache.json"
            legacy.write_text('{"access_token": "plaintext-sentinel"}', encoding="utf-8")
            with self.assertRaisesRegex(ProtectedStateError, "legacy plaintext"):
                refuse_legacy_cache(legacy)
            self.assertTrue(legacy.exists())


class AuthCliTest(unittest.TestCase):
    def test_empower_session_secrets_are_not_command_line_options(self) -> None:
        for parse, argv in [
            (parse_bilt_args, ["retrieve_transactions.py", "--cache-file", "secrets.json"]),
            (parse_upload_args, ["upload_transactions.py", "rows.csv", "--jsessionid", "secret"]),
            (parse_delete_args, ["delete_transactions.py", "--csrf", "secret"]),
        ]:
            with patch.object(sys, "argv", argv), self.assertRaises(SystemExit):
                parse()

    def test_http_failures_do_not_expose_response_secrets(self) -> None:
        sentinels = ["password-sentinel", "otp-sentinel", "token-sentinel", "cookie-sentinel"]

        class SecretResponse:
            status_code = 500
            text = " ".join(sentinels)

        class SecretSession:
            def request(self, **kwargs: object) -> SecretResponse:
                return SecretResponse()

        with self.assertRaises(BiltError) as bilt_error:
            request_json(SecretSession(), "GET", "https://token-sentinel.invalid")  # type: ignore[arg-type]

        client = EmpowerClient("cookie-sentinel", "token-sentinel")
        client.session = SecretSession()  # type: ignore[assignment]
        with self.assertRaises(EmpowerError) as empower_error:
            client.get_accounts()

        combined_errors = f"{bilt_error.exception} {empower_error.exception}"
        for sentinel in sentinels:
            self.assertNotIn(sentinel, combined_errors)

        class InvalidJsonResponse(SecretResponse):
            status_code = 200
            text = "not JSON"

            def json(self) -> object:
                raise ValueError("invalid")

        class InvalidJsonSession:
            def request(self, **kwargs: object) -> InvalidJsonResponse:
                return InvalidJsonResponse()

        with self.assertRaises(BiltError) as invalid_json_error:
            request_json(
                InvalidJsonSession(),  # type: ignore[arg-type]
                "GET",
                "https://token-sentinel.invalid",
            )
        self.assertNotIn("token-sentinel", str(invalid_json_error.exception))


if __name__ == "__main__":
    unittest.main()
