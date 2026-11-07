"""TEST-ONLY: verify PR-head GitHub Actions propagates a pytest failure.

Never merge this file. Locally the test passes, so normal pre-push checks
remain enabled. On GitHub-hosted Actions it deliberately fails.
"""

import os


def test_ci8_hosted_negative_probe() -> None:
    assert os.environ.get("GITHUB_ACTIONS") != "true", (
        "CI8_NEGATIVE_PROBE_EXPECTED_FAILURE: test-only PR must fail hosted CI"
    )
