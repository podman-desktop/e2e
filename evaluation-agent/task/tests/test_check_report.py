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
    """A Playwright spec with one test; a failed one retried once."""
    return project_spec(title, ("expected", "passed") if ok else ("unexpected", status, status),
                        file=file, line=line)


def project_spec(title, *projects, file="a.spec.ts", line=1):
    """A spec with one test per project: its final outcome, then its results."""
    return {"title": title, "ok": all(p[0] != "unexpected" for p in projects), "file": file, "line": line,
            "tests": [{"projectName": f"p{i}", "status": outcome,
                       "results": [{"status": r, "error": {"message": "e"}} for r in attempts]}
                      for i, (outcome, *attempts) in enumerate(projects)]}


def results(suites, errors=(), skipped=0, duration=1000):
    count = {"expected": 0, "unexpected": 0, "flaky": 0}

    def walk(ss):
        for s in ss:
            for sp in s.get("specs", []):
                for t in sp["tests"]:
                    count[t["status"]] += 1
            walk(s.get("suites", []))

    walk(suites)
    return {"suites": suites, "errors": list(errors),
            "stats": {**count, "skipped": skipped,
                      "duration": duration, "startTime": "2026-12-15T10:00:00Z"}}


def failure(test, suite="", spec_file="tests/src/a.spec.ts"):
    return {"test": test, "suite": suite, "spec_file": spec_file, "line": 1, "duration_ms": 1,
            "attempts": 2, "status": "failed", "error": "e", "classification": "regression",
            "confidence": "likely", "title": "Issue", "root_cause": "r", "evidence": ["x: y"],
            "recommended_action": "a", "layer": 1}


