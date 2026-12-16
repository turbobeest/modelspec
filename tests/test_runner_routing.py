"""Runner routing guard (MODEL-578).

PR test jobs may run on a third party's runner when the repository variable
MODELSPEC_PR_RUNNER names one, and only for `pull_request` events:

    runs-on: ${{ github.event_name == 'pull_request' && vars.MODELSPEC_PR_RUNNER
                 || 'ubuntu-latest' }}   (one line in the workflows)

Unset, or on push, schedule or dispatch, every job runs on GitHub's runner.

The lane is partitioned by WORKFLOW, not by job, so no data flow inside a
workflow has to be traced:

1. Only the workflows in MOVED_WORKFLOWS use the variable, and every job in
   them uses it. Each moved workflow is unprivileged on every trigger: no
   `secrets`, no permission beyond `contents: read` / `actions: read`
   (declared explicitly), no environment, no reusable-workflow call, no
   deploy or publish step, no private-data read, no privileged trigger.
2. Every other workflow keeps an allowed GitHub label and never names the
   variable.
3. Nothing a moved workflow produces can reach a privileged job in another
   workflow: no workflow may trigger on `workflow_run` or download artifacts
   from another run.

Rule 4 holds on every trigger, with or without the variable (MODEL-582): a job
that holds a secret, a write scope, an environment, a reusable-workflow call or
a deploy step restores no cache. Nor does it take an artifact from a run that
has any cache-restoring job, or read `needs` outputs relayed from one.

Rule 5 holds on every trigger (MODEL-583): a job that holds a privilege reads
another job's outputs only in one of two ways, and fails closed otherwise.

- As a gate: in a job or step `if:`, compared with `==` or `!=` to a quoted
  literal. Only a boolean leaves the comparison; no step sees the value.
- As its matrix, `strategy.matrix: ${{ fromJSON(needs.<job>.outputs.<name>) }}`,
  and then only behind the validation step `id: validate-job-outputs`. That
  step takes the whole leg as `${{ toJSON(matrix) }}` through `env`, holds no
  expression in its `run`, has no `if:` or `continue-on-error`, and checks
  the leg against a strict schema or a recomputed list. No step before it and
  no job-level key reads the matrix, and no step after it runs on failure.

OUTPUT_EXCEPTIONS lists the other reads, each with its reason. An exception
may only name a source job that itself holds a privilege: a job without one
never feeds a privileged job except through the two forms above.

Rule 4 also covers the cache service reached without a cache action
(MODEL-584): no job step names the runtime cache token, URL or client, and no
tracked file outside this test does, so no script run by a step can.

Rule 5 also covers dispatch and call inputs (MODEL-592). A privileged job reads
`inputs.*` or `github.event.inputs.*` only as a gate, or as a step `env` value
that is exactly `${{ inputs.<name> }}` at or after the step
`id: validate-inputs`, which takes them the same way and fails closed. Steps
after it that read inputs never run on its failure. INPUT_EXCEPTIONS lists
job-level reads with their reasons. In a privileged job, no job output and no
input appears in `run:` or `with:` text: no exception covers those fields.
A validation step has no `shell:`; its job and workflow set no
`defaults.run.shell` and no shell start-up variable, and no `run` step comes
before it. Each validation step names a test that executes it.

Rule 6 (MODEL-584): a job that looks like it deploys or publishes carries a
`# privileged` comment inside its block, which makes it privileged for rules 4
and 5, or is listed in NOT_DEPLOYING with the reason it does not deploy. A job
that holds a deploy credential deploys however it does so, plain HTTP
included: it carries the marker, and NOT_DEPLOYING cannot excuse it
(MODEL-596). A deploy credential is any secret not listed in
NON_DEPLOY_SECRETS, a secret read the guard cannot name, an OIDC token, or a
GITHUB_TOKEN scope above read (write-all or the repository default too). No list excuses a job that holds one: what it does with
the credential is not something a text scan can bound.

An exception names a step by its name, so that name is unique among the job's
steps; a step whose name another step shares is covered by no exception
(MODEL-596).
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
WORKFLOWS = REPO_ROOT / ".github" / "workflows"

PR_RUNNER = (
    "${{ github.event_name == 'pull_request' && vars.MODELSPEC_PR_RUNNER || 'ubuntu-latest' }}"
)
ALLOWED_LABELS = frozenset({"ubuntu-latest"})

# Adding a workflow here is a reviewed decision: read every job and trigger.
MOVED_WORKFLOWS = frozenset({"chart-check.yml", "data-freeze.yml", "test.yml"})

READ_SCOPES = frozenset({"contents", "actions"})
PRIVILEGED_TRIGGERS = frozenset({"pull_request_target", "workflow_run"})
PRIVATE_DATA_MARKERS = ("modelspec-data", "MODELSPEC_DATA", "--private-data")
DEPLOY_ACTIONS = ("cloudflare/wrangler-action", "pypa/gh-action-pypi-publish")
# An action whose name holds "cache" restores one, whatever its inputs.
CACHE_ACTION_NAME = re.compile(r"cache", re.I)
# Any input whose name holds "cache" (cache, enable-cache, bundler-cache,
# package-manager-cache, ...) turns a cache on unless it is off. A negated input
# (cache-disabled, no-cache, skip-cache) turns it on unless it is true.
CACHE_INPUT = re.compile(r"cache", re.I)
NEGATED_INPUT = re.compile(r"disable|^no-|skip", re.I)
# These cache unless told not to (setup-uv's `auto`, setup-go's default).
CACHE_ON_BY_DEFAULT = {"astral-sh/setup-uv": "enable-cache", "actions/setup-go": "cache"}
OFF = (None, "", False, "false")
ON = (True, "true")
# Every action, at its exact pin, that may run in a workflow holding a
# privileged job, upstream jobs included: each was read for what it caches
# (MODEL-582). A new action, a new pin, a local action or a reusable workflow
# is opaque here: review it, then add it.
REVIEWED_ACTIONS = frozenset(
    {
        "actions/checkout@11d5960a326750d5838078e36cf38b85af677262",
        # v3.1.1: mints/revokes GitHub App token; no cache (MODEL-626)
        "actions/create-github-app-token@1b10c78c7865c340bc4f6099eb2f838309f1e8c3",
        "actions/download-artifact@d3f86a106a0bac45b974a628896c90dbdf5c8093",
        "actions/github-script@f28e40c7f34bde8b3046d885e986cb6290c5673b",
        "actions/setup-node@49933ea5288caeca8642d1e84afbd3f7d6820020",  # v4: no default cache
        "actions/setup-python@a26af69be951a213d495a4c3e4e4022e16d87065",
        "actions/upload-artifact@ea165f8d65b6e75b540449e92b4886f43607fa02",
        "astral-sh/setup-uv@d0cc045d04ccac9d8b7881df0226f9e82c39688e",
        "cloudflare/wrangler-action@9acf94ace14e7dc412b076f2c5c20b8ce93c79cd",
        "peter-evans/create-pull-request@22a9089034f40e5a961c8808d113e2c98fb63676",
        "pypa/gh-action-pypi-publish@7245906fb61fa33a13554f9d5fb856fe61758086",
        # Detected as a cache wherever it appears.
        "actions/cache@0057852bfaa89a56745cba8c7296529d2fc39830",
    }
)
# Context names are case-insensitive: `Secrets.K` is a secret too.
SECRETS = re.compile(r"\bsecrets\b", re.I)
EXPRESSION = re.compile(r"\$\{\{(.*?)\}\}", re.S)
# Any use of the `needs` context except `needs.<job>.result` reads job data.
NEEDS_DATA = re.compile(r"\bneeds\b(?!\.[A-Za-z0-9_-]+\.result\b)", re.I)
# The cache service without a cache action: its runtime variables, its clients
# and its endpoints (MODEL-584). Matched in every string of a step.
CACHE_API = re.compile(
    r"ACTIONS_RUNTIME_TOKEN|ACTIONS_CACHE_URL|ACTIONS_RESULTS_URL|ACTIONS_CACHE_SERVICE"
    r"|@actions/cache|\bactions/cache\b|artifactcache|CacheService|restoreCache"
    r"|ghaction-github-runtime|type\s*=\s*gha\b|\bgh\s+cache\b|actions/caches"
    r"|\bcache\s+(?:restore|load)\b",
    re.I,
)
# CACHE_API is searched in every tracked file too: a script a step runs is code.
# Prose and the tests that quote these names are not run by any step.
CACHE_SCAN_SKIP = ("docs/", "tests/test_", ".github/workflows/")
# Rule 6. A job that looks like it deploys: wide on purpose, since a reviewed
# entry in NOT_DEPLOYING is cheap and a missed deploy is not.
PRIVILEGED_MARK = "# privileged"
MARKER_LINE = re.compile(r"#\s*privileged\b")
DEPLOY_LIKE = re.compile(
    r"\b(deploy|publish)\b|wrangler|\btwine\b|\bgh\s+release\b|\b(docker|git)\s+push\b"
    r"|\bkubectl\b|\bterraform\b|\bhelm\b|\bflyctl\b|\bvercel\b|\bnetlify\b"
    r"|\bfirebase\b|\bgcloud\b|\baws\b|\brsync\b|\bscp\b",
    re.I,
)
# Rule 6 by credential (MODEL-596). Fail closed: a named secret deploys unless it
# is listed here with what the workflows use it for. Adding one is a reviewed
# decision; no name DEPLOY_SECRET matches may be added. A token that can start a
# workflow (a dispatch token) is never listed: what it starts may write or spend.
# Not covered: a token kept in `vars.*` or fetched at run time is invisible here.
NON_DEPLOY_SECRETS = {
    "INDEXNOW_KEY": "the IndexNow site key, sent to search engines after a deploy",
    "MODELSPEC_DATA_TOKEN": (
        "a fine-grained token with read-only Contents and Actions on the private data"
        " repository only (Actions read-only since 2026-12-02; docs/design/data-split.md)"
    ),
    "MODELSPEC_SNAPSHOT_ED25519_KEY": (
        "signs what the public site serves; a signing key cannot deploy or write"
    ),
    "MODELSPEC_SNAPSHOT_KEY": "signs what the public site serves; a signing key cannot deploy or write",
}
# Every GITHUB_TOKEN scope above read can write, publish or spend (MODEL-596):
# push and releases, packages, Pages, deployments, OIDC, dispatching workflows,
# issues, pull requests, checks, statuses, billed requests and any scope GitHub
# adds later. So any level other than read or none is a deploy credential.
# Names that always deploy: Cloudflare (Workers, Pages, KV, account), Wrangler,
# package registries and other hosts. NON_DEPLOY_SECRETS may not list them.
DEPLOY_SECRET = re.compile(
    r"CLOUDFLARE|^CF_|WRANGLER|PAGES|PYPI|TWINE|NPM|DEPLOY|PUBLISH|RELEASE|REGISTRY"
    r"|VERCEL|NETLIFY|FLY_|HEROKU|FIREBASE|GCP|GCLOUD|GOOGLE_|AWS|AZURE|DOCKER|GHCR"
    r"|KUBE|HELM|TERRAFORM|SSH|DEPLOY_KEY",
    re.I,
)
SECRET_NAME = re.compile(r"secrets\s*(?:\.\s*([A-Za-z0-9_-]+)|\[\s*'([A-Za-z0-9_-]+)'\s*\])", re.I)
DEPLOY_ACTION_NAME = re.compile(r"deploy|publish|wrangler|release|pages|push", re.I)
# (workflow, job): (why a job that matches DEPLOY_LIKE does not deploy, the
# number of matching lines reviewed). A new matching line fails until reviewed
# again. A job that deploys carries the marker instead.
NOT_DEPLOYING = {
    ("deploy-sites.yml", "build"): ("the words are in messages; it builds and uploads artifacts", 2),
    ("mcp.yml", "test"): ("wrangler runs with --dry-run into a local directory", 1),
    ("rank-api.yml", "bundle"): ("installs wrangler and bundles with --dry-run", 2),
}
CROSS_RUN_DOWNLOAD = re.compile(
    r"\bgh\s+run\s+download\b|actions/artifacts|actions/runs/.*?/artifacts"
    r"|listWorkflowRunArtifacts|downloadArtifact|getArtifact"
)


def _marked_jobs(text: str) -> set[str]:
    """Jobs with a `# privileged` comment inside their own block (rule 6).

    A comment is invisible to the YAML loader, so the text is read. A job key
    this scan cannot find has no marker: it fails closed.
    """
    marked, indent, job = set(), None, None
    lines = text.splitlines()
    try:
        start = next(i for i, line in enumerate(lines) if re.match(r"jobs:\s*(#.*)?$", line))
    except StopIteration:
        return marked
    for line in lines[start + 1 :]:
        stripped = line.strip()
        if not stripped:
            continue
        depth = len(line) - len(line.lstrip(" "))
        if depth == 0 and not stripped.startswith("#"):
            break
        key = re.match(r"""\s*["']?([A-Za-z0-9_-]+)["']?\s*:\s*(#.*)?$""", line)
        if key and not stripped.startswith("#") and (indent is None or depth == indent):
            indent, job = depth, key.group(1)
        elif job and indent is not None and depth > indent and MARKER_LINE.match(stripped):
            marked.add(job)
    return marked


def _workflows() -> dict[str, dict]:
    workflows = {}
    for path in sorted(WORKFLOWS.iterdir()):
        if path.suffix not in {".yml", ".yaml"}:
            continue
        text = path.read_text(encoding="utf-8")
        workflow = yaml.safe_load(text)
        for job_name in _marked_jobs(text):
            if isinstance(_jobs(workflow).get(job_name), dict):
                workflow["jobs"][job_name][PRIVILEGED_MARK] = True
        workflows[path.name] = workflow
    return workflows


def _triggers(workflow: dict) -> set[str]:
    on = workflow.get("on", workflow.get(True))  # PyYAML reads bare `on` as True
    if isinstance(on, str):
        return {on}
    if isinstance(on, list):
        return set(on)
    return set(on or {})


def _jobs(workflow: dict) -> dict[str, dict]:
    return workflow.get("jobs") or {}


def _dump(value) -> str:
    return yaml.safe_dump(value, sort_keys=True)


def _read_only(permissions) -> bool:
    if not isinstance(permissions, dict):
        return False  # None means the repository default; strings grant broadly
    return all(
        scope in READ_SCOPES and level in {"read", "none"} for scope, level in permissions.items()
    )


def _grants_write(permissions) -> bool:
    if permissions is None:
        return True  # the repository default may grant write
    if isinstance(permissions, str):
        return permissions != "read-all"
    return any(level not in {"read", "none"} for level in permissions.values())


def _deploy_steps(job: dict) -> list[str]:
    found = []
    for step in job.get("steps", []):
        uses = step.get("uses", "")
        if uses.startswith(DEPLOY_ACTIONS):
            found.append(uses)
        for line in str(step.get("run", "")).splitlines():
            if line.lstrip().startswith("#") or "--dry-run" in line:
                continue
            wrangler = re.search(r"wrangler", line, re.I) and re.search(
                r"\b(deploy|publish|pages|secret|kv|d1|r2|versions)\b", line
            )
            publish = re.search(
                r"\b(npm|uv|twine|poetry|hatch)\s+(publish|upload)\b|\bgh\s+release\b", line
            )
            if wrangler or publish:
                found.append(line.strip())
    return found


def _restores_cache(job: dict, workflow: dict | None = None) -> bool:
    envs = [job.get("env"), (workflow or {}).get("env")]
    if any(CACHE_API.search(text) for text in _raw(envs)):
        return True
    for step in job.get("steps", []):
        if any(CACHE_API.search(text) for text in _raw(step)):
            return True
        uses = step.get("uses", "").split("@", 1)[0]
        with_ = step.get("with") or {}
        if CACHE_ACTION_NAME.search(uses):
            return True
        for key, value in with_.items():
            if not CACHE_INPUT.search(str(key)):
                continue
            if (value not in ON) if NEGATED_INPUT.search(str(key)) else (value not in OFF):
                return True
        default_input = CACHE_ON_BY_DEFAULT.get(uses)
        if default_input and (default_input not in with_ or with_[default_input] not in OFF):
            return True
    return False


def _reads_needs_data(job: dict) -> bool:
    """True if any expression reads the `needs` context beyond `.result`."""
    rest = {key: value for key, value in job.items() if key != "needs"}
    texts = EXPRESSION.findall(_dump(rest))
    # `if:` conditions may omit the ${{ }} wrapper.
    texts += [str(job.get("if") or "")]
    texts += [str(step.get("if") or "") for step in job.get("steps", [])]
    return any(NEEDS_DATA.search(text) for text in texts)


def _opaque_actions(job: dict) -> list[str]:
    found = []
    if "uses" in job:
        found.append(f"reusable workflow {job['uses']}")
    for step in job.get("steps", []):
        uses = step.get("uses")
        if uses and uses not in REVIEWED_ACTIONS:
            found.append(uses)
    return found


def _needs(job: dict) -> list[str]:
    needs = job.get("needs") or []
    return [needs] if isinstance(needs, str) else list(needs)


def _ancestors(jobs: dict[str, dict], job_name: str) -> set[str]:
    seen, todo = set(), list(_needs(jobs[job_name]))
    while todo:
        name = todo.pop()
        if name not in seen and name in jobs:
            seen.add(name)
            todo.extend(_needs(jobs[name]))
    return seen


def _downloads_artifacts(job: dict) -> bool:
    return _cross_run_download(job) or any(
        step.get("uses", "").startswith("actions/download-artifact")
        for step in job.get("steps", [])
    )


def _cross_run_download(job: dict) -> bool:
    for step in job.get("steps", []):
        with_ = step.get("with") or {}
        if step.get("uses", "").startswith("actions/download-artifact") and (
            "run-id" in with_ or "github-token" in with_
        ):
            return True
        if any(CROSS_RUN_DOWNLOAD.search(text) for text in _raw(step)):
            return True
    return False


def _holds_privilege(workflow: dict, job: dict) -> bool:
    """On any trigger: a PR-gated secret is still a secret on push."""
    body = _dump(job) + _dump(workflow.get("env") or {})
    permissions = job.get("permissions", workflow.get("permissions"))
    return (
        bool(SECRETS.search(body))
        or "environment" in job
        or "uses" in job
        or _grants_write(permissions)
        or bool(_deploy_steps(job))
        or job.get(PRIVILEGED_MARK) is True
    )


def _deploy_like(job: dict) -> list[str]:
    found = []
    for step in job.get("steps", []):
        uses = str(step.get("uses", "")).split("@", 1)[0]
        if DEPLOY_ACTION_NAME.search(uses) and not uses.startswith("actions/"):
            found.append(uses)
        texts = [str(step.get("run", ""))] + _raw(step.get("with") or {})
        for text in texts:
            for line in text.splitlines():
                if not line.lstrip().startswith("#") and DEPLOY_LIKE.search(line):
                    found.append(line.strip())
    return found


def _deploy_credentials(workflow: dict, job: dict) -> set[str]:
    """The deploy credentials a job holds; "secrets" for a read it cannot name."""
    found = set()
    texts = _raw({k: v for k, v in job.items() if k != PRIVILEGED_MARK})
    texts += _raw(workflow.get("env") or {})
    for text in texts:
        for expression in _expressions(text):
            for word in SECRETS.finditer(expression):
                named = SECRET_NAME.match(expression, word.start())
                secret = named and (named.group(1) or named.group(2))
                if not secret or secret.upper() not in NON_DEPLOY_SECRETS:
                    found.add(secret.upper() if secret else "secrets")
    if "secrets" in job:  # a reusable-workflow call passes secrets by key or inherits all
        passed = job["secrets"]
        if not isinstance(passed, dict):
            found.add("secrets")
        else:
            found |= {str(k).upper() for k in passed if str(k).upper() not in NON_DEPLOY_SECRETS}
    permissions = job.get("permissions", workflow.get("permissions"))
    if permissions is None:
        found.add("permissions: default")  # the repository default may grant write
    elif isinstance(permissions, str):
        if permissions not in {"read-all", ""}:
            found.add(f"permissions: {permissions}")
    elif not isinstance(permissions, dict):
        found.add("permissions: unknown")
    else:
        for scope, level in permissions.items():
            if level not in {"read", "none"}:
                found.add(f"{scope}: {level}")
    return found


def deploy_credential_failures(name: str, workflow: dict) -> list[str]:
    """Rule 6 by credential: a job that can deploy is marked, whatever it runs."""
    failures = []
    for job_name, job in _jobs(workflow).items():
        if job.get(PRIVILEGED_MARK) is True:
            continue
        held = _deploy_credentials(workflow, job)
        if not held:
            continue
        failures.append(
            f"{name}:{job_name}: holds a deploy credential ({sorted(held)[0]}): mark it"
            f" `{PRIVILEGED_MARK}`"
        )
    return failures


def marker_failures(name: str, workflow: dict, not_deploying=None) -> list[str]:
    """Rule 6: a job that looks like a deploy is marked privileged or reviewed."""
    not_deploying = NOT_DEPLOYING if not_deploying is None else not_deploying
    failures = []
    for job_name, job in _jobs(workflow).items():
        if job.get(PRIVILEGED_MARK) is True:
            continue
        if _deploy_credentials(workflow, job):
            continue  # deploy_credential_failures judges it; NOT_DEPLOYING cannot
        found = _deploy_like(job)
        reviewed = not_deploying.get((name, job_name))
        if reviewed and len(found) == reviewed[1]:
            continue
        for line in found[:1]:
            failures.append(
                f"{name}:{job_name}: looks like a deploy ({line[:60]}): mark it"
                f" `{PRIVILEGED_MARK}` or list it in NOT_DEPLOYING"
            )
    return failures


def cache_failures(name: str, workflow: dict) -> list[str]:
    """Rule 4: no cache, and nothing built under one, inside a privileged job."""
    failures = []
    jobs = _jobs(workflow)
    caching = {job_name for job_name, job in jobs.items() if _restores_cache(job, workflow)}
    if any(_holds_privilege(workflow, job) for job in jobs.values()):
        # What an upstream job runs can reach a privileged job, so every job counts.
        for job_name, job in jobs.items():
            for action in _opaque_actions(job):
                failures.append(f"{name}:{job_name}: unreviewed action beside a privileged job: {action}")
    for job_name, job in jobs.items():
        if not _holds_privilege(workflow, job):
            continue
        where = f"{name}:{job_name}"
        if job_name in caching:
            failures.append(f"{where}: privileged and restores a cache")
        if caching and _downloads_artifacts(job):
            failures.append(f"{where}: privileged and downloads artifacts in a run that caches")
        if caching and _reads_needs_data(job):
            # Data can relay what any ancestor computed or downloaded.
            upstream = _ancestors(jobs, job_name)
            if upstream & caching or any(_downloads_artifacts(jobs[u]) for u in upstream):
                failures.append(f"{where}: privileged and reads needs data built under a cache")
    return failures


# Where an exception applies: the job's own env, or the env of the step with
# this exact name. An exception covers an env value and nothing else.
JOB_ENV = "job env"
# (workflow, privileged job, where, source job, output): reason. Only privileged
# sources may appear here; tests check that and that each entry is still used.
OUTPUT_EXCEPTIONS = {
    ("deploy-sites.yml", "deploy", "Check the build's site mode", "build", "mode"): (
        "deploy runs only for main outside pull_request, from the same run's build;"
        " one step takes mode through env and fails unless it is live or holding,"
        " before any deploy step, which reads it only as a gate"
    ),
    ("coverage-slo.yml", "report", "Measure every target", "release-counts", "counts"): (
        "release-counts holds the private-data token in the same scheduled or"
        " dispatched run of main; its only output is the counts JSON its CLI"
        " validated, and report parses it again with scripts.slo read_counts"
    ),
    ("deploy-sites.yml", "smoke", "Fetch agent discovery from the deployed sites", "build", "mode"): (
        "smoke runs only after a real deploy for main, from the same run's build;"
        " the step takes mode through env and fails first unless it is live or holding"
    ),
    ("deploy-sites.yml", "smoke", "Load the deployed /decide/ in Chromium", "build", "mode"): (
        "as for the discovery step: env, then a check for live or holding first"
    ),
}
# (workflow, privileged job, where, input): reason. Only for an env value that
# is exactly ${{ inputs.<name> }}; tests check each is still used.
INPUT_EXCEPTIONS = {
    ("accuracy-nightly.yml", "accuracy", JOB_ENV, "stage_failure"): (
        "a boolean dispatch input; the one step that uses it compares it with the"
        " literal true and passes only a fixed flag"
    ),
    ("coverage-slo.yml", "report", "Measure every target", "stage_breach"): (
        "passed quoted as one argument; scripts.slo exits before it writes"
        " anything unless the value is a known target or release stage"
    ),
}

VALIDATOR_ID = "validate-job-outputs"
INPUT_VALIDATOR_ID = "validate-inputs"
# The structure guard cannot read what a validator's script checks. Each
# validation step names the test that runs its script against bad values, so a
# validator emptied to a no-op fails that test.
VALIDATOR_TESTS = {
    ("release-breakdown.yml", "draft", VALIDATOR_ID): (
        "tests/test_release_pipeline.py",
        "test_draft_job_validates_its_matrix_leg_before_using_it",
    ),
    ("latency-probe.yml", "probe", INPUT_VALIDATOR_ID): (
        "tests/test_latency_probe.py",
        "test_the_dispatch_inputs_are_validated_before_the_key_step",
    ),
}
# Variables that change what a validation script runs or loads.
SHELL_STARTUP = re.compile(
    r"^(BASH_ENV|ENV|SHELLOPTS|BASHOPTS|PS4|BASH_FUNC_.*|PATH|IFS|CDPATH|GLOBIGNORE"
    r"|LD_.*|PYTHON.*|NODE_OPTIONS|NODE_PATH|GIT_.*|HOME|TMPDIR)$",
    re.I,
)
# The only action that may run before a validation step.
BEFORE_VALIDATOR = re.compile(r"actions/checkout@[0-9a-f]{40}$")
# The event payload read from its file carries the inputs too.
EVENT_FILE = re.compile(r"GITHUB_EVENT_PATH|\bevent_path\b", re.I)
NAME = r"[A-Za-z0-9_-]+"
# Context and function names are case-insensitive in expressions.
OUTPUT_REF = re.compile(
    rf"needs(?:\.({NAME})|\[\s*'({NAME})'\s*\])\.outputs(?:\.({NAME})|\[\s*'({NAME})'\s*\])",
    re.I,
)
LITERAL_COMPARE = r"\s*[!=]=\s*'[^']*'"
MATRIX_FROM_OUTPUT = re.compile(
    rf"\$\{{\{{\s*fromJSON\(\s*({OUTPUT_REF.pattern})\s*\)\s*\}}\}}", re.I
)
# Any status function replaces the implicit success(), so `!success()` runs on failure.
STATUS_FUNCTION = re.compile(r"\b(always|failure|cancelled|success)\s*\(", re.I)
MATRIX_READ = re.compile(r"\bmatrix\b", re.I)
WHOLE_LEG = re.compile(r"\$\{\{\s*toJSON\(\s*matrix\s*\)\s*\}\}", re.I)
INPUT_WORD = re.compile(r"\binputs\b", re.I)
INPUT_REF = re.compile(
    rf"(?:github\s*\.\s*event\s*\.\s*)?inputs(?:\s*\.\s*({NAME})|\s*\[\s*'({NAME})'\s*\])",
    re.I,
)
INPUT_ENV = re.compile(
    rf"\$\{{\{{\s*(?:github\.event\.)?inputs\.({NAME})\s*\}}\}}", re.I
)
# The event payload or the github context taken whole carries the inputs too.
WHOLE_EVENT = re.compile(
    r"\bgithub\s*(?:\.\s*event\b|\[\s*'event'\s*\])(?!\s*(?:\.\s*[A-Za-z_]|\[\s*'))"
    r"|\bgithub\b(?!\s*\.|\s*\[\s*')",
    re.I,
)


def _strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for key, item in value.items():
            yield from _strings(key)
            yield from _strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item)


