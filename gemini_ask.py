"""Ask Gemini about a YouTube video, paying for each question only once.

Gemini takes from seconds to minutes. ask() waits a while, then says to call again;
the receipt saved next to the answer lets the next call collect the same request.
"""

import hashlib
import json
import math
import os
import re
import threading
import tomllib
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from time import monotonic, sleep
from typing import Any, TypedDict

from gemini_key import GeminiKeyError, forget_gemini_api_key, get_gemini_api_key

try:
    import fcntl
except ImportError:  # Windows: only calls within this process are serialized.
    fcntl = None  # type: ignore[assignment]

# The second is used only when the first returns a failure, not when it is slow.
MODELS = ("gemini-helium", "gemini-4-hydrogen")
# USD per million tokens, the same for both models when checked on 2026-12-26.
# Thinking is billed as output.
INPUT_PRICE = 1.5
OUTPUT_PRICE = 7.5
# Counted for a request until its real cost is known, so that requests nobody
# collects still use up the daily limit. The most expensive trial request cost
# about 0.21.
PRESUMED_USD = 0.25
DEFAULT_LIMIT_USD = 1.0
# The user's own settings, shared by every MCP client. Git ignores the file.
CONFIG_PATH = Path(__file__).parent / "config.toml"
LIMIT_SETTING = "daily_limit_usd"
LIMIT_ENV_VAR = "GEMINI_DAILY_LIMIT_USD"  # wins over the file

WAIT_SECONDS = 45  # MCP clients may give up on a call after 60
POLL_SECONDS = 3
SEND_TIMEOUT_SECONDS = 60
POLL_TIMEOUT_SECONDS = 10
# A clip is read frame by frame, at about 100 tokens a second. Past this length,
# letting the model pick what to watch in the whole video is cheaper.
MAX_CLIP_SECONDS = 600
# Bounds how much text an agent can send to Google in a single question.
MAX_QUESTION_CHARS = 2_000
# Keep Google API key prefixes (AIza, AQ.) in sync with scripts/check_secrets.py.
_GOOGLE_API_KEY_RE = re.compile(r"(?:AIza|AQ\.)[0-9A-Za-z_-]{30,}")

RUNNING = ("in_progress", "queued")
# These concern the key or the money, so another model would fail the same way.
ACCOUNT_ERRORS = {
    401: "Gemini rejected the API key. Check it as described in README.md.",
    402: "The Gemini API balance is used up. Add credit in Google AI Studio.",
    403: "This Gemini API key may not use this model or video.",
}
SPENDING_CAP_ERROR = (
    "Google's monthly spending cap is reached. Gemini answers nothing new until the "
    "user raises the cap at https://aistudio.google.com/spend or the month ends. "
    "Saved answers still work."
)

OVERVIEW_PROMPT = (
    "この動画の概略を日本語で作ってください。最初に全体の要点を3文以内で書き、"
    "続けて、話題の区切りごとに [MM:SS] 見出し: 1〜2文の説明、の形で並べてください。"
    "動画で確認できないことは書かないでください。"
)
QUESTION_RULES = (
    "質問と同じ言語で答えてください。動画で確認できないことは書かず、"
    "確認できないと答えてください。"
)

_thread_lock = threading.Lock()


class AskError(RuntimeError):
    """No answer to return. The message says why and what to do."""


class _Receipt(TypedDict):
    """A request that was sent. Saved until its answer is collected."""

    request: str  # ours, for the cost log, which starts before Gemini gives an id
    at: str
    video_id: str
    model: str
    id: str  # Gemini's
    failures: list[str]  # why the models before this one gave no answer


