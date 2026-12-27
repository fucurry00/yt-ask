#!/usr/bin/env bash
#
# Interactive macOS / Google AI Studio verification wizard for yt-ask.
# Based on the /wizard skill (trimmed to read-only verification helpers).

set -euo pipefail

# ──────────────────────────────────────────────────────────────────────────
# Wizard UI helpers (no .env or disk writes).
# ──────────────────────────────────────────────────────────────────────────

if [[ -t 1 ]] && command -v tput >/dev/null 2>&1 && [[ "$(tput colors 2>/dev/null || echo 0)" -ge 8 ]]; then
  BOLD=$(tput bold || true); DIM=$(tput dim || printf '\033[2m'); RESET=$(tput sgr0 || true)
  BLUE=$(tput setaf 4 || true); GREEN=$(tput setaf 2 || true); YELLOW=$(tput setaf 3 || true)
else
  BOLD=""; DIM=""; RESET=""; BLUE=""; GREEN=""; YELLOW=""
fi

# Author sets this at the top of the stages section.
TOTAL_STAGES=0

_STAGE_INDEX=0
SKIPPED=()        # things we couldn't do or still need to re-verify

# _clear wipes the terminal so only the current step is on screen. No-op when
# output isn't a terminal, so piped logs stay readable.
_clear() {
  [[ -t 1 ]] || return 0
  if command -v tput >/dev/null 2>&1 && tput clear 2>/dev/null; then return 0; fi
  printf '\033[2J\033[3J\033[H'
}

# banner "Title" shows the opening frame: what this wizard does.
banner() {
  _clear
  printf '\n%s%s  %s%s\n' "$BOLD" "$BLUE" "$1" "$RESET"
  printf '%s  %s stages%s\n\n' "$DIM" "$TOTAL_STAGES" "$RESET"
  printf '%s  This wizard walks you through Google AI Studio and macOS Keychain checks.\n' "$DIM"
  printf '  It never reads or writes your API key to disk. Stop any time with Ctrl-C\n'
  printf '  and re-run whenever you want to verify again.%s\n' "$RESET"
  pause "Ready to start?"
}

# stage "Name" clears the screen, then announces a stage and shows progress.
# Clearing keeps only the current step on screen.
stage() {
  _clear
  _STAGE_INDEX=$((_STAGE_INDEX + 1))
  printf '\n%s%s▸ Stage %s/%s · %s%s\n' \
    "$BOLD" "$BLUE" "$_STAGE_INDEX" "$TOTAL_STAGES" "$1" "$RESET"
}

# say "..." prints a plain instruction line.
say()  { printf '  %s\n' "$1"; }
# step "..." is a numbered-feeling action the human takes in the browser.
step() { printf '  %s•%s %s\n' "$BLUE" "$RESET" "$1"; }
note() { printf '  %s%s%s\n' "$DIM" "$1" "$RESET"; }
warn() { printf '  %s⚠ %s%s\n' "$YELLOW" "$1" "$RESET"; }

# open_url URL opens it in the human's browser, cross-platform incl. WSL.
open_url() {
  local url="$1"
  printf '  %s↗ opening%s %s\n' "$GREEN" "$RESET" "$url"
  { if   command -v wslview     >/dev/null 2>&1; then wslview "$url"
    elif command -v explorer.exe >/dev/null 2>&1; then explorer.exe "$url"
    elif command -v xdg-open    >/dev/null 2>&1; then xdg-open "$url"
    elif command -v open        >/dev/null 2>&1; then open "$url"
    else false; fi
  } >/dev/null 2>&1 || warn "couldn't open a browser, so visit it manually: $url"
}

# pause "msg" waits for the human to confirm they've done the manual part.
pause() {
  printf '  %s%s%s ' "$DIM" "${1:-Press Enter to continue}" "$RESET"
  read -r _ || true
}

