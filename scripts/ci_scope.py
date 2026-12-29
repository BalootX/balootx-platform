"""Select CI work and require exact job and shard coverage for that selection."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from scripts.run_heavy_pytest import HEAVY_SHARDS, validate_union
from scripts.run_isolated_pytest import fast_files, node_sharded_files, validate_shards

HISTORY = Path(".github/python-test-durations.json")
VERSIONS = ("3.12", "3.13")
MAX_MATRIX_JOBS = 256  # GitHub Actions limit per matrix.
# BalootX PR CI row in TEMPORARY-BUDGETS.md. The workflow setting controls rollback to the standing budget.
MAX_PR_HOSTED_SLOTS = 10
MAX_SCOPED_TEST_SECONDS = 600
# Preserve the previous assignments outside PRs. Order the heaviest independent PR jobs first.
HOSTED_SINGLE_JOB_SLOTS = {
    "foundry": 3,
    "sdks": 3,
    "native-build": 4,
    "remotion-image-parity": 4,
    "ffmpeg-packages": 3,
    "remotion-checks": 4,
    "media-inputs": 2,
    "python-windows": 1,
    "identity-postgres": 4,
    "docker-constraints": 2,
    "postgres-configuration": 4,
    "python-version-smoke": 4,
    "python-coverage": 3,
    "media-release-smoke": 1,
}
FULL = {
    "python-wheelhouse", "ffmpeg-packages", "native-build", "native-sanitizers", "python-fast-run",
    "python-backend-run", "python-heavy", "python-windows", "python-coverage", "media-inputs",
    "media-render", "media-release-smoke", "identity-postgres", "postgres-configuration",
}
SCOPED = {
    "sdks": "sdk", "foundry": "foundry", "remotion-checks": "remotion", "remotion-image-parity": "video_worker",
    "docker-constraints": "docker_constraints",
}
# These producers are full-suite jobs on protected events, while selected path
# owners can run them on an ordinary pull request without widening the profile.
PATH_SCOPED = {
    "identity-postgres": "identity_postgres",
    "postgres-configuration": "postgres_configuration",
    "native-build": "native",
    "native-sanitizers": "sanitizers",
    "media-render": "media_render",
}
MEDIA_SCOPED = {
    "python-wheelhouse": "media_render",
    "ffmpeg-packages": "media_render",
    "media-inputs": "media_render",
    "media-release-smoke": "media_render",
}
DOCKER_CONSTRAINT_INPUTS = {
    "Dockerfile", ".dockerignore", "Dockerfile.dockerignore", "pyproject.toml", "requirements-docker.txt",
    ".github/workflows/ci.yml", "scripts/ci_scope.py",
}
SAFE_DELETION_PREFIXES = (
    "src/baloot_platform/service/foundry_dashboard/src/",
    "src/baloot_platform/service/foundry_dashboard/dist/",
    "src/baloot_platform/service/foundry_dashboard/e2e/",
    "src/baloot_platform/service/static/foundry/",
)
SAFE_DELETION_FILES = {
    "generated/localization-usage-ortools-v4.json",
    "generated/localization-usage-v1.json",
    "src/baloot_platform/resources/generated/localization-usage-ortools-v4.json",
    "src/baloot_platform/resources/generated/localization-usage-v1.json",
}
DEPENDENCY_INPUTS = {
    "pyproject.toml",
    "requirements-docker.txt",
    "src/baloot_platform/service/foundry_dashboard/package.json",
    "src/baloot_platform/service/foundry_dashboard/package-lock.json",
    "src/baloot_platform/video/remotion/package.json",
    "src/baloot_platform/video/remotion/package-lock.json",
    "sdk/typescript/package.json",
    "sdk/typescript/package-lock.json",
    "sdk/go/go.mod",
    "sdk/go/go.sum",
}
PYTHON_DEPENDENCY_INPUTS = {"pyproject.toml", "requirements-docker.txt"}
FOUNDRY_DEPENDENCY_INPUTS = {
    "src/baloot_platform/service/foundry_dashboard/package.json",
    "src/baloot_platform/service/foundry_dashboard/package-lock.json",
}
REMOTION_DEPENDENCY_INPUTS = {
    "src/baloot_platform/video/remotion/package.json",
    "src/baloot_platform/video/remotion/package-lock.json",
}
SAFETY_TESTS = {
    "tests/test_observer_information_projection.py",
    "tests/test_research_v4_observer_safety.py",
    "tests/test_package_resources.py",
    "tests/test_openapi_drift.py",
}
AUTHORITY_PATHS = (
    "src/baloot_platform/core/",
    "src/baloot_platform/service/api.py",
    "src/baloot_platform/service/authorization.py",
    "src/baloot_platform/service/routes/auth.py",
    "src/baloot_platform/service/routes/security.py",
    "src/baloot_platform/service/routes/configuration.py",
    "migrations/",
    "src/baloot_platform/identity/",
    "src/baloot_platform/security/",
    "src/baloot_platform/configuration/",
    "src/baloot_platform/config.py",
    "src/baloot_platform/storage/",
)
NATIVE_PATHS = ("native/", "src/baloot_platform/native/")
VIDEO_PATHS = ("src/baloot_platform/video/", "configs/video/")
REMOTION_MEDIA_PATHS = (
    "src/baloot_platform/video/remotion/scripts/",
    "src/baloot_platform/video/remotion/src/",
    "src/baloot_platform/video/render_bundle.py",
    "src/baloot_platform/video/remotion_renderer.py",
)
FOUNDRY = "src/baloot_platform/service/foundry_dashboard/src/"
FOUNDRY_E2E = "src/baloot_platform/service/foundry_dashboard/e2e/"
FOUNDRY_BUILD = (
    "src/baloot_platform/service/foundry_dashboard/dist/",
    "src/baloot_platform/service/static/foundry/",
)
FOUNDRY_LOCALIZATION_MANIFESTS = {
    "generated/localization-usage-ortools-v4.json",
    "generated/localization-usage-v1.json",
    "src/baloot_platform/resources/generated/localization-usage-ortools-v4.json",
    "src/baloot_platform/resources/generated/localization-usage-v1.json",
}
FOUNDRY_DOCUMENTS = {"DESIGN.md", "docs/UI_VERIFICATION.md"}
FOUNDRY_TESTS = {
    "tests/test_configuration_draft_governance.py",
    "tests/test_foundry_dashboard.py",
}
SCOPED_PYTHON_SCRIPTS = {"scripts/pick_nightly_candidates.py"}
SCOPED_PYTHON_FIXTURE_PREFIXES = ("tests/fixtures/publishing/",)
FOUNDRY_PYTHON_PATHS = {"src/baloot_platform/service/foundry_copy.py"}
VIDEO_TESTS = {
    "tests/test_media_render_artifact.py",
    "tests/test_render_bundle.py",
    "tests/test_video_motion_release.py",
}
SDK_BUILD_INPUTS = {"sdk/go/go.mod", "sdk/go/go.sum", "sdk/typescript/tsconfig.json"}
CI_TESTS = {
    "tests/test_heavy_pytest.py", "tests/test_isolated_pytest.py",
    "tests/test_repository_structure.py", "tests/test_media_render_artifact.py",
    "tests/test_remotion_image_parity.py",
    "tests/test_combined_finalist_policy_pilot.py", "tests/test_local_cpu_launcher.py",
    "tests/test_v18_hitl_governance.py", "tests/test_v20_asan_verifier_portability.py", "tests/test_verifier_preflight.py",
    "tests/test_v8_identity_sakka.py",
}
NATIVE_TESTS = {"tests/test_config_plugins_ml_native.py", "tests/test_v20_state_of_art_closure.py", "tests/test_exact_search.py"} | {
    f"tests/{path.name}" for path in (ROOT / "tests").glob("test_native_*.py")
}
RUNTIME_DEPENDENT_TESTS = NATIVE_TESTS | {
    "tests/test_audio_postprocess.py", "tests/test_media_validation_seek.py",
    "tests/test_nightly_candidates.py", "tests/test_release_media.py",
    "tests/test_render_bundle.py", "tests/test_v18_hitl_governance.py",
    "tests/test_video_motion_release.py", "tests/test_localization_usage_manifest.py",
    "tests/test_remotion_renderer.py", "tests/test_storage_service_studio.py",
}


def git(*args: str) -> bytes:
    return subprocess.run(["git", *args], cwd=ROOT, check=True, capture_output=True, timeout=10).stdout


def pull_request_merge(read_git, head: str) -> tuple[str, str]:
    parents = read_git("rev-list", "--parents", "-n", "1", "HEAD").decode("ascii").split()
    if len(parents) != 3 or parents[2] != head:
        raise ValueError(
            "Expected a two-parent checkout with the event's PR head as the second parent. "
            "Update the PR branch to start a fresh CI run."
        )
    return parents[0], parents[1]


def changed_paths(base: str, head: str) -> set[str]:
    """Read the exact PR merge delta, including both sides of renames."""
    if not all(re.fullmatch(r"[0-9a-f]{40}", sha) for sha in (base, head)):
        raise ValueError("PR event commit identity is missing")
    checkout, merge_base = pull_request_merge(git, head)
    if merge_base != base:
        raise ValueError("checkout does not match both PR event parents")
    fields = git("diff", "--raw", "-z", "--no-renames", "--no-ext-diff", base, checkout, "--").split(b"\0")
    if fields[-1] != b"" or (len(fields) - 1) % 2:
        raise ValueError("malformed PR diff")
    paths = set()
    for header, path in zip(fields[:-1:2], fields[1:-1:2], strict=True):
        old_mode, new_mode, _, _, status = header.split()
        decoded_path = path.decode("ascii") if re.fullmatch(rb"[a-zA-Z0-9_./-]+", path) else None
        added_or_modified = (new_mode == b"100644" and (old_mode, status) in {
            (b":000000", b"A"), (b":100644", b"M"),
        })
        safe_deletion = (
            old_mode == b":100644" and new_mode == b"000000" and status == b"D"
            and decoded_path is not None
            and (decoded_path in SAFE_DELETION_FILES
                 or any(decoded_path.startswith(prefix) for prefix in SAFE_DELETION_PREFIXES))
        )
        if decoded_path is None or not (added_or_modified or safe_deletion):
            raise ValueError("PR diff includes a removal, mode change or unsupported path")
        paths.add(decoded_path)
    return paths


def has_repository_reference(documents: set[str], changed_tests: set[str]) -> bool:
    # Search basenames as well as literal and Path-style references.
    names = {Path(path).name for path in documents} | {Path(path).stem for path in changed_tests}
    for path in documents:
        parts = Path(path).parts
        names.add(path)
        for quote in ('"', "'"):
            joined = " / ".join(f"{quote}{part}{quote}" for part in parts)
            names.update({joined, f"Path({joined})"})
    if not names:
        return False
    args = [arg for name in sorted(names) for arg in ("-e", name)]
    excluded = [f":(exclude,literal){path}" for path in sorted(changed_tests)]
    try:
        git("grep", "--cached", "--quiet", "--text", "--fixed-strings", "--word-regexp",
            *args, "--", "tests", "src", "configs", *excluded)
    except subprocess.CalledProcessError as exc:
        if exc.returncode != 1 or exc.stderr:
            raise
        return False
    return True


def _python_affected_tests(paths: set[str]) -> set[str] | None:
    changed_tests = {path for path in paths if re.fullmatch(r"tests/test_[a-zA-Z0-9_]+\.py", path)}
    source = {
        path for path in paths
        if path.startswith("src/") and path.endswith(".py") and path not in FOUNDRY_PYTHON_PATHS
    }
    names = set()
    for path in source:
        source_path = Path(path)
        stem = source_path.stem
        parent = source_path.parent.name
        names.update({f"test_{stem}", f"test_{parent}"})
        if path.startswith(VIDEO_PATHS):
            names.add("test_render_bundle")
        if path.startswith(NATIVE_PATHS):
            names.update(Path(test).stem for test in NATIVE_TESTS)
    inventory = {
        path.relative_to(ROOT).as_posix()
        for path in ROOT.glob("tests/test_*.py")
    }
    mapped = {
        path for path in inventory
        if Path(path).stem in names or any(
            Path(path).stem.startswith(f"{name}_") for name in names
        )
    }
    if source and not mapped:
        # A newly-added source module and its newly-added focused test are both
        # present in the PR checkout. Keep local simulations fail-closed when
        # the base checkout cannot see that test yet.
        mapped = {
            path for path in changed_tests
            if any(Path(path).stem.startswith(f"{name}_") for name in names)
        }
    if source and not mapped:
        return None
    return changed_tests | mapped


def scoped_plan(paths: set[str]) -> dict | None:
    if not paths:
        return None
    # Dependency, Docker and workflow changes are contract-wide by definition.
    if paths & DOCKER_CONSTRAINT_INPUTS:
        return None
    if paths & PYTHON_DEPENDENCY_INPUTS:
        return None
    if any(path.startswith(prefix) for path in paths for prefix in AUTHORITY_PATHS):
        return None
    npm_dependency_inputs = FOUNDRY_DEPENDENCY_INPUTS | REMOTION_DEPENDENCY_INPUTS | {
        "sdk/typescript/package.json", "sdk/typescript/package-lock.json",
    }
    third_party_is_paired = "THIRD-PARTY-NOTICES" in paths and bool(paths & npm_dependency_inputs)
    sdk = foundry = remotion = video_worker = dependency = False
    identity_postgres = postgres_configuration = native = sanitizers = media_render = False
    documents = set()
    changed_tests = set()
    tests = set()
    python_changed = False
    for path in paths:
        if path in {"AGENTS.md", "DELIVERY.md", "README.md", "SECURITY.md"}:
            continue
        elif path in FOUNDRY_DOCUMENTS:
            documents.add(path)
        elif path == "THIRD-PARTY-NOTICES" and third_party_is_paired:
            continue
        elif path.startswith("docs/") and path.endswith(".md"):
            documents.add(path)
        elif path in DEPENDENCY_INPUTS:
            if path in FOUNDRY_DEPENDENCY_INPUTS:
                foundry = True
                tests.update(FOUNDRY_TESTS)
            elif path in REMOTION_DEPENDENCY_INPUTS:
                remotion = video_worker = True
            elif path.startswith("sdk/"):
                sdk = True
        elif path.startswith(FOUNDRY) and path.endswith((".ts", ".tsx", ".css")):
            foundry = True
            tests.update(FOUNDRY_TESTS)
        elif path.startswith(FOUNDRY_E2E) and path.endswith((".ts", ".tsx")):
            foundry = True
            tests.update(FOUNDRY_TESTS)
        elif path in FOUNDRY_LOCALIZATION_MANIFESTS or any(path.startswith(prefix) for prefix in FOUNDRY_BUILD):
            foundry = True
            tests.update(FOUNDRY_TESTS)
        elif path == "src/baloot_platform/service/foundry_copy.py":
            foundry = True
            tests.update(FOUNDRY_TESTS)
        elif path.startswith("configs/product/foundry_settings_copy_") and path.endswith(".yaml"):
            foundry = True
            tests.update(FOUNDRY_TESTS)
        elif path.startswith("src/baloot_platform/resources/configs/product/foundry_settings_copy_") and path.endswith(".yaml"):
            foundry = True
            tests.update(FOUNDRY_TESTS)
        elif path in SCOPED_PYTHON_SCRIPTS:
            python_changed = True
        elif any(path.startswith(prefix) for prefix in SCOPED_PYTHON_FIXTURE_PREFIXES):
            continue
        elif path == ".github/python-test-durations.json":
            continue
        elif (path in SDK_BUILD_INPUTS
              or (path.startswith("sdk/go/") and path.endswith(".go"))
              or (path.startswith("sdk/typescript/src/") and path.endswith(".ts"))):
            sdk = True
        elif path.startswith(NATIVE_PATHS):
            native = sanitizers = True
            python_changed = True
        elif path.startswith(VIDEO_PATHS):
            remotion = True
            if path.startswith(("src/baloot_platform/video/remotion/", "configs/video/")):
                video_worker = True
            media_render |= path.startswith(("src/baloot_platform/video/", "configs/video/")) or any(
                path.startswith(prefix) for prefix in REMOTION_MEDIA_PATHS
            )
            if path.endswith(".py"):
                python_changed = True
                tests.add("tests/test_render_bundle.py")
        elif path.startswith("src/") and path.endswith(".py"):
            python_changed = True
        elif path.startswith("tests/") and path.endswith(".py"):
            if not re.fullmatch(r"tests/test_[a-zA-Z0-9_]+\.py", path):
                return None
            if path in CI_TESTS or path.startswith("tests/test_ci_"):
                return None
            changed_tests.add(path)
            python_changed = True
        else:
            return None
    # These two documents are contract references for the Foundry dashboard.
    # Keep them scoped only when the same PR also changes Foundry-owned files.
    # A standalone design or documentation edit remains fail-closed below.
    if foundry and documents <= FOUNDRY_DOCUMENTS:
        documents.clear()
    if has_repository_reference(documents, changed_tests):
        return None
    if changed_tests & RUNTIME_DEPENDENT_TESTS:
        return None
    if python_changed or tests or foundry or remotion:
        mapped_tests = _python_affected_tests(paths)
        if mapped_tests is None or mapped_tests & RUNTIME_DEPENDENT_TESTS:
            return None
        tests.update(mapped_tests)
        if python_changed or foundry or remotion:
            tests.update(SAFETY_TESTS)
        if remotion:
            tests.update(VIDEO_TESTS)
        if tests & RUNTIME_DEPENDENT_TESTS:
            return None
    if tests:
        history = json.loads((ROOT / HISTORY).read_bytes())
        seconds = history["shardSeconds"]
        if (not tests <= set(fast_files(history)) or not tests <= seconds.keys()
                or sum(seconds[path] for path in tests) > MAX_SCOPED_TEST_SECONDS):
            return None
    if media_render:
        video_worker = True
    # Keep the selected profile explicit for the workflow producer predicates.
    return {
        "full": False, "sdk": sdk, "foundry": foundry, "remotion": remotion, "video_worker": video_worker,
        "dependencies": dependency, "identity_postgres": identity_postgres,
        "postgres_configuration": postgres_configuration, "native": native, "sanitizers": sanitizers,
        "media_render": media_render, "docker_constraints": False, "tests": sorted(tests),
    }


def current_plan(event: str = "", base: str = "", head: str = "", labels: str = "") -> dict:
    """Only pull requests can narrow work. A known diff scopes Docker constraint resolution independently."""
    full = {
        "full": True, **dict.fromkeys(SCOPED.values(), True),
        **dict.fromkeys(PATH_SCOPED.values(), True),
        "dependencies": False, "tests": [],
    }
    if event == "pull_request":
        try:
            paths = changed_paths(base, head)
            if "full-ci" in {label.strip() for label in labels.split(",") if label.strip()}:
                return full
            resolve_docker = not paths or bool(paths & DOCKER_CONSTRAINT_INPUTS)
            return {**(scoped_plan(paths) or full), "docker_constraints": resolve_docker}
        except (OSError, ValueError, subprocess.SubprocessError, KeyError, TypeError):
            print("CI scope could not be established; running the full profile.", file=sys.stderr)
    return full


def validate_results(event: str, results: dict) -> None:
    """Require success from selected producers and an explicit skip from every other producer."""
    plan = results.get("plan", {})
    selection = plan.get("outputs")
    if plan.get("result") != "success" or not isinstance(selection, dict):
        raise ValueError("CI plan did not succeed or its outputs are unavailable")
    for key in ("full", *SCOPED.values(), *PATH_SCOPED.values(), "dependencies"):
        if selection.get(key) not in ("true", "false"):
            raise ValueError(f"invalid CI plan output: {key}")
    tests = json.loads(selection["tests"])
    if not isinstance(tests, list) or any(not isinstance(path, str) for path in tests):
        raise ValueError("invalid CI plan test list")
    full = selection["full"] == "true"
    expected = {
        "plan": "success",
        "preflight": "success",
        "dependency-review": "success" if event == "pull_request" else "skipped",
        "python-version-smoke": "success" if event == "pull_request" and (full or selection["dependencies"] == "true") else "skipped",
        "python-affected": "success" if tests else "skipped",
        **{
            job: "skipped" if event == "pull_request" and job == "docker-constraints" and selection[key] == "false"
            else "success" if full or selection[key] == "true" else "skipped"
            for job, key in SCOPED.items()
        },
        **{job: "success" if full or selection[key] == "true" else "skipped" for job, key in PATH_SCOPED.items()},
        **{job: "success" if full or selection[key] == "true" else "skipped" for job, key in MEDIA_SCOPED.items()},
        **{job: "success" if full else "skipped" for job in FULL - set(PATH_SCOPED) - set(MEDIA_SCOPED)},
    }
    if not full and event != "pull_request":
        raise ValueError("full CI plan is required for this event")
    full_keys = set(SCOPED.values()) | set(PATH_SCOPED.values())
    if event == "pull_request":
        full_keys.remove("docker_constraints")
    if full and (tests or any(selection[key] != "true" for key in full_keys)):
        raise ValueError("full CI plan must select all full producers")
    actual = {job: details["result"] for job, details in results.items()}
    if actual != expected:
        raise ValueError(f"CI producers differ from the plan: expected={expected}, actual={actual}")


def validate_nightly_results(results: dict) -> None:
    head = git("rev-parse", "HEAD").decode("ascii").strip()
    event_head = os.environ["GITHUB_SHA"]
    result = "failure"
    try:
        if head != event_head:
            raise ValueError("nightly rollup checkout does not match the event head")
        validate_results("schedule", results)
        result = "success"
    finally:
        plan_outputs = results.get("plan", {}).get("outputs")
        receipt = {
            "event": "schedule",
            "ref": os.environ["GITHUB_REF"],
            "runId": os.environ["GITHUB_RUN_ID"],
            "runAttempt": os.environ["GITHUB_RUN_ATTEMPT"],
            "eventHead": event_head,
            "head": head,
            "tree": git("rev-parse", "HEAD^{tree}").decode("ascii").strip(),
            "profile": "full" if isinstance(plan_outputs, dict) and plan_outputs.get("full") == "true" else None,
            "result": result,
            "producers": {name: job.get("result") for name, job in results.items()},
        }
        path = Path(os.environ["RUNNER_TEMP"], "nightly-full-result.json")
        path.write_text(json.dumps(receipt, indent=2) + "\n", encoding="utf-8")


def validate_coverage(receipts: Path, head: str, history: dict, event: str) -> dict:
    """Verify every shard for the event's Python versions."""
    files = fast_files(history)
    coverage = {}
    versions = ("3.13",) if event == "pull_request" else VERSIONS
    for pattern, filename in (("python-fast-run", "python-fast-status.json"), ("python-backend-run", "receipt.json"),
                              ("python-heavy", "receipt.json")):
        prefix = f"{pattern}-"
        if any(path.parent.name.removeprefix(prefix).split("-", 1)[0] not in versions
               for path in receipts.glob(f"{pattern}-*/{filename}")):
            raise ValueError("unexpected Python version in shard receipts")
    for version in versions:
        fast = [json.loads(path.read_bytes()) for path in receipts.glob(
            f"python-fast-run-{version}-*/python-fast-status.json")]
        validate_shards(fast, head, version, files, history)
        backend = [json.loads(path.read_bytes()) for path in
                   receipts.glob(f"python-backend-run-{version}-*/receipt.json")]
        coverage[f"backend-{version}"] = validate_union(
            backend, head, sorted(history["versionedNodeShardedFiles"]),
            python=version, seconds=history["nodeSeconds"][version],
            shards=history["versionedNodeShards"],
        )
        heavy = [json.loads(path.read_bytes()) for path in receipts.glob(f"python-heavy-{version}-*/receipt.json")]
        coverage[f"heavy-{version}"] = validate_union(
            heavy, head, sorted(node_sharded_files(history)), python=version,
            seconds=history["heavyNodeSeconds"], shards=HEAVY_SHARDS,
        )
    return coverage


