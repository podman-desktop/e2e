# agent-runner

A hardened base image and Tekton Task for running **headless Codex agents on CI**
(OpenShift Pipelines). The base carries the Codex CLI, the security policy and a
generic entrypoint, but no task of its own. Each CI job is a small **bundle**
image built `FROM agent-runner` that adds skills, a prompt and an output schema.

```
agent-runner (this directory)          bundle, e.g. evaluation-agent
├── Codex CLI 0.164.0 (pinned)          ├── /etc/codex/skills/<skill>/   skills
├── /etc/codex/requirements.toml       ├── /opt/agent/task/prompt.md
├── /etc/codex/managed_config.toml     ├── /opt/agent/task/output.schema.json
├── /usr/local/bin/agent-runner        └── /opt/agent/task/post.sh      (optional)
└── tkn/task.yaml  (run-agent Task)
```

The security policy lives in one place and every bundle inherits it. Adding a new
CI agent is content only (Markdown + JSON schema), with no new shell, image
hardening or Tekton YAML to review.

## Bundle contract

| Path in the bundle image | Required | Purpose |
|---|---|---|
| `/opt/agent/task/prompt.md` | yes | The request. `{{INPUT_DIR}}` is replaced with the input path; a prompt that uses it needs an input. Name the skill explicitly (`$skill-name`). |
| `/opt/agent/task/output.schema.json` | yes | JSON schema the final answer must match (`codex exec --output-schema`). |
| `/opt/agent/task/post.sh` | no | Bundle-specific checks; must be executable (a non-executable file fails with exit 2). Run as `post.sh <report.json> [<input-dir>]` (the input dir only when there is one) in the check step, without the API key. Non-zero fails the check. When `OUTPUT_DIR` is set it may write its outputs there; write the one a consumer acts on last, so a failed check leaves none. |
| `/etc/codex/skills/<name>/` | no | Skills, in Codex's admin skill location (root-owned, read-only). |

Runtime environment:

| Variable | Default | Meaning |
|---|---|---|
| `INPUT_DIR` | — | Optional directory the agent works on (read-only mount). Leave it unset for a job that needs no input data. |
| `CODEX_API_KEY` | — (required) | OpenAI API key. See [Secrets](#secrets). |
| `AGENT_MODEL` | `gpt-6-luna` | Model alias or id. |
| `AGENT_REASONING_EFFORT` | `high` | Model reasoning effort: `none`, `minimal`, `low`, `medium`, `high` or `xhigh`. Higher costs more tokens and time. |
| `AGENT_TIMEOUT` | `12m` | Hard wall-clock limit for the agent (GNU `timeout` syntax). |
| `AGENT_POST_TIMEOUT` | `1m` | Hard wall-clock limit for `post.sh`. Keep `AGENT_TIMEOUT` + `AGENT_POST_TIMEOUT` plus the image pull below the pipelineTask timeout (15m in the examples): a TaskRun killed by that timeout fails despite `onError: continue`. |
| `AGENT_REPORT` | `$AGENT_STATE_DIR/report.json` | Where `run` writes the agent's answer and `check` reads it. |
| `OUTPUT_DIR` | — | Optional writable directory for the outputs. `check` owns only `OUTPUT_DIR/agent-runner/`: it removes it first and, once every check has passed, publishes `report.json` and the files `post.sh` wrote there. It stages them in `OUTPUT_DIR/.agent-runner.tmp/`, also its own, and touches nothing else in `OUTPUT_DIR`. |
| `AGENT_EXIT_CODE` | — (`check` only) | The agent's exit code. `check` stops unless it is `0`. |
| `AGENT_EXIT_CODE_FILE` | — (`check` only) | A file holding the agent's exit code, used instead of `AGENT_EXIT_CODE` (the Tekton step's `exitCode` file). `check` reads it after removing the previous outputs: at most a few bytes of a regular file, not a link or FIFO. |
| `PIPELINE_NAME`, `ARTIFACTS_URL` | — | Run metadata for bundles that link back to the run. |
| `RUN_INFO` | — | Free-form `key=value` lines describing the run, for the bundle to report. agent-runner does not read them. |

The entrypoint has two parts, and the Tekton Task runs each in its own step:

- **`agent-runner run`**, the model: validate the configuration (an
  `INPUT_DIR`, when set, must be readable) → create a fresh Codex home →
  `exec timeout … codex exec --ephemeral --output-schema … -o $AGENT_REPORT`.