def _raw(value) -> list[str]:
    """Every string, whole: a quoted '}}' must not end the scan of an expression early."""
    return list(_strings(value))


def _expressions(text: str, bare: bool = False) -> list[str]:
    """The bodies of the ${{ }} expressions in text, read past quoted strings.

    An `if:` may omit the wrapper (bare). An unterminated expression runs to the
    end of the text, so nothing is skipped.
    """
    if bare and "${{" not in text:
        return [text]
    found, at = [], text.find("${{")
    while at != -1:
        i, quoted = at + 3, False
        while i < len(text):
            if text[i] == "'":
                quoted = not quoted  # '' inside a string toggles twice
            elif not quoted and text.startswith("}}", i):
                break
            i += 1
        found.append(text[at + 3 : i])
        at = text.find("${{", i + 2)
    return found


def _places(job: dict):
    """Yield (kind, step index or None, field text) for every string in a job.

    kind is "if" for a condition, "matrix" for a string strategy.matrix, "run"
    and "with" for a step's code and action inputs, "env" for a job or step env
    value and "other" for anything else.
    """
    for key, value in job.items():
        if key in {"needs", PRIVILEGED_MARK}:
            continue
        if key == "if":
            yield "if", None, str(value)
        elif key == "steps":
            for index, step in enumerate(value or []):
                for skey, svalue in step.items():
                    if skey == "if":
                        yield "if", index, str(svalue)
                    elif skey in {"run", "with"}:
                        for text in _raw(svalue):
                            yield skey, index, text
                    elif skey == "env" and isinstance(svalue, dict):
                        for ekey, evalue in svalue.items():
                            yield "other", index, str(ekey)
                            for text in _raw(evalue):
                                yield "env", index, text
                    else:
                        for text in _raw({skey: svalue}):
                            yield "other", index, text
        elif key == "strategy" and isinstance(value, dict):
            for skey, svalue in value.items():
                if skey == "matrix" and isinstance(svalue, str):
                    yield "matrix", None, svalue
                else:
                    for text in _raw({skey: svalue}):
                        yield "other", None, text
        elif key == "env" and isinstance(value, dict):
            for ekey, evalue in value.items():
                yield "other", None, str(ekey)
                for text in _raw(evalue):
                    yield "env", None, text
        elif key == "with":
            for text in _raw(value):
                yield "with", None, text
        else:
            for text in _raw({key: value}):
                yield "other", None, text


