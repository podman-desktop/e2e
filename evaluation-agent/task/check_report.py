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
from collections import Counter, defaultdict

# The skill's Step 1 lists a test as failed when its spec is not ok and one of
# its results failed, timed out or was interrupted. Count failures the same way.
FAILED_RESULTS = {"failed", "timedOut", "interrupted"}
DURATION_TOLERANCE_S = 0.02
MAX_UNANALYSED = 500


def slash(path):
    """Windows runners report `\\` paths."""
    return (path or "").replace("\\", "/")


def spec_name(path):
    """The spec file name. The report has repo-relative paths, json-results.json
    paths relative to the test dir."""
    return slash(path).rsplit("/", 1)[-1]


def describe_path(text):
    """A describe path with its whitespace collapsed: the report's copy is
    written by the model, which may not keep a trailing space."""
    return " ".join(str(text or "").split())


def failed_tests(results):
    """(describe path, spec) for each failed test, in report order. A spec runs
    once per Playwright project, so it can appear more than once. The path is
    built as in the skill's Step 1: the outermost suite is the spec file and is
    left out."""
    out = []

    def walk(suites, path, depth):
        for suite in suites or []:
            title = suite.get("title", "")
            current = path if depth == 0 else (f"{path} > {title}" if path else title)
            for spec in suite.get("specs") or []:
                if spec.get("ok", True):
                    continue
                for test in spec.get("tests") or []:
                    if any(r.get("status") in FAILED_RESULTS for r in test.get("results") or []):
                        out.append((current, spec))
            walk(suite.get("suites"), current, depth + 1)

    walk(results.get("suites"), "", 0)
    return out


def failed_specs(results):
    """One spec per failed test, in report order."""
    return [spec for _, spec in failed_tests(results)]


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
    if want["skipped"] > 0 and not isinstance(report.get("skipped_analysis"), dict):
        problems.append("json-results.json has skipped tests but skipped_analysis is null")

    # Every failed test must be listed. A test is matched by title and spec file
    # name, which tests in different describe blocks or directories can share,
    # so such a key must be listed as often as it failed. The formatter merges
    # entries with the same test, suite and spec_file into one, so only
    # distinct ones count.
    failures = report.get("failures") or []
    failed = Counter((spec.get("title"), spec_name(spec.get("file")))
                     for spec in failed_specs(results))
    listed = defaultdict(set)
    for f in failures:
        listed[(f.get("test"), spec_name(f.get("spec_file")))].add(
            (f.get("test"), f.get("suite"), f.get("spec_file")))
    covered = sum(min(len(listed[key]), n) for key, n in failed.items())
    missing = [(key, n, len(listed[key])) for key, n in failed.items() if len(listed[key]) < n]
    unknown = [key for key in listed if key not in failed]

    # A globalSetup or config error fails the run before any test exists to
    # count, so it is only in the top-level errors, and the skill reports it as
    # a failure that names no failed test: one such entry per error.
    errors = len(results.get("errors") or [])
    if errors and not failures:
        problems.append(f"json-results.json has {errors} top-level error(s) but failures is empty")
    extra = sum(len(listed[key]) for key in unknown)
    if extra > errors:
        problems.append(f"failures lists {extra} test(s) that did not fail, json-results.json "
                        f"has {errors} top-level error(s): "
                        + "; ".join(f"{file}: {title}" for title, file in unknown[:5]))

    # Past its 20-failure budget the skill stops, and truncated_count must
    # account for each failed test it left out.
    if report.get("truncated") is True:
        total = sum(failed.values())
        left_out = report.get("truncated_count") or 0
        if covered + left_out != total:
            problems.append(f"failures lists {covered} failed test(s) and truncated_count says "
                            f"{left_out} more, json-results.json has {total}")
    elif missing:
        problems.append(
            f"failures omits {sum(n - got for _, n, got in missing)} failed test(s): "
            + "; ".join(f"{file}: {title}" + (f" (listed {got} of {n})" if n > 1 else "")
                        for (title, file), n, got in missing[:5]))
    return problems


def prepare(report, results):
    """The report as the formatter takes it. The schema needs every key, and the
    skill's convention is to omit unknown ones. From the results, which are
    ground truth: when the run started and, past the failure budget, the failed
    tests the skill never reached, so the digest can still name them."""
    out = dict(report)
    if out.get("skipped_analysis") is None:
        out.pop("skipped_analysis", None)
    platform = {k: v for k, v in (out.get("platform") or {}).items() if v is not None}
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
    """The failed tests the report leaves out, in report order. Tests that share
    a title and spec file name are told apart by describe path, so one the
    skill never reached keeps its name even when another with the same title
    was analysed."""
    tests = list({id(spec): (path, spec) for path, spec in failed_tests(results)}.values())
    by_key = defaultdict(list)
    for path, spec in tests:
        by_key[(spec.get("title"), spec_name(spec.get("file")))].append((path, spec))
    named = defaultdict(set)
    for f in report.get("failures") or []:
        named[(f.get("test"), spec_name(f.get("spec_file")))].add(describe_path(f.get("suite")))

    left_out = set()
    for key, entries in by_key.items():
        paths = named[key]
        count = len(entries) - min(len(entries), len(paths))
        # Leave out first the ones the report does not name by describe path;
        # one it worded differently still counts as listed.
        order = ([e for e in entries if describe_path(e[0]) not in paths]
                 + [e for e in entries if describe_path(e[0]) in paths])
        left_out.update(id(spec) for _, spec in order[:count])
    return [{"test": spec.get("title"), "suite": path, "spec_file": slash(spec.get("file")),
             "line": spec.get("line")}
            for path, spec in tests if id(spec) in left_out]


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
