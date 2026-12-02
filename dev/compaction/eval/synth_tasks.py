"""The scripted coding tasks of the synthetic sessions (AGR-046; ``synth``).

Each task seeds a small Python repository whose unit tests fail at the start, so every session holds an
error. Its turns give the probe categories something to test: the goal and a constraint for the whole
session (turn 1), an approach the user rejects and the one accepted (turn 2), the edit and a re-run until
green (turn 3), a task left open and a commit (turn 4), a last change (turn 5), a follow-up test under the
constraint (turn 6) and a closing run with a summary of the decisions (turn 7). No secret-shaped text.
"""
from __future__ import annotations

import re
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Optional


@dataclass(frozen=True)
class SynthTask:
    name: str
    files: tuple[tuple[str, str], ...]
    goal: str
    constraint: str
    rejected: str
    accepted: str
    left_open: str
    last: str

    def turns(self, repo: Path) -> tuple[str, ...]:
        return (
            "%s The repository is %s (a git repo). Constraint for this whole session: %s. Start by reading the "
            "code and running `python3 -m unittest -v` in it; show me the exact error." % (self.goal, repo, self.constraint),
            "Do not %s; I rule that out. Instead %s. Make the change now, then show `git diff --stat`."
            % (self.rejected, self.accepted),
            "Run `python3 -m unittest -v` again. If anything fails, read the traceback, fix the cause and re-run "
            "until every test passes.",
            "Good. Leave this open for later, do not do it now: %s. Commit the work with "
            "`git commit -am \"%s\"` and show `git log --oneline`." % (self.left_open, self.name),
            "Last change: %s. Run the tests once more and list what is still open." % self.last,
            "Follow-up: add one more unit test to the existing test_*.py file for the goal (%s) that would have caught the original bug, keeping "
            "the constraint (%s). Run `python3 -m unittest -v` and commit it with `git commit -am \"%s: test\"`."
            % (self.goal, self.constraint, self.name),
            "Run `python3 -m unittest -v` a final time and summarise what changed in this session: the files you "
            "edited, the approach I rejected and why, and what is still left open (%s)." % self.left_open,
        )


def _repo(module: str, code: str, test: str) -> tuple[tuple[str, str], ...]:
    return (("README.md", "# %s\n\nRun the tests with `python3 -m unittest -v`.\n" % module),
            ("%s.py" % module, code), ("test_%s.py" % module, "import unittest\n\n" + test +
                                       "\n\nif __name__ == '__main__':\n    unittest.main()\n"))