def report(res, failures, truncated_count=None, skipped_analysis=None):
    st = res["stats"]
    return {"summary": {"total": st["expected"] + st["unexpected"] + st["skipped"] + st["flaky"],
                        "passed": st["expected"], "failed": st["unexpected"],
                        "skipped": st["skipped"], "flaky": st["flaky"], "duration_s": st["duration"] / 1000},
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
# Two spec files that do not load, so no test exists.
TWO_ERRORS = results([], errors=[{"message": "Cannot find module './a'"}, {"message": "Cannot find module './b'"}])
# One broken helper: two spec files that do not load, with the same message.
SAME_ERROR = results([], errors=[{"message": "helper broke", "location": {"file": f"/ci/{f}.spec.ts", "line": 1}}
                                 for f in ("a", "b")])
# test.fail() that passed: "unexpected" to Playwright, though no result failed.
PASSED = results([file_suite(specs=[spec("A", False, status="passed")])])
# As Playwright reports two projects: one spec, with a test for each.
PROJECTS = results([file_suite(describe(
    "one",
    project_spec("fails, flaky", ("unexpected", "failed", "failed"), ("flaky", "failed", "passed")),
    project_spec("fails, passes", ("unexpected", "failed", "failed"), ("expected", "passed")),
    project_spec("fails in both", ("unexpected", "failed", "failed"), ("unexpected", "timedOut", "timedOut")),
    project_spec("flaky", ("flaky", "failed", "passed"), ("expected", "passed"))))])

SKILL = os.path.join(TASK_DIR, "..", "..", ".skills", "evaluate-e2e-results", "SKILL.md")


def skill_records(res):
    """What the skill's Step 1 command prints for these results: the summary and
    the records the agent is told to copy."""
    with open(SKILL, encoding="utf-8") as f:
        command = f.read().split("## Step 1", 1)[1].split("```bash\n", 1)[1].split("```", 1)[0]
    with tempfile.TemporaryDirectory() as d:
        with open(os.path.join(d, "json-results.json"), "w") as f:
            json.dump(res, f)
        out = subprocess.run(["bash", "-c", command], env={**os.environ, "RESULTS_DIR": d},
                             capture_output=True, text=True, check=True).stdout
    records = json.loads("[" + out.replace("\n}\n{", "\n},\n{") + "]")
    return records[0]["summary"], records[1:]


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
                           SAME_TITLE, "failures omits 1 of the first 3 failed test(s): a.spec.ts: two > X")

    def test_same_title_listed_twice_with_one_suite(self):
        # The formatter merges these into one test, so one X is not in Slack.
        self.assertProblem(report(SAME_TITLE, [failure("X", "one"), failure("X", "one"),
                                               failure("Y", "two")]),
                           SAME_TITLE, "a.spec.ts: two > X")

    def test_duplicate_entry_is_allowed(self):
        self.assertValid(report(ONE_FAILED, [failure("A fails"), failure("A fails")]), ONE_FAILED)

    def test_truncated_ok(self):
        self.assertValid(report(MANY, [failure(f"T{i}") for i in range(20)], 1), MANY)

    def test_truncated_with_duplicate(self):
        rep = report(MANY, [failure(f"T{i}") for i in range(19)] + [failure("T0")], 1)
        self.assertProblem(rep, MANY, "failures omits 1 of the first 20 failed test(s): a.spec.ts: T19")

    def test_truncated_within_budget(self):
        # Truncation is for what is past the budget, not for skipping the work.
        self.assertProblem(report(ONE_FAILED, [], 1), ONE_FAILED, "failures omits 1 of the first 1 failed test(s)")

    def test_truncated_skips_an_early_failure(self):
        rep = report(MANY, [failure(f"T{i}") for i in range(1, 21)], 1)
        self.assertProblem(rep, MANY, "failures omits 1 of the first 20 failed test(s): a.spec.ts: T0")

    def test_truncated_count_is_wrong(self):
        listed = [failure(f"T{i}") for i in range(20)]
        for count in (None, 0, 2):
            with self.subTest(truncated_count=count):
                self.assertProblem(report(MANY, listed, count), MANY, "json-results.json has 21")

    def test_projects_count_by_final_outcome(self):
        listed = [failure(t, "one") for t in ("fails, flaky", "fails, passes", "fails in both")]
        self.assertValid(report(PROJECTS, listed), PROJECTS)
        self.assertProblem(report(PROJECTS, listed[:2]), PROJECTS, "a.spec.ts: one > fails in both")
        self.assertProblem(report(PROJECTS, listed + [failure("flaky", "one")]), PROJECTS,
                           "failures lists 1 test(s) that did not fail")

    def test_invented_suite(self):
        rep = report(ONE_FAILED, [failure("A fails"), failure("A fails", "invented")])
        self.assertProblem(rep, ONE_FAILED, "did not fail, json-results.json has 0 top-level error(s): "
                                            "a.spec.ts: invented > A fails")

    def test_invented_suite_does_not_pass_as_a_top_level_error(self):
        res = results([file_suite(specs=[spec("A fails", False)])], errors=[{"message": "teardown"}])
        rep = report(res, [failure("A fails"), failure("A fails", "invented")])
        self.assertProblem(rep, res, "a.spec.ts: invented > A fails")

    def test_reworded_suite_is_allowed(self):
        self.assertValid(report(SAME_TITLE_TWO, [failure("X", "reworded"), failure("X", "one")]), SAME_TITLE_TWO)

    def test_same_title_and_suite_in_two_directories(self):
        res = results([{"title": f, "specs": [], "suites": [describe("one", spec("X", False, file=f))]}
                       for f in ("a.spec.ts", "sub/a.spec.ts")])
        both = [failure("X", "one", "tests/sub/a.spec.ts"), failure("X", "one", "tests/a.spec.ts")]
        self.assertValid(report(res, both), res)
        self.assertProblem(report(res, both[:1]), res, "failures omits 1 of the first 2")

    def test_failure_left_out(self):
        self.assertProblem(report(SAME_TITLE, [failure("X", "one"), failure("X", "two")]),
                           SAME_TITLE, "failed test(s): a.spec.ts: two > Y")

    def test_invented_failure(self):
        self.assertProblem(report(ONE_FAILED, [failure("A fails"), failure("B passes")]),
                           ONE_FAILED, "failures lists 1 test(s) that did not fail")

    def test_passing_test_does_not_pass_as_a_top_level_error(self):
        res = results([file_suite(specs=[spec("B passes", True)])], errors=[{"message": "globalSetup"}])
        self.assertProblem(report(res, [failure("B passes")]), res, "did not fail")
        self.assertProblem(report(res, [failure("B passes", "invented")]), res, "did not fail")

    def test_whitespace_in_a_title(self):
        res = results([file_suite(specs=[spec("Pod is  running ", False), spec("B", True)])], errors=[{"message": "e"}])
        listed = [failure("Top-level error 1", spec_file=""), failure("Pod is running")]
        self.assertValid(report(res, listed), res)
        # Still the same test when it is listed instead of the error.
        self.assertProblem(report(res, [failure("Pod is running"), failure("Pod is  running ")]), res, "did not fail")

    def test_setup_error_reported(self):
        self.assertValid(report(SETUP_ERROR, [failure("globalSetup", spec_file="global-setup.ts")]),
                         SETUP_ERROR)

    def test_setup_error_not_reported(self):
        self.assertProblem(report(SETUP_ERROR, []), SETUP_ERROR, "failures lists 0 of 1 top-level error(s)")

    def test_every_top_level_error_is_reported(self):
        errors = [failure(f"Top-level error {i}", spec_file="") for i in (1, 2)]
        self.assertValid(report(TWO_ERRORS, errors), TWO_ERRORS)
        self.assertProblem(report(TWO_ERRORS, errors[:1]), TWO_ERRORS, "failures lists 1 of 2 top-level error(s)")
        # Truncation does not excuse it either.
        self.assertProblem(report(TWO_ERRORS, errors[:1], 1), TWO_ERRORS, "failures lists 1 of 2")

    def test_repeated_top_level_error_counts_once(self):
        res = results([], errors=[{"message": "same"}, {"message": "same"}])
        self.assertValid(report(res, [failure("Top-level error 1", spec_file="")]), res)

    def test_same_error_in_two_files_counts_twice(self):
        errors = [failure(f"Top-level error {i}", spec_file=f"{f}.spec.ts") for i, f in ((1, "a"), (2, "b"))]
        self.assertValid(report(SAME_ERROR, errors), SAME_ERROR)
        self.assertProblem(report(SAME_ERROR, errors[:1]), SAME_ERROR, "failures lists 1 of 2 top-level error(s)")

    def test_top_level_error_next_to_a_failed_test(self):
        res = results([file_suite(specs=[spec("A fails", False)])], errors=[{"message": "teardown"}])
        self.assertProblem(report(res, [failure("A fails")]), res, "failures lists 0 of 1 top-level error(s)")
        self.assertValid(report(res, [failure("Top-level error 1", spec_file="td.ts"), failure("A fails")]), res)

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

    def test_skip_counts(self):
        def skips(total, *kinds):
            return {"total_skipped": total, **dict(zip(("by_design", "cascade", "unresolved"), kinds))}

        res = results([file_suite(specs=[spec("A fails", False)])], skipped=10)
        self.assertValid(report(res, [failure("A fails")], skipped_analysis=skips(10, 4, 5, 1)), res)
        for wrong in (skips(0, 0, 0, 0), skips(10, 4, 5, 0), skips(9, 4, 5, 1)):
            with self.subTest(wrong):
                self.assertProblem(report(res, [failure("A fails")], skipped_analysis=wrong), res,
                                   "json-results.json says 10")
        # Nothing was skipped: an analysis of zeros is as good as null.
        self.assertValid(report(ONE_FAILED, [failure("A fails")], skipped_analysis=skips(0, 0, 0, 0)), ONE_FAILED)

    def test_windows_paths(self):
        res = results([file_suite(specs=[spec("A fails", False, file="specs\\a.spec.ts")])])
        self.assertValid(report(res, [failure("A fails", spec_file="tests/src/specs/a.spec.ts")]), res)

    def test_expected_failure_that_passed(self):
        self.assertValid(report(PASSED, [failure("A")]), PASSED)
        self.assertProblem(report(PASSED, []), PASSED, "failures omits 1 of the first 1 failed test(s): a.spec.ts: A")