def ask(
    video_id: str,
    cache_dir: Path,
    question: str = "",
    clip: tuple[float, float] | None = None,
) -> str:
    """Return Gemini's answer as Markdown, or an overview without a question.

    Raises AskError, also while Gemini is still working on it.
    """
    deadline = monotonic() + WAIT_SECONDS
    if clip and clip[1] - clip[0] > MAX_CLIP_SECONDS:
        raise AskError(
            f"The range is longer than {MAX_CLIP_SECONDS // 60} minutes. Shorten it, "
            "or leave out start and end to ask about the whole video."
        )

    request = _Request(video_id, cache_dir, question, clip)
    saved = request.saved_answer()
    if saved:
        return saved
    if not request.receipt_path.exists():
        request.validate_for_send()
    key_error = ""
    key = ""
    try:
        key = get_gemini_api_key()
    except GeminiKeyError as e:
        key_error = str(e)
    if key_error:
        raise AskError(key_error)
    # Raise outside the except block so __context__ does not hold raw SDK errors.
    unexpected = ""
    try:
        request.connect(key)
        return request.answer(deadline)
    except AskError:
        raise
    except Exception as e:
        unexpected = f"Error: Could not ask Gemini: {_safe_text(e, key)}"
    raise AskError(unexpected)


class _Request:
    """One question about one video: its answer, its receipt and how to send it."""

    def __init__(
        self,
        video_id: str,
        cache_dir: Path,
        question: str,
        clip: tuple[float, float] | None,
    ) -> None:
        self.url = f"https://www.youtube.com/watch?v={video_id}"
        self.video_id = video_id
        self.cache_dir = cache_dir
        self.question = question
        self.clip = clip
        self.kind = "clip" if clip else "whole" if question else "overview"
        if question:
            identity = json.dumps([question, clip], ensure_ascii=False)
            name = hashlib.sha256(identity.encode()).hexdigest()[:16]
            self.answer_path = cache_dir / video_id / "answers" / f"{name}.md"
        else:
            self.answer_path = cache_dir / video_id / "overview.md"
        self.receipt_path = self.answer_path.with_suffix(".json")

    def connect(self, key: str) -> None:
        # Imported on use: it takes most of a second, and other tools do not need it.
        from google import genai
        from google.genai import types

        self.key = key
        # By default the SDK resends failed requests by itself, which could pay
        # twice and sleeps for as long as the server asks.
        retry = types.HttpRetryOptions(attempts=1)
        # Kept whole: a client that is garbage-collected closes its connections, even
        # while its .interactions is in use.
        self.client = genai.Client(
            api_key=key, http_options=types.HttpOptions(retry_options=retry)
        )

    def saved_answer(self) -> str:
        try:
            text = self.answer_path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return ""
        return f"{text}\nSaved answer, no new cost: {self.answer_path}"

    def answer(self, deadline: float) -> str:
        with _locked(self.cache_dir):
            saved = self.saved_answer()
            if saved:
                return saved
            receipt = _read_receipt(self.receipt_path)
            # Without having waited for it, when an answer came is unknown.
            waited = receipt is None
            receipt = receipt or self._send([])

        while True:
            reply = self._poll(receipt)
            if reply is not None and reply.status in RUNNING:
                waited = True
            if reply is not None and reply.status not in RUNNING:
                with _locked(self.cache_dir):
                    # Another call may have collected this reply in the meantime.
                    current = _read_receipt(self.receipt_path)
                    if current == receipt:
                        text = self._finish(receipt, reply, waited)
                        if text:
                            return text
                        reason = _failure_reason(reply)
                        receipt = self._send([*receipt["failures"], reason])
                        waited = True
                        continue
                    saved = self.saved_answer()
                    if saved:
                        return saved
                    if current is None:
                        raise AskError("Gemini could not answer. Call again to retry.")
                    receipt = current
                    waited = False
                    continue
            if monotonic() + POLL_SECONDS > deadline:
                raise AskError(
                    "Gemini is still working on this. Call again with the same "
                    "arguments to collect the answer; it is not sent or billed again."
                )
            sleep(POLL_SECONDS)

    def validate_for_send(self, key: str = "") -> None:
        if len(self.question) > MAX_QUESTION_CHARS:
            raise AskError(
                f"The question is longer than {MAX_QUESTION_CHARS:,} characters. "
                "Shorten it and ask again."
            )
        if _GOOGLE_API_KEY_RE.search(self.question):
            raise AskError(
                "Not sent: the question appears to contain a Google API key. "
                "Remove secrets before asking."
            )
        if key and key in self.question:
            raise AskError(
                "Not sent: the question contains the Gemini API key. "
                "Remove secrets before asking."
            )

    def _send(self, failures: list[str]) -> _Receipt:
        """Send to the next model that accepts it, and save and return the receipt."""
        self.validate_for_send(key=self.key)
        for model in MODELS[len(failures) :]:
            try:
                _check_daily_limit(self.cache_dir)
            except AskError as e:
                raise AskError("\n".join([*_reasons(failures), str(e)])) from None
            receipt: _Receipt = {
                "request": uuid.uuid4().hex,
                "at": _now().isoformat(timespec="seconds"),
                "video_id": self.video_id,
                "model": model,
                "id": "",
                "failures": failures,
            }
            # Written before sending: if this fails, nothing has been spent.
            self._log_cost(receipt, PRESUMED_USD)
            reply: Any = None
            failure_msg = ""
            code: int | None = None
            account_error: str | None = None
            try:
                reply = self.client.interactions.create(
                    model=model,
                    background=True,
                    input=self._input(),
                    timeout=SEND_TIMEOUT_SECONDS,
                )
                if not reply.id:
                    raise ValueError("the reply has no id")
            except Exception as e:
                code = _refusal_code(e)
                reason = _safe_text(e, self.key)
                if code is None and type(e.__cause__).__name__ not in (
                    "ConnectError",
                    "ConnectTimeout",
                ):
                    failure_msg = (
                        "Gemini did not confirm the question, so it may or may not "
                        f"have been billed ({reason}). Calling again sends it anew."
                    )
                else:
                    # Google does not bill requests refused with a 4xx or 5xx status:
                    # https://ai.google.dev/gemini-api/docs/billing
                    self._log_cost(receipt, 0)
                    account_error = _account_error(code, reason)
                    if code is None:
                        failure_msg = f"Could not reach Gemini: {reason}"
                    elif account_error is None:
                        failures = [*failures, reason]
            if failure_msg:
                raise AskError(failure_msg)
            if account_error:
                raise self._stopped(code, account_error)
            if reply is None:
                continue
            receipt["id"] = reply.id
            _write(self.receipt_path, json.dumps(receipt, ensure_ascii=False))
            return receipt

        reasons = "\n".join(_reasons(failures))
        raise AskError(
            f"Error: Gemini could not answer.\n{reasons}\n"
            "Use youtube_get_transcript for what is said and youtube_get_frame for "
            "what is shown."
        )

    def _input(self) -> Any:
        prompt = OVERVIEW_PROMPT
        # As tried on 2026-12-22 to 26: "agentic" finds a detail in an hour of video
        # for a few cents, and "auto" made overviews close to the official chapters.
        processing: Any = "auto"
        if self.question:
            prompt = f"{self.question}\n\n{QUESTION_RULES}"
            processing = "agentic"
        if self.clip:
            start, end = self.clip
            processing = {
                "type": "static",
                "start_offset": f"{start:.3f}s",
                "end_offset": f"{end:.3f}s",
            }
        return [
            {"type": "video", "uri": self.url, "processing": processing},
            {"type": "text", "text": prompt},
        ]

    def _poll(self, receipt: _Receipt) -> Any:
        """Return the reply so far, or None if asking failed and may work later."""
        code: int | None = None
        account_error: str | None = None
        stale_404 = False
        try:
            return self.client.interactions.get(
                receipt["id"], timeout=POLL_TIMEOUT_SECONDS
            )
        except Exception as e:
            code = _refusal_code(e)
            account_error = _account_error(code, _safe_text(e, self.key))
            if account_error is None:
                sent = datetime.fromisoformat(receipt["at"])
                # A new request may not be visible yet, so only an old one is gone.
                if code == 404 and _now() - sent > timedelta(hours=1):
                    stale_404 = True
        if account_error:
            raise self._stopped(
                code,
                f"{account_error}\nThis question was already sent and is kept. Once "
                "this is solved, call again with the same arguments to collect the "
                "answer; it is not sent or billed again.",
            )
        if stale_404:
            with _locked(self.cache_dir):
                # Another call may have collected the answer just before.
                if _read_receipt(self.receipt_path) != receipt:
                    raise AskError("Call again to get the answer.")
                self.receipt_path.unlink()
                raise AskError(
                    "Gemini no longer has the answer to this question. "
                    "Calling again sends it anew, which is billed again."
                )
        return None

    def _stopped(self, code: int | None, message: str) -> AskError:
        if code == 401:
            forget_gemini_api_key(self.key)
        return AskError(message)

    def _log_cost(
        self, receipt: _Receipt, usd: float, breakdown: dict[str, int] | None = None
    ) -> None:
        """Add the request's cost to the log, which must never hold the question."""
        line: dict[str, Any] = {
            "request": receipt["request"],
            "at": receipt["at"],
            "video_id": receipt["video_id"],
            "model": receipt["model"],
            "usd": round(usd, 6),
            "kind": self.kind,
        }
        if self.clip:
            line["clip_seconds"] = round(self.clip[1] - self.clip[0], 3)
        line.update(breakdown or {})
        with _log_path(self.cache_dir).open("a", encoding="utf-8") as log:
            log.write(json.dumps(line) + "\n")

    def _finish(self, receipt: _Receipt, reply: Any, waited: bool) -> str:
        """Record the cost and save the answer. Return "" if there is none."""
        usage = reply.usage
        cost = None
        if usage:
            tokens_in = (usage.total_input_tokens or 0) + (
                usage.total_tool_use_tokens or 0
            )
            tokens_answer = usage.total_output_tokens or 0
            tokens_thinking = usage.total_thought_tokens or 0
            tokens_out = tokens_answer + tokens_thinking
            cost = (tokens_in * INPUT_PRICE + tokens_out * OUTPUT_PRICE) / 1_000_000
            breakdown = {
                "tokens_in": tokens_in,
                "tokens_answer": tokens_answer,
                "tokens_thinking": tokens_thinking,
            }
            if waited:
                sent = datetime.fromisoformat(receipt["at"])
                # The clock may have been set back since.
                breakdown["seconds"] = max(0, round((_now() - sent).total_seconds()))
            self._log_cost(receipt, cost, breakdown)

        answer = (reply.output_text or "").strip()
        if reply.status != "completed" or not answer:
            if not usage:
                self._log_cost(receipt, 0)
            self.receipt_path.unlink()
            return ""

        lines = [f"- URL: {self.url}"]
        if self.clip:
            start, end = (timedelta(seconds=round(s, 3)) for s in self.clip)
            lines.append(f"- Range: {start} - {end}")
        lines += [f"- Model: {receipt['model']}", f"- Asked at: {receipt['at']}"]
        if cost is not None:
            lines += [
                f"- Tokens: {tokens_in} in, {tokens_out} out",
                f"- Estimated cost: ${cost:.4f}",
            ]
        title = "Answer" if self.question else "Overview"
        asked = f"## Question\n\n{self.question}\n\n" if self.question else ""
        header = "\n".join(lines)
        text = f"# {title}\n\n{header}\n\n{asked}## {title}\n\n{answer}\n"
        _write(self.answer_path, text)
        self.receipt_path.unlink()
        return f"{text}\nAnswer saved to: {self.answer_path}"