def _where(job: dict, index) -> str | None:
    """JOB_ENV for the job's env, the step's name for a step's env, else None.

    Only a name no other step in the job shares identifies a step: a copy of an
    excepted step's name, or a second step renamed to it, is covered by nothing.
    """
    if index is None:
        return JOB_ENV
    steps = job.get("steps") or []
    name = steps[index].get("name")
    if not isinstance(name, str) or name == JOB_ENV:
        return None
    if sum(step.get("name") == name for step in steps) != 1:
        return None
    return name


def _output_reads(job: dict):
    """Yield (kind, step index, text, match) for each read of `needs` data in a job.

    kind is as in _places. match is None for a read that is not a plain
    `needs.<job>.outputs.<name>` (toJSON(needs), needs[expr], ...).
    """
    for kind, index, text in _places(job):
        for found in NEEDS_DATA.finditer(text):
            yield kind, index, text, OUTPUT_REF.match(text, found.start())


def _gate(text: str, match) -> bool:
    after = re.match(LITERAL_COMPARE, text[match.end():])
    before = re.search(r"'[^']*'\s*[!=]=\s*$", text[: match.start()])
    return bool(after or before)


def _validator_index(job: dict, step_id: str) -> int | None:
    at = [i for i, step in enumerate(job.get("steps") or []) if step.get("id") == step_id]
    return at[0] if len(at) == 1 else None


def _validator_structure(where: str, workflow: dict, job: dict, step_id: str) -> list[str]:
    """What every validation step needs: it runs, as written, in plain bash, first."""
    failures = []
    steps = job.get("steps") or []
    at = _validator_index(job, step_id)
    validator = steps[at]
    if "if" in validator or "continue-on-error" in validator:
        failures.append(f"{where}: {step_id} may be skipped or ignored")
    if "${{" in str(validator.get("run", "")) or "uses" in validator or "run" not in validator:
        failures.append(f"{where}: {step_id} must be a run step without expressions")
    if "shell" in validator:
        failures.append(f"{where}: {step_id} sets its own shell")
    for scope, holder in (("job", job), ("workflow", workflow)):
        run_defaults = ((holder.get("defaults") or {}).get("run") or {})
        if not isinstance(run_defaults, dict) or "shell" in run_defaults:
            failures.append(f"{where}: {scope} defaults.run.shell in a job with {step_id}")
    for scope, env in (("workflow", workflow.get("env")), ("job", job.get("env")),
                       ("step", validator.get("env"))):
        if env is not None and not isinstance(env, dict):
            failures.append(f"{where}: {scope} env is not a mapping in a job with {step_id}")
        elif any(SHELL_STARTUP.match(str(key)) for key in env or {}):
            failures.append(f"{where}: {scope} env sets a shell start-up variable")
    if any(set(step) - {"name", "uses", "with"} or not BEFORE_VALIDATOR.match(str(step.get("uses", "")))
           for step in steps[:at]):
        failures.append(f"{where}: a step other than a pinned checkout comes before {step_id}")
    if "continue-on-error" in job:
        failures.append(f"{where}: continue-on-error on a job behind {step_id}")
    return failures


def _excepted_step_failures(where: str, workflow: dict, job: dict, index) -> list[str]:
    """An env value an exception covers reaches a script that runs as written."""
    failures = []
    step = (job.get("steps") or [])[index] if index is not None else {}
    if "shell" in step:
        failures.append(f"{where}: a step an exception covers sets its own shell")
    for scope, holder in (("job", job), ("workflow", workflow)):
        run_defaults = (holder.get("defaults") or {}).get("run") or {}
        if not isinstance(run_defaults, dict) or "shell" in run_defaults:
            failures.append(f"{where}: {scope} defaults.run.shell beside an exception")
    for env in (workflow.get("env"), job.get("env"), step.get("env")):
        if any(SHELL_STARTUP.match(str(key)) for key in (env if isinstance(env, dict) else {})):
            failures.append(f"{where}: a shell start-up variable beside an exception")
    return failures


def _validator_failures(where: str, workflow: dict, job: dict) -> list[str]:
    steps = job.get("steps") or []
    at = _validator_index(job, VALIDATOR_ID)
    if at is None:
        return [f"{where}: matrix from another job's output without one {VALIDATOR_ID} step"]
    validator = steps[at]
    failures = _validator_structure(where, workflow, job, VALIDATOR_ID)
    at = [at]
    env = validator.get("env") or {}
    if sum(bool(WHOLE_LEG.fullmatch(str(value))) for value in env.values()) != 1:
        failures.append(f"{where}: {VALIDATOR_ID} must take the whole leg as one toJSON(matrix)")
    # The runner reads the step's other fields before its script runs.
    elsewhere = [v for v in env.values() if not WHOLE_LEG.fullmatch(str(v))] + [
        value for key, value in validator.items() if key not in {"env", "run"}
    ]
    if any(MATRIX_READ.search(text) for text in _raw(elsewhere)):
        failures.append(f"{where}: {VALIDATOR_ID} reads the matrix outside its whole-leg env value")
    for step in steps[: at[0]]:
        if any(MATRIX_READ.search(text) for text in _raw(step) + [str(step.get("if", ""))]):
            failures.append(f"{where}: a step reads the matrix before {VALIDATOR_ID}")
    for step in steps[at[0] + 1 :]:
        if STATUS_FUNCTION.search(str(step.get("if", ""))):
            failures.append(f"{where}: a step after {VALIDATOR_ID} runs when it fails")
    for key, value in job.items():
        if key not in {"steps", "strategy", "needs"} and any(
            MATRIX_READ.search(text) for text in _raw(value)
        ):
            failures.append(f"{where}: job-level {key} reads the matrix")
    return failures


