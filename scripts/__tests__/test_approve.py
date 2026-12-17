import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


SCRIPT = Path(__file__).resolve().parents[2] / "skills/external-audit/approve"
HEAD = "a" * 40
URL = "https://github.com/example/repo/pull/123"


class ApproveTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="approve-test-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        shutil.copy2(SCRIPT.with_name("reviewer.sh"), self.root)
        self.script = self.root / "approve"
        shutil.copy2(SCRIPT, self.script)
        self.config = self.root / ".env"
        self.config.write_text("API_KEY=synthetic-legacy\n")
        self.env = dict(os.environ, PATH=str(self.root) + os.pathsep + os.environ["PATH"],
                        AUDIT_TEST_ROOT=str(self.root), EXTERNAL_AUDIT_REVIEWED_HEAD=HEAD)
        mock = self.root / "gh"
        mock.write_text("""#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
root = Path(os.environ['AUDIT_TEST_ROOT'])
with (root / 'tokens.jsonl').open('a') as log:
    log.write(json.dumps(os.environ['GH_TOKEN']) + '\\n')
args = sys.argv[1:]
assert args[args.index('--hostname') + 1] == 'github.com'
if 'POST' in args:
    assert 'repos/example/repo/pulls/123/reviews' in args
    assert 'event=APPROVE' in args
    assert 'commit_id=' + os.environ['EXTERNAL_AUDIT_REVIEWED_HEAD'] in args
    (root / 'posted').touch()
    if os.environ.get('AUDIT_TEST_FAIL_POST'):
        print('API unavailable', file=sys.stderr)
        sys.exit(1)
    print(json.dumps({'reviewer': 'auditor', 'state': 'APPROVED'}))
elif 'user' in args:
    if os.environ['GH_TOKEN'] == 'synthetic-expired':
        status = os.environ.get('LOOKUP_STATUS', '401')
        if '--include' in args:
            print('HTTP/2.0 ' + status + ' Error')
        print('Rejected synthetic-expired', file=sys.stderr)
        sys.exit(1)
    if '--include' in args:
        print('HTTP/2.0 200 OK\\n')
    print(os.environ['GH_TOKEN'].split('-')[-1] if os.environ.get('DISTINCT_USERS') else 'auditor')
elif '--paginate' in args:
    assert os.environ['GH_TOKEN'] != 'synthetic-expired'
    assert 'repos/example/repo/pulls/123/reviews?per_page=100' in args
    if os.environ.get('FAIL_HISTORY'):
        sys.exit(1)
    os.execlp('jq', 'jq', '-nr', '--argjson', 'reviews', os.environ.get('HISTORY', '[]'),
              '$reviews | ' + args[args.index('--jq') + 1])
else:
    print(os.environ.get('AUDIT_TEST_AUTHOR', 'author') + '\\t' +
          os.environ.get('AUDIT_TEST_STATE', 'open') + '\\t' +
          os.environ.get('AUDIT_TEST_HEAD', os.environ['EXTERNAL_AUDIT_REVIEWED_HEAD']))
""")
        mock.chmod(0o755)

    def run_script(self):
        return subprocess.run(
            ["/bin/bash", str(self.script), URL],
            env=self.env, capture_output=True, text=True,
        )

    def tokens(self):
        path = self.root / "tokens.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def test_keeps_legacy_single_token_support(self):
        result = self.run_script()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.tokens(), ["synthetic-legacy"] * 4)
        self.assertNotIn("synthetic-legacy", result.stdout + result.stderr)

    def test_reuses_first_legacy_reviewer_then_prefers_marked_account(self):
        self.config.write_text('API_KEY="synthetic-one, synthetic-two ,synthetic-three"\n')
        self.env["DISTINCT_USERS"] = "1"
        history = [{"user": {"login": name}, "state": state} for name, state in
                   [("other", "APPROVED"), ("one", "COMMENTED"), ("two", "CHANGES_REQUESTED"),
                    ("one", "APPROVED")]]
        for expected in ("two", "three"):
            self.env["HISTORY"] = json.dumps(history)
            result = self.run_script()
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(self.tokens()[-2:], ["synthetic-" + expected] * 2)
            self.assertNotIn("synthetic-", result.stdout + result.stderr)
            history.extend({"user": {"login": name}, "state": "DISMISSED",
                            "body": "Review\n\n<!-- external-audit:reviewer -->"}
                           for name in ("three", "one"))

    def test_missing_reviewer_or_failed_history_never_posts(self):
        missing = [{"user": {"login": "missing"}, "state": "CHANGES_REQUESTED",
                    "body": "<!-- external-audit:reviewer -->"}]
        for env in ({"HISTORY": json.dumps(missing)}, {"FAIL_HISTORY": "1"}):
            self.env.update(env)
            result = self.run_script()
            self.assertNotEqual(result.returncode, 0)
            self.assertFalse((self.root / "posted").exists())
            self.env.pop(next(iter(env)))

    def test_trims_a_single_token(self):
        self.config.write_text('API_KEY=" synthetic-one "\n')
        result = self.run_script()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.tokens(), ["synthetic-one"] * 4)

    def test_401_does_not_displace_the_recorded_reviewer(self):
        self.env["DISTINCT_USERS"] = "1"
        self.env["HISTORY"] = json.dumps([
            {"user": {"login": "other"}, "state": "APPROVED"},
            {"user": {"login": "one"}, "state": "CHANGES_REQUESTED",
             "body": "<!-- external-audit:reviewer -->"}])
        for keys in ("expired,two,one", "two,expired,one", "one,two,expired"):
            with self.subTest(keys=keys):
                self.config.write_text("API_KEY=synthetic-" + keys.replace(",", ",synthetic-") + "\n")
                result = self.run_script()
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(self.tokens()[-2:], ["synthetic-one"] * 2)
                self.assertNotIn("synthetic-", result.stdout + result.stderr)

    def test_401_with_legacy_history_keeps_first_reviewer_or_stops(self):
        self.env["DISTINCT_USERS"] = "1"
        self.env["HISTORY"] = json.dumps([{"user": {"login": login}, "state": "CHANGES_REQUESTED"}
                                         for login in ("first", "second")])
        for keys in ("synthetic-expired,synthetic-second", "synthetic-expired,synthetic-other"):
            self.config.write_text("API_KEY=" + keys + "\n")
            result = self.run_script()
            self.assertNotEqual(result.returncode, 0)
            self.assertFalse((self.root / "posted").exists())
        self.config.write_text("API_KEY=synthetic-expired,synthetic-first\n")
        result = self.run_script()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.tokens()[-3:], ["synthetic-first"] * 3)

    def test_401_does_not_allow_fallback_from_a_missing_marked_reviewer(self):
        self.config.write_text("API_KEY=synthetic-other,synthetic-expired\n")
        self.env["DISTINCT_USERS"] = "1"
        self.env["HISTORY"] = json.dumps([
            {"user": {"login": "other"}, "state": "APPROVED"},
            {"user": {"login": "original"}, "state": "CHANGES_REQUESTED",
             "body": "<!-- external-audit:reviewer -->"}])
        result = self.run_script()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("original external-audit reviewer is unavailable", result.stderr)
        self.assertFalse((self.root / "posted").exists())

    def test_failed_identity_lookup_never_leaks_or_posts(self):
        for status, keys in (("401", "synthetic-expired"), ("403", "synthetic-expired,synthetic-one"),
                             ("500", "synthetic-one,synthetic-expired")):
            with self.subTest(status=status):
                self.config.write_text("API_KEY=" + keys + "\n")
                self.env["LOOKUP_STATUS"] = status
                result = self.run_script()
                self.assertNotEqual(result.returncode, 0)
                self.assertFalse((self.root / "posted").exists())
                self.assertNotIn("synthetic-", result.stdout + result.stderr)

    def test_rejects_empty_csv_entries_before_contacting_github(self):
        for value in ["", " ", ",synthetic-one", "synthetic-one,", "synthetic-one,,synthetic-two"]:
            with self.subTest(value=value):
                self.config.write_text('API_KEY="' + value + '"\n')
                result = self.run_script()
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(self.tokens(), [])
                self.assertNotIn("synthetic-", result.stdout + result.stderr)

    def test_ignores_inherited_credentials(self):
        self.config.write_text("# No credentials configured here\n")
        self.env.update(API_KEY="synthetic-inherited", API_KEYS="synthetic-inherited-list")
        result = self.run_script()
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.tokens(), [])

    def test_rejects_self_review_closed_pr_and_changed_head(self):
        self.config.write_text("API_KEY=synthetic-one,synthetic-two\n")
        for key, value in [("AUDIT_TEST_AUTHOR", "auditor"), ("AUDIT_TEST_STATE", "closed"),
                           ("AUDIT_TEST_HEAD", "b" * 40)]:
            with self.subTest(key=key):
                self.env[key] = value
                result = self.run_script()
                self.assertNotEqual(result.returncode, 0)
                self.assertFalse((self.root / "posted").exists())
                self.env.pop(key)

    def test_propagates_publication_failure_without_trying_another_token(self):
        self.config.write_text("API_KEY=synthetic-one,synthetic-two\n")
        self.env["AUDIT_TEST_FAIL_POST"] = "1"
        result = self.run_script()
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(len(self.tokens()), 5)
        self.assertIn("API unavailable", result.stderr)

    def test_rejects_missing_dotenv(self):
        self.config.unlink()
        result = self.run_script()
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.tokens(), [])


if __name__ == "__main__":
    unittest.main()
