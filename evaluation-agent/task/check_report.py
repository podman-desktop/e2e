"""Check an evaluation report against the run's Playwright results, then
prepare it for the skill's slack_formatter.py:

    python3 -I check_report.py <report.json> <results-dir>

The schema checks the report's shape; this checks that it describes this run,
so a hallucinated or incomplete triage never reaches Slack. On success it
prints the prepared report; otherwise it prints each problem and exits 1.
"""
import json
import os
import sys

# What the skill's Step 1 lists, counted the same way here: each top-level error,
# then each failed test. It analyses the first BUDGET of them.
BUDGET = 20
DURATION_TOLERANCE_S = 0.02
MAX_UNANALYSED = 500


def slash(path):
    """Windows runners report `\\` paths."""
    return (path or "").replace("\\", "/")


def spec_name(path):
    return slash(path).rsplit("/", 1)[-1]


def same_path(a, b):
    """The report has repo-relative paths, json-results.json paths relative to
    the test dir, so one can be the end of the other."""
    a, b = "/" + slash(a).lstrip("/"), "/" + slash(b).lstrip("/")
    return a.endswith(b) or b.endswith(a)


def words(text):
    """A test title or describe path with its whitespace collapsed: the report's
    copy is written by the model, which may not keep a trailing space."""
    return " ".join(str(text or "").split())


def test_name(title, path):
    """What names a test in the report: its title and spec file name."""
    return words(title), spec_name(path)


def all_specs(results):
    """(describe path, spec) for each test, in report order. The path is built
    as in the skill's Step 1: the outermost suite is the spec file and is left
    out."""
    def walk(suites, path, depth):
        for suite in suites or []:
            title = suite.get("title", "")
            current = path if depth == 0 else (f"{path} > {title}" if path else title)
            for spec in suite.get("specs") or []:
                yield current, spec
            yield from walk(suite.get("suites"), current, depth + 1)

    return list(walk(results.get("suites"), "", 0))


def failed_tests(results):
    """(describe path, spec) for each failed test, in report order.

    A spec holds one test per Playwright project, each with its final outcome:
    one that passed on a retry is "flaky", and a test.fail() test that passed is
    "unexpected" although no result failed. A spec that failed in several
    projects is one failure: a report entry has no project, and the formatter
    would merge the entries."""
    return [(path, spec) for path, spec in all_specs(results)
            if any(test.get("status") == "unexpected" for test in spec.get("tests") or [])]


def top_level_errors(results):
    """(message, file) for each error outside any test (globalSetup, a spec file
    that does not load, a teardown), each once. One broken helper gives every
    spec file that imports it the same message, so the file counts too."""
    return list(dict.fromkeys((str(e.get("message") or e.get("value") or ""),
                               slash((e.get("location") or {}).get("file")))
                              for e in results.get("errors") or []))


def match(report, tests):
    """Pairs each distinct failure entry with a failed test of its own. Returns
    the indexes of the tests that have one, and the entries left without.

    Title and spec file name must agree. Tests in different describe blocks or
    directories can share both, so entries that also name the describe path and
    directory choose first; one the model worded differently then takes a test
    that is still free. Entries are distinct when the formatter, which merges
    those with the same test, suite and spec_file, would show them separately."""
    entries = list(dict.fromkeys((f.get("test"), f.get("suite"), f.get("spec_file"))
                                 for f in report.get("failures") or []))
    matched = set()
    for by_suite, by_path in ((True, True), (True, False), (False, True), (False, False)):
        unmatched = []
        for entry in entries:
            test, suite, spec_file = entry
            for i, (path, spec) in enumerate(tests):
                if (i not in matched
                        and test_name(test, spec_file) == test_name(spec.get("title"), spec.get("file"))
                        and (not by_suite or words(suite) == words(path))
                        and (not by_path or same_path(spec_file, spec.get("file")))):
                    matched.add(i)
                    break
            else:
                unmatched.append(entry)
        entries = unmatched
    return matched, entries


def label(path, spec):
    return f"{spec_name(spec.get('file'))}: " + (f"{path} > " if path else "") + str(spec.get("title"))


