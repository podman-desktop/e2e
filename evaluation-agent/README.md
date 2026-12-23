# evaluation-agent

An [agent-runner](../agent-runner/README.md) bundle that triages Podman Desktop
E2E failures. It reads the Playwright results of a run (`json-results.json`,
`error-context.md`, traces), classifies each failure with the
[`evaluate-e2e-results`](../.skills/evaluate-e2e-results/SKILL.md) skill, and
produces:

- the full JSON report (schema: `task/output.schema.json`) in the log of
  run-agent's check step, and as `agent-runner/report.json` in its `output`
  workspace;
- `agent-runner/digest.json` in that workspace, which `tkn/slack-task.yaml` posts to a Slack
  Workflow Builder trigger: an overview of the run, then each failure group,
  worst first, with its reason once and every test it hit, in Slack-sized
  messages. It is written only when the report passed its checks, so its
  presence is the go/no-go for the Slack task.

## Layout

| File | Role |
|---|---|
| `Containerfile` | `FROM agent-runner`, adds the skill and `task/` |
| `task/prompt.md` | Asks for the skill on `{{INPUT_DIR}}` and states the null/omission conventions of the schema |
| `task/output.schema.json` | Strict report schema: summary, failures, skipped analysis, platform |
| `task/post.sh` | Run by run-agent's check step: `check_report.py`, then the skill's formatter into `$OUTPUT_DIR/digest.json` |
| `task/check_report.py` | Checks the report against `json-results.json` and prepares it for the formatter (stdlib only, `python3 -I`) |
| `task/tests/` | Unit tests for `check_report.py`: `make test` |
| `tkn/slack-task.yaml` | `post-evaluation-to-slack`: posts the digest messages in order; holds the Slack secret only |

## What `check_report.py` checks

The output schema checks the report's shape. `check_report.py` checks that it
describes *this* run, so a hallucinated or incomplete triage never reaches
Slack:

- `summary.passed/failed/skipped/flaky/total` equal Playwright's
  `stats.expected/unexpected/skipped/flaky` (and their sum);
- `summary.duration_s` matches `stats.duration` (ms → s, ±0.02);
- `failures` lists every failed test, counted as the skill's Step 1 counts them:
  a spec that failed for good in at least one Playwright project (a project that
  passed on a retry does not count, a `test.fail()` test that passed does), once
  however many projects it failed in;
- each entry stands for a failed test of its own, matched by title and spec file
  name, then by describe path and directory when tests share those. An entry
  with no failed test left to match, or that names a test that did not fail, is
  rejected;
- every top-level error in `json-results.json` (`globalSetup`, a spec file that
  does not load, a teardown) has an entry too, whether or not tests failed. The
  same message from two files is two errors. The check counts these entries; it
  cannot tell which error each one describes;
- only what is past the skill's 20-failure budget may be left out (the errors
  count first, then the tests in report order), and `truncated_count` accounts
  for each one;
- `skipped_analysis` is present when `skipped > 0`, and its `total_skipped` and
  the sum of its three kinds equal `skipped`.

Then it removes the null fields that the schema requires and the skill omits,
and `platform.ci_url`, which only the model vouches for (the digest links the
run from `ARTIFACTS_URL`). It adds the run's start time and, when the skill hit
its 20-failure budget, the failures it never reached (from `json-results.json`,
listed without a verdict). `post.sh` passes the result to the skill's
`scripts/slack_formatter.py --split-chars 3500`, which writes every failure,
nothing left out, to `$OUTPUT_DIR/digest.json` (`{"parts": [...]}`).

The digest header names the run from `RUN_INFO` (run-agent's `run-info` param,
set on the check step):
`pd_version`, `trigger`, `os`, `os_version`, `arch`, `podman_version`,
`provider`, `rootful`, `user_networking`. Without it, the formatter guesses OS and
backend from `PIPELINE_NAME`.

## Pipeline wiring

A pipelineTask timeout also counts scheduling and the volume attach (6 minutes
in one run), and it fails the PipelineRun whatever `onError` says. So the
timeouts below are well above the limits the tasks keep themselves: 12m for the
agent, 90 s for Slack.

The evaluation runs as the generic `run-agent` Task with this image. Slack
delivery is a separate TaskRun that gets the digest (read-only) and the
webhook, but never the model key or the results. The two Tasks share only the
run's `evaluation/` directory on the PVC: run-agent publishes its outputs as
`evaluation/agent-runner/`, which is what the Slack task reads. run-agent has
no Tekton results:

