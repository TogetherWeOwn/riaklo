"""Runs `python3 -m unittest discover START -p PATTERN` with one test at a time on each CPU this process may use.

Shard K/N runs every Nth discovered test from the Kth, so shards 1/N to N/N together run each test once. Any other
selector, such as 0/2, 3/2 or 2/1, is refused before discovery.
It exits non-zero unless every selected test ran and passed, as unittest does.
Usage: python3 -B .github/scripts/run_python_tests.py START PATTERN [K/N]
"""
import multiprocessing
import os
import re
import sys
import time
import unittest
from concurrent.futures import ProcessPoolExecutor

TESTS = []


def flatten(suite):
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            yield from flatten(item)
        else:
            yield item


def run(index):
    result = unittest.TestResult()
    unittest.TestSuite([TESTS[index]]).run(result)
    problems = [("FAIL", str(test), trace) for test, trace in result.failures]
    problems += [("ERROR", str(test), trace) for test, trace in result.errors]
    problems += [("UNEXPECTED SUCCESS", str(test), "") for test in result.unexpectedSuccesses]
    return result.testsRun, len(result.skipped), problems


def main():
    start, pattern, shard = (sys.argv[1:] + ["1/1"])[:3]
    selector = re.fullmatch(r"([1-9][0-9]*)/([1-9][0-9]*)", shard)
    index, count = map(int, selector.groups()) if selector else (0, 0)
    if not 1 <= index <= count:
        print(f"Shard {shard!r} is not K/N with 1 <= K <= N, so no test ran.", file=sys.stderr)
        return 2
    found = list(flatten(unittest.defaultTestLoader.discover(start, pattern=pattern)))
    TESTS.extend(found[index - 1::count])
    workers = len(os.sched_getaffinity(0))
    began = time.monotonic()
    with ProcessPoolExecutor(workers, mp_context=multiprocessing.get_context("fork")) as pool:
        results = list(pool.map(run, range(len(TESTS))))
    ran = sum(result[0] for result in results)
    skipped = sum(result[1] for result in results)
    problems = [problem for result in results for problem in result[2]]
    for kind, name, trace in problems:
        print(f"{'=' * 70}\n{kind}: {name}\n{'-' * 70}\n{trace}", file=sys.stderr)
    print(f"Ran {ran} of {len(found)} discovered tests (shard {shard}) in {time.monotonic() - began:.1f}s "
          f"on {workers} workers", file=sys.stderr)
    if problems or not ran:
        print(f"FAILED ({len(problems)} problems)", file=sys.stderr)
        return 1
    print(f"OK (skipped={skipped})", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