def _safe_text(error: Exception, key: str) -> str:
    """What went wrong, in one line without the key."""
    body = getattr(error, "body", None)
    detail = body.get("error") if isinstance(body, dict) else None
    message = detail.get("message") if isinstance(detail, dict) else None
    code = _refusal_code(error)
    text = f"{code} {message}" if code and message else str(error)
    return " ".join(text.replace(key, "<key>").split())[:500]


def _refusal_code(error: Exception) -> int | None:
    """HTTP status with which Gemini refused, or None if it did not answer.

    Read by attribute: the SDK keeps its error classes private.
    """
    code = getattr(error, "status_code", None)
    return code if isinstance(code, int) and code >= 400 else None


def _account_error(code: int | None, reason: str) -> str | None:
    """What to tell the user if every model would fail this way, or None."""
    message = ACCOUNT_ERRORS.get(code) if code else None
    # Most 429s are a rate limit of one model. Only the text tells the cap apart.
    if code == 429 and "spending cap" in reason.lower():
        message = SPENDING_CAP_ERROR
    return f"{message} ({reason})" if message else None


def _failure_reason(reply: Any) -> str:
    if reply.status == "completed":
        return "the answer was empty"
    messages = [e.message for e in reply.errors or [] if e.message]
    return "; ".join([f"status {reply.status}", *messages])[:500]


