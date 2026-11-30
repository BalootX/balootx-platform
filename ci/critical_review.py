"""Require an App-recorded review for critical paths and test coverage changes."""

import ast
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tomllib


POLICY_PATH = "ci/critical-paths.json"
SHA = r"[0-9a-f]{40}"
VERDICT = re.compile(rf"VERDICT: (GO|NO_GO) ({SHA})")
PYTEST_MODULE = re.compile(rb"tests/test_[a-zA-Z0-9_]+\.py")
FILE_STATUS = {"added", "removed", "modified", "renamed", "copied", "changed", "unchanged"}
QUEUE_ENTRY = """
query($owner: String!, $name: String!, $number: Int!) {
  repository(owner: $owner, name: $name) {
    pullRequest(number: $number) {
      headRefOid baseRefOid
      mergeQueueEntry { baseCommit { oid } headCommit { oid } }
    }
  }
}
"""


def git(*args):
    return subprocess.run(["git", *args], check=True, capture_output=True, timeout=10).stdout


def pull_request_merge(read_git, head):
    parents = read_git("rev-list", "--parents", "-n", "1", "HEAD").decode("ascii").split()
    if len(parents) != 3 or parents[2] != head:
        raise ValueError(
            "Expected a two-parent checkout with the event's PR head as the second parent. "
            "Update the PR branch to start a fresh CI run."
        )
    return parents[0], parents[1]


def github(*args):
    return json.loads(subprocess.run(["gh", "api", *args], check=True, capture_output=True, timeout=30).stdout)


def path_patterns(globs, name, commit):
    if not isinstance(globs, list) or not globs or any(
        not isinstance(pattern, str) or not re.fullmatch(r"[\w.*-]+(?:/[\w.*-]+)*", pattern, re.ASCII)
        or {".", ".."} & set(pattern.split("/")) for pattern in globs
    ):
        raise ValueError(f"Invalid critical-path globs in {name} at {commit}")
    return [
        re.compile(
            re.escape(pattern).replace(r"\*\*/", "(?:.*/)?").replace(r"\*\*", ".*").replace(r"\*", "[^/]*"),
            re.DOTALL,
        )
        for pattern in globs
    ]


def policy(commit):
    config = json.loads(git("cat-file", "blob", f"{commit}:{POLICY_PATH}"))
    if type(config["schemaVersion"]) is not int or config["schemaVersion"] != 1:
        raise ValueError(f"Unsupported critical-path schema version at {commit}")
    reviewer_ids, classes = config["reviewerAccountIds"], config["classes"]
    if not isinstance(reviewer_ids, list) or not reviewer_ids or any(
        type(account_id) is not int or account_id <= 0 for account_id in reviewer_ids
    ):
        raise ValueError(f"Invalid reviewerAccountIds at {commit}")
    if not isinstance(classes, dict) or not classes:
        raise ValueError(f"Missing critical-path classes at {commit}")
    if "" in classes:
        raise ValueError(f"Unnamed critical-path class at {commit}")
    critical = [pattern for name, globs in classes.items() for pattern in path_patterns(globs, name, commit)]
    if not any(".github/workflows/**" in globs for globs in classes.values()):
        raise ValueError(f"Missing critical workflow paths at {commit}")
    coverage = path_patterns(config["testCoveragePaths"], "testCoveragePaths", commit)
    return set(reviewer_ids), critical, coverage


def queue_pr_number(group, ref, candidate):
    branch = group["base_ref"].removeprefix("refs/heads/")
    pattern = rf"refs/heads/gh-readonly-queue/{re.escape(branch)}/pr-([1-9][0-9]*)-{SHA}"
    match = re.fullmatch(pattern, group["head_ref"])
    if match is None or group["head_ref"] != ref or group["head_sha"] != candidate:
        raise ValueError("Merge-group ref does not identify the event's PR, base and candidate")
    return int(match[1])