# confirm "question" is a y/N gate; returns success on yes.
confirm() {
  local reply=""
  printf '  %s? %s [y/N] ' "$YELLOW" "$1"
  read -r reply || true
  [[ "$reply" =~ ^[Yy] ]]
}

# finish clears, then shows a closing summary of everything verified.
finish() {
  _clear
  printf '\n%s%s  ✓ Verification complete%s\n' "$BOLD" "$GREEN" "$RESET"
  if (( ${#SKIPPED[@]} )); then
    printf '\n'; warn "still to do by hand:"
    for s in "${SKIPPED[@]}"; do note "  - $s"; done
  fi
  printf '\n'
}

# ──────────────────────────────────────────────────────────────────────────
# STAGES: author this section. One stage() per step the human takes.
# Keep every stage inside run_wizard and the last line as is: bash then parses
# the whole file before the first prompt, so an edit mid-run can't break it.
# ──────────────────────────────────────────────────────────────────────────

# Keep in sync with gemini_key.py (KEYCHAIN_SERVICE / KEYCHAIN_ACCOUNT) and README.md.
KEYCHAIN_SERVICE="yt-ask"
KEYCHAIN_ACCOUNT="GEMINI_API_KEY"
REGISTER_CMD="security add-generic-password -s ${KEYCHAIN_SERVICE} -a ${KEYCHAIN_ACCOUNT} -T \"\" -w"

register_keychain_item() {
  while true; do
    say "Paste your Gemini API key twice into macOS security (input stays hidden):"
    if security add-generic-password -s "$KEYCHAIN_SERVICE" -a "$KEYCHAIN_ACCOUNT" -T "" -w; then
      say "Keychain item registered with -T \"\"."
      return 0
    fi
    warn "Keychain registration did not succeed (for example, the two pastes did not match or it was cancelled)."
    if ! confirm "Try registering the key again now?"; then
      warn "Keychain item is NOT registered. Run this command manually when ready:"
      note "  $REGISTER_CMD"
      SKIPPED+=("Register keychain item with: $REGISTER_CMD")
      return 1
    fi
  done
}

run_wizard() {

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
TOTAL_STAGES=4

banner "yt-ask: Gemini API key security verification (macOS + Google AI Studio)"

# ── Stage 1: Google AI Studio / Cloud key restrictions & budget ───────────
stage "Google AI Studio & Cloud billing guardrails"
say "First, confirm the blast radius on Google's side (this script never reads or writes your key to disk)."
open_url "https://aistudio.google.com/api-keys"
step "Confirm only the active key for yt-ask exists; delete any unused old keys."
step "Confirm API restrictions: newer Auth keys (AQ., default since 2026-05-28) are restricted to Generative Language API by default; older Standard keys (AIza) must be restricted manually in AI Studio or Google Cloud Console."
pause "Press Enter once API key restrictions are checked"

open_url "https://console.cloud.google.com/billing"
step "Confirm a monthly budget alert (and spend notification) is set on the billing account for this project."
pause "Press Enter once billing alerts are checked"

# ── Stage 2: macOS Keychain -T "" registration check ──────────────────────
stage "macOS Keychain registration (-T \"\")"
if [[ "$(uname -s)" != "Darwin" ]]; then
  warn "Not running on macOS; stages 2-4 must be run on your Mac."
  SKIPPED+=("macOS Keychain -T \"\" registration check")
  SKIPPED+=("macOS Keychain Deny dialog check")
  SKIPPED+=("macOS Keychain Allow + once-per-process check")
  finish
  return 0
fi

if security find-generic-password -s "$KEYCHAIN_SERVICE" -a "$KEYCHAIN_ACCOUNT" >/dev/null 2>&1; then
  say "Keychain item (service='${KEYCHAIN_SERVICE}', account='${KEYCHAIN_ACCOUNT}') exists."
  note "Note: if you registered it before PR #32 (without -T \"\"), re-registering is needed so macOS prompts on every process."
  if confirm "Delete and re-register the keychain item now with -T \"\"?"; then
    if confirm "Do you have your Gemini API key ready to paste right now? (The old item will be deleted first.)"; then
      if security delete-generic-password -s "$KEYCHAIN_SERVICE" -a "$KEYCHAIN_ACCOUNT"; then
        register_keychain_item || true
      else
        warn "Could not delete the existing keychain item; keeping it untouched."
        SKIPPED+=("Re-register keychain item with -T \"\"")
      fi
    else
      warn "Skipping deletion because the key is not ready to paste yet."
      SKIPPED+=("Re-register keychain item with -T \"\" once the key is ready")
    fi
  fi
else
  warn "No keychain item found for service='${KEYCHAIN_SERVICE}', account='${KEYCHAIN_ACCOUNT}'."
  if confirm "Register it now with -T \"\"?"; then
    register_keychain_item || true
  else
    SKIPPED+=("Register keychain item with: $REGISTER_CMD")
  fi
fi
pause "Press Enter to test the Deny path"

# ── Stage 3: Verify macOS Deny dialog fails safely ────────────────────────
stage "Verify macOS Deny path"
say "Next, we trigger a keychain read through gemini_key.py."
step "When the macOS permission dialog appears, click 'Deny' (拒否)."
note "Expected: GeminiKeyError mentioning 'refused access', with no key output."
pause "Press Enter to trigger the dialog (click Deny!)"

if env -u GEMINI_API_KEY uv run --directory "$REPO_ROOT" python -c '
import gemini_key
try:
    gemini_key.get_gemini_api_key()
except gemini_key.GeminiKeyError as e:
    msg = str(e)
    if "refused access" in msg.lower():
        print("OK (blocked as expected):", msg)
    else:
        raise SystemExit(f"UNEXPECTED GeminiKeyError (not a Deny refusal): {msg}")
else:
    raise SystemExit("UNEXPECTED: keychain read succeeded without denying or was pre-authorized (check -T \"\")!")
'; then
  say "Deny path verified."
else
  warn "Deny check failed! Ensure the item is registered with -T \"\" in Stage 2 and click Deny within 60 seconds."
  SKIPPED+=("Re-verify Deny path after checking -T \"\" registration")
fi
pause "Press Enter to test the Allow + once-per-process cache path"

# ── Stage 4: Verify macOS Allow + once-per-process cache ──────────────────
stage "Verify macOS Allow + once-per-process cache"
say "Next, one Python process will call get_gemini_api_key() TWICE."
step "When the macOS dialog appears, enter your Mac password and click 'Allow' (許可) — do NOT click 'Always Allow' (常に許可)."
note "Expected: dialog appears ONCE across both calls, and only the key length is printed."
pause "Press Enter to trigger the dialog (click Allow once!)"

if env -u GEMINI_API_KEY uv run --directory "$REPO_ROOT" python -c '
import gemini_key
first = gemini_key.get_gemini_api_key()
second = gemini_key.get_gemini_api_key()
assert first == second and len(first) > 0
print(f"OK: read twice in one process; key length = {len(first)} chars (key itself not printed).")
'; then
  if confirm "Did the macOS permission dialog appear EXACTLY ONCE across both calls?" \
    && confirm "Did you click 'Allow' (許可) and NOT 'Always Allow' (常に許可)?"; then
    say "Allow + once-per-process cache verified."
    note "If you re-registered or rotated your key, restart any running yt-ask MCP server processes."
  else
    warn "Keychain ACL check not confirmed! If no dialog appeared or you clicked 'Always Allow', re-register with -T \"\" to remove pre-authorized access."
    SKIPPED+=("Re-register keychain item with -T \"\" and re-verify Allow-only prompt (1 dialog, not Always Allow)")
  fi
else
  warn "Allow check did not complete; re-run this script when ready."
  SKIPPED+=("Re-run Allow + once-per-process check")
fi
pause "Press Enter for the final summary"

finish
}

run_wizard "$@"; exit