def hosted_job_slots(pr_slot_setting: str | None) -> dict[str, list[int] | dict[str, int]]:
    """Assign heavy jobs and matrix legs to the event's hosted groups."""
    if pr_slot_setting is None:
        slots = [1, 2, 3, 4] * 2 + [4] * (MAX_MATRIX_JOBS - 8)
        return {"single": HOSTED_SINGLE_JOB_SLOTS.copy(), "producer": slots, "media": slots}
    budget_error = f"PR_HOSTED_SLOT_COUNT must be an integer from 1 to {MAX_PR_HOSTED_SLOTS}"
    try:
        pr_slot_count = int(pr_slot_setting)
    except ValueError:
        raise ValueError(budget_error) from None
    if not 1 <= pr_slot_count <= MAX_PR_HOSTED_SLOTS:
        raise ValueError(budget_error)

    # Start heavy jobs after the four existing keys and media in the final four slots.
    matrix_slots = {
        family: [(start + index) % pr_slot_count + 1 for index in range(MAX_MATRIX_JOBS)]
        for family, start in (("producer", 4), ("media", pr_slot_count - 4))
    }
    single_slots = {
        job: slot for job, slot in zip(HOSTED_SINGLE_JOB_SLOTS, matrix_slots["producer"])
    }
    return {"single": single_slots, **matrix_slots}


