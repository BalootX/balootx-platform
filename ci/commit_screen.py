"""Screen Git changes and live pull request text against the event's base policies."""

from collections import Counter
from contextlib import contextmanager
from hashlib import sha256
from io import BytesIO
from itertools import batched
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory
from urllib.parse import quote
from zipfile import BadZipFile, ZipFile

from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError, ValidationError


POLICY_PATH = "ci/commit-identities.json"
SCHEMA_PATH = "schemas/contracts/commit-identities-v1.schema.json"
CONTENT_POLICY_PATH = "ci/commit-content.json"
CONTENT_SCHEMA_PATH = "ci/commit-content.schema.json"
PR_WORKFLOW = ".github/workflows/commit-privacy-pr.yml"
CI_WORKFLOW = ".github/workflows/ci.yml"
ADMISSION_REPO = "BalootX/balootx-platform"
ADMISSION_ORIGIN = f"https://github.com/{ADMISSION_REPO}.git"
ADMISSION_BASE_REF = "refs/heads/main"
VERDICT_PATH = "ci/critical_review.py"
SHA = re.compile(r"[0-9a-f]{40}")
ZERO = "0" * 40
REPOSITORY = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
BLOB_MODES = {b"100644", b"100755", b"120000"}
DIFF_ENTRY = re.compile(rb":([0-7]{6}) ([0-7]{6}) ([a-f0-9]{40}) ([a-f0-9]{40}) [ADMT]")
HUNK = re.compile(rb"@@ -\d+(?:,(\d+))? \+\d+(?:,(\d+))? @@.*")
EMAIL = re.compile(r"[\w.!#$%&'*+/=?^_{|}~\[\]-]+@[\w-]+(?:\.[\w-]+)+")
IDENTITY_TRAILERS = {"co-authored-by": "Co-authored-by", "signed-off-by": "Signed-off-by"}
IDENTITY_KEYS = {"author", "co-author", "committer", "reviewer", "signer", "cc", "bcc", "to"}
COMMIT_FORMAT = (
    "%H%x00%an%x00%ae%x00%cn%x00%ce%x00%B%x00"
    "%(trailers:only,unfold,separator=%x0a,key_value_separator=%x3a%x20)"
)


class ScreenError(ValueError):
    """A diagnostic safe to print without commit contents."""


def git(*args):
    return subprocess.run(
        ["git", "--no-replace-objects", *args], check=True, capture_output=True, timeout=30
    ).stdout


def commit_sha(value):
    if not isinstance(value, str) or value == ZERO or not SHA.fullmatch(value):
        raise ScreenError("The event needs a full commit SHA.")
    return value


def new_branch_revisions(pushed, base, candidate):
    if len(pushed) >= 2048:
        raise ScreenError("The new branch push needs a complete commit list below the GitHub payload limit.")
    if len(pushed) != len(set(pushed)) or (pushed and candidate not in pushed):
        raise ScreenError("The new branch commit list needs unique IDs and must include the pushed head.")
    if git("rev-parse", "--is-shallow-repository").strip() != b"false":
        raise ScreenError("The new branch commit list requires complete Git history.")
    required = set(git("rev-list", f"{base}..{candidate}").decode("ascii").split())
    if required.difference(pushed):
        raise ScreenError("The new branch commit list must cover all commits outside the trusted base history.")
    if not pushed:
        return []
    try:
        listed = git("rev-list", "--no-walk=unsorted", *pushed).decode("ascii").split()
    except subprocess.CalledProcessError as exc:
        raise ScreenError("The new branch commit IDs must identify commit objects.") from exc
    if set(listed) != set(pushed):
        raise ScreenError("The new branch commit IDs must identify commit objects.")
    if git("rev-list", "--max-count=1", *pushed, f"^{candidate}"):
        raise ScreenError("The new branch commit list contains a commit outside the pushed head history.")
    return ["--no-walk=unsorted", *pushed]