def output_failures(
    name: str, workflow: dict, exceptions=None, validator_tests=None
) -> list[str]:
    """Rule 5: a privileged job reads job outputs only as a gate or a validated matrix."""
    exceptions = OUTPUT_EXCEPTIONS if exceptions is None else exceptions
    validator_tests = VALIDATOR_TESTS if validator_tests is None else validator_tests
    failures = []
    jobs = _jobs(workflow)
    for job_name, job in jobs.items():
        if not _holds_privilege(workflow, job):
            continue
        where = f"{name}:{job_name}"
        validated_matrix = False
        for kind, index, text, match in _output_reads(job):
            if match is None:
                failures.append(f"{where}: reads needs data other than needs.<job>.outputs.<name>")
                continue
            source = match.group(1) or match.group(2)
            output = match.group(3) or match.group(4)
            if kind == "if" and _gate(text, match):
                continue
            if kind == "matrix" and MATRIX_FROM_OUTPUT.fullmatch(text.strip()):
                validated_matrix = True
                continue
            if kind in {"run", "with"}:
                # No exception covers code or action inputs.
                failures.append(f"{where}: needs.{source}.outputs.{output} in {kind}: text")
                continue
            key = (name, job_name, _where(job, index), source, output)
            if (
                kind == "env"
                and key in exceptions
                and source in jobs
                and _holds_privilege(workflow, jobs[source])
            ):
                failures.extend(_excepted_step_failures(where, workflow, job, index))
                continue
            failures.append(f"{where}: uses needs.{source}.outputs.{output} without validation")
        if validated_matrix:
            failures.extend(_validator_failures(where, workflow, job))
            if (name, job_name, VALIDATOR_ID) not in validator_tests:
                failures.append(f"{where}: {VALIDATOR_ID} has no executing test in VALIDATOR_TESTS")
    return failures


def _input_reads(job: dict):
    """Yield (kind, step index, field text, expression) for each expression in a
    job that reads an input or takes the event payload or github context whole."""
    for kind, index, text in _places(job):
        for expression in _expressions(text, bare=kind == "if"):
            if INPUT_WORD.search(expression) or WHOLE_EVENT.search(expression):
                yield kind, index, text, expression


def _input_gate(expression: str) -> bool:
    """Every input in the expression is compared with a quoted literal, and
    nothing takes the event or github context whole."""
    if WHOLE_EVENT.search(expression):
        return False
    for found in INPUT_WORD.finditer(expression):
        prefix = re.search(r"github\s*\.\s*event\s*\.\s*$", expression[: found.start()])
        start = prefix.start() if prefix else found.start()
        match = INPUT_REF.match(expression, start)
        if not match or not _gate(expression, match):
            return False
    return True


def input_failures(name: str, workflow: dict, exceptions=None, validator_tests=None) -> list[str]:
    """Rule 5 for inputs: a privileged job reads them as a gate or behind validate-inputs."""
    exceptions = INPUT_EXCEPTIONS if exceptions is None else exceptions
    validator_tests = VALIDATOR_TESTS if validator_tests is None else validator_tests
    failures = []
    jobs = _jobs(workflow)
    privileged = {n for n, job in jobs.items() if _holds_privilege(workflow, job)}
    if privileged:
        for text in _raw(workflow.get("env") or {}):
            if any(INPUT_WORD.search(e) or WHOLE_EVENT.search(e) for e in _expressions(text)):
                failures.append(f"{name}: workflow env reads inputs beside a privileged job")
    for job_name in sorted(privileged):
        job = jobs[job_name]
        where = f"{name}:{job_name}"
        steps = job.get("steps") or []
        # Either validation step may check inputs; the first one present counts.
        found = {i: v for v in (INPUT_VALIDATOR_ID, VALIDATOR_ID)
                 if (i := _validator_index(job, v)) is not None}
        at = min(found) if found else None
        step_id = found.get(at, INPUT_VALIDATOR_ID)
        checked = {
            value.strip()
            for value in ((steps[at].get("env") or {}).values() if at is not None else [])
            if isinstance(value, str) and INPUT_ENV.fullmatch(value.strip())
        }
        validated = False
        if any(EVENT_FILE.search(text) for _, _, text in _places(job)) or any(
            EVENT_FILE.search(text) for text in _raw(workflow.get("env") or {})
        ):
            failures.append(f"{where}: reads the event payload file")
        for kind, index, text, expression in _input_reads(job):
            if kind == "if" and _input_gate(expression):
                continue
            plain = INPUT_ENV.fullmatch(text.strip()) if kind == "env" else None
            if plain and index is not None and at is not None and index >= at:
                validated = True
                if text.strip() not in checked:
                    failures.append(f"{where}: {text.strip()} is read but {step_id} does not take it")
                if index > at and STATUS_FUNCTION.search(str(steps[index].get("if", ""))):
                    failures.append(f"{where}: a step reading inputs runs when {step_id} fails")
                continue
            if plain and (name, job_name, _where(job, index), plain.group(1)) in exceptions:
                failures.extend(_excepted_step_failures(where, workflow, job, index))
                continue
            failures.append(f"{where}: reads inputs in {kind} without {INPUT_VALIDATOR_ID}")
        if step_id == INPUT_VALIDATOR_ID and at is not None and not validated:
            failures.append(f"{where}: {INPUT_VALIDATOR_ID} takes no input")
        if validated:
            failures.extend(_validator_structure(where, workflow, job, step_id))
            if (name, job_name, step_id) not in validator_tests:
                failures.append(f"{where}: {step_id} has no executing test in VALIDATOR_TESTS")
    return failures


def unprivileged_failures(name: str, workflow: dict) -> list[str]:
    """Rule 1: a moved workflow holds no privilege on any trigger."""
    failures = []
    privileged = _triggers(workflow) & PRIVILEGED_TRIGGERS
    if privileged:
        failures.append(f"{name}: privileged trigger {sorted(privileged)}")
    if "pull_request" not in _triggers(workflow):
        failures.append(f"{name}: does not run on pull_request")
    if SECRETS.search(_dump(workflow.get("env") or {})):
        failures.append(f"{name}: workflow env references secrets")
    if not _read_only(workflow.get("permissions")):
        failures.append(f"{name}: workflow permissions are not explicit and read-only")
    for job_name, job in _jobs(workflow).items():
        where = f"{name}:{job_name}"
        body = _dump(job)
        if job.get("runs-on") != PR_RUNNER:
            failures.append(f"{where}: runs-on is not the PR runner expression")
        if SECRETS.search(body):
            failures.append(f"{where}: references secrets")
        if job.get(PRIVILEGED_MARK) is True:
            failures.append(f"{where}: marked privileged")
        if "environment" in job:
            failures.append(f"{where}: uses an environment")
        if "uses" in job:
            failures.append(f"{where}: calls a reusable workflow")
        if "permissions" in job and not _read_only(job["permissions"]):
            failures.append(f"{where}: permissions beyond contents/actions read")
        for marker in PRIVATE_DATA_MARKERS:
            if marker in body:
                failures.append(f"{where}: reads private data ({marker})")
        for step in _deploy_steps(job):
            failures.append(f"{where}: deploys or publishes: {step}")
    return failures


def routing_failures(workflows: dict[str, dict], moved: frozenset[str]) -> list[str]:
    failures = []
    for name in sorted(moved - set(workflows)):
        failures.append(f"{name}: listed as moved but missing")
    for name, workflow in workflows.items():
        if name in moved:
            failures.extend(unprivileged_failures(name, workflow))
        else:
            if "MODELSPEC_PR_RUNNER" in _dump(workflow):
                failures.append(f"{name}: not a moved workflow but names MODELSPEC_PR_RUNNER")
            for job_name, job in _jobs(workflow).items():
                if job.get("runs-on") not in ALLOWED_LABELS:
                    failures.append(f"{name}:{job_name}: runs-on {job.get('runs-on')!r}")
        # Rule 3, across workflows.
        if "workflow_run" in _triggers(workflow):
            failures.append(f"{name}: workflow_run trigger")
        for job_name, job in _jobs(workflow).items():
            if _cross_run_download(job):
                failures.append(f"{name}:{job_name}: downloads artifacts from another run")
        failures.extend(cache_failures(name, workflow))
        failures.extend(output_failures(name, workflow))
        failures.extend(input_failures(name, workflow))
        failures.extend(marker_failures(name, workflow))
        failures.extend(deploy_credential_failures(name, workflow))
    return failures


def test_workflows_route_by_the_structural_rules() -> None:
    failures = routing_failures(_workflows(), MOVED_WORKFLOWS)
    assert not failures, "\n".join(failures)


# The guard itself.


def _wf(job: dict | None = None, **extra) -> dict:
    base = {
        "on": {"pull_request": {}, "push": {}},
        "permissions": {"contents": "read"},
        "jobs": {"j": job if job is not None else {"runs-on": PR_RUNNER, "steps": [{"run": "t"}]}},
    }
    base.update(extra)
    return base


def _lane_job(**extra) -> dict:
    return {"runs-on": PR_RUNNER, "steps": [{"run": "pytest -q"}], **extra}


def test_the_guard_accepts_an_unprivileged_moved_workflow() -> None:
    assert routing_failures({"m.yml": _wf()}, frozenset({"m.yml"})) == []


@pytest.mark.parametrize(
    "workflow",
    [
        _wf(_lane_job(env={"K": "${{ secrets.K }}"})),
        _wf(_lane_job(steps=[{"run": "x", "env": {"K": "${{ secrets.K }}"}}])),
        # A PR-gated secret is still a secret on push: the whole workflow stays.
        _wf(_lane_job(env={"K": "${{ github.event_name != 'pull_request' && secrets.K || '' }}"})),
        _wf(env={"K": "${{ secrets.K }}"}),
        _wf(_lane_job(environment="production")),
        _wf({"uses": "./.github/workflows/r.yml", "secrets": "inherit"}),
        _wf(_lane_job(permissions={"pull-requests": "write"})),
        _wf(_lane_job(permissions={"pull-requests": "read"})),
        _wf(_lane_job(permissions={"id-token": "write"})),
        _wf(permissions=None),
        _wf(permissions="read-all"),
        _wf(_lane_job(steps=[{"run": "npx wrangler deploy"}])),
        _wf(_lane_job(steps=[{"uses": "cloudflare/wrangler-action@x"}])),
        _wf(_lane_job(steps=[{"uses": "pypa/gh-action-pypi-publish@x"}])),
        _wf(_lane_job(steps=[{"run": "git clone https://github.com/turbobeest/modelspec-data"}])),
        _wf(on={"pull_request_target": {}}),
        _wf(on={"schedule": [{"cron": "0 0 * * *"}]}),
        _wf({"runs-on": "ubuntu-latest"}),  # a job left behind in a moved workflow
        _wf({"runs-on": "${{ vars.MODELSPEC_PR_RUNNER || 'ubuntu-latest' }}"}),  # no event gate
    ],
)
def test_the_guard_rejects_a_privileged_moved_workflow(workflow) -> None:
    assert routing_failures({"m.yml": workflow}, frozenset({"m.yml"}))


def test_a_privileged_job_anywhere_keeps_its_whole_workflow_on_github() -> None:
    workflow = _wf()
    workflow["jobs"]["deploy"] = {
        "runs-on": "ubuntu-latest",
        "if": "github.ref == 'refs/heads/main'",
        "env": {"K": "${{ secrets.K }}"},
        "steps": [{"run": "x"}],
    }
    assert routing_failures({"m.yml": workflow}, frozenset({"m.yml"}))


@pytest.mark.parametrize(
    "job",
    [
        {"runs-on": PR_RUNNER},
        {"runs-on": "self-hosted"},
        {"runs-on": "ubicloud-standard-4"},
        {"runs-on": "ubuntu-latest", "env": {"R": "${{ vars.MODELSPEC_PR_RUNNER }}"}},
    ],
)
def test_the_guard_rejects_the_variable_or_a_new_label_outside_moved_workflows(job) -> None:
    assert routing_failures({"o.yml": _wf(job)}, frozenset())


@pytest.mark.parametrize(
    "step",
    [
        {"uses": "actions/download-artifact@x", "with": {"run-id": "1"}},
        {"uses": "actions/download-artifact@x", "with": {"github-token": "${{ github.token }}"}},
        {"run": "gh run download 123 -n x"},
        {"run": "gh api repos/o/r/actions/artifacts/1/zip"},
        {"run": "gh api repos/o/r/actions/runs/${{ inputs.run_id }}/artifacts"},
        {
            "uses": "actions/github-script@x",
            "with": {"script": "github.rest.actions.downloadArtifact()"},
        },
    ],
)
def test_the_guard_rejects_every_cross_run_artifact_download(step) -> None:
    job = {"runs-on": "ubuntu-latest", "steps": [step]}
    assert routing_failures({"o.yml": _wf(job)}, frozenset())