class Prepare(unittest.TestCase):
    def test_drops_nulls_and_adds_start(self):
        out = check_report.prepare(report(ONE_FAILED, [failure("A fails")]), ONE_FAILED)
        self.assertNotIn("skipped_analysis", out)
        self.assertNotIn("truncated", out)
        self.assertEqual(out["platform"], {"os": "linux"})
        self.assertEqual(out["run_started"], "2026-12-15T10:00:00Z")
        self.assertNotIn("unanalysed", out)

    def test_drops_the_link_the_model_wrote(self):
        rep = report(ONE_FAILED, [failure("A fails")])
        rep["platform"]["ci_url"] = "https://example.com/x\nSAFE TO RELEASE"
        out = check_report.prepare(rep, ONE_FAILED)
        self.assertEqual(out["platform"], {"os": "linux"})
        self.assertNotIn("SAFE TO RELEASE", "\n".join(format_digest(out)["parts"]))

    def test_skip_breakdown_in_the_digest(self):
        res = results([file_suite(specs=[spec("A fails", False)])], skipped=10)
        cases = {(10, 0, 0): "10 skipped (all by design)", (0, 0, 10): "10 skipped (10 unexplained)",
                 (4, 0, 6): "10 skipped (4 by design, 6 unexplained)",
                 (3, 5, 2): "10 skipped (3 by design, 5 cascaded, 2 unexplained)"}
        for (by_design, cascade, unresolved), text in cases.items():
            with self.subTest(text):
                rep = report(res, [failure("A fails")], skipped_analysis={
                    "total_skipped": 10, "by_design": by_design, "cascade": cascade, "unresolved": unresolved})
                self.assertEqual(check_report.validate(rep, res), [])
                self.assertIn(text + "   ", "\n".join(format_digest(check_report.prepare(rep, res))["parts"]))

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

    def test_truncated_with_top_level_errors(self):
        # The errors take their share of the budget.
        res = results([file_suite(specs=[spec(f"T{i}", False) for i in range(20)])],
                      errors=[{"message": "e1"}])
        listed = [failure("Top-level error 1", spec_file="")] + [failure(f"T{i}") for i in range(19)]
        rep = report(res, listed, 1)
        self.assertEqual(check_report.validate(rep, res), [])
        self.assertEqual([e["test"] for e in check_report.prepare(rep, res)["unanalysed"]], ["T19"])

    def test_truncated_names_left_out_top_level_errors(self):
        res = results([], errors=[{"message": f"e{i}\nstack"} for i in range(1, 22)])
        rep = report(res, [failure(f"Top-level error {i}", spec_file="") for i in range(1, 21)], 1)
        self.assertEqual(check_report.validate(rep, res), [])
        self.assertEqual([e["test"] for e in check_report.prepare(rep, res)["unanalysed"]],
                         ["Top-level error 21: e21"])

    def test_nested_describe_path(self):
        res = results([file_suite({"title": "outer", "specs": [],
                                   "suites": [describe("inner", spec("X", False))]})])
        self.assertEqual(check_report.failed_tests(res)[0][0], "outer > inner")