def queued_pr_identity(repo, number, base, candidate):
    owner, name = repo.split("/", 1)
    response = github(
        "graphql", "-f", f"query={QUEUE_ENTRY}", "-f", f"owner={owner}", "-f", f"name={name}",
        "-F", f"number={number}",
    )
    if response.get("errors"):
        raise ValueError(f"PR #{number} merge-queue identity is unavailable")
    pr = response["data"]["repository"]["pullRequest"]
    entry = pr["mergeQueueEntry"]
    if entry is None or entry["headCommit"]["oid"] != candidate or entry["baseCommit"]["oid"] != base:
        raise ValueError(f"PR #{number} no longer has the event's merge-queue entry")
    head, pr_base = pr["headRefOid"], pr["baseRefOid"]
    if not all(re.fullmatch(SHA, sha) for sha in (head, pr_base)):
        raise ValueError(f"PR #{number} has no full head or base SHA")
    return head, pr_base


def reviewed_sha(comments, reviewer_ids, number, coverage_changed):
    for comment in comments:
        author = comment["user"]
        if author is None or author["id"] not in reviewer_ids:
            continue
        lines = [line for line in (comment["body"] or "").splitlines() if line.lstrip().startswith("VERDICT:")]
        if not lines:
            continue
        match = VERDICT.fullmatch(lines[0])
        if len(lines) != 1 or match is None:
            raise ValueError(f"PR #{number} has a malformed VERDICT line in comment {comment['id']}")
        if match[1] != "GO":
            raise ValueError(f"PR #{number} has a NO_GO verdict on {match[2]}")
        return match[2]
    reason = " for changes affecting test coverage" if coverage_changed else ""
    raise ValueError(f"PR #{number} needs a VERDICT: GO from a configured reviewer{reason}")


def pr_snapshot(endpoint, number):
    pr = github(endpoint)
    head, base, count = pr["head"]["sha"], pr["base"]["sha"], pr["changed_files"]
    if (pr["number"] != number or pr["state"] != "open"
            or not all(re.fullmatch(SHA, sha) for sha in (head, base))
            or type(count) is not int or not 0 <= count <= 3000):
        raise ValueError(f"PR #{number} has no complete changed-file snapshot")
    return head, base, count


def critical_paths(repo, number, head, base, patterns, coverage_patterns):
    endpoint = f"repos/{repo}/pulls/{number}"
    snapshot = pr_snapshot(endpoint, number)
    if snapshot[:2] != (head, base):
        raise ValueError(f"PR #{number} no longer matches the event's head or base")
    pages = github("--paginate", "--slurp", f"{endpoint}/files?per_page=100")
    if not isinstance(pages, list) or not pages or any(not isinstance(page, list) for page in pages):
        raise ValueError(f"PR #{number} changed-file snapshot is unavailable")
    files = [item for page in pages for item in page]
    statuses = {item["filename"]: item["status"] for item in files}
    if snapshot[2] != len(files) or len(files) != len(statuses) or pr_snapshot(endpoint, number) != snapshot:
        raise ValueError(f"PR #{number} changed-file snapshot is incomplete or has moved")
    if any(status not in FILE_STATUS for status in statuses.values()):
        raise ValueError(f"PR #{number} has an invalid changed-file status")
    renames = [(item["previous_filename"], item["filename"]) for item in files if item["status"] == "renamed"]
    filenames = statuses.keys() | {old for old, _ in renames}
    for path in filenames:
        if not isinstance(path, str) or "\0" in path or {"", ".", ".."} & set(path.split("/")):
            raise ValueError(f"PR #{number} has an invalid changed-file path")
    critical = {
        path.encode("utf-8") for path in filenames if any(pattern.fullmatch(path) for pattern in patterns)
    }
    coverage = {path for path in filenames if any(pattern.fullmatch(path) for pattern in coverage_patterns)}
    if not coverage:
        return base, critical, False

    # The files API reports the PR's three-dot diff. Its comparison base can precede the base ref tip.
    comparison = github(f"repos/{repo}/compare/{base}...{head}?per_page=1")
    diff_base = comparison["merge_base_commit"]["sha"]
    if comparison["base_commit"]["sha"] != base or not re.fullmatch(SHA, diff_base):
        raise ValueError(f"PR #{number} has no exact base for test coverage comparison")
    coverage_renames = {path for pair in renames if coverage.intersection(pair) for path in pair}
    test_changes = {
        path.encode("utf-8"): "renamed" if path in coverage_renames else statuses[path]
        for path in coverage | coverage_renames
    }
    reduced = changed_test_coverage(number, diff_base, head, test_changes)
    return diff_base, critical | reduced, bool(reduced)


