"""The container has no keyring: lamarzocco-mcp must read LAMARZOCCO_CREDENTIALS_FILE.

lamarzocco-mcp 0.1.0 from PyPI only knew the keyring, so every match failed with NoKeyringError
in production while the tests (with a fake machine) passed. These tests use the real package.
"""

from __future__ import annotations

import json
from pathlib import Path

import keyring
import pytest
from keyring.backends.fail import Keyring as NoKeyring
from lamarzocco_mcp import credentials


@pytest.fixture(autouse=True)
def no_keyring(monkeypatch: pytest.MonkeyPatch) -> None:
    """Like the container: any keyring access fails."""
    monkeypatch.setattr(keyring, "get_keyring", lambda: NoKeyring())  # type: ignore[no-untyped-call]
    monkeypatch.delenv(credentials.SERIAL_ENV_VAR, raising=False)


def write(tmp_path: Path, data: dict[str, object]) -> Path:
    path = tmp_path / "lamarzocco_credentials"
    path.write_text(json.dumps(data), encoding="utf-8")
    path.chmod(0o600)
    return path


def test_serial_number_comes_from_the_credentials_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = write(tmp_path, {"username": "u", "password": "p", "serial_number": "GS012345"})
    monkeypatch.setenv(credentials.CREDENTIALS_FILE_ENV_VAR, str(path))
    monkeypatch.chdir(tmp_path)  # no stray .env
    assert credentials.load_serial_number() == "GS012345"


def test_credentials_come_from_the_file_not_the_keyring(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Without an installation key the file is incomplete: the error must name the file, which
    # shows it was read (the keyring would have raised NoKeyringError instead).
    path = write(tmp_path, {"username": "u", "password": "p"})
    monkeypatch.setenv(credentials.CREDENTIALS_FILE_ENV_VAR, str(path))
    with pytest.raises(credentials.CredentialsMissingError, match="credentials file"):
        credentials.load_credentials()