def main() -> None:
    mode = sys.argv[1]
    if mode == "plan":
        event = os.environ["GITHUB_EVENT_NAME"]
        if event == "merge_group":
            group = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_bytes())["merge_group"]
            checked_out = git("rev-parse", "HEAD").decode("ascii").strip()
            if (group["head_ref"] != os.environ["GITHUB_REF"] or group["head_sha"] != os.environ["GITHUB_SHA"]
                    or group["head_sha"] != checked_out):
                raise ValueError("checkout or workflow context does not match the merge group head")
        elif event == "schedule":
            if os.environ["GITHUB_REF"] != "refs/heads/main" or os.environ["GITHUB_REF_PROTECTED"] != "true":
                raise ValueError("nightly CI requires protected main")
            if git("rev-parse", "HEAD").decode("ascii").strip() != os.environ["GITHUB_SHA"]:
                raise ValueError("nightly checkout does not match the event head")
        pr_slot_setting = os.getenv("PR_HOSTED_SLOT_COUNT", "") if event == "pull_request" else None
        slots = hosted_job_slots(pr_slot_setting)
        outputs = current_plan(
            event,
            os.getenv("PR_BASE", ""),
            os.getenv("PR_HEAD", ""),
            os.getenv("PR_LABELS", ""),
        )
        outputs["hosted-job-slots"] = slots
        with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as stream:
            for key, value in outputs.items():
                print(f"{key}={json.dumps(value, ensure_ascii=True, separators=(',', ':'))}", file=stream)
    elif mode == "gate":
        event = os.environ["GITHUB_EVENT_NAME"]
        results = json.loads(os.environ["CI_RESULTS"])
        if event == "schedule":
            validate_nightly_results(results)
        else:
            validate_results(event, results)
    elif mode == "coverage":
        coverage = validate_coverage(Path(sys.argv[2]), os.environ["GITHUB_SHA"],
                                     json.loads(HISTORY.read_bytes()), os.environ["GITHUB_EVENT_NAME"])
        print(json.dumps(coverage, indent=2))
    else:
        raise ValueError(f"unknown CI mode: {mode}")


if __name__ == "__main__":
    main()