- **`agent-runner check`**, no model and no key: remove
  `OUTPUT_DIR/agent-runner` → stop unless the agent exited 0 → read the
  report once into a private copy (a regular file, not a link or FIFO, of at
  most 1 MiB) → require exactly one JSON object in that copy → print it to
  the log and stage it, re-serialized, as `report.json` in a private directory
  → run `post.sh` under its own timeout, in a fresh `HOME` and working
  directory, with `OUTPUT_DIR` set to that private directory → publish the
  directory as `OUTPUT_DIR/agent-runner` in one rename.

With no argument (a local `podman run`) it runs both, one after the other, in
one container. That mode has no boundary between the agent and the check: a
process the agent leaves behind is still there while the check runs.

Exit codes: `2` bad configuration, `124` timeout, any other non-zero is an agent
or post-check failure. A failure leaves no `OUTPUT_DIR/agent-runner` for a
consumer to act on, and a success publishes all of its files at once. In Tekton both steps have `onError: continue`: the exit code is
recorded on the step and the TaskRun still succeeds, so the advisory agent
never fails the PipelineRun. The one exception is a wrong pod identity, which
[`verify-identity`](#running-in-openshift-pipelines) treats as a configuration
error.

## Adding a bundle

1. Write the skill under `.skills/<name>/` (`SKILL.md` + optional `scripts/`,
   `references/`).
2. Create `<bundle>/task/prompt.md` and `<bundle>/task/output.schema.json`. Add
   `post.sh` if the answer can be checked against the input.
3. Add a Containerfile:

   ```dockerfile
   ARG AGENT_RUNNER_IMAGE=ghcr.io/podman-desktop/agent-runner:v0.1.0
   FROM ${AGENT_RUNNER_IMAGE}
   USER 0
   COPY .skills/<name> /etc/codex/skills/<name>
   COPY <bundle>/task/ /opt/agent/task/
   RUN chmod -R a+rX,go-w /etc/codex/skills /opt/agent/task
   USER 1001
   ```

4. Run it with the `run-agent` Task and `image: <your bundle>`.

`evaluation-agent/` is the reference bundle.

## Running in OpenShift Pipelines

`tkn/task.yaml` is a generic `run-agent` Task. It needs Tekton Pipelines 0.50 or
later, where step `onError` is stable and isolated (step-level) workspaces are
on with the default `enable-api-fields: beta`. It is tested on OpenShift
Pipelines 1.20 (Tekton 1.3). A pipeline uses it like this:

```yaml
tasks:
- name: evaluate-results
  runAfter: [podman-desktop-runner]
  timeout: 15m
  # Tekton substitutes a result in subPath only when a param or when
  # expression of this task also uses it.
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
  - {name: input-path, value: podman-desktop}
  - {name: api-key-secret, value: codex-api-key}
  - {name: api-key-secret-key, value: api-key}
  - {name: pipeline-name, value: $(context.pipelineRun.name)}
  workspaces:
  - name: input
    workspace: pipelines-data
    # Only this run's results; other runs on the shared PVC stay invisible.
    subPath: $(tasks.correlate.results.workspace-resources-path)/qe-results
```

The `input` workspace is optional. A job that needs no input data leaves it
unbound, along with `input-path` and the `when` expression, and the agent then
has no PVC mounted at all.

The `output` workspace is optional too. Bind it to a per-run directory when a
later task consumes the outputs, e.g. a Slack task that posts a digest:

```yaml
  - name: output
    workspace: pipelines-data
    subPath: $(tasks.correlate.results.workspace-resources-path)/evaluation
```

Upgrade the Task and the bundle image together: the image holds the entrypoint
the Task calls. With an image built on an older agent-runner, `check` may not
find the agent's exit code, and then it publishes nothing while the PipelineRun
still succeeds.

The Task has no results: the outputs are files in this workspace's
`agent-runner/` directory, and their presence is the signal. The agent never sees the workspace. It runs in the
`agent` step and passes only its answer to the `check` step, through a
pod-local volume. `check` runs in a new container, without the key, with its
own `/tmp` and `HOME`, and it is the only step that mounts the `output`
workspace, so only bundle code writes the outputs, and only after the report
passed its checks. `check` does not rely on the agent having ended: Tekton
starts a step when the previous one writes its completion file in
`/tekton/run`, which the agent step can write itself. So `check` reads the
report once, into a private copy, and everything it checks and publishes comes
from that copy.

The task runs under its own ServiceAccount, which the namespace that runs the
pipeline creates. It holds no RoleBindings and mounts no token, so a
prompt-injected agent cannot read Secrets, start pods or change pipelines:

```yaml
apiVersion: v1
kind: ServiceAccount
metadata:
  name: agent-runner
automountServiceAccountToken: false
```

The PipelineRun binds it to that task only:

```yaml
apiVersion: tekton.dev/v1
kind: PipelineRun
spec:
  taskRunSpecs:
  - pipelineTaskName: evaluate-results
    serviceAccountName: agent-runner
    podTemplate:
      automountServiceAccountToken: false
```

In a `tekton.dev/v1beta1` PipelineRun the fields are `taskServiceAccountName`
and `taskPodTemplate`. The API silently drops the v1 names there.

A Task cannot choose its ServiceAccount, so the binding depends on every
PipelineRun. Without it the task would run as the namespace's default
ServiceAccount (`pipeline` on OpenShift Pipelines), which can read Secrets and
create pods, with its token mounted. The first step, `verify-identity`, checks
the pod before the agent starts. If the pod runs as any ServiceAccount other
than `agent-runner`, or has an API token mounted, it fails the TaskRun, and the
agent and its key never run. The name is fixed, not a param, so a PipelineTask
cannot point the check at a ServiceAccount with more rights. This is a
configuration error, so unlike an agent failure it does fail the PipelineRun.

To check what the ServiceAccount can do (every answer should be `no`):

```bash
bash -c 'for a in "get secrets" "create pods" "create pods/exec" "get pods/log" "create pipelineruns.tekton.dev" "get configmaps"; do echo "$a: $(oc auth can-i $a --as=system:serviceaccount:$(oc project -q):agent-runner)"; done'
```

### Secrets

The Task reads one Secret: the required `api-key-secret` param names it and
`api-key-secret-key` names the key that holds the OpenAI key, so an existing
Secret can be used as it is. Use a **dedicated OpenAI project key with an
enforced spend limit** (a hard limit that blocks requests, not only an alert),
used only by CI agents, so that a leaked key costs about that limit (usage can
overshoot it a little while enforcement catches up) and can be rotated without
touching anything else:

```bash
oc create secret generic codex-api-key --from-literal=api-key="$OPENAI_PROJECT_KEY"
```

Don't give the agent pod any other credential. Reporting (Slack, etc.) runs in
a separate Task that reads the `output` workspace and never gets the model key.

One exception is outside the Task's control: Tekton copies docker-type secrets
linked to the ServiceAccount into `/tekton/creds-secrets` and the step's `HOME`
(`/tekton/home`), where the agent can read them. On OpenShift every
ServiceAccount gets such an image-pull secret for the internal registry, and it
holds a token for `agent-runner` itself. That is why the ServiceAccount must
have no RoleBindings: whatever that token can do, a prompt-injected agent can
do. Link no other secrets to `agent-runner`.

## Security model

**Threat model.** Agent input is CI output: logs, page snapshots and traces.
Any of it can contain text that steers the model (prompt injection), and the
model can simply make a wrong call. We can't make the model trustworthy, so we
make it **harmless**: the pod limits what it can reach, Codex config limits what
it tries, and the only credential it is given is spend-capped (see
[Secrets](#secrets) for the image-pull secret OpenShift adds).

| Asset | Protected by |
|---|---|
| Kubernetes API, other secrets | ServiceAccount without RoleBindings or a mounted token; `verify-identity` stops the task if the pod runs as anything else |
| Other runs' data on the shared PVC | Read-only workspace bound with a run-scoped `subPath` |
| The image and its policy | Non-root, `readOnlyRootFilesystem`, root-owned `/etc/codex`, no privilege escalation, all capabilities dropped, `seccompProfile: RuntimeDefault` |
| The model API key | Excluded from every command the model runs; dedicated project key with a spend limit |
| Other services (Slack, ...) | Their credentials live only in separate Tasks |
| Outputs (what reaches Slack, etc.) | Written only by the `check` step, a new container without the key and the only one that mounts the `output` workspace, after `post.sh` accepts the report |
| Pipeline result | Hard timeouts; `onError: continue` keeps the advisory agent from failing the run |

### Codex policy (`codex/`)

- **`requirements.toml`** is Codex's enforced admin layer: user config, profiles
  and `-c` flags cannot loosen it.
  - Approval is `never` only, because nobody is there to approve.
  - Web search is disabled, and all MCP servers are disabled (empty `[mcp_servers]`).
    These are the two built-in ways to move data that shell rules don't cover.
  - `forbidden` rules cover network clients, `git`, package managers and environment dumps.
- **`managed_config.toml`** holds the defaults that override user config:
  - `approval_policy = "never"` and `sandbox_mode = "danger-full-access"` (see below).
  - History persistence off, and no update checks.
  - `shell_environment_policy` drops `*KEY*`, `*TOKEN*`, `*SECRET*`, `*PASSWORD*`,
    `*CREDENTIAL*` and `*WEBHOOK*` variables from every command the model runs.
- **The image** has no `curl`, `wget`, `git`, `ssh`, `npm` or package manager.
  The rules are a second line, not the only one.

### Inner sandbox

Codex's own sandbox (bubblewrap + seccomp) needs user namespaces, which an
OpenShift Pipelines pod can't create. The fix would be `hostUsers: false` with
the `restricted-v3` or `nested-container` SCC, but Tekton's pod template doesn't
expose `hostUsers` yet (SRVKP-9726). We don't weaken the cluster to make it start,
and Codex's guidance allows `danger-full-access` inside an isolated container.
So **the pod is the sandbox**.

Upgrade path, once user namespaces are available to TaskRuns: replace
`sandbox_mode` in `managed_config.toml` with a permission profile (read-only
filesystem except the output directory, `network.enabled = false`) and restrict
`allowed_permission_profiles` in `requirements.toml`. Bundles change nothing.

### Residual risks (accepted)

- **The rules are a blocklist.** Codex has no default-deny, and an `allow` rule
  would run a command *outside* any sandbox. Skills need `python3`, so a
  determined injection can still open an HTTPS connection with the Python
  standard library. What it could send is the read-only input and, at worst,
  the spend-capped API key.
- **The key is in the Codex process environment.** A command can still read
  `/proc/<pid>/environ` as the same UID. The spend cap and rotation bound this.
- **The agent can fake its exit status.** Its step can write its own completion
  and exit-code files in `/tekton/run`, and a Task has no signal it could not
  write. So outputs do not prove that the agent finished: a run that then fails
  or times out may have published a report. It gains no more than that. The agent
  writes the report anyway, and `check` validates it whatever the exit code says.
- **Egress is not restricted.** NetworkPolicy filters by IP and the model API is
  behind a CDN, so it can't tell "OpenAI" from "any HTTPS host". If needed, add a
  pod-label NetworkPolicy (port 443 to non-cluster CIDRs + DNS) or an egress
  proxy / EgressFirewall `dnsName` rule agreed with the namespace owners.

## Build

```bash
make oci-build                          # ghcr.io/podman-desktop/agent-runner:v$(VERSION), linux/amd64
make oci-build PLATFORM=linux/arm64 IMG=localhost/agent-runner:dev   # local testing on Apple Silicon
make test                               # tests of entrypoint.sh; needs Linux
make test-image IMG=localhost/agent-runner:dev   # the same tests inside the image, e.g. on macOS
make oci-push
make tkn-push                           # run-agent Task bundle
```

## Local run

The same restrictions as the cluster pod, with rootless Podman:

```bash
mkdir -p out
podman run --rm --read-only --tmpfs /tmp --tmpfs /var/lib/agent-runner:U \
  --userns=keep-id --cap-drop ALL --security-opt no-new-privileges \
  -e CODEX_API_KEY -e INPUT_DIR=/in -v ./results:/in:ro,Z \
  -e OUTPUT_DIR=/out -v ./out:/out:Z \
  ghcr.io/podman-desktop/evaluation-agent:v0.2.0
```

This runs `run` and then `check` in one container (see the flow above), so it
lacks the container boundary of the Tekton Task. The outputs land in
`out/agent-runner/`.

`--userns=keep-id` runs the container as your own UID, so it can write `out/`.
`:U` gives that UID the state tmpfs, which the image leaves to group 0 for
OpenShift. OpenShift runs it as an arbitrary UID in group 0 instead; `--user
1000770000:0` reproduces that only with rootful Podman, where that UID needs
write access to `out/`. With rootful Podman (on Linux, or a rootful Podman
machine), `keep-id` runs as root, so use the `--user` form there.
