"""Tests for check_report.py:  python3 -m unittest discover -s task/tests"""
import json
import os
import subprocess
import sys
import tempfile
import unittest

TASK_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, TASK_DIR)
import check_report  # noqa: E402


def spec(title, ok, file="a.spec.ts", status="failed", line=1):
    """A Playwright spec with one test; a failed one retried twice."""
    results = [{"status": status}, {"status": status}] if not ok else [{"status": "passed"}]
    return {"title": title, "ok": ok, "file": file, "line": line, "tests": [{"results": results}]}


def results(suites, errors=(), skipped=0, duration=1000):
    passed = failed = 0

    def walk(ss):
        nonlocal passed, failed
        for s in ss:
            for sp in s.get("specs", []):
                if sp["ok"]:
                    passed += 1
                else:
                    failed += 1
            walk(s.get("suites", []))

    walk(suites)
    return {"suites": suites, "errors": list(errors),
            "stats": {"expected": passed, "unexpected": failed, "skipped": skipped, "flaky": 0,
                      "duration": duration, "startTime": "2026-12-15T10:00:00Z"}}


def failure(test, suite="", spec_file="tests/src/a.spec.ts"):
    return {"test": test, "suite": suite, "spec_file": spec_file, "line": 1, "duration_ms": 1,
            "attempts": 2, "status": "failed", "error": "e", "classification": "regression",
            "confidence": "likely", "title": "Issue", "root_cause": "r", "evidence": ["x: y"],
            "recommended_action": "a", "layer": 1}


def report(res, failures, truncated_count=None, skipped_analysis=None):
    st = res["stats"]
    return {"summary": {"total": st["expected"] + st["unexpected"] + st["skipped"],
                        "passed": st["expected"], "failed": st["unexpected"],
                        "skipped": st["skipped"], "flaky": 0, "duration_s": st["duration"] / 1000},
            "failures": failures, "skipped_analysis": skipped_analysis,
            "platform": {"os": "linux", "arch": None},
            "truncated": truncated_count is not None, "truncated_count": truncated_count or 0}


def file_suite(*children, specs=()):
    """The outermost suite is the spec file; describe blocks nest under it."""
    return {"title": "a.spec.ts", "file": "a.spec.ts", "specs": list(specs), "suites": list(children)}


def describe(title, *specs):
    return {"title": title, "specs": list(specs)}


# Two describe blocks in one file with a failing test of the same title.
SAME_TITLE = results([file_suite(describe("one", spec("X", False)),
                                 describe("two", spec("X", False), spec("Y", False)),
                                 describe("three", spec("P", True)))])
# The same, without other failures.
SAME_TITLE_TWO = results([file_suite(describe("one", spec("X", False)),
                                     describe("two", spec("X", False)))])
# 21 failures, past the skill's 20-failure budget.
MANY = results([file_suite(specs=[spec(f"T{i}", False) for i in range(21)])])
ONE_FAILED = results([file_suite(specs=[spec("A fails", False), spec("B passes", True)])])
SETUP_ERROR = results([], errors=[{"message": "globalSetup failed"}])


FORMATTER = os.path.join(TASK_DIR, "..", "..", ".skills", "evaluate-e2e-results",
                         "scripts", "slack_formatter.py")


def format_digest(prepared):
    out = subprocess.run([sys.executable, "-I", FORMATTER, "--split-chars", "3500"],
                         input=json.dumps(prepared), capture_output=True, text=True, check=True)
    return json.loads(out.stdout)


class Validate(unittest.TestCase):
    def assertValid(self, rep, res):
        self.assertEqual(check_report.validate(rep, res), [])

    def assertProblem(self, rep, res, text):
        problems = check_report.validate(rep, res)
        self.assertTrue(any(text in p for p in problems), problems)

    def test_same_title_both_listed(self):
        self.assertValid(report(SAME_TITLE, [failure("X", "one"), failure("X", "two"),
                                             failure("Y", "two")]), SAME_TITLE)

    def test_same_title_one_of_two_listed(self):
        self.assertProblem(report(SAME_TITLE, [failure("X", "one"), failure("Y", "two")]),
                           SAME_TITLE, "a.spec.ts: X (listed 1 of 2)")

    def test_same_title_listed_twice_with_one_suite(self):
        # The formatter merges these into one test, so one X is not in Slack.
        self.assertProblem(report(SAME_TITLE, [failure("X", "one"), failure("X", "one"),
                                               failure("Y", "two")]),
                           SAME_TITLE, "listed 1 of 2")

    def test_duplicate_entry_is_allowed(self):
        self.assertValid(report(ONE_FAILED, [failure("A fails"), failure("A fails")]), ONE_FAILED)

    def test_truncated_ok(self):
        self.assertValid(report(MANY, [failure(f"T{i}") for i in range(20)], 1), MANY)

    def test_truncated_with_duplicate(self):
        rep = report(MANY, [failure(f"T{i}") for i in range(19)] + [failure("T0")], 1)
        self.assertProblem(rep, MANY, "failures lists 19 failed test(s) and truncated_count says 1")

    def test_failure_left_out(self):
        self.assertProblem(report(SAME_TITLE, [failure("X", "one"), failure("X", "two")]),
                           SAME_TITLE, "failures omits 1 failed test(s): a.spec.ts: Y")

    def test_invented_failure(self):
        self.assertProblem(report(ONE_FAILED, [failure("A fails"), failure("B passes")]),
                           ONE_FAILED, "failures lists 1 test(s) that did not fail")

    def test_setup_error_reported(self):
        self.assertValid(report(SETUP_ERROR, [failure("globalSetup", spec_file="global-setup.ts")]),
                         SETUP_ERROR)

    def test_setup_error_not_reported(self):
        self.assertProblem(report(SETUP_ERROR, []), SETUP_ERROR, "1 top-level error(s) but failures is empty")

    def test_setup_error_with_invented_failure(self):
        rep = report(SETUP_ERROR, [failure("globalSetup", spec_file="global-setup.ts"), failure("Other")])
        self.assertProblem(rep, SETUP_ERROR, "failures lists 2 test(s) that did not fail")

    def test_duration_mismatch(self):
        rep = report(ONE_FAILED, [failure("A fails")])
        rep["summary"]["duration_s"] = 1.5
        self.assertProblem(rep, ONE_FAILED, "summary.duration_s is 1.5")

    def test_count_mismatch(self):
        rep = report(ONE_FAILED, [failure("A fails")])
        rep["summary"]["passed"] = 2
        self.assertProblem(rep, ONE_FAILED, "summary.passed is 2, json-results.json says 1")

    def test_skipped_without_analysis(self):
        res = results([file_suite(specs=[spec("A fails", False)])], skipped=3)
        self.assertProblem(report(res, [failure("A fails")]), res, "skipped_analysis is null")

    def test_windows_paths(self):
        res = results([file_suite(specs=[spec("A fails", False, file="specs\\a.spec.ts")])])
        self.assertValid(report(res, [failure("A fails", spec_file="tests/src/specs/a.spec.ts")]), res)

    def test_expected_failure_that_passed(self):
        # test.fail() that passed: Playwright counts it as unexpected, but no
        # result failed, so the skill does not list it.
        res = results([file_suite(specs=[spec("A", False, status="passed")])])
        self.assertValid(report(res, []), res)


