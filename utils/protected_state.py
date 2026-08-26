"""Windows DPAPI-backed connector state."""

from __future__ import annotations

import ctypes
import json
import os
import sys
from ctypes import wintypes
from pathlib import Path
from typing import Any

from utils.errors import ProtectedStateError

APP_NAME = "BiltEmpowerConnector"


class _DataBlob(ctypes.Structure):
    _fields_ = [("size", wintypes.DWORD), ("data", ctypes.POINTER(ctypes.c_char))]


def application_dir() -> Path:
    local_app_data = os.environ.get("LOCALAPPDATA")
    if not local_app_data:
        raise ProtectedStateError("LOCALAPPDATA is unavailable; protected connector state cannot be resolved.")
    return Path(local_app_data) / APP_NAME


def _crypt(data: bytes, *, decrypt: bool) -> bytes:
    if sys.platform != "win32":
        raise ProtectedStateError("Windows DPAPI is required for connector authentication state.")

    source_buffer = ctypes.create_string_buffer(data)
    source = _DataBlob(len(data), ctypes.cast(source_buffer, ctypes.POINTER(ctypes.c_char)))
    result = _DataBlob()
    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    function = crypt32.CryptUnprotectData if decrypt else crypt32.CryptProtectData
    arguments = (
        ctypes.byref(source),
        None,
        None,
        None,
        None,
        1,  # CRYPTPROTECT_UI_FORBIDDEN
        ctypes.byref(result),
    )
    if not function(*arguments):
        raise ProtectedStateError(f"Windows DPAPI failed with error {ctypes.get_last_error()}.")
    try:
        return ctypes.string_at(result.data, result.size)
    finally:
        kernel32.LocalFree(result.data)


def load_protected_json(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        payload = json.loads(_crypt(path.read_bytes(), decrypt=True).decode("utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ProtectedStateError(f"Protected state is unreadable: {path}") from exc
    if not isinstance(payload, dict):
        raise ProtectedStateError(f"Protected state must contain a JSON object: {path}")
    return payload


def save_protected_json(path: Path, payload: dict[str, Any]) -> None:
    encrypted = _crypt(json.dumps(payload, sort_keys=True).encode("utf-8"), decrypt=False)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path = path.with_suffix(f"{path.suffix}.tmp")
    try:
        temporary_path.write_bytes(encrypted)
        os.replace(temporary_path, path)
    finally:
        temporary_path.unlink(missing_ok=True)


def refuse_legacy_cache(path: Path) -> None:
    if path.exists():
        raise ProtectedStateError(
            f"Refusing legacy plaintext authentication cache: {path}. "
            "Move it aside, rerun to establish protected state, then delete it manually."
        )
