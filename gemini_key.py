"""Read the Gemini API key without keeping it in a plaintext file."""

import os
import subprocess
import sys
import threading
from concurrent.futures import Future

ENV_VAR = "GEMINI_API_KEY"
# README.md and scripts/verify_gemini_security.sh register the key under these
# names; change all three together.
KEYCHAIN_SERVICE = "yt-ask"
KEYCHAIN_ACCOUNT = "GEMINI_API_KEY"
# Long enough for a person to answer macOS's unlock or permission dialog.
KEYCHAIN_TIMEOUT_SECONDS = 60

# `security` exits with the low 8 bits of the OSStatus.
EXIT_NOT_FOUND = 44  # errSecItemNotFound (-25300)
EXIT_DENIED = {
    36,  # errSecInteractionNotAllowed (-25308): locked, and no dialog possible
    51,  # errSecAuthFailed (-25293)
    128,  # errSecUserCanceled (-128)
}


# macOS asks the user on every read, so the key is read once per server process.
# Holds the read in progress or the one that succeeded, never one that failed.
_keychain_read: Future[str] | None = None
_keychain_lock = threading.Lock()


class GeminiKeyError(RuntimeError):
    """The key is unavailable. The message says what to do, never the key."""


def get_gemini_api_key() -> str:
    """Return the key from GEMINI_API_KEY, or else from the macOS keychain."""
    global _keychain_read
    key = os.environ.get(ENV_VAR, "").strip()
    if key:
        return key

    if sys.platform != "darwin":
        raise GeminiKeyError(
            f"No Gemini API key: set the {ENV_VAR} environment variable. "
            "Reading it from the keychain works only on macOS."
        )

    with _keychain_lock:
        read = _keychain_read
        if read is None:
            mine = _keychain_read = Future()
    if read is not None:
        # Also shares a refusal, so that denying once is enough.
        return read.result()

    try:
        mine.set_result(_read_keychain())
    except BaseException as e:
        with _keychain_lock:
            _keychain_read = None
        mine.set_exception(e)
        raise
    return mine.result()


def forget_gemini_api_key(rejected: str) -> None:
    """Read the keychain again next time, unless a newer key was read already."""
    global _keychain_read
    with _keychain_lock:
        read = _keychain_read
        if read is not None and read.done() and read.result() == rejected:
            _keychain_read = None


def _read_keychain() -> str:
    # Raise outside the except blocks: TimeoutExpired holds the captured output,
    # and even `raise ... from None` keeps it reachable as __context__.
    result = None
    failure = ""
    try:
        result = subprocess.run(
            [
                "/usr/bin/security",
                "find-generic-password",
                "-s",
                KEYCHAIN_SERVICE,
                "-a",
                KEYCHAIN_ACCOUNT,
                "-w",
            ],
            # The MCP server's own stdin carries JSON-RPC.
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=KEYCHAIN_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired:
        failure = (
            f"The keychain did not answer within {KEYCHAIN_TIMEOUT_SECONDS} seconds. "
            "Look for a macOS dialog waiting for your answer, then try again."
        )
    except OSError:
        failure = "Could not run /usr/bin/security to read the keychain."
    if result is None:
        raise GeminiKeyError(failure)

    if result.returncode == EXIT_NOT_FOUND:
        raise GeminiKeyError(
            f"No Gemini API key in the keychain (service {KEYCHAIN_SERVICE!r}, "
            f"account {KEYCHAIN_ACCOUNT!r}). Register it as described in README.md, "
            f"or set {ENV_VAR}."
        )
    if result.returncode in EXIT_DENIED:
        raise GeminiKeyError(
            "macOS refused access to the Gemini API key "
            f"(security exit code {result.returncode}). Unlock the login keychain, "
            "try again, and allow access if macOS asks."
        )
    if result.returncode != 0:
        raise GeminiKeyError(
            "Reading the Gemini API key from the keychain failed "
            f"(security exit code {result.returncode}). Check the item as described "
            "in README.md."
        )

    key = result.stdout.strip()
    if not key:
        raise GeminiKeyError(
            "The Gemini API key in the keychain is empty. "
            "Register it again as described in README.md."
        )
    return key
