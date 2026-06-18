"""
Symmetric encryption for portal passwords at rest.

Uses Fernet (AES-128-CBC + HMAC-SHA256) from the `cryptography` package.
The key lives in ENCRYPTION_KEY env var — generate one with:

    python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"

Store it in .env and never commit it.
"""

import os
from cryptography.fernet import Fernet, InvalidToken
from dotenv import load_dotenv

load_dotenv()

_KEY_ENV = "ENCRYPTION_KEY"


def _fernet() -> Fernet:
    key = os.getenv(_KEY_ENV, "").strip()
    if not key:
        raise RuntimeError(
            f"Missing {_KEY_ENV} in .env.\n"
            f"Generate one with:\n"
            f"  python -c \"from cryptography.fernet import Fernet; "
            f"print(Fernet.generate_key().decode())\""
        )
    return Fernet(key.encode())


def encrypt(plaintext: str) -> str:
    """Return the encrypted, base64-encoded ciphertext."""
    return _fernet().encrypt(plaintext.encode()).decode()


def decrypt(ciphertext: str) -> str:
    """Return the original plaintext. Raises InvalidToken if tampered."""
    try:
        return _fernet().decrypt(ciphertext.encode()).decode()
    except InvalidToken:
        raise ValueError("Could not decrypt password — wrong ENCRYPTION_KEY or corrupted data.")
