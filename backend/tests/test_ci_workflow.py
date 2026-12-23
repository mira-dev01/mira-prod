"""Guards on .github/workflows/ci.yml (feature 0.2, docs/specs/0.2-ci.md).

The workflow is read as plain text on purpose: PyYAML is not a dependency of this project, and
these rules are about what the file says, not how GitHub parses it. None of these tests touch the
database or Redis.

What they pin: CI runs only against the throwaway service containers on localhost, uses no repository
secrets and has no deploy step; it triggers on pull requests to mira-sales (and the stacked cleanup
branch) and never on dev, main or production; the five checks exist as separate jobs; pytest reports
every failure instead of stopping at the first.
"""

import re
from pathlib import Path
from urllib.parse import urlparse

WORKFLOW = Path(__file__).resolve().parents[2] / ".github" / "workflows" / "ci.yml"
LOCAL_HOSTS = {"localhost", "127.0.0.1"}


def _text() -> str:
    assert WORKFLOW.is_file(), f"CI workflow missing: {WORKFLOW}"
    return WORKFLOW.read_text()


def _code() -> str:
    """The workflow without full-line comments, so prose in a comment never trips a guard."""
    return "\n".join(line for line in _text().splitlines() if not line.lstrip().startswith("#"))


def _has_job(job_id: str) -> bool:
    return re.search(rf"^  {re.escape(job_id)}:\s*$", _text(), re.M) is not None


def test_ci_workflow_file_exists():
    assert WORKFLOW.is_file()


def test_ci_workflow_has_no_secret_references():
    assert re.search(r"\$\{\{\s*secrets\.", _text()) is None


def test_ci_database_and_redis_urls_are_local():
    found = re.findall(r"^\s*(DATABASE_URL|REDIS_URL):\s*(\S+)", _text(), re.M)
    names = {name for name, _ in found}
    assert names == {"DATABASE_URL", "REDIS_URL"}, f"CI must set both explicitly, found {names}"
    for name, value in found:
        assert urlparse(value).hostname in LOCAL_HOSTS, f"{name} must point at a local container: {value}"


def test_ci_has_no_deploy_or_hosted_service_references():
    assert re.search(r"deploy|\b(railway|vercel|supabase|neon)\b", _code(), re.I) is None


def test_ci_runs_on_pull_requests_to_mira_sales():
    match = re.search(r"pull_request:\s*\n\s*branches:\s*\[([^\]]*)\]", _text())
    assert match, "pull_request needs a branch filter"
    branches = {b.strip() for b in match.group(1).split(",")}
    assert {"mira-sales", "ms/cleanup-first-cut"} <= branches
    assert not branches & {"dev", "main", "production"}


def test_ci_defines_backend_checks():
    assert _has_job("backend-lint")
    assert _has_job("backend-tests")


def test_ci_pytest_reports_every_failure():
    code = _code()  # comments may talk about the flags; only real commands count
    assert "--junitxml" in code
    assert "--continue-on-collection-errors" in code
    assert "--maxfail" not in code
    assert not re.search(r"pytest[^\n]* -x\b", code)


def test_ci_defines_frontend_checks():
    assert _has_job("frontend-tsc")
    assert _has_job("frontend-lint")
    assert _has_job("frontend-knip")


def test_ci_frontend_installs_with_npm_ci():
    code = _code()
    assert "npm ci" in code
    assert "npm install" not in code  # npm install can rewrite package-lock.json inside CI
    assert "--max-old-space-size" in code  # knip ran out of memory without it
    assert "knip@6.55.0" in code  # pinned: knip is not a project dependency