def push_scope(event, candidate):
    ref = event.get("ref")
    repository = event.get("repository")
    default = repository.get("default_branch") if isinstance(repository, dict) else None
    if not isinstance(ref, str) or not ref.startswith("refs/heads/") or not isinstance(default, str) or not default:
        raise ScreenError("The push event needs a branch ref and a default branch.")
    default_ref = f"refs/heads/{default}"
    try:
        git("check-ref-format", ref)
        git("check-ref-format", default_ref)
    except subprocess.CalledProcessError as exc:
        raise ScreenError("The push event needs valid branch refs.") from exc

    before, after = event.get("before"), event.get("after")
    created, deleted, forced = (event.get(field) for field in ("created", "deleted", "forced"))
    if before != ZERO:
        commit_sha(before)
    if after != ZERO:
        commit_sha(after)
    if (any(type(flag) is not bool for flag in (created, deleted, forced))
            or created != (before == ZERO) or deleted != (after == ZERO) or (created and deleted)
            or ((created or deleted) and ref == default_ref)):
        raise ScreenError("The push event needs consistent branch creation and deletion metadata.")

    commits = event.get("commits")
    if not isinstance(commits, list) or not all(isinstance(row, dict) and "id" in row for row in commits):
        raise ScreenError("The push event needs a commit list containing commit IDs.")
    pushed = [commit_sha(row["id"]) for row in commits]
    head = event.get("head_commit")
    if "head_commit" not in event or (head is not None and (not isinstance(head, dict) or head.get("id") != after)):
        raise ScreenError("The push event needs consistent head commit metadata.")
    if deleted:
        if pushed or head is not None or forced:
            raise ScreenError("A branch deletion must have no pushed commits, head commit, or force flag.")
        return None, []
    if pushed and head is None:
        raise ScreenError("The push event needs consistent head commit metadata.")
    if after != candidate:
        raise ScreenError("The checkout must match the pushed head.")

    if ref == default_ref:
        # A push to the default branch uses its pre-push policy.
        base = commit_sha(before)
    else:
        base = commit_sha(git("rev-parse", "--verify", f"refs/remotes/origin/{default}^{{commit}}").decode().strip())

    if created:
        return base, new_branch_revisions(pushed, base, candidate)

    if git("rev-parse", "--is-shallow-repository").strip() != b"false":
        raise ScreenError("A branch update requires complete Git history.")
    try:
        old_kind = git("cat-file", "-t", before).strip()
    except subprocess.CalledProcessError:
        # Force pushes can leave the previous tip outside fetched refs.
        git("fetch", "--no-tags", "--no-recurse-submodules", "origin", before)
        old_kind = git("cat-file", "-t", before).strip()
    if old_kind != b"commit":
        raise ScreenError("The branch update's previous tip must be a commit object.")
    if not forced:
        try:
            git("merge-base", "--is-ancestor", before, candidate)
        except subprocess.CalledProcessError as exc:
            raise ScreenError("A non-forced branch update must be a fast-forward.") from exc

    update_range = f"{before}..{candidate}"
    actual = set(git("rev-list", update_range).decode("ascii").split())
    supplied = set(pushed)
    if len(supplied) != len(pushed) or not supplied <= actual:
        raise ScreenError("The branch update commit list needs unique IDs within the Git update range.")
    return base, [update_range]


def event_scope(event_name, event, candidate):
    """Return the policy commit and the git-log selection for this event."""
    candidate = commit_sha(candidate)
    parents = git("rev-list", "--parents", "-n", "1", "HEAD").decode("ascii").split()
    if not parents or parents[0] != candidate:
        raise ScreenError("The checkout must match the event commit.")

    if event_name == "pull_request":
        if git("rev-parse", "--is-shallow-repository").strip() != b"false":
            raise ScreenError("Pull request screening requires complete Git history.")
        pr = event["pull_request"]
        base, head = commit_sha(pr["base"]["sha"]), commit_sha(pr["head"]["sha"])
        if parents != [candidate, base, head]:
            raise ScreenError("The checkout must match both pull request merge parents.")
        return base, [f"{base}..{head}"]

    if event_name == "merge_group":
        group = event["merge_group"]
        base = commit_sha(group["base_sha"])
        if candidate != commit_sha(group["head_sha"]) or base == candidate:
            raise ScreenError("The checkout must match the merge group head and follow its base.")
        git("merge-base", "--is-ancestor", base, candidate)
        return base, [f"{base}..{candidate}"]

    if event_name == "push":
        return push_scope(event, candidate)
    raise ScreenError("The checkout must match a supported screening event.")


def load_base_json(base, policy_path, schema_path):
    policy = json.loads(git("show", f"{base}:{policy_path}"))
    schema = json.loads(git("show", f"{base}:{schema_path}"))
    Draft202012Validator.check_schema(schema)
    Draft202012Validator(schema).validate(policy)
    return policy