def test_the_guard_rejects_a_workflow_run_trigger() -> None:
    workflow = _wf({"runs-on": "ubuntu-latest"}, on={"workflow_run": {"workflows": ["Test suite"]}})
    assert routing_failures({"o.yml": workflow}, frozenset())


_READ_SECRET = "${{ secrets.MODELSPEC_SNAPSHOT_KEY }}"
PRIVILEGES = [
    {"permissions": {"pull-requests": "write"}},
    {"permissions": {"issues": "write"}},
    {"env": {"K": "${{ secrets.K }}"}},
    # A PR-gated secret is still a secret on push and dispatch.
    {"env": {"K": "${{ github.event_name != 'pull_request' && secrets.K || '' }}"}},
    {"environment": "production"},
    {"steps": [{"run": "npx wrangler deploy"}]},
]
CACHE_STEPS = [
    {"uses": "actions/setup-python@x", "with": {"cache": "pip"}},
    {"uses": "actions/setup-node@x", "with": {"cache": "npm"}},
    {"uses": "actions/setup-node@x", "with": {"package-manager-cache": True}},
    {"uses": "astral-sh/setup-uv@x", "with": {"enable-cache": True}},
    {"uses": "astral-sh/setup-uv@x", "with": {"enable-cache": "${{ vars.X != 'true' }}"}},
    {"uses": "astral-sh/setup-uv@x"},  # `auto` caches on GitHub's runners
    {"uses": "actions/setup-go@x"},  # caches unless told not to
    {"uses": "actions/setup-python@x", "with": {"cache": "pip", "cache-dependency-path": "p"}},
    {"uses": "actions/cache@x", "with": {"path": "p", "key": "k"}},
    {"uses": "actions/cache/restore@x", "with": {"path": "p", "key": "k"}},
]


_PINS = {uses.split("@", 1)[0]: uses for uses in REVIEWED_ACTIONS}


def _pin(step: dict) -> dict:
    """Swap a placeholder `name@x` for the reviewed pin of that action, if any."""
    uses = step.get("uses", "")
    if uses.endswith("@x") and uses[:-2] in _PINS:
        return {**step, "uses": _PINS[uses[:-2]]}
    return step


def _job(*steps, **extra) -> dict:
    job = {"runs-on": "ubuntu-latest", **extra}
    job["steps"] = [_pin(step) for step in [*steps, *extra.get("steps", [])]]
    return job


def _other(**jobs) -> dict:
    return {"on": {"push": {}, "workflow_dispatch": {}}, "permissions": {"contents": "read"}, "jobs": jobs}


@pytest.mark.parametrize("privilege", PRIVILEGES)
@pytest.mark.parametrize("cache_step", CACHE_STEPS)
@pytest.mark.parametrize("moved", [frozenset(), frozenset({"m.yml"})])
def test_the_guard_rejects_a_privileged_job_restoring_a_cache(privilege, cache_step, moved) -> None:
    # On any trigger, whether or not any workflow is in the PR-runner lane.
    workflows = {"o.yml": _other(j=_job(cache_step, **privilege))}
    if moved:
        workflows["m.yml"] = _wf()
    assert routing_failures(workflows, moved)
    assert _restores_cache(_job(cache_step))
    assert any("restores a cache" in f for f in cache_failures("o.yml", workflows["o.yml"]))


@pytest.mark.parametrize(
    "step",
    [
        {"uses": "actions/setup-python@x", "with": {"python-version": "3.11"}},
        {"uses": "actions/setup-node@x", "with": {"node-version": "22"}},
        {"uses": "astral-sh/setup-uv@x", "with": {"enable-cache": False}},
        {"uses": "astral-sh/setup-uv@x", "with": {"enable-cache": "false"}},
        {"uses": "actions/setup-node@x", "with": {"cache": ""}},
        {"uses": "actions/setup-python@x", "with": {"cache": ""}},
    ],
)
def test_the_guard_accepts_a_privileged_job_without_a_cache(step) -> None:
    # A reviewed non-deploy secret: an unreviewed one needs the marker (MODEL-596).
    workflow = _other(j=_job(step, environment="production", env={"K": _READ_SECRET}))
    assert routing_failures({"o.yml": workflow}, frozenset()) == []


def test_the_guard_accepts_a_cache_in_an_unprivileged_job_beside_a_privileged_one() -> None:
    build = _job({"uses": "actions/setup-node@x", "with": {"cache": "npm"}})
    deploy = _job({"run": "x"}, needs="build", environment="production", **{"if": "needs.build.result == 'success'"})
    assert routing_failures({"o.yml": _other(build=build, deploy=deploy)}, frozenset()) == []


def test_the_guard_rejects_a_privileged_job_taking_artifacts_from_a_run_that_caches() -> None:
    # Any job in the run can upload an artifact, needs or not.
    lint = _job({"uses": "actions/setup-node@x", "with": {"cache": "npm"}})
    build = _job({"uses": "actions/upload-artifact@x", "with": {"name": "site"}})
    deploy = _job(
        {"uses": "actions/download-artifact@x", "with": {"name": "site"}},
        needs="build",
        environment="production",
    )
    workflow = _other(lint=lint, build=build, deploy=deploy)
    assert routing_failures({"o.yml": workflow}, frozenset())
    del workflow["jobs"]["lint"]
    assert routing_failures({"o.yml": workflow}, frozenset()) == []


@pytest.mark.parametrize("relay", [False, True])
@pytest.mark.parametrize(
    "read",
    [
        "${{{{ needs.{0}.outputs.v }}}}",
        "${{{{ needs['{0}'].outputs.v }}}}",
        "${{{{ toJSON(needs) }}}}",
        "${{{{ needs.{0}.outputs['v'] }}}}",
    ],
)
def test_the_guard_rejects_a_privileged_job_reading_needs_data_built_under_a_cache(relay, read) -> None:
    cached = _job({"uses": "actions/setup-python@x", "with": {"cache": "pip"}}, outputs={"v": "x"})
    jobs = {"build": cached}
    if relay:
        jobs["relay"] = _job({"run": "x"}, needs="build", outputs={"v": "${{ needs.build.outputs.v }}"})
    source = "relay" if relay else "build"
    jobs["deploy"] = _job(
        {"run": "echo " + read.format(source)},
        needs=source,
        env={"K": "${{ secrets.K }}"},
    )
    assert routing_failures({"o.yml": _other(**jobs)}, frozenset())


def test_the_guard_accepts_a_privileged_job_reading_only_a_result() -> None:
    build = _job({"uses": "actions/setup-python@x", "with": {"cache": "pip"}}, outputs={"v": "x"})
    alert = _job(
        {"run": "x", "if": "needs.build.result == 'failure'"},
        needs="build",
        permissions={"issues": "write"},
        **{PRIVILEGED_MARK: True},  # issues: write needs the marker (MODEL-596)
        **{"if": "${{ always() && needs.build.result != 'skipped' }}"},
    )
    assert routing_failures({"o.yml": _other(build=build, alert=alert)}, frozenset()) == []


@pytest.mark.parametrize(
    "step",
    [
        {"uses": "actions/setup-dotnet@x", "with": {"cache": True}},
        {"uses": "ruby/setup-ruby@x", "with": {"bundler-cache": True}},
        {"uses": "Swatinem/rust-cache@x"},
        {"uses": "some/tool@x", "with": {"cache-disabled": False}},
        {"uses": "some/tool@x", "with": {"cache-disabled": "${{ vars.X }}"}},
    ],
)
def test_the_guard_reads_cache_inputs_on_any_action(step) -> None:
    assert _restores_cache(_job(step))


def test_a_negated_cache_input_set_to_true_is_off() -> None:
    assert not _restores_cache(_job({"uses": "some/tool@x", "with": {"cache-disabled": True}}))


@pytest.mark.parametrize(
    "upstream",
    [
        _job({"uses": "./.github/actions/setup"}, outputs={"v": "x"}),
        _job({"uses": "gradle/actions/setup-gradle@x"}, outputs={"v": "x"}),
        # A reviewed action at a new pin is opaque until reviewed again.
        _job({"uses": "actions/setup-node@v9"}, outputs={"v": "x"}),
    ],
)
def test_the_guard_rejects_an_unreviewed_action_upstream_of_a_privileged_job(upstream) -> None:
    deploy = _job({"run": "echo ${{ needs.build.outputs.v }}"}, needs="build", environment="production")
    assert routing_failures({"o.yml": _other(build=upstream, deploy=deploy)}, frozenset())


def test_the_guard_ignores_unreviewed_actions_in_a_workflow_without_privilege() -> None:
    lint = _job({"uses": "Swatinem/rust-cache@x"})
    assert routing_failures({"o.yml": _other(lint=lint)}, frozenset()) == []


@pytest.mark.parametrize(
    "job",
    [
        _job({"uses": "./.github/actions/setup"}, environment="production"),
        _job({"uses": "someone/new-action@x"}, permissions={"contents": "write"}),
        {"uses": "./.github/workflows/r.yml", "secrets": "inherit"},
    ],
)
def test_the_guard_rejects_an_unreviewed_action_in_a_privileged_job(job) -> None:
    assert routing_failures({"o.yml": _other(j=job)}, frozenset())


# Rule 5 (MODEL-583): a privileged job reads job outputs only as a gate or a validated matrix.

_SECRET = {"env": {"K": "${{ secrets.K }}"}}
_COUNT = "${{ needs.plan.outputs.count }}"


def _validator(**extra) -> dict:
    return {
        "id": VALIDATOR_ID,
        "env": {"LEG": "${{ toJSON(matrix) }}"},
        "run": "python check.py",
        **extra,
    }


def _matrix_job(*steps, **extra) -> dict:
    return _job(
        *steps,
        needs="plan",
        strategy={"matrix": "${{ fromJSON(needs.plan.outputs.matrix) }}"},
        **{**_SECRET, **extra},
    )


def _plan_and(job: dict) -> dict:
    plan = _job({"run": "x"}, outputs={"matrix": "x", "count": "1"})
    return _other(plan=plan, use=job)


@pytest.mark.parametrize(
    "condition",
    [
        "needs.plan.outputs.count != '0'",
        "${{ needs.plan.outputs.count == '1' && github.ref == 'refs/heads/main' }}",
        "${{ !cancelled() && 'true' == needs['plan'].outputs['count'] }}",
    ],
)
def test_the_guard_accepts_a_privileged_job_gated_on_an_output(condition) -> None:
    job = _job({"run": "x", "if": condition}, needs="plan", env={"K": _READ_SECRET}, **{"if": condition})
    assert routing_failures({"o.yml": _plan_and(job)}, frozenset()) == []


def test_the_guard_accepts_a_matrix_behind_the_validation_step() -> None:
    job = _matrix_job(
        {"uses": "actions/checkout@x"},
        _validator(),
        {"run": "go", "env": {"S": "${{ matrix.signal }}"}},
    )
    registered = {("o.yml", "use", VALIDATOR_ID): ("tests/t.py", "test_v")}
    assert output_failures("o.yml", _plan_and(job), validator_tests=registered) == []
    assert cache_failures("o.yml", _plan_and(job)) == []
    # Unregistered, the validator has no test that runs its script.
    assert routing_failures({"o.yml": _plan_and(job)}, frozenset())


def test_every_registered_validator_test_exists() -> None:
    workflows = _workflows()
    for (name, job_name, step_id), (path, test) in VALIDATOR_TESTS.items():
        assert f"def {test}(" in (REPO_ROOT / path).read_text(encoding="utf-8"), (path, test)
        assert _validator_index(_jobs(workflows[name])[job_name], step_id) is not None, (name, job_name)