def validate(report, results):
    """The problems that make the report disagree with the results."""
    problems = []
    stats = results.get("stats") or {}
    summary = report.get("summary") or {}

    # Playwright stats: expected=passed, unexpected=failed; duration is in ms.
    want = {"passed": stats.get("expected", 0), "failed": stats.get("unexpected", 0),
            "skipped": stats.get("skipped", 0), "flaky": stats.get("flaky", 0)}
    want["total"] = sum(want.values())
    for name, value in want.items():
        if summary.get(name) != value:
            problems.append(f"summary.{name} is {summary.get(name)}, json-results.json says {value}")
    duration = summary.get("duration_s")
    if (not isinstance(duration, (int, float))
            or abs(duration - stats.get("duration", 0) / 1000) > DURATION_TOLERANCE_S):
        problems.append(f"summary.duration_s is {duration}, json-results.json says "
                        f"{stats.get('duration', 0) / 1000}")
    skips = report.get("skipped_analysis")
    if isinstance(skips, dict):
        kinds = sum(skips.get(kind) or 0 for kind in ("by_design", "cascade", "unresolved"))
        if not skips.get("total_skipped") == kinds == want["skipped"]:
            problems.append(f"skipped_analysis has total_skipped {skips.get('total_skipped')} and kinds that add "
                            f"up to {kinds}, json-results.json says {want['skipped']}")
    elif want["skipped"] > 0:
        problems.append("json-results.json has skipped tests but skipped_analysis is null")

    tests = failed_tests(results)
    errors = top_level_errors(results)
    matched, others = match(report, tests)

    # An entry that matches no failed test can only be a top-level error, which
    # has no name to compare: there must be one entry per error. One with the
    # name of a test in this run is that test, listed again or listed although
    # it did not fail, and not an error.
    names = {test_name(spec.get("title"), spec.get("file")) for _, spec in all_specs(results)}
    if len(others) > len(errors) or any(test_name(test, file) in names for test, _, file in others):
        problems.append(f"failures lists {len(others)} test(s) that did not fail, json-results.json "
                        f"has {len(errors)} top-level error(s): "
                        + "; ".join(f"{spec_name(file)}: {suite} > {test}" if suite
                                    else f"{spec_name(file)}: {test}"
                                    for test, suite, file in others[:5]))

    # The budget covers the errors first, then the tests in report order. All
    # within it must be listed, and truncated_count must account for the rest.
    due_errors = min(len(errors), BUDGET)
    due_tests = tests[:BUDGET - due_errors]
    missing = [test for i, test in enumerate(due_tests) if i not in matched]
    if len(others) < due_errors:
        problems.append(f"failures lists {len(others)} of {due_errors} top-level error(s)")
    if missing:
        problems.append(f"failures omits {len(missing)} of the first {len(due_tests)} failed test(s): "
                        + "; ".join(label(*test) for test in missing[:5]))
    total = len(errors) + len(tests)
    covered = len(others) + len(matched)
    left_out = (report.get("truncated_count") or 0) if report.get("truncated") is True else 0
    if not problems and covered + left_out != total:
        problems.append(f"failures lists {covered} failure(s) and truncated_count says {left_out} "
                        f"more, json-results.json has {total}")
    return problems


def prepare(report, results):
    """The report as the formatter takes it. The schema needs every key, and the
    skill's convention is to omit unknown ones. ci_url goes too: the model wrote
    it, and the digest links the run from ARTIFACTS_URL. From the results, which are
    ground truth: when the run started and, past the failure budget, the failed
    tests the skill never reached, so the digest can still name them."""
    out = dict(report)
    if out.get("skipped_analysis") is None:
        out.pop("skipped_analysis", None)
    platform = {k: v for k, v in (out.get("platform") or {}).items()
                if v is not None and k != "ci_url"}
    if platform:
        out["platform"] = platform
    else:
        out.pop("platform", None)
    if out.get("truncated") is False:
        out.pop("truncated", None)
        out.pop("truncated_count", None)
    started = (results.get("stats") or {}).get("startTime")
    if started:
        out["run_started"] = started
    if out.get("truncated"):
        out["unanalysed"] = unanalysed(report, results)[:MAX_UNANALYSED]
    return out


def unanalysed(report, results):
    """The failures the report leaves out, in report order: top-level errors,
    then failed tests."""
    tests = failed_tests(results)
    matched, others = match(report, tests)
    errors = [{"test": f"Top-level error {i}: {message.strip().partition(chr(10))[0]}",
               "suite": "", "spec_file": file, "line": None}
              for i, (message, file) in enumerate(top_level_errors(results), 1) if i > len(others)]
    return errors + [{"test": spec.get("title"), "suite": path,
                      "spec_file": slash(spec.get("file")), "line": spec.get("line")}
                     for i, (path, spec) in enumerate(tests) if i not in matched]


def main(argv):
    if len(argv) != 3:
        print("usage: check_report.py <report.json> <results-dir>", file=sys.stderr)
        return 2
    try:
        with open(argv[1], encoding="utf-8") as f:
            report = json.load(f)
        with open(os.path.join(argv[2], "json-results.json"), encoding="utf-8") as f:
            results = json.load(f)
        problems = validate(report, results)
        prepared = None if problems else prepare(report, results)
    except (OSError, ValueError, TypeError, AttributeError) as e:
        # The report comes from the agent: any shape the schema did not catch.
        print(f"ERROR: could not compare the report with json-results.json: {e!r}", file=sys.stderr)
        return 1
    if problems:
        print("ERROR: report does not match the test results:", *problems, sep="\n", file=sys.stderr)
        return 1
    json.dump(prepared, sys.stdout, ensure_ascii=False)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