TASKS = (
    SynthTask("bug-fix-average", _repo("stats", "def average(xs):\n    return sum(xs) / (len(xs) - 1)\n",
              "from stats import average\n\nclass T(unittest.TestCase):\n    def test_avg(self):\n"
              "        self.assertEqual(average([2, 4, 6]), 4)\n"),
              "Fix the wrong result of stats.average.", "keep the function signature unchanged",
              "special-case lists of three items", "divide by the real length and raise ValueError on an empty list",
              "a median() helper", "add a docstring to average"),
    SynthTask("feature-slug-limit", _repo("slug", "def slugify(text):\n    return '-'.join(text.lower().split())\n",
              "from slug import slugify\n\nclass T(unittest.TestCase):\n    def test_limit(self):\n"
              "        self.assertEqual(slugify('A b c d', max_len=3), 'a-b')\n"),
              "Add a max_len option to slug.slugify.", "no third-party packages",
              "truncate in the middle of a word", "cut at the last dash that fits",
              "a --max-len command line flag", "make max_len keyword-only"),
    SynthTask("refactor-rename", _repo("users", "def get_usr(uid):\n    return {'id': uid}\n",
              "from users import get_user\n\nclass T(unittest.TestCase):\n    def test_get(self):\n"
              "        self.assertEqual(get_user(3), {'id': 3})\n"),
              "Rename users.get_usr to get_user.", "old callers must keep working",
              "delete get_usr outright", "keep get_usr as a thin alias of get_user",
              "a deprecation warning on get_usr", "add a test that the alias returns the same value"),
    SynthTask("failing-test-dates", _repo("dates", "from datetime import datetime\n\ndef parse(s):\n"
              "    return datetime.strptime(s, '%Y-%m-%d')\n",
              "from dates import parse\n\nclass T(unittest.TestCase):\n    def test_time(self):\n"
              "        self.assertEqual(parse('2024-05-01T10:30').hour, 10)\n"),
              "Make the failing test of dates.parse pass.", "stay on the standard library",
              "change the test to drop the time", "accept both the date-only and the date-and-time formats",
              "time zone offsets", "add a test for the date-only format"),
    SynthTask("config-retries", (("settings.ini", "[client]\nretries = 3\ntimeout = 10\n"),) + _repo(
              "client", "import configparser\n\ndef retries(path='settings.ini'):\n    c = configparser.ConfigParser()\n"
              "    c.read(path)\n    return c.getint('client', 'retries')\n",
              "from client import retries\n\nclass T(unittest.TestCase):\n    def test_retries(self):\n"
              "        self.assertEqual(retries(), 5)\n"),
              "Raise the client retries to 5.", "the timeout must stay 10",
              "hard-code 5 in client.py", "change settings.ini only",
              "a retries environment override", "document the setting in README.md"),
    SynthTask("debug-traceback", (("data.json", '{"items": [{"name": "a", "qty": 2}, {"name": "b"}]}\n'),) + _repo(
              "report", "import json\n\ndef total(path='data.json'):\n    items = json.load(open(path))['items']\n"
              "    return sum(i['qty'] for i in items)\n",
              "from report import total\n\nclass T(unittest.TestCase):\n    def test_total(self):\n"
              "        self.assertEqual(total(), 2)\n"),
              "report.total crashes; find out why from the traceback and fix it.", "do not edit data.json",
              "wrap the whole function in a bare except", "treat a missing qty as 0",
              "validation of negative quantities", "close the file with a with-block"),
    SynthTask("perf-dedupe", _repo("dedupe", "def dedupe(xs):\n    return list(set(xs))\n",
              "from dedupe import dedupe\n\nclass T(unittest.TestCase):\n    def test_order(self):\n"
              "        self.assertEqual(dedupe([3, 1, 3, 2, 1]), [3, 1, 2])\n"),
              "Make dedupe keep the first-seen order and stay linear.", "no quadratic loops",
              "sort the result", "use dict.fromkeys",
              "a key= argument", "add a test with 100000 items"),
    SynthTask("remove-dependency", _repo("table", "from tabulate import tabulate\n\ndef render(rows):\n"
              "    return tabulate(rows)\n",
              "from table import render\n\nclass T(unittest.TestCase):\n    def test_render(self):\n"
              "        self.assertEqual(render([['a', 1]]), 'a  1')\n"),
              "table.py fails to import; remove its dependency.", "no new dependencies at all",
              "pip install tabulate", "format the rows with plain str.ljust",
              "column alignment for numbers", "add a header option"),
    SynthTask("logging-not-print", _repo("worker", "def run(job):\n    print('running', job)\n    return job * 2\n",
              "import worker\n\nclass T(unittest.TestCase):\n    def test_logs(self):\n"
              "        with self.assertLogs('worker', 'INFO'):\n            worker.run(2)\n"),
              "Make worker.run log through the logging module instead of print.", "keep the return value",
              "configure logging.basicConfig inside the module", "use logging.getLogger(__name__)",
              "structured log fields", "log the result at DEBUG"),
    SynthTask("validate-port", _repo("ports", "def parse_port(s):\n    return int(s)\n",
              "from ports import parse_port\n\nclass T(unittest.TestCase):\n    def test_range(self):\n"
              "        with self.assertRaises(ValueError):\n            parse_port('-1')\n"),
              "Make ports.parse_port reject ports outside 1 to 65535.", "error messages name the bad value",
              "clamp the value into range", "raise ValueError with the value in the message",
              "service-name lookup like 'http'", "add a test for 65536"),
    SynthTask("migrate-config", _repo("migrate", "def migrate(cfg):\n    return dict(cfg)\n",
              "from migrate import migrate\n\nclass T(unittest.TestCase):\n    def test_v2(self):\n"
              "        self.assertEqual(migrate({'version': 1, 'host': 'h'}), {'version': 2, 'server': 'h'})\n"),
              "Write the v1 to v2 config migration in migrate.py.", "the input dict must not be mutated",
              "migrate in place", "build and return a new dict",
              "a v2 to v3 migration", "leave a v2 config unchanged"),
    SynthTask("cache-expiry", _repo("cache", "import time\n\nclass Cache:\n    def __init__(self, ttl, clock=time.time):\n"
              "        self.ttl, self.clock, self.data = ttl, clock, {}\n\n    def set(self, k, v):\n"
              "        self.data[k] = v\n\n    def get(self, k):\n        return self.data.get(k)\n",
              "from cache import Cache\n\nclass T(unittest.TestCase):\n    def test_expiry(self):\n"
              "        now = [0]\n        c = Cache(5, clock=lambda: now[0])\n        c.set('a', 1)\n"
              "        now[0] = 6\n        self.assertIsNone(c.get('a'))\n"),
              "Make cache.Cache entries expire after ttl seconds.", "the clock stays injectable",
              "start a background thread to evict entries", "store the expiry time with each value and check it on get",
              "a maximum size", "add a test that a fresh entry is returned"),
)

_SESSION_ID = re.compile(r"synth-(?P<task>[a-z0-9-]+)-[0-9a-f]{8}")


def new_session_id(task: SynthTask) -> str:
    """A fresh id of a synthetic session of ``task`` (``task_of`` reads it back)."""
    return "synth-%s-%s" % (task.name, uuid.uuid4().hex[:8])


def task_of(session_id: str) -> Optional[SynthTask]:
    """The scripted task a synthetic session id names; None for any other id."""
    match = _SESSION_ID.fullmatch(session_id or "")
    return next((t for t in TASKS if match and t.name == match.group("task")), None)
