"""CLI and rule regression tests using a disposable Git repository."""
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


BAD_MODULE = '''
import os
import sys as stream
from .helper import helper
from urllib.request import urlopen as fetch
from pathlib import Path
try:
    import json
except ImportError:
    json = None

def probe(value: float, id):
    import os
    assert id
    print(id)
    stream.stdout.write("sample")
    if type(id) is not bool:
        return 1
    if value == 4:
        return 2
    return 3  # pylint: disable=too-many-return-statements

def closures():
    callbacks = []
    for item in range(3):
        callbacks.append(lambda: item)  # noqa: B023
    return callbacks

class Example:
    def sample(self):
        return 42

def errors():
    try:
        fetch("https://example.invalid")
    except (ValueError, UnicodeError):
        raise RuntimeError("sample")
    except OSError as exc:
        raise RuntimeError(str(exc))
'''

GOOD_MODULE = '''
from urllib.request import urlopen as fetch

def probe(token):
    if not isinstance(token, bool):
        raise TypeError("expected bool")
    if token:
        return 1
    return 2

def nested(token):
    def child():
        return 1
    if token:
        return child()
    return 2

def closures():
    return [lambda item=item: item for item in range(3)]

class Example:
    @staticmethod
    def sample():
        return 42

def errors():
    try:
        with fetch("https://example.invalid") as response:
            return response.read()
    except (OSError, ValueError) as exc:
        raise RuntimeError("sample") from exc
'''


class PreflightTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.name", "test_owner")
        self.git("config", "user.email", "test-owner@example.invalid")
        self.entry = self.root / "tools/local_preflight/check.py"
        self.entry.parent.mkdir(parents=True)
        shutil.copyfile(Path(__file__).with_name("check.py"), self.entry)

    def git(self, *args):
        subprocess.run(["git", *args], cwd=self.root, check=True, capture_output=True)

    def source(self, name, content):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")

    def run_scan(self, expected, *args):
        result = subprocess.run(
            [sys.executable, str(self.entry), "--format", "json", *args],
            cwd=self.root, capture_output=True, text=True, check=False,
        )
        self.assertEqual(expected, result.returncode, result.stderr or result.stdout)
        return json.loads(result.stdout)

    def test_each_rule_has_a_cli_hit(self):
        identity = "T" + "0" * 8
        self.source("tests/test_identity.py", f'assert "{identity}"\n')
        self.source("module.py", BAD_MODULE + "\n" * 1000 + "#" * 121 + "\n")
        self.git("add", "module.py", "tests")
        report = self.run_scan(1)
        findings = report["findings"]
        self.assertEqual({f"Q{number:02}" for number in range(1, 19)}, {item["rule"] for item in findings})
        self.assertNotIn(identity, json.dumps(report))
        self.assertEqual(2, report["files"])

    def test_clean_controls_and_identity_boundaries(self):
        self.source("module.py", GOOD_MODULE + "\n" + "#" * 120)
        values = ("AA" + "9" * 8, "A" + "9" * 7, "A" + "9" * 9, "A" + "１" * 8, "test_owner")
        self.source("tests/test_sample.py", f"assert {values!r}\n")
        self.source("sample_identity.py", f"'{'z' + '9' * 8}'\n")
        self.git("add", "module.py", "tests", "sample_identity.py")
        self.assertEqual([], self.run_scan(0)["findings"])

    def test_changed_tree_skips_unchanged_untracked_and_deleted_files(self):
        for name in ("legacy.py", "deleted.py", "edit.py"):
            self.source(name, 'print("old")\n')
        self.git("add", ".")
        self.git("commit", "-qm", "baseline")
        self.git("rm", "-q", "deleted.py")
        self.source("edit.py", 'print("changed")\n')
        self.source("untracked.py", 'print("skip")\n')
        self.source("new.py", "assert False\n")
        self.git("add", "-N", "new.py")
        report = self.run_scan(1, "--base", "main")
        self.assertEqual({"edit.py", "new.py"}, {item["path"] for item in report["findings"]})
        self.assertEqual(2, report["files"])
        self.assertEqual(0, self.run_scan(0, "--base", "main", "--fail-on", "never")["totals"]["convention"])

    def test_skill_exclusion_keeps_the_runtime_in_scope(self):
        sources = (
            "skills/example/script.py", "skillhub/example/script.py", "scripts/skillhub/run.py",
            "umeko/builtin_skills/example/script.py", "umeko/server/admin_skill/scripts/example.py",
        )
        for name in (*sources, "umeko/skills/runtime.py"):
            self.source(name, 'print("sample")\n')
        self.git("add", ".")
        self.assertEqual(6, self.run_scan(1)["totals"]["error"])
        report = self.run_scan(1, "--exclude-skill-sources")
        self.assertEqual(["umeko/skills/runtime.py"], [item["path"] for item in report["findings"]])

    def test_new_only_detects_changed_behavior_at_an_unchanged_signature(self):
        previous = 'print("existing")\n\nclass Probe:\n    def value(self):\n        return self.result\n' + "\n" * 1001
        self.source("probe.py", previous)
        self.git("add", ".")
        self.git("commit", "-qm", "baseline")
        self.source("probe.py", "# line numbers shifted\n" + previous.replace("return self.result", "return 1"))
        report = self.run_scan(1, "--base", "main", "--new-only", "--fail-on", "warning")
        self.assertEqual([("Q07", 5)], [(item["rule"], item["line"]) for item in report["findings"]])

    def test_new_only_preserves_renames_and_flags_new_assertion_scope(self):
        self.source("tests/test_sample.py", 'print("existing")\n\ndef test_value(value):\n    assert value\n')
        self.git("add", ".")
        self.git("commit", "-qm", "baseline")
        self.git("mv", "tests/test_sample.py", "sample.py")
        report = self.run_scan(1, "--base", "main", "--new-only")
        self.assertEqual([("Q16", "sample.py")], [(item["rule"], item["path"]) for item in report["findings"]])

    def test_fixture_startup_assert_and_unused_local(self):
        self.source("tests/test_fixture.py", (
            "def running_server(server):\n    unused = 1\n    assert server.started\n"
            "\ndef test_started(server):\n    assert server.started\n"
        ))
        self.git("add", ".")
        report = self.run_scan(1)
        self.assertEqual([("Q15", 2), ("Q16", 3)], [(item["rule"], item["line"]) for item in report["findings"]])

    def test_thresholds_and_syntax_errors(self):
        self.source("format.py", "#" * 121)
        self.source("broken.py", "def bad(\n")
        self.git("add", "format.py", "broken.py")
        self.assertEqual(1, self.run_scan(0, "--fail-on", "warning", "format.py")["totals"]["convention"])
        self.assertEqual("PARSE", self.run_scan(1, "--fail-on", "error", "broken.py")["findings"][0]["rule"])