def critical_entries(commit, paths):
    try:
        kind = git("cat-file", "-t", commit)
    except subprocess.CalledProcessError:
        git("fetch", "--no-tags", "--no-recurse-submodules", "--depth=1", "origin", commit)
        kind = git("cat-file", "-t", commit)
    if kind.strip() != b"commit":
        raise ValueError(f"Review comparison needs a commit at {commit}")
    entries = {}
    for line in git("ls-tree", "-r", "-z", "--full-tree", commit).split(b"\0")[:-1]:
        identity, _, path = line.partition(b"\t")
        if path in paths:
            entries[path] = identity
    return entries


def adds_pytest_cases(before, after):
    if not after.startswith(before):
        return False
    try:
        old = ast.parse(before)
        new = ast.parse(after)
    except (SyntaxError, ValueError):
        return False
    if [ast.dump(node) for node in old.body] != [ast.dump(node) for node in new.body[:len(old.body)]]:
        return False
    names = {
        node.name for node in ast.walk(old)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
    }
    names.update(node.id for node in ast.walk(old) if isinstance(node, ast.Name))
    names.update(node.asname or node.name.split(".")[0] for node in ast.walk(old) if isinstance(node, ast.alias))
    additions = new.body[len(old.body):]
    for node in additions:
        # Allow only fresh declarations with no collection-time behavior and bodies made of ordinary assertions.
        if (not isinstance(node, ast.FunctionDef) or not node.name.startswith("test_") or node.name in names
                or node.decorator_list or node.returns or node.type_params or node.args.defaults
                or any(node.args.kw_defaults)
                or any(isinstance(item, ast.arg) and item.annotation for item in ast.walk(node.args))
                or any(not isinstance(item, ast.Assert) for item in node.body)
                or any(isinstance(item, (ast.Call, ast.NamedExpr, ast.Yield, ast.YieldFrom)) for item in ast.walk(node))):
            return False
        names.add(node.name)
    return bool(additions)


def same_test_settings(path, before, after):
    if path == b"pyproject.toml":
        def pytest_settings(blob):
            tool = tomllib.loads(blob.decode("utf-8")).get("tool", {})
            return tool.get("pytest")

        return pytest_settings(before) == pytest_settings(after)

    def package_settings(blob):
        fields = json.loads(blob)
        keys = ("type", "scripts", "config", "imports", "exports", "workspaces", "jest", "vitest", "playwright")
        return {key: fields.get(key) for key in keys}

    return package_settings(before) == package_settings(after)


def changed_test_coverage(number, base, head, test_changes):
    before, after = critical_entries(base, test_changes), critical_entries(head, test_changes)
    regular = b"100644 blob "
    expected_presence = {"added": (False, True), "removed": (True, False), "modified": (True, True)}
    reduced = set()
    for path, status in test_changes.items():
        old, new = before.get(path, b""), after.get(path, b"")
        if old == new or (status in expected_presence and (bool(old), bool(new)) != expected_presence[status]):
            raise ValueError(f"PR #{number} changed-file snapshot disagrees with the test coverage trees")

        if status in {"added", "modified"} and new.startswith(regular) and (not old or old.startswith(regular)):
            if PYTEST_MODULE.fullmatch(path):
                old_source = git("cat-file", "blob", old[len(regular):].decode("ascii")) if old else b""
                if adds_pytest_cases(old_source, git("cat-file", "blob", new[len(regular):].decode("ascii"))):
                    continue
            elif old and (path == b"pyproject.toml" or path.rsplit(b"/", 1)[-1] == b"package.json"):
                if same_test_settings(path, git("cat-file", "blob", old[len(regular):].decode("ascii")),
                                      git("cat-file", "blob", new[len(regular):].decode("ascii"))):
                    continue
        reduced.add(path)
    return reduced