@pytest.mark.parametrize(
    "job",
    [
        _job({"run": "echo " + _COUNT}, needs="plan", **_SECRET),
        _job({"run": "x", "env": {"C": _COUNT}}, needs="plan", **_SECRET),
        _job({"run": "x", "with": {"c": _COUNT}}, needs="plan", **_SECRET),
        _job({"run": "x", "name": "n " + _COUNT}, needs="plan", **_SECRET),
        _job({"run": "x"}, needs="plan", outputs={"c": _COUNT}, **_SECRET),
        _job({"run": "x"}, needs="plan", env={"C": _COUNT, "K": "${{ secrets.K }}"}),
        _job({"run": "echo ${{ toJSON(needs) }}"}, needs="plan", **_SECRET),
        _job({"run": "echo ${{ NEEDS.plan.Outputs.count }}"}, needs="plan", **_SECRET),
        _job({"run": "echo " + _COUNT}, needs="plan", env={"K": "${{ Secrets.K }}"}),
        _job({"run": "echo ${{ format('}}') && needs.plan.outputs.c }}"}, needs="plan", **_SECRET),
        _job({"run": "echo ${{ needs[format('p{0}', 'n')].outputs.c }}"}, needs="plan", **_SECRET),
        # A condition that is not a comparison with a literal is not a gate.
        _job({"run": "x"}, needs="plan", **_SECRET, **{"if": "contains(needs.plan.outputs.c, '')"}),
        _job({"run": "x"}, needs="plan", **_SECRET, **{"if": "needs.plan.outputs.count"}),
        _job({"run": "x"}, needs="plan", permissions={"contents": "write"},
             **{"if": "needs.plan.outputs.count == needs.plan.outputs.matrix"}),
        # A matrix without the validation step, or around it.
        _matrix_job({"run": "go ${{ matrix.signal }}"}),
        _matrix_job({"run": "go ${{ matrix.signal }}"}, _validator()),
        _matrix_job({"run": "x", "if": "matrix.signal == 'a'"}, _validator()),
        _matrix_job(_validator(**{"if": "github.ref == 'refs/heads/main'"})),
        _matrix_job(_validator(**{"continue-on-error": True})),
        _matrix_job(_validator(run="python check.py '${{ matrix.signal }}'")),
        _matrix_job(_validator(env={"LEG": "${{ matrix.signal }}"})),
        _matrix_job(_validator(**{"working-directory": "${{ matrix.signal }}"})),
        _matrix_job(_validator(env={"LEG": "${{ toJSON(matrix) }}", "S": "${{ matrix.signal }}"})),
        _matrix_job(_validator(), {"run": "go", "if": "${{ always() }}"}),
        _matrix_job(_validator(), {"run": "go", "if": "failure()"}),
        _matrix_job(_validator(), {"run": "go", "if": "${{ !success() }}"}),
        _matrix_job({"run": "x ${{ MATRIX.signal }}"}, _validator()),
        _matrix_job(_validator(), _validator()),
        _matrix_job(_validator(env={"A": "${{ toJSON(matrix) }}", "B": "${{ toJSON(matrix) }}"})),
        _matrix_job(_validator(), env={"S": "${{ matrix.signal }}", "K": "${{ secrets.K }}"}),
        _matrix_job(_validator(), **{"continue-on-error": True}),
        _job(
            _validator(),
            needs="plan",
            strategy={"matrix": {"include": "${{ fromJSON(needs.plan.outputs.matrix) }}"}},
            **_SECRET,
        ),
    ],
)
def test_the_guard_rejects_a_privileged_job_using_an_output_unvalidated(job) -> None:
    assert routing_failures({"o.yml": _plan_and(job)}, frozenset())


def test_the_guard_ignores_outputs_read_by_an_unprivileged_job() -> None:
    job = _job({"run": "echo ${{ needs.plan.outputs.count }}"}, needs="plan")
    assert routing_failures({"o.yml": _plan_and(job)}, frozenset()) == []


def test_an_exception_never_covers_an_unprivileged_source() -> None:
    job = _job({"name": "s", "run": "echo \"$C\"", "env": {"C": _COUNT}}, needs="plan", **_SECRET)
    workflow = _plan_and(job)
    exception = {("o.yml", "use", "s", "plan", "count"): "reason"}
    assert output_failures("o.yml", workflow, exception)
    workflow["jobs"]["plan"].update(_SECRET)
    assert output_failures("o.yml", workflow, exception) == []
    assert output_failures("o.yml", workflow, {})


def test_every_output_exception_is_reasoned_used_and_privileged() -> None:
    workflows = _workflows()
    for (name, job_name, where, source, output), reason in OUTPUT_EXCEPTIONS.items():
        assert reason.strip(), (name, job_name)
        jobs = _jobs(workflows[name])
        assert _holds_privilege(workflows[name], jobs[source]), (name, source)
        reads = {
            (_where(jobs[job_name], index), m.group(1) or m.group(2), m.group(3) or m.group(4))
            for kind, index, _, m in _output_reads(jobs[job_name])
            if m and kind == "env"
        }
        assert (where, source, output) in reads, (name, job_name, where, source, output)


def test_release_breakdown_validates_its_matrix_inside_the_secret_job() -> None:
    workflow = _workflows()["release-breakdown.yml"]
    assert output_failures("release-breakdown.yml", workflow) == []
    draft = workflow["jobs"]["draft"]
    del draft["steps"][[s.get("id") for s in draft["steps"]].index(VALIDATOR_ID)]
    assert output_failures("release-breakdown.yml", workflow)


def test_every_input_exception_is_reasoned_and_used() -> None:
    workflows = _workflows()
    for (name, job_name, where, input_name), reason in INPUT_EXCEPTIONS.items():
        assert reason.strip(), (name, job_name)
        workflow = workflows[name]
        job = _jobs(workflow)[job_name]
        assert _holds_privilege(workflow, job), (name, job_name)
        used = {
            (_where(job, index), plain.group(1))
            for kind, index, text, _ in _input_reads(job)
            if kind == "env" and (plain := INPUT_ENV.fullmatch(text.strip()))
        }
        assert (where, input_name) in used, (name, job_name, where, input_name)
        assert input_failures(name, workflow, exceptions={})


# Rule 4 without a cache action (MODEL-584).

CACHE_API_STEPS = [
    {"run": "node restore.js", "env": {"T": "${{ env.ACTIONS_RUNTIME_TOKEN }}"}},
    {"run": 'curl -H "Authorization: Bearer $ACTIONS_RUNTIME_TOKEN" "$ACTIONS_CACHE_URL"'},
    {"run": "curl \"$ACTIONS_RESULTS_URL/twirp/github.actions.results.api.v1.CacheService/GetCacheEntryDownloadURL\""},
    {"run": "npx -y @actions/cache restore"},
    {"run": "docker buildx build --cache-from type=gha ."},
    {"run": "gh cache list"},
    {"run": "gh api repos/o/r/actions/caches"},
    {"uses": "actions/github-script@x", "with": {"script": "require('@actions/cache').restoreCache(['p'], 'k')"}},
    {"uses": "crazy-max/ghaction-github-runtime@x"},
    {"run": "make cache restore"},
]


@pytest.mark.parametrize("privilege", PRIVILEGES)
@pytest.mark.parametrize("step", CACHE_API_STEPS)
def test_the_guard_rejects_a_privileged_job_reaching_the_cache_service(privilege, step) -> None:
    job = _job(step, **privilege)
    assert _restores_cache(job)
    assert any("restores a cache" in f for f in cache_failures("o.yml", _other(j=job)))


@pytest.mark.parametrize("step", CACHE_API_STEPS[:4])
def test_the_guard_rejects_a_cache_service_call_upstream_of_a_privileged_reader(step) -> None:
    build = _job(step, outputs={"v": "x"})
    deploy = _job({"run": "x", "env": {"V": "${{ needs.build.outputs.v }}"}}, needs="build", environment="production")
    assert any("built under a cache" in f for f in cache_failures("o.yml", _other(build=build, deploy=deploy)))


def _tracked_files() -> list[Path]:
    try:
        out = subprocess.run(
            ["git", "-C", str(REPO_ROOT), "ls-files", "-z"], check=True, capture_output=True, text=True
        ).stdout
        return [REPO_ROOT / name for name in out.split("\0") if name]
    except (OSError, subprocess.CalledProcessError):
        skip = {".git", "node_modules", ".venv", "dist"}
        return [p for p in REPO_ROOT.rglob("*") if p.is_file() and not skip & set(p.parts)]


def test_no_tracked_file_reaches_the_cache_service() -> None:
    """A step that runs a script runs whatever the script calls."""
    found = []
    for path in _tracked_files():
        relative = path.relative_to(REPO_ROOT).as_posix()
        if relative.startswith(CACHE_SCAN_SKIP) or relative.endswith(".md"):
            continue
        if path.is_symlink() or not path.is_file():
            continue
        text = path.read_bytes().decode("utf-8", errors="replace")
        if CACHE_API.search(text):
            found.append(relative)
    assert not found, found


# Rule 6: a job that looks like a deploy is marked or reviewed (MODEL-584).


@pytest.mark.parametrize(
    "step",
    [
        {"run": "make deploy"},
        {"run": "npm run deploy"},
        {"run": "./scripts/deploy.sh"},
        {"run": "./tool publish"},
        {"run": "npx wrangler versions upload"},
        {"run": "twine upload dist/*"},
        {"run": "gh release create v1"},
        {"run": "git push origin HEAD:main"},
        {"run": "docker push ghcr.io/o/i"},
        {"run": "aws s3 sync site s3://b"},
        {"run": "rsync -a site/ host:/srv"},
        {"run": "kubectl rollout restart deploy/x"},
        {"uses": "someone/pages-deploy-action@x"},
        {"uses": "some/thing@x", "with": {"command": "pages deploy dist"}},
    ],
)
def test_the_guard_rejects_an_unmarked_deploy_like_job(step) -> None:
    workflow = _other(j=_job(step))
    assert marker_failures("o.yml", workflow)
    assert routing_failures({"o.yml": workflow}, frozenset())
    assert marker_failures("o.yml", workflow, {("o.yml", "j"): ("reviewed", 1)}) == []
    # A reviewed job that gains a second matching line fails again.
    workflow["jobs"]["j"]["steps"].append({"run": "make deploy"})
    assert marker_failures("o.yml", workflow, {("o.yml", "j"): ("reviewed", 1)})
    workflow["jobs"]["j"][PRIVILEGED_MARK] = True
    assert marker_failures("o.yml", workflow) == []


def test_a_marked_job_is_privileged() -> None:
    job = _job({"run": "./ship.sh"}, {"uses": "actions/setup-python@x", "with": {"cache": "pip"}})
    assert cache_failures("o.yml", _other(j=job)) == []
    job[PRIVILEGED_MARK] = True
    assert cache_failures("o.yml", _other(j=job))


MARKED = """
on: push
jobs:
  # privileged: a comment above a job is not inside it
  build:
    runs-on: ubuntu-latest
    steps:
      - run: make
  "deploy":
    # privileged: deploys
    runs-on: ubuntu-latest
    steps:
      - run: make deploy
  other: {runs-on: ubuntu-latest}
# privileged
"""


def test_only_a_marker_inside_a_job_block_counts() -> None:
    assert _marked_jobs(MARKED) == {"deploy"}
    assert _marked_jobs(MARKED.replace("    # privileged: deploys\n", "")) == set()
    assert _marked_jobs("jobs:\n  a:\n    # not privileged\n    runs-on: x\n") == set()


def test_every_not_deploying_entry_is_reasoned_used_and_unmarked() -> None:
    workflows = _workflows()
    for (name, job_name), (reason, count) in NOT_DEPLOYING.items():
        assert reason.strip(), (name, job_name)
        job = _jobs(workflows[name])[job_name]
        assert len(_deploy_like(job)) == count, (name, job_name, _deploy_like(job))
        assert PRIVILEGED_MARK not in job, (name, job_name)


def test_the_known_deploy_jobs_carry_the_marker() -> None:
    workflows = _workflows()
    for name, job_name in [
        ("deploy-sites.yml", "deploy"),
        ("rank-api.yml", "deploy"),
        ("rank-api.yml", "deploy-staging"),
        ("mcp.yml", "deploy"),
        ("release-pypi.yml", "publish"),
        ("publish-mcp-registry.yml", "publish"),
        ("coverage-slo.yml", "report"),
    ]:
        assert _jobs(workflows[name])[job_name].get(PRIVILEGED_MARK) is True, (name, job_name)


# Rule 5 for outputs in code, and for inputs (MODEL-592).


