#!/usr/bin/env bash
# Post-check for the evaluation bundle, run by agent-runner's check step:
#   post.sh <report.json> <results-dir>
# check_report.py checks the report against json-results.json, so a
# hallucinated or incomplete triage never reaches Slack, and prepares it. The
# skill's formatter then writes every failure, as Slack-sized messages, to
# $OUTPUT_DIR/digest.json for post-evaluation-to-slack. $OUTPUT_DIR is
# agent-runner's private staging directory, published only when this script
# succeeds, so the digest's presence is the signal to post.
set -euo pipefail

formatter=/etc/codex/skills/evaluate-e2e-results/scripts/slack_formatter.py
[[ -n "${OUTPUT_DIR:-}" ]] || { echo "ERROR: OUTPUT_DIR is required" >&2; exit 2; }

prepared="$(mktemp)"
python3 -I "$(dirname -- "$0")/check_report.py" "$1" "$2" >"$prepared"
python3 -I "$formatter" --split-chars "${SLACK_SPLIT_CHARS:-3500}" <"$prepared" \
  >"$OUTPUT_DIR/digest.json.tmp"
mv -f -- "$OUTPUT_DIR/digest.json.tmp" "$OUTPUT_DIR/digest.json"
