"""Tests for entrypoint.sh's output contract:  python3 -m unittest discover -s tests

They run the real script with temporary directories and a stub codex, and check
the exit status and the files left in OUTPUT_DIR. The script needs jq, timeout
and mv -T, which macOS lacks: run them in the image there (make test-image).
"""
import json
import os
import shutil
import subprocess
import tempfile
import unittest

ENTRYPOINT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "entrypoint.sh")
REPORT = {"verdict": "ok"}

# Writes $STUB_ANSWER where codex would, and exits with $STUB_EXIT.
CODEX = """#!/usr/bin/env bash
[[ -n "$CODEX_API_KEY" ]] || exit 99
printf '%s\\0' "$@" >"$HOME/codex.args"
while (( $# )); do
  if [[ "$1" == --output-last-message ]]; then printf '%s' "$STUB_ANSWER" >"$2"; fi
  shift
done
exit "${STUB_EXIT:-0}"
"""
# Leaves an output behind even when it then rejects the report.
POST = """#!/usr/bin/env bash
[[ -z "${CODEX_API_KEY:-}" ]] || exit 98
echo '{"parts": ["new"]}' >"$OUTPUT_DIR/digest.json"
exit %d
"""


def has_tools():
    if not (shutil.which("jq") and shutil.which("timeout")):
        return False
    help_text = subprocess.run(["mv", "--help"], capture_output=True, text=True).stdout
    return "--no-target-directory" in help_text