def load_policy(base):
    try:
        policy = load_base_json(base, POLICY_PATH, SCHEMA_PATH)
    except (ValueError, SchemaError, ValidationError, subprocess.SubprocessError) as exc:
        raise ScreenError(f"Commit {base} needs a valid base commit identity policy and schema.") from exc
    rows = policy["identities"]
    identities = {(row["name"], row["email"]): row["use"] for row in rows}
    if len(identities) != len(rows):
        raise ScreenError(f"Commit {base} needs unique commit identity pairs in its policy.")
    openers = policy["pullRequestOpenerIds"]
    if any(type(account_id) is not int for account_id in openers):
        raise ScreenError(f"Commit {base} needs integer pull request opener IDs in its policy.")
    return identities, set(openers)


def load_content_policy(base):
    try:
        policy = load_base_json(base, CONTENT_POLICY_PATH, CONTENT_SCHEMA_PATH)
        rules = {"path": [], "text": []}
        for row in policy["rules"]:
            rules[row["surface"]].append((row["class"], re.compile(row["pattern"], re.IGNORECASE)))
        return rules, set(policy["deniedBlobSha256"])
    except (ValueError, SchemaError, ValidationError, re.error, subprocess.SubprocessError) as exc:
        raise ScreenError("The trusted base needs a valid content screening policy and schema.") from exc


def changed_entries(*trees):
    # Work from Git objects to avoid the REST API's file and patch size limits.
    records = git("diff-tree", "--root", "-m", "-r", "--raw", "--no-renames", "--no-commit-id",
                  "--no-abbrev", "--ignore-submodules=none", "-z", *trees, "--")
    if records and not records.endswith(b"\0"):
        raise ScreenError("Git did not return a complete changed-path diff.")
    fields = records.split(b"\0")[:-1]
    if len(fields) % 2:
        raise ScreenError("Git did not return a complete changed-path diff.")
    for header, path in batched(fields, 2):
        record = DIFF_ENTRY.fullmatch(header)
        if not record or not path:
            raise ScreenError("Git did not return valid changed-path records.")
        old_mode, new_mode, old_blob, new_blob = record.groups()
        yield path.decode("utf-8"), old_mode, new_mode, old_blob.decode("ascii"), new_blob.decode("ascii")


def text_blob(blob):
    if blob.startswith((b"\xff\xfe", b"\xfe\xff")):
        try:
            return blob.decode("utf-16"), "utf-16"
        except UnicodeDecodeError:
            return None, None
    if b"\0" in blob:
        return None, None
    try:
        return blob.decode("utf-8"), "utf-8"
    except UnicodeDecodeError:
        return blob.decode("cp1252", errors="replace"), "cp1252"