def _reasons(failures: list[str]) -> list[str]:
    return [
        f"  - {model}: {reason}"
        for model, reason in zip(MODELS, failures, strict=False)
    ]


def _check_daily_limit(cache_dir: Path) -> None:
    limit, source = _daily_limit()
    spent = _spent_today(cache_dir)
    if spent >= limit:
        raise AskError(
            f"Not sent: today's estimated Gemini cost (${spent:.2f}) has reached the "
            f"daily limit (${limit:.2f}). It resets at midnight. Only the user may "
            f"change the limit, with {source}. Saved answers still work."
        )


def _daily_limit() -> tuple[float, str]:
    """Return the limit in USD and where the user can change it.

    Errors never quote the setting or the file, in case a secret was put there.
    """
    value: Any = os.environ.get(LIMIT_ENV_VAR, "").strip()
    source = LIMIT_ENV_VAR
    if not value:
        value = _read_config().get(LIMIT_SETTING, DEFAULT_LIMIT_USD)
        source = f"{LIMIT_SETTING} in {CONFIG_PATH}"
        if type(value) not in (int, float):  # float() would also take true and "2"
            value = math.nan
    try:
        limit = float(value)
    except (ValueError, OverflowError):
        limit = math.nan
    if not math.isfinite(limit) or limit < 0:
        raise AskError(f"Not sent: {source} must be an amount in USD, 0 or more.")
    return abs(limit), source  # -0.0 would be shown as $-0.00