@pytest.mark.parametrize(
    "step",
    [
        {"run": "echo " + _COUNT},
        {"run": "echo ${{ needs['plan'].outputs['count'] }}"},
        {"uses": "some/action@x", "with": {"command": "go " + _COUNT}},
        {"uses": "actions/github-script@x", "with": {"script": "run(`" + _COUNT + "`)"}},
    ],
)
def test_no_exception_covers_an_output_in_run_or_with_text(step) -> None:
    workflow = _plan_and(_job(step, needs="plan", **_SECRET))
    workflow["jobs"]["plan"].update(_SECRET)
    exception = {("o.yml", "use", None, "plan", "count"): "reason"}
    assert any("text" in f for f in output_failures("o.yml", workflow, exception))


_DISPATCH = {"on": {"workflow_dispatch": {"inputs": {"n": {"default": "1"}}}}, "permissions": {"contents": "read"}}


def _dispatch(job: dict, **extra) -> dict:
    return {**_DISPATCH, "jobs": {"use": job}, **extra}


def _input_validator(**extra) -> dict:
    return {"id": INPUT_VALIDATOR_ID, "env": {"N": "${{ inputs.n }}"}, "run": "check", **extra}


_REGISTERED = {("o.yml", "use", INPUT_VALIDATOR_ID): ("tests/t.py", "test_v")}


@pytest.mark.parametrize(
    "job",
    [
        _job({"run": "x", "if": "inputs.n == '1'"}, **_SECRET, **{"if": "${{ github.event.inputs.n != '' }}"}),
        _job(_input_validator(), {"run": "go", "env": {"N": "${{ inputs.n }}"}}, **_SECRET),
        _job({"uses": "actions/checkout@x"}, _input_validator(), {"run": "go", "if": "always()"}, **_SECRET),
        # An unprivileged job may read inputs as it likes.
        _job({"run": "echo ${{ inputs.n }}"}, matrix={"x": "${{ fromJSON(inputs.n) }}"}),
    ],
)
def test_the_guard_accepts_inputs_gated_or_behind_the_validation_step(job) -> None:
    assert input_failures("o.yml", _dispatch(job), validator_tests=_REGISTERED) == []


@pytest.mark.parametrize(
    "job",
    [
        _job({"run": "go", "env": {"N": "${{ inputs.n }}"}}, **_SECRET),
        _job({"run": "go ${{ inputs.n }}"}, **_SECRET),
        _job({"run": "go ${{ github.event.inputs.n }}"}, **_SECRET),
        _job({"run": "go ${{ INPUTS['n'] }}"}, **_SECRET),
        _job({"run": "go ${{ toJSON(inputs) }}"}, **_SECRET),
        _job({"run": "go ${{ toJSON(github.event) }}"}, **_SECRET),
        _job({"run": "go ${{ github.event[format('{0}', 'inputs')].n }}"}, **_SECRET),
        _job({"run": "go ${{ toJSON(github) }}"}, **_SECRET),
        _job({"run": "go ${{ format('}}') }} ${{ inputs.n }}"}, **_SECRET),
        _job({"uses": "some/action@x", "with": {"n": "${{ inputs.n }}"}}, **_SECRET),
        _job({"run": "go", "env": {"N": "x-${{ inputs.n }}"}}, **_SECRET),
        _job({"run": "go", "working-directory": "${{ inputs.n }}"}, **_SECRET),
        _job({"run": "go"}, env={"N": "${{ inputs.n }}", "K": "${{ secrets.K }}"}),
        _job({"run": "go"}, **_SECRET, **{"runs-on": "${{ inputs.n }}"}),
        _job({"run": "go"}, **_SECRET, strategy={"matrix": "${{ fromJSON(inputs.n) }}"}),
        _job({"run": "go"}, **_SECRET, strategy={"matrix": {"x": "${{ fromJSON(inputs.n) }}"}}),
        _job({"run": "go"}, **_SECRET, **{"if": "inputs.n"}),
        _job({"run": "go"}, **_SECRET, **{"if": "contains(inputs.n, 'x')"}),
        # Behind the validation step, but not in the plain env form, or around it.
        _job(_input_validator(), {"run": "go ${{ inputs.n }}"}, **_SECRET),
        _job({"run": "go", "env": {"N": "${{ inputs.n }}"}}, _input_validator(), **_SECRET),
        _job(_input_validator(), {"run": "go", "if": "always()", "env": {"N": "${{ inputs.n }}"}}, **_SECRET),
        _job(_input_validator(), {"run": "go", "if": "${{ failure() }}", "env": {"N": "${{ inputs.n }}"}}, **_SECRET),
        _job(_input_validator(**{"if": "github.ref == 'refs/heads/main'"}), **_SECRET),
        _job(_input_validator(**{"continue-on-error": True}), **_SECRET),
        _job(_input_validator(run="check '${{ inputs.n }}'"), **_SECRET),
        _job(_input_validator(**{"shell": "sh"}), **_SECRET),
        _job(_input_validator(**{"shell": "python {0}"}), **_SECRET),
        _job(_input_validator(), defaults={"run": {"shell": "sh"}}, **_SECRET),
        _job(_input_validator(), env={"BASH_ENV": "./x", "K": "${{ secrets.K }}"}),
        _job(_input_validator(env={"N": "${{ inputs.n }}", "BASH_ENV": "./x"}), **_SECRET),
        _job({"run": "echo PATH=. >> $GITHUB_ENV"}, _input_validator(), **_SECRET),
        _job(_input_validator(), **_SECRET, **{"continue-on-error": True}),
        _job({"run": "go", "id": INPUT_VALIDATOR_ID}, **_SECRET),
        _job(_input_validator(), _input_validator(), **_SECRET),
    ],
)
def test_the_guard_rejects_inputs_reaching_a_privileged_job_unvalidated(job) -> None:
    assert input_failures("o.yml", _dispatch(job), validator_tests=_REGISTERED)
    assert routing_failures({"o.yml": _dispatch(job)}, frozenset())


def test_the_guard_rejects_inputs_in_workflow_env_or_shell_defaults() -> None:
    job = _job(_input_validator(), **_SECRET)
    assert input_failures("o.yml", _dispatch(job), validator_tests=_REGISTERED) == []
    for extra in ({"env": {"N": "${{ inputs.n }}"}}, {"defaults": {"run": {"shell": "sh"}}},
                  {"env": {"BASH_ENV": "./x"}}):
        assert input_failures("o.yml", _dispatch(job, **extra), validator_tests=_REGISTERED), extra
    # Unregistered, the validation step has no test that runs it.
    assert input_failures("o.yml", _dispatch(job))


def test_an_input_exception_covers_only_the_plain_env_form() -> None:
    exception = {("o.yml", "use", JOB_ENV, "n"): "reason"}
    plain = _job({"run": "go"}, env={"N": "${{ inputs.n }}", "K": "${{ secrets.K }}"})
    assert input_failures("o.yml", _dispatch(plain), exceptions=exception) == []
    for job in (_job({"run": "go ${{ inputs.n }}"}, **_SECRET),
                _job({"uses": "a/b@x", "with": {"n": "${{ inputs.n }}"}}, **_SECRET)):
        assert input_failures("o.yml", _dispatch(job), exceptions=exception)


@pytest.mark.parametrize(
    "extra",
    [
        {"shell": "sh"},
        {"shell": "bash"},
    ],
)
def test_the_guard_rejects_a_shell_override_on_the_matrix_validation_step(extra) -> None:
    job = _matrix_job({"uses": "actions/checkout@x"}, _validator(**extra))
    registered = {("o.yml", "use", VALIDATOR_ID): ("tests/t.py", "test_v")}
    assert output_failures("o.yml", _plan_and(job), validator_tests=registered)


@pytest.mark.parametrize(
    "job_extra, workflow_extra",
    [
        ({"defaults": {"run": {"shell": "sh"}}}, {}),
        ({}, {"defaults": {"run": {"shell": "sh"}}}),
        ({"env": {"BASH_ENV": "x", "K": "${{ secrets.K }}"}}, {}),
        ({}, {"env": {"SHELLOPTS": "x"}}),
    ],
)
def test_the_guard_rejects_shell_defaults_around_the_matrix_validation_step(job_extra, workflow_extra) -> None:
    job = _matrix_job(_validator(), **job_extra)
    registered = {("o.yml", "use", VALIDATOR_ID): ("tests/t.py", "test_v")}
    assert output_failures("o.yml", {**_plan_and(job), **workflow_extra}, validator_tests=registered)


def test_a_run_step_before_the_matrix_validation_step_fails() -> None:
    job = _matrix_job({"run": "echo PATH=. >> $GITHUB_PATH"}, _validator())
    registered = {("o.yml", "use", VALIDATOR_ID): ("tests/t.py", "test_v")}
    assert output_failures("o.yml", _plan_and(job), validator_tests=registered)


def test_expressions_are_read_past_quoted_braces() -> None:
    assert _expressions("a ${{ format('}}') }} b ${{ x }}") == [" format('}}') ", " x "]
    assert _expressions("a ${{ never closed") == [" never closed"]
    assert _expressions("inputs.n == 'x'", bare=True) == ["inputs.n == 'x'"]


@pytest.mark.parametrize(
    "job",
    [
        # The validation step checks one input; the step after it reads another.
        _job(_input_validator(), {"run": "go", "env": {"M": "${{ inputs.m }}"}}, **_SECRET),
        _job(_input_validator(), {"run": "go", "env": {"N": "${{ github.event.inputs.n }}"}}, **_SECRET),
        _job({"run": "go < \"$GITHUB_EVENT_PATH\""}, **_SECRET),
        _job({"run": "go", "env": {"E": "${{ github.event_path }}"}}, **_SECRET),
        _job({"run": "go ${{ github['event'][format('{0}puts', 'in')].n }}"}, **_SECRET),
        _job({"uses": "actions/github-script@x", "with": {"script": "x"}}, _input_validator(), **_SECRET),
        _job({"uses": "actions/setup-python@x"}, _input_validator(), **_SECRET),
        _job(_input_validator(), env={"PATH": "./bin", "K": "${{ secrets.K }}"}),
        _job(_input_validator(env={"N": "${{ inputs.n }}", "LD_PRELOAD": "x"}), **_SECRET),
    ],
)
def test_the_guard_rejects_unbound_or_indirect_input_reads(job) -> None:
    assert input_failures("o.yml", _dispatch(job), validator_tests=_REGISTERED)


def test_an_input_exception_covers_only_its_own_step() -> None:
    exception = {("o.yml", "use", "s", "n"): "reason"}
    job = _job({"name": "s", "run": "go", "env": {"N": "${{ inputs.n }}"}}, **_SECRET)
    assert input_failures("o.yml", _dispatch(job), exceptions=exception) == []
    for other in ({"name": "t"}, {"name": None}, {}):
        moved = _job({**job["steps"][0], **other} if other else
                     {k: v for k, v in job["steps"][0].items() if k != "name"}, **_SECRET)
        assert input_failures("o.yml", _dispatch(moved), exceptions=exception), other
    # The job's own env is a different place.
    assert input_failures("o.yml", _dispatch(_job({"run": "go"}, env={"N": "${{ inputs.n }}", **_SECRET["env"]})),
                          exceptions=exception)


@pytest.mark.parametrize(
    "job",
    [
        _job({"run": "go", "working-directory": _COUNT}, needs="plan", **_SECRET),
        _job({"run": "go", "name": _COUNT}, needs="plan", **_SECRET),
        {"uses": "./.github/workflows/r.yml", "needs": "plan", "with": {"c": _COUNT}, "secrets": "inherit"},
    ],
)
def test_an_output_exception_covers_only_env(job) -> None:
    workflow = _plan_and(job)
    workflow["jobs"]["plan"].update(_SECRET)
    exception = {("o.yml", "use", where, "plan", "count"): "reason" for where in (None, JOB_ENV, _COUNT)}
    assert output_failures("o.yml", workflow, exception)


def test_a_marked_job_never_runs_in_the_pr_runner_lane() -> None:
    workflow = _wf(_lane_job(**{PRIVILEGED_MARK: True}))
    assert routing_failures({"m.yml": workflow}, frozenset({"m.yml"}))


def test_the_event_file_named_in_workflow_env_counts() -> None:
    job = _job({"run": "go < \"$E\""}, **_SECRET)
    assert input_failures("o.yml", _dispatch(job, env={"E": "${{ github.event_path }}"}))