@contextmanager
def read_blobs():
    with subprocess.Popen(["git", "--no-replace-objects", "cat-file", "--batch"],
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as process:
        def read(oid):
            process.stdin.write(oid.encode("ascii") + b"\n")
            process.stdin.flush()
            header = process.stdout.readline(128)
            match = re.fullmatch(rb"([a-f0-9]{40}) blob ([0-9]+)\n", header)
            if not match or match[1].decode("ascii") != oid:
                raise ScreenError("Git did not provide the expected blob.")
            size = int(match[2])
            blob = process.stdout.read(size)
            if len(blob) != size or process.stdout.read(1) != b"\n":
                raise ScreenError("Git did not provide a complete blob.")
            return blob

        try:
            yield read
            process.stdin.close()
            if process.wait(timeout=30) != 0:
                raise ScreenError("Git did not finish reading blobs.")
        finally:
            if process.poll() is None:
                process.kill()


def added_lines(patch):
    old = new = 0
    found_hunk = False
    lines = []
    for record in patch:
        if not record.endswith(b"\n"):
            raise ScreenError("Git did not return a complete text diff.")
        line = record[:-1]
        if line == b"\\ No newline at end of file":
            continue
        if old or new:
            marker = line[:1]
            if marker == b"+" and new:
                lines.append(line[1:])
                new -= 1
            elif marker == b"-" and old:
                old -= 1
            else:
                raise ScreenError("Git did not return a complete text diff hunk.")
        elif match := HUNK.fullmatch(line):
            if lines:
                yield b"\n".join(lines)
                lines.clear()
            found_hunk = True
            old, new = (1 if count is None else int(count) for count in match.groups())
        elif found_hunk or not line.startswith((b"diff --git ", b"index ", b"--- ", b"+++ ")):
            raise ScreenError("Git did not return valid text diff records.")
    if old or new or not found_hunk:
        raise ScreenError("Git did not return a complete text diff hunk.")
    if lines:
        yield b"\n".join(lines)


def added_content(text, encoding, old_mode, old_blob, new_blob):
    if old_mode in BLOB_MODES and old_blob == new_blob:
        return
    if old_mode in BLOB_MODES and encoding != "utf-16":
        with TemporaryDirectory(prefix="privacy-diff-") as scratch:
            patch = Path(scratch) / "patch"
            git("diff", "--text", "--no-ext-diff", "--no-textconv", "--no-color", "--unified=0",
                "--inter-hunk-context=0", "--diff-algorithm=histogram", f"--output={patch}", old_blob, new_blob, "--")
            with patch.open("rb") as stream:
                for lines in added_lines(stream):
                    yield lines.decode(encoding, errors="replace")
        return
    # Git splits hunks on byte newlines, so a UTF-16 blob needs a full decoded scan.
    yield text


def github_bytes(*args):
    return subprocess.run(["gh", "api", *args], check=True, capture_output=True, timeout=15).stdout


def github_pull_request(repo, number):
    return json.loads(github_bytes(f"repos/{repo}/pulls/{number}"))


def privacy_binding(repo, number, base_ref, base, head, title, body):
    # Bind the exact text used by the squash, without storing either field in the receipt.
    payload = json.dumps([repo.casefold(), number, base_ref, base, head, title, body],
                         ensure_ascii=False, separators=(",", ":"))
    return sha256(payload.encode("utf-8")).hexdigest()


def read_live_pr(event, *, repo=None):
    try:
        repository = repo if repo is not None else os.environ["GITHUB_REPOSITORY"]
        number = event["number"]
        if type(number) is not int or number < 1 or not REPOSITORY.fullmatch(repository):
            raise ValueError
        live = github_pull_request(repository, number)
        pr = event["pull_request"]
        if (type(live["number"]) is not int or live["number"] != number or live["state"] != "open"
                or live["head"]["sha"] != pr["head"]["sha"] or live["base"]["sha"] != pr["base"]["sha"]
                or live["base"]["ref"] != pr["base"]["ref"]
                or not isinstance(live["title"], str) or not live["title"].strip()
                or (live["body"] is not None and not isinstance(live["body"], str))):
            raise ValueError
        return live
    except (KeyError, TypeError, ValueError, OSError, subprocess.SubprocessError) as exc:
        raise ScreenError("GitHub did not return live pull request text for the checked head and base.") from exc


def live_pr_fields(event, *, repo=None):
    live = read_live_pr(event, repo=repo)
    return live["title"], live["body"]


def screen_content(base, commits, event_name, candidate, pr_fields):
    rules, denied_hashes = load_content_policy(base)
    hits = Counter()

    def check(surface, text):
        hits.update({name for name, matcher in rules[surface] if matcher.search(text)})

    entries = set()
    for commit, _, _, _, _, message, _ in commits:
        check("text", message)
        entries.update(changed_entries(commit))
    if event_name == "pull_request":
        # Include the merge preview relative to its base for the prospective squash tree.
        entries.update(changed_entries(base, candidate))
    if entries:
        with read_blobs() as read:
            for path, old_mode, new_mode, old_blob, new_blob in entries:
                check("path", path)
                check("text", path)
                if new_mode not in BLOB_MODES:
                    continue
                blob = read(new_blob)
                if denied_hashes and sha256(blob).hexdigest() in denied_hashes:
                    hits["blob-hash"] += 1
                text, encoding = text_blob(blob)
                if text is not None:
                    for added in added_content(text, encoding, old_mode, old_blob, new_blob):
                        check("text", added)
    for field in pr_fields:
        check("text", field or "")
    if hits:
        counts = ", ".join(f"{name}={count}" for name, count in sorted(hits.items()))
        raise ScreenError(f"Content screening refused changes. Match counts {counts}.")
    print(f"Screened {len(entries)} changed path records with zero content matches.")


def write_binding(event, base, fields):
    pr = event["pull_request"]
    head = commit_sha(pr["head"]["sha"])
    binding = privacy_binding(os.environ["GITHUB_REPOSITORY"], event["number"], pr["base"]["ref"], base, head, *fields)
    path = Path(os.environ["RUNNER_TEMP"]) / "privacy-binding.json"
    path.write_text(json.dumps({"binding": binding}), encoding="utf-8")


def screen(event_name, event, candidate, *, admission=False):
    trusted_pr = event_name == "pull_request_target"
    if trusted_pr:
        event_name = "pull_request"
    if admission and event_name != "pull_request":
        raise ScreenError("PR privacy admission requires a pull request event.")
    base, revisions = event_scope(event_name, event, candidate)
    if base is None:
        print("Screened 0 commits. The branch was deleted.")
        return
    identities, approved_openers = load_policy(base)
    if event_name == "pull_request":
        opener = event["pull_request"].get("user")
        if (not isinstance(opener, dict) or opener.get("type") != "Bot"
                or type(opener.get("id")) is not int or opener["id"] not in approved_openers):
            raise ScreenError("Open this pull request through an approved GitHub App.")
    allowed_addresses = {email for (_, email), use in identities.items() if use == "all"}
    trailer_identities = {f"{name} <{email}>": (email, use) for (name, email), use in identities.items()}
    fields = []
    if revisions:
        raw = git("log", "-z", "--encoding=UTF-8", f"--format=tformat:{COMMIT_FORMAT}", *revisions, "--")
        if raw:
            if not raw.endswith(b"\0"):
                raise ScreenError("Git did not return complete commit records.")
            fields = raw.decode("utf-8").split("\0")[:-1]
    if len(fields) % 7:
        raise ScreenError("Git did not return complete commit records.")
    commits = list(batched(fields, 7))
    failures = []
    for sha, author, author_email, committer, committer_email, message, trailers in commits:
        commit_sha(sha)
        for field, pair in (("author", (author, author_email)), ("committer", (committer, committer_email))):
            if identities.get(pair) != "all":
                failures.append(f"Commit {sha} {field}: use a listed identity permitted for this field.")
        message_addresses = Counter(EMAIL.findall(message))
        for index, trailer in enumerate(trailers.split("\n") if trailers else (), 1):
            key, separator, value = trailer.partition(": ")
            if not key or not separator:
                raise ScreenError(f"Commit {sha} has an invalid Git trailer record.")
            key = key.casefold()
            known = IDENTITY_TRAILERS.get(key)
            identifies_person = key.endswith("-by") or key in IDENTITY_KEYS
            carries_address = EMAIL.search(value) or all(char in value for char in "<@>")
            if not (identifies_person or carries_address):
                continue
            email, use = trailer_identities.get(value, (None, None))
            if use == "all":
                continue
            if use is not None and use == known and message_addresses[email] > 0:
                # Each matched trailer accounts for one occurrence in the raw message.
                message_addresses[email] -= 1
            else:
                field = known or f"trailer #{index}"
                failures.append(f"Commit {sha} {field}: use a listed identity permitted for this trailer.")
        if any(count > 0 and email not in allowed_addresses for email, count in message_addresses.items()):
            failures.append(f"Commit {sha} message: use listed no-reply addresses for attribution.")
    if failures:
        raise ScreenError("\n".join(failures))
    fields = live_pr_fields(event) if event_name == "pull_request" else ()
    screen_content(base, commits, event_name, candidate, fields)
    if (admission or trusted_pr) and live_pr_fields(event) != fields:
        raise ScreenError("The pull request text changed during privacy screening.")
    if admission or trusted_pr:
        write_binding(event, base, fields)
    print(f"Screened {len(commits)} commits using the policy at {base}.")


def verify_binding(repo, number, reviewed_head, run_id):
    """Verify the selected workflow and its receipt against the live PR before admission."""
    if not REPOSITORY.fullmatch(repo) or number < 1 or run_id < 1:
        raise ScreenError("Privacy verification needs a repository, PR number and trusted run ID.")
    endpoint = f"repos/{repo}"
    run_endpoint = f"{endpoint}/actions/runs/{run_id}"
    run = json.loads(github_bytes(run_endpoint))
    pr = github_pull_request(repo, number)
    base, head = commit_sha(pr["base"]["sha"]), commit_sha(pr["head"]["sha"])
    if head != commit_sha(reviewed_head):
        raise ScreenError("The live PR head differs from the reviewed head.")
    base_ref = pr["base"]["ref"]
    base_repo = pr["base"]["repo"]
    if base_repo["full_name"].casefold() != repo.casefold() or base_repo["default_branch"] != base_ref:
        raise ScreenError("The live PR must target the repository's protected default branch.")
    event, workflow = "pull_request_target", PR_WORKFLOW
    if workflow_tree(endpoint, base) == workflow_tree(endpoint, head):
        event, workflow = "pull_request", CI_WORKFLOW
    paths = {workflow, f"{workflow}@{base_ref}", f"{workflow}@refs/heads/{base_ref}"}
    # The Runs API identifies the PR head. The receipt binds the base used by the runner.
    if (run["id"] != run_id or run["event"] != event or run["path"] not in paths
            or run["status"] != "completed" or run["conclusion"] != "success" or run["head_sha"] != head
            or run["repository"]["full_name"].casefold() != repo.casefold()
            or type(run["run_attempt"]) is not int or run["run_attempt"] < 1):
        raise ScreenError("The Actions run is unavailable or does not match the trusted privacy workflow and PR head.")
    if event == "pull_request":
        jobs = json.loads(github_bytes(f"{run_endpoint}/attempts/{run['run_attempt']}/jobs?per_page=100"))
        gates = [job for job in jobs["jobs"] if job["name"] == "ci-gate"]
        if (len(jobs["jobs"]) != jobs["total_count"] or len(gates) != 1
                or gates[0]["status"] != "completed" or gates[0]["conclusion"] != "success"):
            raise ScreenError("The screened PR needs a successful ci-gate from the selected run attempt.")
    artifact_name = f"privacy-binding-{run['run_attempt']}"
    listing = json.loads(github_bytes(f"{run_endpoint}/artifacts?name={artifact_name}"))
    artifact, = listing["artifacts"]
    if (listing["total_count"] != 1 or artifact["name"] != artifact_name or artifact["expired"] is not False
            or type(artifact["id"]) is not int or artifact["id"] < 1 or artifact["size_in_bytes"] > 2048):
        raise ScreenError("The trusted privacy receipt is unavailable.")
    archive = github_bytes(f"{endpoint}/actions/artifacts/{artifact['id']}/zip")
    with ZipFile(BytesIO(archive)) as zipped:
        entry, = zipped.infolist()
        if entry.filename != "privacy-binding.json" or entry.file_size > 256:
            raise ScreenError("The trusted privacy receipt is invalid.")
        receipt = json.loads(zipped.read(entry))
    fields = live_pr_fields({"number": number, "pull_request": pr}, repo=repo)
    if receipt != {"binding": privacy_binding(repo, number, base_ref, base, head, *fields)}:
        raise ScreenError("The PR head, base or live text differs from the trusted privacy receipt.")
    rules = json.loads(github_bytes(f"{endpoint}/rules/branches/{quote(base_ref, safe='')}"))
    if not any(
        rule["type"] == "required_status_checks"
        and rule["parameters"]["strict_required_status_checks_policy"] is True
        and any(check["context"] == "ci-gate" for check in rule["parameters"]["required_status_checks"])
        for rule in rules
    ):
        raise ScreenError("A privacy-verified squash requires an up-to-date branch enforced by the ci-gate ruleset.")
    live = read_live_pr({"number": number, "pull_request": pr}, repo=repo)
    if (live["title"], live["body"]) != fields:
        raise ScreenError("The pull request text changed during privacy verification.")
    return live, fields


def workflow_tree(endpoint, ref):
    """Look up the workflow tree through the exact commit's Git objects."""
    for name in (".github", "workflows"):
        tree = json.loads(github_bytes(f"{endpoint}/git/trees/{ref}"))
        if tree["truncated"] is not False:
            raise ScreenError("GitHub did not return a complete workflow tree.")
        entries = [item for item in tree["tree"] if item["path"] == name and item["type"] == "tree"]
        if len(entries) != 1:
            raise ScreenError("GitHub could not identify a unique workflow tree.")
        ref = commit_sha(entries[0]["sha"])
    return ref


def admission_git(directory, *args):
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_TERMINAL_PROMPT="0")
    return subprocess.run(["git", "--no-replace-objects", "-C", str(directory), *args], env=env,
                          check=True, capture_output=True, timeout=30).stdout