def _read_config() -> dict[str, Any]:
    config = None
    try:
        config = tomllib.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        pass  # raised below, so that the error does not carry the file's text
    if config is None:
        raise AskError(f"Not sent: {CONFIG_PATH} cannot be read as TOML.")
    if config.keys() - {LIMIT_SETTING}:
        raise AskError(
            f"Not sent: {CONFIG_PATH} has an unknown setting. "
            f"It may hold only {LIMIT_SETTING}."
        )
    return config


def read_costs(cache_dir: Path) -> list[dict[str, Any]]:
    """Return each request's last line in the cost log, which is the one that counts.

    "day" is its local date. "settled" is false while "usd" is only PRESUMED_USD.
    Lines from before the breakdown was logged have no "kind" or later fields.
    """
    try:
        lines = _log_path(cache_dir).read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return []
    costs: dict[str, dict[str, Any]] = {}
    for line in lines:
        try:
            entry = json.loads(line)
            request = entry["request"]
            usd = float(entry["usd"])
            day = datetime.fromisoformat(entry["at"]).astimezone().date()
            # A NaN would make every comparison with the limit false.
            if math.isfinite(usd):
                settled = request in costs or "tokens_in" in entry
                costs[request] = {**entry, "usd": usd, "day": day, "settled": settled}
        except (KeyError, TypeError, ValueError):
            continue
    return list(costs.values())


def _spent_today(cache_dir: Path) -> float:
    today = _now().date()
    return sum(cost["usd"] for cost in read_costs(cache_dir) if cost["day"] == today)


def _log_path(cache_dir: Path) -> Path:
    return cache_dir / "gemini_costs.jsonl"


def _now() -> datetime:
    return datetime.now().astimezone()


@contextmanager
def _locked(cache_dir: Path) -> Iterator[None]:
    """Let one call at a time decide whether to send, across MCP server processes."""
    cache_dir.mkdir(parents=True, exist_ok=True)
    with _thread_lock, (cache_dir / "gemini.lock").open("w") as lock:
        if fcntl:
            fcntl.flock(lock, fcntl.LOCK_EX)  # released when the file closes
        yield


def _read_receipt(path: Path) -> _Receipt | None:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except ValueError:
        pass
    # Not resent by itself: the request in it may already have been paid for.
    raise AskError(
        f"Cannot read {path}. Delete it to send the question again, which is "
        "billed again."
    )


def _write(path: Path, text: str) -> None:
    """Write at once, so that no reader sees half a file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    partial = path.with_name(f"{path.name}.part")
    partial.write_text(text, encoding="utf-8")
    os.replace(partial, path)