def evaluate(event_name, event, repo, ref, candidate, *, comments=None, expected_pr=None, reviewer_input=None):
    if event_name == "pull_request":
        pr = event["pull_request"]
        number, base, head = pr["number"], pr["base"]["sha"], pr["head"]["sha"]
        checkout, policy_base = pull_request_merge(git, head)
        if checkout != candidate:
            raise ValueError("Expected the workflow's PR merge commit. Update the PR branch to start a fresh CI run.")
    elif event_name == "merge_group":
        group = event["merge_group"]
        base, head = group["base_sha"], None
        policy_base = base
        number = queue_pr_number(group, ref, candidate)
        if git("rev-list", "--parents", "-n", "1", "HEAD").decode("ascii").split() != [candidate, base]:
            raise ValueError("Checkout does not match the merge group commit and its base parent")
    else:
        raise ValueError(f"Unsupported review gate event {event_name}")
    if not all(re.fullmatch(SHA, sha) for sha in (candidate, base, policy_base)):
        raise ValueError("Missing full commit identity for critical-path comparison")
    if type(number) is not int or number <= 0:
        raise ValueError("Missing PR number")

    reviewer_ids, patterns, coverage_patterns = policy(policy_base)
    expected_base = base if event_name == "pull_request" else None
    if event_name == "merge_group":
        head, expected_base = queued_pr_identity(repo, number, base, candidate)
        if expected_pr is not None and (head, expected_base) != expected_pr:
            raise ValueError(f"PR #{number} no longer matches the discovered queue head or base")
    pr_base, critical_changes, coverage_changed = critical_paths(
        repo, number, head, expected_base, patterns, coverage_patterns,
    )
    if not critical_changes:
        return f"No critical paths changed (policy {policy_base[:12]})."

    if reviewer_input is not None:
        account_id, state = reviewer_input
        if type(account_id) is not int or account_id <= 0 or account_id in reviewer_ids or state != "success":
            raise ValueError(f"PR #{number} needs independent reviewer input on {head}")

    head_entries = critical_entries(head, critical_changes)
    missing = critical_changes.difference(head_entries)
    if missing:
        unresolved = missing.difference(critical_entries(pr_base, missing))
        if unresolved:
            raise ValueError(
                f"PR #{number} lists {len(unresolved)} critical changed paths absent from both the PR base and head"
            )

    if comments is None:
        pages = github("--paginate", "--slurp", f"repos/{repo}/issues/{number}/comments?per_page=100")
        comments = [comment for page in pages for comment in page]
    # GitHub lists issue comments in ascending ID order across pages.
    reviewed = reviewed_sha(reversed(comments), reviewer_ids, number, coverage_changed)
    reviewed_entries = head_entries if reviewed == head else critical_entries(reviewed, critical_changes)
    if head_entries != reviewed_entries:
        raise ValueError(f"PR #{number} has changed or missing critical paths relative to the GO on {reviewed}")
    return f"PR #{number} head {head} is covered by the GO on {reviewed}."


def check(event_name, event, repo, ref, candidate):
    print(evaluate(event_name, event, repo, ref, candidate))


if __name__ == "__main__":
    try:
        check(
            os.environ["GITHUB_EVENT_NAME"], json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_bytes()),
            os.environ["GITHUB_REPOSITORY"], os.environ["GITHUB_REF"], os.environ["GITHUB_SHA"],
        )
    except (KeyError, TypeError, ValueError, OSError, subprocess.SubprocessError) as exc:
        sys.exit(f"Critical review gate failed: {exc}")