@contextmanager
def protected_admission_source():
    """Resolve both programs from protected main before handing off to the App helper."""
    with TemporaryDirectory(prefix="privacy-admission-") as scratch:
        directory = Path(scratch)
        admission_git(directory, "init", "--quiet", "--bare", "--template=", "objects.git")
        objects = directory / "objects.git"
        admission_git(objects, "remote", "add", "origin", ADMISSION_ORIGIN)
        admission_git(objects, "fetch", "--quiet", "--no-tags", "--no-recurse-submodules", "--depth=1", "origin",
                      f"{ADMISSION_BASE_REF}:{ADMISSION_BASE_REF}")
        base = commit_sha(admission_git(objects, "rev-parse", ADMISSION_BASE_REF).decode("ascii").strip())
        evaluator = admission_git(objects, "show", f"{base}:ci/commit_screen.py")
        if Path(__file__).read_bytes() != evaluator:
            raise ScreenError("The admission program differs from protected main.")
        (directory / "commit_screen.py").write_bytes(evaluator)
        (directory / "critical_review.py").write_bytes(admission_git(objects, "show", f"{base}:{VERDICT_PATH}"))
        yield directory


def require_live_review(repo, number, pr, directory):
    """Apply the protected verdict policy to the exact merge preview before squash."""
    base, head = pr["base"]["sha"], pr["head"]["sha"]
    merge_ref = f"refs/pull/{number}/merge"
    objects = directory / "objects.git"

    def read_git(*args):
        try:
            return admission_git(objects, *args)
        except subprocess.SubprocessError as exc:
            if args[0] == "fetch" and SHA.fullmatch(args[-1]):
                raise ScreenError("The earlier reviewed commit is unavailable from the admission remote.") from exc
            raise

    try:
        protected_base = read_git("rev-parse", ADMISSION_BASE_REF).decode("ascii").strip()
        if pr["base"]["ref"] != ADMISSION_BASE_REF.removeprefix("refs/heads/") or base != protected_base:
            raise ScreenError("The PR base differs from the protected main snapshot. Prepare admission again.")
        evaluator = (directory / "critical_review.py").read_bytes()
        if evaluator != read_git("show", f"{protected_base}:{VERDICT_PATH}"):
            raise ScreenError("The verdict evaluator differs from protected main.")
        read_git("fetch", "--quiet", "--no-tags", "--no-recurse-submodules", "--depth=2", "origin", merge_ref)
        merge, first, second = read_git("rev-list", "--parents", "-n", "1", "FETCH_HEAD").decode("ascii").split()
        if (first, second) != (base, head):
            raise ValueError
        read_git("update-ref", "--no-deref", "HEAD", commit_sha(merge))
        scope = {"__name__": "base_critical_review"}
        exec(compile(evaluator, VERDICT_PATH, "exec"), scope)
        scope.update(git=read_git, github=lambda *args: json.loads(github_bytes(*args)))
        comments = None
        workflow_path = ".github/workflows"
        workflows_changed = read_git("rev-parse", f"{base}:{workflow_path}") != read_git("rev-parse", f"{head}:{workflow_path}")
        if workflows_changed:
            pages = scope["github"]("--paginate", "--slurp", f"repos/{repo}/issues/{number}/comments?per_page=100")
            if not pages or any(not isinstance(page, list) for page in pages):
                raise ValueError
            comments = [row for page in pages for row in page]
            ids = [row["id"] for row in comments]
            if ids != sorted(set(ids)):
                raise ValueError
            reviewer_ids, _, _ = scope["policy"](base)
            if scope["reviewed_sha"](reversed(comments), reviewer_ids, number, False) != head:
                raise ValueError
        scope["evaluate"]("pull_request", {"pull_request": pr}, repo, merge_ref, merge, comments=comments)
        return workflows_changed
    except ScreenError:
        raise
    except (KeyError, TypeError, ValueError, OSError, subprocess.SubprocessError) as exc:
        raise ScreenError("The protected verdict policy did not admit the current pull request.") from exc


