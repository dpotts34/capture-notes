#!/usr/bin/env bash
# Review-only helper for the deploy step. It changes Hermes configuration, so it
# is never run by tests or by the build; the owner runs it on the host.
#
#   plugins/hermes/install-route.sh [--yes]
#
# Without --yes it only prints what it would do.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
HERMES="${HERMES_BIN:-hermes}"
PROFILE="${HERMES_ROUTE_PROFILE:-default}"
ROUTE="${HERMES_ROUTE_NAME:-voice-proposal-run}"
# The conversation that receives the runs (session id, also its local chat id). See README.md.
MAIN_CHAT_ID="${HERMES_MAIN_CHAT_ID:?set HERMES_MAIN_CHAT_ID to the conversation id (see README.md)}"
SKILL=voice-proposal-run
SKILL_DIR="${HERMES_HOME:-$HOME/.hermes}/profiles/$PROFILE/skills/$SKILL"
SECRET_FILE="${VOICE_HERMES_WEBHOOK_SECRET_FILE:?set VOICE_HERMES_WEBHOOK_SECRET_FILE to the path the intake will read the route secret from}"

PROMPT='{prompt}'

apply=false
[[ "${1:-}" == "--yes" ]] && apply=true

run() {
  printf '+ %q' "$@"; printf '\n'
  if $apply; then "$@"; fi
}

run mkdir -p "$SKILL_DIR"
run cp "$HERE/skills/$SKILL/SKILL.md" "$SKILL_DIR/SKILL.md"
# A fixed secret keeps the route and the intake in step; generate it once with
#   umask 077; openssl rand -hex 32 > "$SECRET_FILE"
[[ -s "$SECRET_FILE" ]] || { echo "missing or empty $SECRET_FILE" >&2; exit 1; }
run "$HERMES" webhook subscribe "$ROUTE" \
  --route-profile "$PROFILE" \
  --events voice_proposal_run \
  --description "Voice-note intake proposal runs" \
  --signature generic \
  --secret "$(cat "$SECRET_FILE")" \
  --skills "$SKILL" \
  --prompt "$PROMPT" \
  --deliver local \
  --deliver-chat-id "$MAIN_CHAT_ID" \
  --mirror-to-session
run "$HERMES" webhook test "$ROUTE" --payload '{"event_type":"voice_proposal_run","prompt":"Connectivity check from the voice-note intake. Reply with one word and do nothing else."}'