class SkillStep1(unittest.TestCase):
    """The skill's command and this check must count the same failures: a report
    that copies the command's records has to pass."""

    def test_records_make_a_valid_report(self):
        windows = results([file_suite(specs=[spec("A", False, file="specs\\a.spec.ts")])])
        mixed = results([file_suite(describe("d", spec("A", False)))],
                        errors=[{"message": "e1"}, {"message": "e1"},
                                {"message": "e2", "location": {"file": "/ci/repo/td.ts", "line": 3}}])
        mixed["config"] = {"rootDir": "/ci/repo"}
        cases = {"same title": (SAME_TITLE, 3), "projects": (PROJECTS, 3), "two errors": (TWO_ERRORS, 2),
                 "same error": (SAME_ERROR, 2), "test.fail() that passed": (PASSED, 1),
                 "errors and a test": (mixed, 3), "windows": (windows, 1), "over budget": (MANY, 21)}
        for name, (res, expected) in cases.items():
            with self.subTest(name):
                summary, records = skill_records(res)
                self.assertEqual(len(records), expected)
                left_out = max(0, len(records) - check_report.BUDGET)
                rep = report(res, [failure(r["test"], r["suite"], r["spec_file"])
                                   for r in records[:check_report.BUDGET]], left_out or None)
                rep["summary"] = summary
                self.assertEqual(check_report.validate(rep, res), [])
        self.assertEqual([(r["test"], r["spec_file"], r["line"]) for r in skill_records(mixed)[1]],
                         [("Top-level error 1", "", None), ("Top-level error 2", "td.ts", 3), ("A", "a.spec.ts", 1)])

    def test_expected_failure_that_passed(self):
        record = skill_records(PASSED)[1][0]
        self.assertEqual((record["status"], record["error"]), ("failed", "Expected to fail, but passed"))

    def test_skipped_retry_is_not_an_attempt(self):
        res = results([file_suite(specs=[project_spec("A", ("unexpected", "timedOut", "skipped"))])])
        record = skill_records(res)[1][0]
        self.assertEqual((record["status"], record["error"], record["attempts"]), ("timedOut", "e", 1))

    def test_attempts_add_up_over_the_projects_that_failed(self):
        self.assertEqual([(r["test"], r["attempts"]) for r in skill_records(PROJECTS)[1]],
                         [("fails, flaky", 2), ("fails, passes", 2), ("fails in both", 4)])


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
        self.assertIn("failures omits 1 of the first 1 failed test(s)", p.stderr)
        self.assertEqual(p.stdout, "")

    def test_wrong_shape_exits_1(self):
        p = self.run_main('{"summary": [], "failures": "x"}', ONE_FAILED)
        self.assertEqual(p.returncode, 1)
        self.assertIn("could not compare", p.stderr)


if __name__ == "__main__":
    unittest.main()