def require_green_checks(repo, number):
    try:
        raw = subprocess.run(["gh", "pr", "checks", str(number), "-R", repo, "--required", "--json", "name,bucket"],
                             check=True, capture_output=True, timeout=15).stdout
        checks = json.loads(raw)
        gate = [check["bucket"] for check in checks if check["name"] == "ci-gate"]
        if gate == ["pass"] and all(check["bucket"] in {"pass", "skipping"} for check in checks):
            return
    except (KeyError, TypeError, ValueError, OSError, subprocess.SubprocessError) as exc:
        raise ScreenError("Could not verify the required pull request checks.") from exc
    raise ScreenError("The pull request needs green required checks, including ci-gate.")


def prepare_squash(repo, number, reviewed_head, run_id, directory):
    pr, (title, body) = verify_binding(repo, number, reviewed_head, run_id)
    require_green_checks(repo, number)
    workflows_changed = require_live_review(repo, number, pr, directory)
    live = read_live_pr({"number": number, "pull_request": pr}, repo=repo)
    if (live["title"], live["body"]) != (title, body):
        raise ScreenError("The pull request text changed before squash. Run privacy screening again.")
    if live["draft"] is not False or live["mergeable"] is not True:
        raise ScreenError("Squash requires a ready, mergeable pull request.")
    if live["auto_merge"] is not None:
        raise ScreenError("Disable the existing native auto-merge request before squash admission.")
    return {
        "squash": {"sha": reviewed_head, "commit_title": title, "commit_message": body or "", "merge_method": "squash"},
        "workflows_changed": workflows_changed,
    }