@pytest.mark.parametrize(
    "extra",
    [
        {"step": {"shell": "sh"}},
        {"job": {"defaults": {"run": {"shell": "sh"}}}},
        {"workflow": {"defaults": {"run": {"shell": "sh"}}}},
        {"step": {"env": {"C": _COUNT, "BASH_ENV": _COUNT}}},
        {"job": {"env": {"PATH": "x", "K": "${{ secrets.K }}"}}},
    ],
)
def test_an_excepted_read_runs_in_plain_bash(extra) -> None:
    step = {"name": "s", "run": "echo \"$C\"", "env": {"C": _COUNT}, **extra.get("step", {})}
    job = _job(step, needs="plan", **{**_SECRET, **extra.get("job", {})})
    workflow = {**_plan_and(job), **extra.get("workflow", {})}
    workflow["jobs"]["plan"].update(_SECRET)
    exception = {("o.yml", "use", "s", "plan", "count"): "reason"}
    assert output_failures("o.yml", workflow, exception)


@pytest.mark.parametrize(
    "value",
    [
        "${{ toJSON(github[format('{0}', 'event')]) }}",
        "${{ github[format('{0}', 'event')].inputs.n }}",
    ],
)
def test_a_computed_key_into_github_is_a_whole_read(value) -> None:
    job = _job({"run": "go", "env": {"E": value}}, **_SECRET)
    assert input_failures("o.yml", _dispatch(job))


@pytest.mark.parametrize("scope", ["job", "workflow"])
def test_cache_names_in_job_or_workflow_env_count(scope) -> None:
    env = {"U": "${{ env.ACTIONS_CACHE_URL }}"}
    job = _job({"run": "node c.js"}, env={**_SECRET["env"], **(env if scope == "job" else {})})
    workflow = _other(j=job)
    if scope == "workflow":
        workflow["env"] = env
    assert any("restores a cache" in f for f in cache_failures("o.yml", workflow))


# Exceptions name a unique step; deploy-scoped credentials need the marker (MODEL-596).


def _excepted(*steps) -> dict:
    workflow = _plan_and(_job(*steps, needs="plan", **_SECRET))
    workflow["jobs"]["plan"].update(_SECRET)
    return workflow


_EXCEPTED_STEP = {"name": "s", "run": "echo \"$C\"", "env": {"C": _COUNT}}


@pytest.mark.parametrize(
    "other",
    [
        {"name": "s", "run": "echo \"$C\"", "env": {"C": _COUNT}},  # a copy of the excepted step
        {"name": "s", "run": "go"},  # a step renamed to the excepted name
    ],
)
def test_an_output_exception_needs_a_unique_step_name(other) -> None:
    exception = {("o.yml", "use", "s", "plan", "count"): "reason"}
    assert output_failures("o.yml", _excepted(_EXCEPTED_STEP), exception) == []
    for steps in ((_EXCEPTED_STEP, other), (other, _EXCEPTED_STEP)):
        assert output_failures("o.yml", _excepted(*steps), exception), steps


def test_an_input_exception_needs_a_unique_step_name() -> None:
    exception = {("o.yml", "use", "s", "n"): "reason"}
    step = {"name": "s", "run": "go", "env": {"N": "${{ inputs.n }}"}}
    assert input_failures("o.yml", _dispatch(_job(step, **_SECRET)), exceptions=exception) == []
    for other in (step, {"name": "s", "run": "go"}):
        job = _job(step, other, **_SECRET)
        assert input_failures("o.yml", _dispatch(job), exceptions=exception), other


def test_a_renamed_excepted_step_loses_its_exception() -> None:
    exception = {("o.yml", "use", "s", "plan", "count"): "reason"}
    assert output_failures("o.yml", _excepted({**_EXCEPTED_STEP, "name": "t"}), exception)


def test_every_excepted_step_name_is_unique_in_its_job() -> None:
    workflows = _workflows()
    places = [(n, j, w) for n, j, w, _, _ in OUTPUT_EXCEPTIONS] + [
        (n, j, w) for n, j, w, _ in INPUT_EXCEPTIONS
    ]
    for name, job_name, where in places:
        if where == JOB_ENV:
            continue
        steps = _jobs(workflows[name])[job_name].get("steps") or []
        assert [s.get("name") for s in steps].count(where) == 1, (name, job_name, where)


_PLAIN_HTTP = (
    'curl -X PUT -H "Authorization: Bearer $T"'
    ' "https://api.example.invalid/accounts/$A/workers/scripts/x" --data-binary @w.js'
)


@pytest.mark.parametrize(
    "job",
    [
        _job({"run": _PLAIN_HTTP, "env": {"T": "${{ secrets.CLOUDFLARE_API_TOKEN }}"}}),
        _job({"run": _PLAIN_HTTP}, env={"T": "${{ secrets['CF_API_TOKEN'] }}"}),
        _job({"run": _PLAIN_HTTP, "env": {"T": "${{ secrets.PYPI_TOKEN }}"}}),
        # A name the guard has not reviewed deploys, whatever it is called.
        _job({"run": _PLAIN_HTTP, "env": {"T": "${{ secrets.PROD_TOKEN }}"}}),
        _job({"run": _PLAIN_HTTP, "env": {"S": "${{ toJSON(secrets) }}"}}),
        _job({"run": _PLAIN_HTTP, "env": {"T": "${{ secrets[format('{0}', 'K')] }}"}}),
        _job({"run": _PLAIN_HTTP, "env": {"T": "${{ Secrets . Wrangler_Key }}"}}),
        _job({"run": _PLAIN_HTTP}, permissions={"contents": "read", "id-token": "write"}),
        _job({"run": "curl -X POST -H \"Authorization: Bearer $T\" https://api.github.invalid/repos/o/r/releases",
              "env": {"T": "${{ github.token }}"}}, permissions={"contents": "write"}),
        _job({"run": _PLAIN_HTTP}, permissions={"pages": "write"}),
        _job({"run": _PLAIN_HTTP}, permissions={"packages": "write"}),
        _job({"run": _PLAIN_HTTP}, permissions={"deployments": "write"}),
        _job({"run": "curl -X POST -H \"Authorization: Bearer $T\" \"$GITHUB_API_URL/repos/o/r/actions/workflows/w.yml/dispatches\"",
              "env": {"T": "${{ github.token }}"}}, permissions={"contents": "read", "actions": "write"}),
        _job({"run": _PLAIN_HTTP}, permissions="write-all"),
        {"uses": "./.github/workflows/r.yml", "secrets": "inherit", "permissions": {"contents": "read"}},
        {"uses": "./.github/workflows/r.yml", "permissions": {"contents": "read"},
         "secrets": {"CLOUDFLARE_API_TOKEN": "${{ secrets.MODELSPEC_SMOKE_API_KEY }}"}},
    ],
)
def test_a_job_holding_a_deploy_credential_needs_the_marker(job) -> None:
    assert not _deploy_like(job)  # the deploy-word scan alone misses it
    workflow = _other(j=job)
    assert deploy_credential_failures("o.yml", workflow)
    assert routing_failures({"o.yml": workflow}, frozenset())
    # NOT_DEPLOYING cannot excuse a deploy credential, whatever the count.
    assert marker_failures("o.yml", workflow, {("o.yml", "j"): ("reviewed", 0)}) == []
    assert routing_failures({"o.yml": workflow}, frozenset())
    job[PRIVILEGED_MARK] = True
    assert deploy_credential_failures("o.yml", workflow) == []


def test_the_repository_default_permissions_count_as_a_deploy_credential() -> None:
    workflow = _other(j=_job({"run": _PLAIN_HTTP}))
    assert deploy_credential_failures("o.yml", workflow) == []
    del workflow["permissions"]
    assert deploy_credential_failures("o.yml", workflow)


def test_a_deploy_secret_in_workflow_env_reaches_every_job() -> None:
    workflow = _other(j=_job({"run": _PLAIN_HTTP}))
    workflow["env"] = {"T": "${{ secrets.CLOUDFLARE_API_TOKEN }}"}
    assert deploy_credential_failures("o.yml", workflow)


@pytest.mark.parametrize(
    "job",
    [
        _job({"run": _PLAIN_HTTP, "env": {"K": "${{ secrets.MODELSPEC_SNAPSHOT_KEY }}"}}),
        _job({"run": "echo the secrets are not read here"}),
        _job({"run": _PLAIN_HTTP}, permissions={"contents": "read", "id-token": "none", "checks": "read"}),
        _job({"run": _PLAIN_HTTP}, permissions="read-all"),
    ],
)
def test_reviewed_secrets_read_scopes_and_prose_are_not_deploy_credentials(job) -> None:
    assert deploy_credential_failures("o.yml", _other(j=job)) == []


def test_the_jobs_holding_a_repository_write_or_dispatch_token_carry_the_marker() -> None:
    workflows = _workflows()
    for name, job_name in [
        ("automerge.yml", "enable"),
        ("data-lag.yml", "lag"),
        ("release-breakdown.yml", "draft"),
        ("curation-gate.yml", "dispatch"),
        ("release-watch.yml", "dispatch"),
        ("release-signals-gate.yml", "pending"),
        ("accuracy-nightly.yml", "accuracy"),
        ("card-stats.yml", "coverage"),
        ("deploy-sites.yml", "smoke"),
        ("latency-probe.yml", "probe"),
        ("rank-api.yml", "deploy-alert"),
        ("release-watch.yml", "watch"),
        ("surface-lint-live.yml", "lint"),
        ("validate-cards.yml", "validate"),
        ("dco.yml", "dco"),
    ]:
        job = _jobs(workflows[name])[job_name]
        assert job.get(PRIVILEGED_MARK) is True, (name, job_name)
        del job[PRIVILEGED_MARK]
        assert deploy_credential_failures(name, workflows[name]), (name, job_name)


def test_no_reviewed_non_deploy_secret_has_a_deploy_name() -> None:
    for secret, reason in NON_DEPLOY_SECRETS.items():
        assert reason.strip() and secret == secret.upper(), secret
        assert not DEPLOY_SECRET.search(secret), secret


@pytest.mark.parametrize(
    "secret", ["MODELSPEC_DATA_DISPATCH_TOKEN", "DATA_DISPATCH_TOKEN", "WORKFLOW_TRIGGER_TOKEN"]
)
def test_a_dispatch_token_is_a_deploy_credential(secret) -> None:
    run = "gh workflow run w.yml --repo o/private --ref main"
    job = _job({"run": run, "env": {"GH_TOKEN": "${{ secrets.%s }}" % secret}})
    workflow = _other(j=job)
    assert secret not in NON_DEPLOY_SECRETS
    assert deploy_credential_failures("o.yml", workflow)
    assert routing_failures({"o.yml": workflow}, frozenset())
    job[PRIVILEGED_MARK] = True
    assert deploy_credential_failures("o.yml", workflow) == []
    assert _holds_privilege(workflow, job)


@pytest.mark.parametrize(
    "scope",
    ["issues", "pull-requests", "checks", "statuses", "discussions", "security-events",
     "attestations", "copilot-requests", "a-scope-github-adds-later"],
)
def test_a_repository_write_scope_on_the_built_in_token_needs_the_marker(scope) -> None:
    run = 'gh issue create --title t --body b'
    job = _job({"run": run, "env": {"GH_TOKEN": "${{ github.token }}"}},
               permissions={"contents": "read", scope: "write"})
    workflow = _other(j=job)
    assert deploy_credential_failures("o.yml", workflow)
    assert routing_failures({"o.yml": workflow}, frozenset())
    job["permissions"][scope] = "read"
    assert deploy_credential_failures("o.yml", workflow) == []
    job["permissions"][scope] = "write"
    job[PRIVILEGED_MARK] = True
    assert deploy_credential_failures("o.yml", workflow) == []


@pytest.mark.parametrize(
    "secret",
    ["ACCURACY_ALERT_TOKEN", "MODELSPEC_SIGNALS_READ_KEY", "MODELSPEC_SMOKE_API_KEY", "GITHUB_TOKEN"],
)
def test_secrets_that_write_or_spend_are_not_reviewed_as_non_deploying(secret) -> None:
    assert secret not in NON_DEPLOY_SECRETS
    job = _job({"run": "go", "env": {"K": "${{ secrets.%s }}" % secret}})
    assert deploy_credential_failures("o.yml", _other(j=job))