# Never skipped on CI, where a skip would look like a pass.
@unittest.skipUnless(os.environ.get("CI") or has_tools(), "needs jq, timeout and mv -T: make test-image")
class EntrypointTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = tmp.name
        for d in ("bin", "task", "state", "in", "out/agent-runner", "tmp"):
            os.makedirs(self.path(d))
        self.write("bin/codex", CODEX, 0o755)
        # As in the image: on PATH and executable, since it calls itself again.
        shutil.copy(ENTRYPOINT, self.path("bin/agent-runner"))
        os.chmod(self.path("bin/agent-runner"), 0o755)
        self.write("task/prompt.md", "Evaluate {{INPUT_DIR}}")
        self.write("task/output.schema.json", "{}")
        self.write("task/post.sh", POST % 0, 0o755)
        # What an earlier attempt left: none of it may pass for this run's.
        self.write("state/report.json", json.dumps({"verdict": "old"}))
        self.write("out/agent-runner/digest.json", '{"parts": ["old"]}')
        self.write("out/agent-runner/old.txt", "old")
        os.mkdir(self.path("out/.agent-runner.tmp"))
        self.write("out/other.txt", "not the runner's")

    def path(self, name):
        return os.path.join(self.root, name)

    def write(self, name, text, mode=0o644):
        with open(self.path(name), "w") as f:
            f.write(text)
        os.chmod(self.path(name), mode)

    def runner(self, *args, **env):
        """Runs entrypoint.sh and returns (exit status, stderr)."""
        env = {"PATH": self.path("bin") + os.pathsep + os.environ["PATH"],
               "HOME": self.root, "TMPDIR": self.path("tmp"),
               "AGENT_TASK_DIR": self.path("task"), "AGENT_STATE_DIR": self.path("state"),
               "INPUT_DIR": self.path("in"), "OUTPUT_DIR": self.path("out"), **env}
        # The timeout turns a blocking read (a FIFO) into a failure.
        p = subprocess.run([self.path("bin/agent-runner"), *args], env=env, cwd=self.root, text=True,
                           stdin=subprocess.DEVNULL, capture_output=True, timeout=30)
        return p.returncode, p.stderr

    def check(self, **env):
        self.write("state/report.json", json.dumps(REPORT))
        return self.runner("check", **env)

    def assert_published(self):
        self.assertEqual(sorted(os.listdir(self.path("out"))), ["agent-runner", "other.txt"])
        self.assertEqual(sorted(os.listdir(self.path("out/agent-runner"))), ["digest.json", "report.json"])
        with open(self.path("out/agent-runner/report.json")) as f:
            self.assertEqual(json.load(f), REPORT)
        with open(self.path("out/agent-runner/digest.json")) as f:
            self.assertEqual(json.load(f), {"parts": ["new"]})

    def assert_nothing_published(self):
        """No old, new or half-written output, and nothing else touched."""
        self.assertEqual(os.listdir(self.path("out")), ["other.txt"])

    # check: the Tekton step

    def test_check_replaces_the_previous_outputs(self):
        for content in ("0", "0\n"):
            with self.subTest(content=content):
                self.write("code", content)
                rc, err = self.check(AGENT_EXIT_CODE_FILE=self.path("code"))
                self.assertEqual(rc, 0, err)
                self.assert_published()

    def test_check_accepts_relative_paths(self):
        self.write("code", "0")
        rc, err = self.check(AGENT_EXIT_CODE_FILE="code", OUTPUT_DIR="out", AGENT_TASK_DIR="task",
                             AGENT_STATE_DIR="state", INPUT_DIR="in")
        self.assertEqual(rc, 0, err)
        self.assert_published()

    def test_failed_agent_leaves_no_outputs(self):
        for code, expected in (("1", 1), ("137", 1), ("124", 124)):
            with self.subTest(code=code):
                os.makedirs(self.path("out/agent-runner"), exist_ok=True)
                self.write("out/agent-runner/digest.json", "old")
                self.write("code", code)
                rc, err = self.check(AGENT_EXIT_CODE_FILE=self.path("code"))
                self.assertEqual(rc, expected, err)
                self.assert_nothing_published()

    def test_malformed_exit_code_file_leaves_no_outputs(self):
        self.write("zero", "0")
        os.symlink("zero", self.path("link"))
        os.mkfifo(self.path("fifo"))
        os.mkdir(self.path("dir"))
        for name, content in (("empty", ""), ("word", "abc"), ("negative", "-1"), ("digits", "0000"),
                              ("two-lines", "0\n0\n"), ("large", "0" * (1 << 20))):
            self.write(name, content)
        for name in ("empty", "word", "negative", "digits", "two-lines", "large",
                     "link", "fifo", "dir", "missing"):
            with self.subTest(file=name):
                os.makedirs(self.path("out/agent-runner"), exist_ok=True)
                self.write("out/agent-runner/digest.json", "old")
                rc, err = self.check(AGENT_EXIT_CODE_FILE=self.path(name))
                self.assertEqual(rc, 2, err)
                self.assertIn("could not read the agent's exit code", err)
                self.assert_nothing_published()

    def test_missing_exit_code_leaves_no_outputs(self):
        rc, err = self.check()
        self.assertEqual(rc, 2, err)
        self.assert_nothing_published()

    def test_bad_configuration_leaves_no_outputs(self):
        rc, err = self.check(AGENT_EXIT_CODE="0", INPUT_DIR=self.path("nope"))
        self.assertEqual(rc, 2, err)
        self.assert_nothing_published()

    def test_rejected_post_check_leaves_no_outputs(self):
        self.write("task/post.sh", POST % 3, 0o755)
        rc, err = self.check(AGENT_EXIT_CODE="0")
        self.assertEqual(rc, 1, err)
        self.assertIn("post-check failed (exit 3)", err)
        self.assert_nothing_published()

    def test_bad_report_leaves_no_outputs(self):
        self.write("good.json", json.dumps(REPORT))
        cases = {"not JSON": "oops", "two objects": "{}{}", "an array": "[]",
                 "over 1 MiB": json.dumps({"a": "x" * (1 << 20)}), "link": None, "missing": None}
        for name, content in cases.items():
            with self.subTest(report=name):
                os.makedirs(self.path("out/agent-runner"), exist_ok=True)
                self.write("out/agent-runner/digest.json", "old")
                report = self.path(name)
                if name == "link":
                    os.symlink("good.json", report)
                elif content is not None:
                    self.write(name, content)
                rc, err = self.runner("check", AGENT_EXIT_CODE="0", AGENT_REPORT=report)
                self.assertEqual(rc, 1, err)
                self.assert_nothing_published()

    # no argument: run, then check, as in a local run

    def test_local_run_publishes(self):
        rc, err = self.runner(CODEX_API_KEY="fake", STUB_ANSWER=json.dumps(REPORT))
        self.assertEqual(rc, 0, err)
        self.assert_published()

    def test_prompt_may_start_with_a_dash(self):
        self.write("task/prompt.md", "- Evaluate {{INPUT_DIR}}")
        rc, err = self.runner(CODEX_API_KEY="fake", STUB_ANSWER=json.dumps(REPORT))
        self.assertEqual(rc, 0, err)
        with open(self.path("codex.args")) as f:
            args = f.read().split("\0")[:-1]
        # codex takes it for an option unless -- comes first.
        self.assertEqual(args[-2:], ["--", f"- Evaluate {os.path.realpath(self.path('in'))}"])

    def test_local_run_uses_its_own_exit_status(self):
        """A run that stops before Codex leaves the old report in place, so an
        inherited exit code must not stand in for the real one."""
        self.write("zero", "0")
        for name, env in (("file", {"AGENT_EXIT_CODE_FILE": self.path("zero")}),
                          ("variable", {"AGENT_EXIT_CODE": "0"})):
            with self.subTest(inherited=name):
                rc, err = self.runner(**env)
                self.assertNotEqual(rc, 0, err)
                self.assertIn("CODEX_API_KEY is required", err)
                self.assert_nothing_published()

    def test_local_run_with_failed_codex_leaves_no_outputs(self):
        rc, err = self.runner(CODEX_API_KEY="fake", STUB_ANSWER=json.dumps(REPORT), STUB_EXIT="7")
        self.assertEqual(rc, 1, err)
        self.assertIn("agent exited with code 7", err)
        self.assert_nothing_published()


if __name__ == "__main__":
    unittest.main()