def merge_screened_pr(number, reviewed_head, run_id):
    if number < 1 or run_id < 1:
        raise ScreenError("Squash requires a positive pull request number and workflow run ID.")
    commit_sha(reviewed_head)
    if any(os.environ.get(name) for name in ("GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN")):
        raise ScreenError("Start squash admission without a GitHub token. The App helper supplies each phase's scope.")
    org, repo = ADMISSION_REPO.split("/")
    with protected_admission_source() as directory:
        helper = Path(os.environ.get("BALOOTX_APP_HELPER", ""))
        if not helper.is_absolute() or not helper.is_file():
            raise ScreenError("BALOOTX_APP_HELPER must identify the installed App helper by absolute path.")
        app = [sys.executable, "-I", str(helper), "--org", org, "--repo", repo, "--permissions"]
        read = subprocess.run(
            [*app, "actions=read,checks=read,contents=read,pull_requests=read", sys.executable, "-I",
             str(directory / "commit_screen.py"), "--prepare-squash", str(number), reviewed_head, str(run_id)],
            cwd=directory, capture_output=True, timeout=300,
        )
        if read.returncode != 0:
            # The read phase uses the already verified program, which reports only redacted errors.
            diagnostic = read.stderr.decode("utf-8", errors="replace").strip()
            raise ScreenError(diagnostic or "Read-only squash admission did not complete.")
        prepared = json.loads(read.stdout)
        payload = prepared["squash"]
        if (set(payload) != {"sha", "commit_title", "commit_message", "merge_method"}
                or payload["sha"] != reviewed_head or payload["merge_method"] != "squash"
                or not all(isinstance(payload[key], str) for key in ("commit_title", "commit_message"))
                or type(prepared["workflows_changed"]) is not bool):
            raise ScreenError("The protected admission program did not return the exact expected squash request.")
        permissions = "contents=write,workflows=write" if prepared["workflows_changed"] else "contents=write"
        return publish_squash(app, permissions, directory, number, payload)


