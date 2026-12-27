#!/usr/bin/env bash
# Transcribe a local audio file with the persistent Nemotron ASR server.
#
# Usage:
#   ./run-nemotron-asr.sh /path/to/audio-file
#   ./run-nemotron-asr.sh --json /path/to/audio-file
#   ./run-nemotron-asr.sh --health
#
# Port 8767 is the unified file endpoint. Native PCM16 WAV passes through;
# compressed or incompatible formats are converted to mono 16 kHz PCM16 WAV.

set -euo pipefail

ASR_URL="${NEMOTRON_ASR_URL:-http://127.0.0.1:8767}"
JSON=0
INPUT=""

while [[ $# -gt 0 ]]; do
  case "$1" in
    --json) JSON=1; shift ;;
    --health)
      curl --fail --silent --show-error "$ASR_URL/ready"
      printf '\n'
      exit 0
      ;;
    -h|--help)
      sed -n '2,11p' "$0"
      exit 0
      ;;
    --*) printf 'Unknown option: %s\n' "$1" >&2; exit 2 ;;
    *)
      if [[ -n "$INPUT" ]]; then
        printf 'Only one audio file is supported.\n' >&2
        exit 2
      fi
      INPUT="$1"
      shift
      ;;
  esac
done

[[ -n "$INPUT" && -f "$INPUT" ]] || {
  printf 'Input audio file not found: %s\n' "${INPUT:-<none>}" >&2
  exit 2
}

if [[ "$JSON" -eq 1 ]]; then
  FORMAT="verbose_json"
else
  FORMAT="text"
fi

curl --fail --silent --show-error \
  --form "file=@${INPUT}" \
  --form "response_format=${FORMAT}" \
  "$ASR_URL/v1/audio/transcriptions"

if [[ "$JSON" -eq 0 ]]; then
  printf '\n'
fi