```yaml
- name: evaluate-results
  runAfter: [podman-desktop-runner]
  timeout: 25m
  # Makes Tekton resolve the result used in subPath below.
  when:
  - {input: $(tasks.correlate.results.workspace-resources-path), operator: notin, values: [""]}
  taskRef:
    resolver: bundles
    params:
    - {name: bundle, value: ghcr.io/podman-desktop/agent-runner-tkn:v0.1.0}
    - {name: name, value: run-agent}
    - {name: kind, value: task}
  params:
  - {name: image, value: ghcr.io/podman-desktop/evaluation-agent:v0.2.0}
  - {name: input-path, value: podman-desktop}   # Playwright output inside qe-results
  - {name: api-key-secret, value: codex-api-key}
  - {name: api-key-secret-key, value: api-key}
  - {name: pipeline-name, value: $(context.pipelineRun.name)}
  - {name: artifacts-url, value: $(params.artifacts-url)}
  - name: run-info
    value: |
      pd_version=$(params.tag-name)
      trigger=$(params.trigger-event)
      os=$(tasks.host-info.results.os)
      podman_version=$(params.podman-version)
      provider=$(params.podman-provider)
  workspaces:
  - name: input
    workspace: pipelines-data
    subPath: $(tasks.correlate.results.workspace-resources-path)/qe-results
  - name: output
    workspace: pipelines-data
    subPath: $(tasks.correlate.results.workspace-resources-path)/evaluation

- name: post-evaluation-to-slack
  runAfter: [evaluate-results]
  timeout: 10m
  # Makes Tekton resolve the result used in subPath below.
  when:
  - {input: $(tasks.correlate.results.workspace-resources-path), operator: notin, values: [""]}
  taskRef:
    resolver: bundles
    params:
    - {name: bundle, value: ghcr.io/podman-desktop/evaluation-agent-tkn:v0.2.0}
    - {name: name, value: post-evaluation-to-slack}
    - {name: kind, value: task}
  workspaces:
  - name: digest
    workspace: pipelines-data
    subPath: $(tasks.correlate.results.workspace-resources-path)/evaluation/agent-runner
```

The Slack task needs the same `when` on the `correlate` result as
`evaluate-results`, because its subPath uses the same result. It posts each message of
`digest.json` in order, 2 s apart, at most 15 per run (the 15th says how many
more were left out). Without `digest.json` (the evaluation failed or was
skipped) it posts nothing and succeeds. It stops posting after 90 s, even in
the middle of a request, so a slow or unreachable Slack cannot run it into its
pipelineTask timeout, which would fail the PipelineRun.

Bind the `agent-runner` ServiceAccount (no token) to both tasks with
`taskRunSpecs`, as shown in the agent-runner README.

Secrets (created by the namespace owner):

- A dedicated, spend-limited OpenAI project key, in the Secret and key named by
  `api-key-secret` and `api-key-secret-key` (`codex-api-key` and `api-key` above).
- `slack-webhook`, key `url`: the Workflow Builder trigger URL. The trigger takes
  one flat variable (default `text`); there is no Slack app or incoming webhook.

## Build and run locally

```bash
# Base + bundle, for local testing on Apple Silicon
make oci-build-all PLATFORM=linux/arm64 \
  AGENT_RUNNER_IMAGE=localhost/agent-runner:dev IMG=localhost/evaluation-agent:dev

mkdir -p out
podman run --rm --read-only --tmpfs /tmp --tmpfs /var/lib/agent-runner:U \
  --userns=keep-id --cap-drop ALL --security-opt no-new-privileges \
  -e CODEX_API_KEY -e INPUT_DIR=/in -e OUTPUT_DIR=/out \
  -v ./results/podman-desktop:/in:ro,Z -v ./out:/out:Z localhost/evaluation-agent:dev
```

When the report passed its checks, `out/agent-runner/` holds `report.json` and
`digest.json`; otherwise there is no `out/agent-runner/`. `make test` runs the unit tests of the report check.
`--userns=keep-id` is for rootless Podman; see the agent-runner README's
"Local run" for rootful Podman.

Release: `make oci-build oci-push tkn-push VERSION=x.y.z` (amd64 by default).