class Prepare(unittest.TestCase):
    def test_drops_nulls_and_adds_start(self):
        out = check_report.prepare(report(ONE_FAILED, [failure("A fails")]), ONE_FAILED)
        self.assertNotIn("skipped_analysis", out)
        self.assertNotIn("truncated", out)
        self.assertEqual(out["platform"], {"os": "linux"})
        self.assertEqual(out["run_started"], "2026-12-15T10:00:00Z")
        self.assertNotIn("unanalysed", out)

    def test_truncated_lists_left_out_tests(self):
        out = check_report.prepare(report(MANY, [failure(f"T{i}") for i in range(20)], 1), MANY)
        self.assertEqual(out["unanalysed"],
                         [{"test": "T20", "suite": "", "spec_file": "a.spec.ts", "line": 1}])

    def test_truncated_same_title_keeps_left_out_one(self):
        # One of two same-titled tests was analysed; the other keeps its name.
        rep = report(SAME_TITLE_TWO, [failure("X", "one")], 1)
        out = check_report.prepare(rep, SAME_TITLE_TWO)
        self.assertEqual(out["unanalysed"],
                         [{"test": "X", "suite": "two", "spec_file": "a.spec.ts", "line": 1}])
        self.assertIn("X  ·  a.spec.ts:1", "\n".join(format_digest(out)["parts"]))

    def test_truncated_same_title_differently_worded_suite(self):
        rep = report(SAME_TITLE_TWO, [failure("X", " two ")], 1)
        out = check_report.prepare(rep, SAME_TITLE_TWO)
        self.assertEqual([e["suite"] for e in out["unanalysed"]], ["one"])

    def test_truncated_same_title_unknown_suite_still_counts(self):
        rep = report(SAME_TITLE_TWO, [failure("X", "renamed")], 1)
        out = check_report.prepare(rep, SAME_TITLE_TWO)
        self.assertEqual(len(out["unanalysed"]), 1)

    def test_nested_describe_path(self):
        res = results([file_suite({"title": "outer", "specs": [],
                                   "suites": [describe("inner", spec("X", False))]})])
        self.assertEqual(check_report.failed_tests(res)[0][0], "outer > inner")


class Main(unittest.TestCase):
    def run_main(self, rep, res):
        with tempfile.TemporaryDirectory() as d:
            with open(os.path.join(d, "report.json"), "w") as f:
                f.write(rep if isinstance(rep, str) else json.dumps(rep))
            with open(os.path.join(d, "json-results.json"), "w") as f:
                json.dump(res, f)
            return subprocess.run([sys.executable, "-I", os.path.join(TASK_DIR, "check_report.py"),
                                   os.path.join(d, "report.json"), d],
                                  capture_output=True, text=True)

    def test_valid_prints_prepared(self):
        p = self.run_main(report(ONE_FAILED, [failure("A fails")]), ONE_FAILED)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(json.loads(p.stdout)["failures"][0]["test"], "A fails")

    def test_invalid_exits_1(self):
        p = self.run_main(report(ONE_FAILED, []), ONE_FAILED)
        self.assertEqual(p.returncode, 1)
        self.assertIn("failures omits 1 failed test(s)", p.stderr)
        self.assertEqual(p.stdout, "")

    def test_wrong_shape_exits_1(self):
        p = self.run_main('{"summary": [], "failures": "x"}', ONE_FAILED)
        self.assertEqual(p.returncode, 1)
        self.assertIn("could not compare", p.stderr)


if __name__ == "__main__":
    unittest.main()
