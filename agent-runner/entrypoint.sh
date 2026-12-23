#!/usr/bin/env bash
# Generic headless Codex runner for the task bundle in $AGENT_TASK_DIR:
#   prompt.md           required; {{INPUT_DIR}} is replaced with the input path
#   output.schema.json  required; the final answer must match it
#   post.sh             optional, executable; post.sh <report.json> [<input-dir>]
#
#   agent-runner run    the model only; its answer goes to $AGENT_REPORT
#   agent-runner check  no model and no key: checks $AGENT_REPORT, runs post.sh,
#                       and only then publishes report.json and post.sh's files
#                       in $OUTPUT_DIR/agent-runner
#   agent-runner        both, one after the other (local runs)
# In Tekton, run and check are separate steps: check has no key, is the only
# one that mounts the outputs, and checks its own copy of the report.
# Exit codes: 2 bad configuration, 124 timeout, other non-zero failure.
set -euo pipefail

log() { printf '%s\n' "$*" >&2; }
die() { log "ERROR: $2"; exit "$1"; }
# GNU timeout treats 0 as "no limit", so require a non-zero duration.
is_duration() { [[ "$1" =~ ^[0-9]+([.][0-9]+)?[smhd]?$ && "$1" =~ [1-9] ]]; }
# run and check change directory, so every path is made absolute first: a
# relative one would name another place, or nothing, after the cd.
absolute() { if [[ "$1" == /* ]]; then printf '%s' "$1"; else printf '%s/%s' "$PWD" "$1"; fi; }

task_dir="$(absolute "${AGENT_TASK_DIR:-/opt/agent/task}")"
state_root="$(absolute "${AGENT_STATE_DIR:-/var/lib/agent-runner}")"
report="$(absolute "${AGENT_REPORT:-$state_root/report.json}")"
exit_code_file="${AGENT_EXIT_CODE_FILE:+$(absolute "$AGENT_EXIT_CODE_FILE")}"
max_report_bytes=$((1024 * 1024))
# The entry the runner owns in $OUTPUT_DIR. It replaces it whole, through its
# staging copy .agent-runner.tmp, and touches nothing else there, whatever the
# workspace is bound to. The copy's name is fixed so that a later attempt removes
# what a killed one left.
out_name=agent-runner

# INPUT_DIR is optional: a job without input data runs with nothing mounted.
resolve_input() {
  if [[ -z "${INPUT_DIR:-}" ]]; then
    ! grep -qF '{{INPUT_DIR}}' "$task_dir/prompt.md" \
      || die 2 "prompt.md uses {{INPUT_DIR}} but no INPUT_DIR was given"
    unset INPUT_DIR
    return
  fi
  [[ -d "$INPUT_DIR" && -r "$INPUT_DIR" ]] \
    || die 2 "INPUT_DIR must name a readable directory: '$INPUT_DIR'"
  INPUT_DIR="$(cd -- "$INPUT_DIR" && pwd -P)"
  export INPUT_DIR
}

run() {
  local model="${AGENT_MODEL:-gpt-6-luna}" effort="${AGENT_REASONING_EFFORT:-high}"
  local agent_timeout="${AGENT_TIMEOUT:-12m}" run_dir prompt model_toml

  [[ -n "${CODEX_API_KEY:-}" ]] || die 2 "CODEX_API_KEY is required"
  [[ -r "$task_dir/prompt.md" ]] || die 2 "bundle has no $task_dir/prompt.md"
  [[ -r "$task_dir/output.schema.json" ]] || die 2 "bundle has no $task_dir/output.schema.json"
  resolve_input
  is_duration "$agent_timeout" || die 2 "AGENT_TIMEOUT must be a positive duration, e.g. 5m"
  [[ "$effort" =~ ^(none|minimal|low|medium|high|xhigh)$ ]] \
    || die 2 "AGENT_REASONING_EFFORT must be one of none|minimal|low|medium|high|xhigh"
  [[ -d "$state_root" && -w "$state_root" ]] \
    || die 2 "mount a writable directory at AGENT_STATE_DIR ($state_root)"
  [[ -d "${report%/*}" && -w "${report%/*}" ]] \
    || die 2 "AGENT_REPORT must be in a writable directory ($report)"

  # A fresh Codex home per run: no config, auth or history carries over. Codex
  # refuses helper executables under the system temp dir, hence the state root.
  run_dir="$(mktemp -d "$state_root/run.XXXXXXXX")"
  mkdir -p "$run_dir/home" "$run_dir/cache" "$run_dir/work"
  rm -f -- "$report"

  prompt="$(<"$task_dir/prompt.md")"
  # bash 5.2+ would expand a '&' in the path to the matched text.
  shopt -u patsub_replacement 2>/dev/null || true
  prompt="${prompt//'{{INPUT_DIR}}'/${INPUT_DIR:-}}"
  # Encode the model as a TOML string so the value cannot inject other config.
  model_toml="$(jq -Rn --arg m "$model" '$m')"

  log "agent-runner: model=$model effort=$effort timeout=$agent_timeout input=${INPUT_DIR:-none}"
  cd "$run_dir/work"
  # exec: Tekton's TERM goes to timeout, which passes it on to Codex.
  # --: a prompt may start with a dash (a Markdown list or front matter).
  exec env CODEX_HOME="$run_dir/home" XDG_CACHE_HOME="$run_dir/cache" \
    timeout --signal=TERM --kill-after=10s "$agent_timeout" \
    codex exec -c "model=$model_toml" -c "model_reasoning_effort=\"$effort\"" \
      --ephemeral --skip-git-repo-check \
      --output-schema "$task_dir/output.schema.json" \
      --output-last-message "$report" -- "$prompt" </dev/null
}

check() {
  local post_timeout="${AGENT_POST_TIMEOUT:-1m}" work stage copy rc=0

  # Only bundle code runs here; it never needs the model credential.
  unset CODEX_API_KEY
  # Before any other check: nothing from an earlier attempt may pass for this
  # run's output, whichever way this run fails.
  if [[ -n "${OUTPUT_DIR:-}" ]]; then
    [[ -d "$OUTPUT_DIR" && -w "$OUTPUT_DIR" ]] \
      || die 2 "OUTPUT_DIR must name a writable directory: '$OUTPUT_DIR'"
    OUTPUT_DIR="$(absolute "$OUTPUT_DIR")"
    rm -rf -- "${OUTPUT_DIR:?}/$out_name" "${OUTPUT_DIR:?}/.$out_name.tmp"
  fi
  is_duration "$post_timeout" || die 2 "AGENT_POST_TIMEOUT must be a positive duration, e.g. 1m"
  # A post-check that can't run must not be skipped silently.
  [[ ! -e "$task_dir/post.sh" || -x "$task_dir/post.sh" ]] \
    || die 2 "bundle has $task_dir/post.sh but it is not executable"
  resolve_input
  # A fresh HOME and working directory: the agent may have written to the ones
  # it had (jq, for one, loads ~/.jq). The outputs are staged here and published
  # only once every check has passed.
  work="$(mktemp -d)"
  stage="$work/out"
  mkdir "$stage"
  export HOME="$work"
  cd "$work"

  # The exit code only saves a pointless check; the report is checked anyway.
  # In Tekton it is a file in the agent step's metadata, which the agent can
  # write too: read it only now, after the cleanup above, and read at most a few
  # bytes of a regular file, without following a link or blocking on a FIFO.
  if [[ -n "$exit_code_file" ]]; then
    AGENT_EXIT_CODE="$(python3 -I - "$exit_code_file" <<'PY'
import os, re, stat, sys
try:
    fd = os.open(sys.argv[1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
except OSError:
    sys.exit(1)
with os.fdopen(fd, "rb") as f:
    if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
        sys.exit(1)
    data = f.read(5)
if not re.fullmatch(rb"[0-9]{1,3}\n?", data):
    sys.exit(1)
print(int(data))
PY
    )" || AGENT_EXIT_CODE=""
  fi
  # Not a number means it could not be read: a configuration error.
  case "${AGENT_EXIT_CODE:-}" in
    0) ;;
    124) die 124 "agent timed out" ;;
    "" | *[!0-9]*) die 2 "could not read the agent's exit code${exit_code_file:+ from $exit_code_file} (got '${AGENT_EXIT_CODE:-}')" ;;
    *) die 1 "agent exited with code $AGENT_EXIT_CODE" ;;
  esac
  # The agent can still be running here: it can write its step's completion
  # files in /tekton/run and start this step early. So its report is read once,
  # into a private copy that every check below uses: not through a link, not
  # from a FIFO, at most max_report_bytes.
  copy="$work/report.json"
  python3 -I - "$report" "$copy" "$max_report_bytes" <<'PY' || exit 1
import errno, os, stat, sys

src, dst, limit = sys.argv[1], sys.argv[2], int(sys.argv[3])
try:
    fd = os.open(src, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
except FileNotFoundError:
    sys.exit(f"ERROR: agent wrote no report at {src}")
except OSError as e:
    sys.exit("ERROR: report is a link" if e.errno == errno.ELOOP
             else f"ERROR: cannot open the report: {e.strerror}")
with os.fdopen(fd, "rb") as f:
    if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
        sys.exit("ERROR: report is not a regular file")
    data = f.read(limit + 1)
if len(data) > limit:
    sys.exit(f"ERROR: report is over {limit} bytes")
with open(dst, "wb") as f:
    f.write(data)
PY
  # Exactly one value, an object: jq -e alone judges only the last of several.
  jq -se 'length == 1 and (.[0] | type == "object")' "$copy" >/dev/null 2>&1 \
    || die 1 "agent did not return one JSON object; first bytes: $(head -c 300 -- "$copy")"
  # Re-serialized from the same copy: what is published is what was checked.
  jq . "$copy" >"$stage/report.json"

  # The full report always goes to the log.
  cat "$stage/report.json"

  if [[ -e "$task_dir/post.sh" ]]; then
    # Its own deadline keeps a hung check inside the pipelineTask timeout. It
    # writes its files to the staging directory, not to the workspace.
    OUTPUT_DIR="$stage" timeout --signal=TERM --kill-after=5s "$post_timeout" \
      "$task_dir/post.sh" "$stage/report.json" ${INPUT_DIR:+"$INPUT_DIR"} || rc=$?
    (( rc != 124 )) || die 124 "post-check timed out after $post_timeout"
    (( rc == 0 )) || die 1 "post-check failed (exit $rc)"
  fi
  publish "$stage"
  log "agent-runner: report checked"
}

# Publishes the staged outputs as $OUTPUT_DIR/agent-runner in one rename, so a
# consumer sees all of them or none.
publish() {
  [[ -n "${OUTPUT_DIR:-}" ]] || return 0
  cp -R -- "$1" "$OUTPUT_DIR/.$out_name.tmp"
  mv -T -- "$OUTPUT_DIR/.$out_name.tmp" "$OUTPUT_DIR/$out_name"
}

case "${1:-}" in
  run) run ;;
  check) check ;;
  # Local runs: both in one container, which has no boundary between them.
  "")
    rc=0
    "$0" run || rc=$?
    # This run's status only: an inherited file would win over it, and a run that
    # failed early has left an older report in place.
    exec env -u CODEX_API_KEY -u AGENT_EXIT_CODE_FILE AGENT_EXIT_CODE="$rc" "$0" check
    ;;
  *) die 2 "usage: agent-runner [run|check]" ;;
esac
