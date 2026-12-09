"""Static checks on the workflow file (it can't be run here): the properties the pipeline relies on
must not be edited away by accident. Plain text checks: no YAML library in the standard library."""
from __future__ import annotations

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WF = (ROOT / ".github" / "workflows" / "snapshot.yml").read_text()
CODE = "\n".join(line for line in WF.splitlines() if not line.strip().startswith("#"))


class WorkflowTests(unittest.TestCase):
    def test_one_run_at_a_time_and_never_cancelled(self):
        self.assertRegex(CODE, r"concurrency:\n  group: snapshot\n  cancel-in-progress: false")

    def test_least_privilege(self):
        self.assertIn("\npermissions: {}", CODE)                              # nothing by default
        snapshot, cont = CODE.split("\n  continue:")
        self.assertIn("contents: write", snapshot)
        self.assertNotIn("actions: write", snapshot)
        self.assertIn("actions: write", cont)
        self.assertNotIn("contents: write", cont)
        self.assertNotIn("BLIZZARD", cont)                                    # the chaining job holds no API credentials
        self.assertNotIn("secrets.", cont)

    def test_secrets_only_reach_the_step_that_needs_them(self):
        self.assertEqual(len(re.findall(r"secrets\.BLIZZARD_CLIENT_SECRET", CODE)), 1)
        self.assertEqual(len(re.findall(r"secrets\.GITHUB_TOKEN", CODE)), 1)
        self.assertIn("persist-credentials: false", CODE)
        self.assertIn("env -u BLIZZARD_CLIENT_ID -u BLIZZARD_CLIENT_SECRET -u TOKEN", CODE)   # recipes.py gets none
        self.assertNotIn("set -x", CODE.replace("set +x", ""))
        for line in CODE.splitlines():                                        # no secret is ever echoed
            if re.search(r"\becho\b|\bprintf\b", line):
                self.assertNotRegex(line, r"TOKEN|SECRET|CLIENT_ID", line)

    def test_a_failed_download_never_publishes_over_the_data_branch(self):
        self.assertIn("git ls-remote --exit-code", CODE)
        self.assertIn("stopping rather than publish over", CODE)
        self.assertNotIn("|| mkdir -p data-old", CODE)                        # the old "start empty on any error"
        self.assertIn('EXPECT_FILE="$RUNNER_TEMP/data-head" bash publish.sh data', CODE)

    def test_fails_only_when_everything_failed(self):
        self.assertIn('if [ "$fetched" = "0" ]; then', CODE)
        self.assertIn('if [ "$published" = "0" ]; then', CODE)
        self.assertIn("GITHUB_STEP_SUMMARY", CODE)

    def test_keepalive_and_chain(self):
        self.assertIn('gh api --silent -X PUT "repos/${GITHUB_REPOSITORY}/actions/workflows/${WORKFLOW}/enable"', CODE)
        self.assertIn("needs.snapshot.result == 'success'", CODE)             # a failing run never restarts itself at once
        self.assertIn("vars.CHAIN_RUNS != 'off'", CODE)
        self.assertIn("cron:", CODE)                                          # the schedule stays as the safety net

    def test_round_and_job_time_limits_fit(self):
        timeout = int(re.search(r"snapshot:\n(?:.*\n)*?    timeout-minutes: (\d+)", CODE).group(1))
        loop = int(re.search(r"\|\| '(\d+)' \}\}", CODE).group(1))
        budget = int(re.search(r'MAX_RUN_MINUTES: "(\d+)"', CODE).group(1))
        last_round_starts = (loop - 62) // 60 * 60 + 60                       # the loop's own break rule
        self.assertLessEqual(last_round_starts + budget + 10, timeout)
        self.assertRegex(CODE, r'KEEP_HOURS: "24"')
        self.assertRegex(CODE, r'HISTORY_DAYS: "30"')


if __name__ == "__main__":
    unittest.main()