def publish_squash(app, permissions, directory, number, payload):
    try:
        raw = subprocess.run(
            [*app, permissions, "gh", "api", "--hostname", "github.com", "--method", "PUT",
             f"repos/{ADMISSION_REPO}/pulls/{number}/merge", "--input", "-"],
            input=json.dumps(payload).encode("utf-8"), cwd=directory, check=True, capture_output=True, timeout=60,
        ).stdout
        result = json.loads(raw)
        if result["merged"] is True:
            return commit_sha(result["sha"])
    except (KeyError, TypeError, ValueError, OSError, subprocess.SubprocessError) as exc:
        raise ScreenError("GitHub did not confirm the expected-head squash. Read back the PR before another attempt.") from exc
    raise ScreenError("GitHub refused the expected-head squash.")


def list_armed_prs(repo):
    if not REPOSITORY.fullmatch(repo):
        raise ScreenError("Listing native auto-merge requests needs a repository.")
    pages = json.loads(github_bytes("--paginate", "--slurp", f"repos/{repo}/pulls?state=open&per_page=100"))
    if not pages or any(not isinstance(page, list) for page in pages):
        raise ScreenError("GitHub did not provide the open pull request list.")
    rows = [pr for page in pages for pr in page]
    numbers = [pr["number"] for pr in rows]
    if any(type(number) is not int or number < 1 for number in numbers) or len(numbers) != len(set(numbers)):
        raise ScreenError("GitHub returned invalid open pull request numbers.")
    return sorted(pr["number"] for pr in rows if pr["auto_merge"] is not None)


if __name__ == "__main__":
    try:
        if len(sys.argv) == 5 and sys.argv[1] == "--merge-pr":
            _, _, number, head, run = sys.argv
            squash = merge_screened_pr(int(number), head, int(run))
            print(f"Confirmed squash commit {squash}.")
        elif len(sys.argv) == 5 and sys.argv[1] == "--prepare-squash":
            _, _, number, head, run = sys.argv
            print(json.dumps(prepare_squash(ADMISSION_REPO, int(number), head, int(run), Path(__file__).resolve().parent)))
        elif len(sys.argv) == 3 and sys.argv[1] == "--list-armed-prs":
            print(json.dumps(list_armed_prs(sys.argv[2])))
        elif len(sys.argv) == 1:
            screen(os.environ["GITHUB_EVENT_NAME"], json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_bytes()),
                   os.environ["GITHUB_SHA"], admission=os.environ.get("PRIVACY_ADMISSION") == "1")
        else:
            raise ScreenError("Use --merge-pr or --list-armed-prs.")
    except ScreenError as exc:
        sys.exit(str(exc))
    except (BadZipFile, KeyError, TypeError, ValueError, OSError, subprocess.SubprocessError):
        sys.exit("Commit screening could not read or verify the event's Git objects or content.")
