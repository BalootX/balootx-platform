"""Verify the source and selected worker image before a manual render batch."""

from __future__ import annotations

import argparse
from datetime import UTC, datetime
from fnmatch import fnmatchcase
from functools import partial
import hashlib
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import shutil
from stat import S_IMODE, S_ISDIR, S_ISREG
import subprocess
import sys
from tempfile import TemporaryDirectory
import tomllib
import traceback


TRUSTED_ROOT = Path(__file__).resolve().parents[1]
POLICY = TRUSTED_ROOT / "scripts/render-kickoff.json"
POLICY_SCHEMA = POLICY.with_suffix(".schema.json")
SOURCE_SHA = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")
IMAGE_ID = re.compile(r"sha256:[0-9a-f]{64}")
UTC_TIMESTAMP = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z")


def utc_now() -> datetime:
    return datetime.now(UTC)


def read_object(path: Path, label: str) -> dict:
    try:
        value = json.loads(path.read_bytes())
    except (OSError, ValueError) as exc:
        raise ValueError(f"{label} is unreadable") from exc
    if not isinstance(value, dict):
        raise ValueError(f"{label} must be a JSON object")
    return value


def load_policy() -> dict:
    from jsonschema import Draft202012Validator

    policy = read_object(POLICY, "render kickoff policy")
    schema = read_object(POLICY_SCHEMA, "render kickoff policy schema")
    error = next(Draft202012Validator(schema).iter_errors(policy), None)
    if error is not None:
        field = ".".join(map(str, error.path))
        if error.validator in {"additionalProperties", "required"}:
            field = error.message
        raise ValueError(f"render kickoff policy has an invalid field ({field})")
    return policy


def source_path_is_excluded(name: str, paths: list[str]) -> bool:
    """Apply the reviewed exclusions, preserving checkout attributes."""
    return name.rsplit("/", 1)[-1] != ".gitattributes" and any(
        name.count("/") == path.count("/") and fnmatchcase(name, path)
        if "*" in path else name == path or name.startswith(f"{path}/")
        for path in paths
    )


def verify_worker_build(
    receipt_path: Path, source_head: str, source_tree: str, image_id: str
) -> str:
    if not all(SOURCE_SHA.fullmatch(value) for value in (source_head, source_tree)):
        raise ValueError("public render requires full source commit and tree IDs")
    if not IMAGE_ID.fullmatch(image_id):
        raise ValueError("public render requires the executing image ID")
    build = read_object(receipt_path, "public render build receipt")
    if build.get("status") != "PASSED" or build.get("target") != "video-worker":
        raise ValueError("public render requires a passed video-worker build receipt")
    if (build.get("sourceHead"), build.get("sourceTree")) != (source_head, source_tree):
        raise ValueError("public render build source does not match the selected source")
    if build.get("imageId") != image_id:
        raise ValueError("public render image does not match the selected build")
    lock_digest = build.get("packageLockSha256")
    if not isinstance(lock_digest, str) or not re.fullmatch(r"[0-9a-f]{64}", lock_digest):
        raise ValueError("public render build receipt requires a package lock digest")
    return lock_digest


class RenderContentMismatch(ValueError):
    pass


class RenderSourceTreeMismatch(ValueError):
    pass


def git(checkout: Path, *args: str, timeout: int, outside_repository: bool = False) -> str:
    env = {key: value for key, value in os.environ.items() if not key.upper().startswith("GIT_")}
    env.update(
        GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
        GIT_OPTIONAL_LOCKS="0", GIT_TERMINAL_PROMPT="0",
    )
    if outside_repository:
        env["GIT_CEILING_DIRECTORIES"] = str(checkout.resolve().parent)
    try:
        return subprocess.run(
            ["git", "--no-replace-objects", "-c", "core.fsmonitor=false", *args],
            cwd=checkout,
            env=env,
            check=True,
            capture_output=True,
            timeout=timeout,
        ).stdout.decode("utf-8").strip()
    except (OSError, UnicodeError, subprocess.SubprocessError) as exc:
        if args[:2] == ("diff", "--quiet") and isinstance(exc, subprocess.CalledProcessError) and exc.returncode == 1:
            raise RenderContentMismatch("render source differs from public main; repin and rebuild") from exc
        raise ValueError(f"cannot verify render source with git {args[0]}") from exc


def git_bytes(checkout: Path, *args: str, timeout: int) -> bytes:
    env = {key: value for key, value in os.environ.items() if not key.upper().startswith("GIT_")}
    env.update(
        GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
        GIT_OPTIONAL_LOCKS="0", GIT_TERMINAL_PROMPT="0",
    )
    try:
        return subprocess.run(
            ["git", "--no-replace-objects", "-c", "core.fsmonitor=false", *args],
            cwd=checkout,
            env=env,
            check=True,
            capture_output=True,
            timeout=timeout,
        ).stdout
    except (OSError, subprocess.SubprocessError) as exc:
        raise ValueError(f"cannot read source blob with git {args[0]}") from exc


def project_nightly_checkout(source_head: str, manifest: Path, checkout: Path, destination: Path) -> str:
    """Export the retained blobs and modes of a pinned commit, independent of the index and working tree."""
    if not SOURCE_SHA.fullmatch(source_head):
        raise ValueError("nightly projection requires a full source commit ID")
    local_git = partial(git, checkout, timeout=10)
    top, head, tree = local_git(
        "rev-parse", "--show-toplevel", "HEAD", "HEAD^{tree}",
    ).splitlines()
    if Path(top).resolve() != checkout.resolve() or head != source_head:
        raise ValueError("nightly projection checkout does not match the pinned commit")
    policy = json.loads(local_git("show", f"{head}:scripts/render-kickoff.json"))
    schema = json.loads(local_git("show", f"{head}:scripts/render-kickoff.schema.json"))
    path_pattern = schema["$defs"]["nightlyRepositoryPath"]["pattern"]
    exclusions = policy["nightlyExcludedPaths"]
    if not isinstance(exclusions, list) or not all(
        isinstance(path, str) and re.fullmatch(path_pattern, path) for path in exclusions
    ):
        raise ValueError("render kickoff policy has invalid nightly exclusions")
    if manifest.resolve().is_relative_to(destination.resolve()):
        raise ValueError("nightly projection manifest must be outside the source tree")

    entries = local_git("ls-tree", "--full-tree", "-rz", tree)
    files = {}
    for entry in entries.removesuffix("\0").split("\0"):
        metadata, name = entry.split("\t", 1)
        mode, kind, blob = metadata.split()
        if kind != "blob" or mode not in {"100644", "100755"} or not SOURCE_SHA.fullmatch(blob):
            raise ValueError(f"nightly projection requires regular Git blobs: {name}")
        if not source_path_is_excluded(name, exclusions):
            files[name] = [mode, blob]

    destination.mkdir()
    for name, (mode, _) in files.items():
        # Read the object directly so committed .gitattributes filters cannot
        # rewrite bytes while constructing the projection.
        payload = git_bytes(checkout, "cat-file", "blob", f"{head}:{name}",
                            timeout=policy["gitTimeoutSeconds"]["local"])
        target = destination / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(payload)
        target.chmod(int(mode[-3:], 8))

    payload = json.dumps({"sourceHead": head, "sourceTree": tree, "files": files}, sort_keys=True).encode("utf-8")
    manifest_sha256 = sha256(payload).hexdigest()
    with manifest.open("xb") as stream:
        stream.write(payload)
    verify_projected_source(destination, source_head, manifest, manifest_sha256)
    return manifest_sha256


def verify_projected_source(
    checkout: Path, source_head: str, manifest: Path, manifest_sha256: str, *, read_only: bool = False,
) -> str:
    if checkout.is_symlink() or manifest.is_symlink():
        raise ValueError("projected source inventory cannot be rooted at a symlink")
    checkout = checkout.resolve()
    if any(os.path.lexists(path / ".git") for path in (checkout, *checkout.parents)):
        raise ValueError("nightly projection must not have an accessible Git checkout")
    try:
        if read_only and not all(
            os.statvfs(path).f_flag & os.ST_RDONLY for path in (checkout, manifest)
        ):
            raise ValueError("nightly projection and manifest must be mounted read-only")
        payload = manifest.read_bytes()
    except OSError as error:
        raise ValueError("nightly projection source or manifest is unreadable") from error
    if sha256(payload).hexdigest() != manifest_sha256:
        raise ValueError("nightly projection manifest digest mismatch")
    record = json.loads(payload)
    if (
        not isinstance(record, dict)
        or record.keys() != {"sourceHead", "sourceTree", "files"}
        or not SOURCE_SHA.fullmatch(source_head)
        or record["sourceHead"] != source_head
        or not isinstance(record["sourceTree"], str)
        or not SOURCE_SHA.fullmatch(record["sourceTree"])
        or not isinstance(record["files"], dict)
        or not record["files"]
    ):
        raise ValueError("nightly projection manifest does not bind the requested source")

    files = record["files"]
    directories = {parent.as_posix() for name in files for parent in Path(name).parents} - {"."}
    actual = set()
    algorithm = "sha1" if len(record["sourceTree"]) == 40 else "sha256"
    for path in checkout.rglob("*"):
        name = path.relative_to(checkout).as_posix()
        info = path.lstat()
        if S_ISDIR(info.st_mode) and name in directories:
            continue
        if not S_ISREG(info.st_mode) or name not in files:
            raise ValueError(f"projected source inventory has an unexpected path: {name}")
        mode, blob = files[name]
        if S_IMODE(info.st_mode) != int(mode[-3:], 8):
            raise ValueError(f"projected source mode changed: {name}")
        digest = hashlib.new(algorithm, f"blob {info.st_size}\0".encode("ascii"))
        with path.open("rb") as stream:
            if hashlib.file_digest(stream, lambda: digest).hexdigest() != blob:
                raise ValueError(f"projected source changed: {name}")
        actual.add(name)
    if actual != files.keys():
        raise ValueError("projected source inventory is missing retained files")
    return record["sourceTree"]


def project_hosted_nightly_checkout(source_head: str, checkout: Path, output: Path) -> None:
    """Prepare a read-only mount before any dependency or producer code is loaded."""
    checkout = checkout.resolve()
    if not (checkout / ".git").is_dir() or (checkout / ".git").is_symlink():
        raise ValueError("nightly projection requires a standalone workflow checkout")

    def sudo(*args):
        return subprocess.run(
            ["sudo", "-n", *args], capture_output=True, text=True, check=True, timeout=10,
        ).stdout.strip()

    root = Path(sudo("mktemp", "-d", "/opt/balootx-nightly.XXXXXXXX"))
    sudo("chmod", "0755", str(root))
    projection = root / "projection"
    sudo("install", "-d", "-m", "0755", "-o", str(os.getuid()), str(projection))
    source = projection / "source"
    manifest = projection / "manifest.json"
    digest = project_nightly_checkout(source_head, manifest, checkout, source)
    sudo("mount", "--bind", str(projection), str(projection))
    sudo("mount", "-o", "remount,bind,ro", str(projection))
    verify_projected_source(source, source_head, manifest, digest, read_only=True)
    # The original object store and excluded files must not remain accessible.
    for path in checkout.iterdir():
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path)
        else:
            path.unlink()
    with output.open("a", encoding="utf-8") as stream:
        stream.write(f"root={root}\nsource={source}\nmanifest={manifest}\nsha256={digest}\n")


def verify_checkout(checkout: Path, source_head: str, source_tree: str, *, timeout: int) -> None:
    top, head, tree = git(
        checkout, "rev-parse", "--show-toplevel", "HEAD", "HEAD^{tree}", timeout=timeout
    ).splitlines()
    if Path(top).resolve() != checkout.resolve() or (head, tree) != (source_head, source_tree):
        raise ValueError("render checkout does not match the pinned source commit and tree")
    if git(checkout, "status", "--porcelain", "--untracked-files=all", timeout=timeout):
        raise ValueError("render kickoff requires a clean checkout")


def new_verdict(source_head: str = "", source_tree: str = "", image_id: str = "") -> dict:
    return {
        "schemaVersion": 1,
        "status": "failed",
        "sourceHead": source_head if SOURCE_SHA.fullmatch(source_head) else None,
        "sourceTree": source_tree if SOURCE_SHA.fullmatch(source_tree) else None,
        "imageId": image_id if IMAGE_ID.fullmatch(image_id) else None,
        "packageLockSha256": None,
        "mainHead": None,
        "checkedAt": None,
        "missingRendererCommit": None,
        "reason": None,
    }


def public_main_head(policy: dict) -> str:
    with TemporaryDirectory() as directory:
        main, separator, ref = git(
            Path(directory), "ls-remote", "--exit-code", policy["publicRemote"], policy["mainRef"],
            timeout=policy["gitTimeoutSeconds"]["discovery"], outside_repository=True,
        ).partition("\t")
    if not separator or ref != policy["mainRef"] or not SOURCE_SHA.fullmatch(main):
        raise ValueError("public main did not resolve to one commit")
    return main


def ensure_public_commit(checkout: Path, commit: str, policy: dict) -> None:
    timeouts = policy["gitTimeoutSeconds"]
    try:
        git(checkout, "cat-file", "-e", f"{commit}^{{commit}}", timeout=timeouts["local"])
    except ValueError:
        git(
            checkout, "fetch", "--no-tags", "--no-write-fetch-head", "--no-auto-maintenance",
            "--no-recurse-submodules", policy["publicRemote"], commit, timeout=timeouts["fetch"],
        )


def verify_public_authority(checkout: Path, main: str, *additional_paths: Path, timeout: int) -> None:
    local_git = partial(git, checkout, timeout=timeout)
    script = TRUSTED_ROOT / "scripts/render_kickoff.py"
    for path in (script, POLICY, POLICY_SCHEMA, *additional_paths):
        relative = path.relative_to(TRUSTED_ROOT).as_posix()
        try:
            expected = local_git("rev-parse", "--verify", f"{main}:{relative}")
        except ValueError as exc:
            raise ValueError(f"public main does not contain kickoff authority {relative}") from exc
        if local_git("hash-object", "--no-filters", "--", str(path)) != expected:
            raise ValueError(f"kickoff authority {relative} differs from public main; update the kickoff checkout")


def verify_source_freshness(
    checkout: Path, source_head: str, source_tree: str, policy: dict, verdict: dict
) -> None:
    """Apply the public-main source comparison for both renderer and manual pool inputs."""
    if not isinstance(source_head, str) or not SOURCE_SHA.fullmatch(source_head):
        raise ValueError("render source requires a full commit ID")
    if not isinstance(source_tree, str) or not SOURCE_SHA.fullmatch(source_tree):
        raise RenderSourceTreeMismatch("render source requires a full tree ID")
    timeouts = policy["gitTimeoutSeconds"]
    paths = [".", *(f":(exclude,top,literal){path}" for path in policy["excludedPaths"])]
    local_git = partial(git, checkout, timeout=timeouts["local"])
    if local_git("rev-parse", "--is-shallow-repository") != "false":
        raise ValueError("render kickoff requires a complete Git history")
    checked_at = utc_now().isoformat(timespec="seconds").replace("+00:00", "Z")
    main = public_main_head(policy)
    verdict["mainHead"] = main
    verdict["checkedAt"] = checked_at
    ensure_public_commit(checkout, main, policy)

    commit, tree = local_git(
        "rev-parse", f"{source_head}^{{commit}}", f"{source_head}^{{tree}}"
    ).splitlines()
    if commit != source_head:
        raise ValueError("render source requires a full commit ID")
    if tree != source_tree:
        raise RenderSourceTreeMismatch("render tree does not match the source commit")

    verify_public_authority(checkout, main, timeout=timeouts["local"])

    if main != source_head:
        try:
            local_git(
                "diff", "--quiet", "--no-ext-diff", "--no-textconv", f"{main}..{source_head}", "--", *paths,
            )
        except RenderContentMismatch as exc:
            content_mismatch = exc
        else:
            content_mismatch = None
        common = local_git("merge-base", source_head, main)
        if content_mismatch is not None or common not in (main, source_head):
            missing = local_git(
                "log", "--full-history", "--diff-merges=first-parent",
                "--format=%H", "--max-count=1", f"{source_head}..{main}", "--", *paths,
            )
            if missing:
                verdict["missingRendererCommit"] = missing
                raise RenderContentMismatch(
                "render source is missing a merged renderer commit; repin and rebuild"
            ) from None
        if content_mismatch is not None:
            raise content_mismatch


def verify_kickoff(
    checkout: Path, source_head: str, source_tree: str, receipt_path: Path, image_id: str
) -> dict:
    verdict = new_verdict(source_head, source_tree, image_id)
    try:
        verdict["packageLockSha256"] = verify_worker_build(
            receipt_path, source_head, source_tree, image_id
        )
        policy = load_policy()
        verify_checkout(checkout, source_head, source_tree, timeout=policy["gitTimeoutSeconds"]["local"])
        verify_source_freshness(checkout, source_head, source_tree, policy, verdict)
    except ValueError as exc:
        verdict["reason"] = str(exc)
    except (Exception, KeyboardInterrupt):
        traceback.print_exc()
        verdict["reason"] = "unexpected render kickoff error"
    else:
        verdict["status"] = "passed"
    return verdict


def require_kickoff_receipt(
    path: Path, source_head: str, source_tree: str, image_id: str, lock_digest: str, *, checkout: Path
) -> tuple[str, str]:
    verdict = read_object(path, "render kickoff receipt")
    main = verdict.get("mainHead")
    if (
        verdict.keys() != new_verdict().keys()
        or type(verdict.get("schemaVersion")) is not int
        or verdict["schemaVersion"] != 1
        or verdict.get("status") != "passed"
        or not isinstance(main, str)
        or not SOURCE_SHA.fullmatch(main)
        or verdict.get("missingRendererCommit") is not None
        or verdict.get("reason") is not None
    ):
        raise ValueError("public render requires a passed render kickoff receipt")
    keys = ("sourceHead", "sourceTree", "imageId", "packageLockSha256")
    if tuple(verdict.get(key) for key in keys) != (source_head, source_tree, image_id, lock_digest):
        raise ValueError("public render kickoff receipt does not match the selected source and image")
    checked_at = verdict["checkedAt"]
    if not isinstance(checked_at, str) or not UTC_TIMESTAMP.fullmatch(checked_at):
        raise ValueError("public render kickoff receipt requires a UTC checkedAt timestamp")
    try:
        age = (utc_now() - datetime.fromisoformat(checked_at)).total_seconds()
    except ValueError as exc:
        raise ValueError("public render kickoff receipt requires a valid checkedAt timestamp") from exc
    if age < 0:
        raise ValueError("public render kickoff receipt is future-dated")
    policy = load_policy()
    if age > policy["maxReceiptAgeSeconds"]:
        raise ValueError("public render kickoff receipt has expired; rerun kickoff")
    verify_checkout(checkout, source_head, source_tree, timeout=policy["gitTimeoutSeconds"]["local"])
    return main, checked_at


class VerdictParser(argparse.ArgumentParser):
    def print_help(self, file=None):
        super().print_help(file or sys.stderr)


def main(argv: list[str] | None = None) -> int:
    parser = VerdictParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--checkout", type=Path, required=True)
    parser.add_argument("--source-head", required=True)
    parser.add_argument("--source-tree", required=True)
    parser.add_argument("--build-receipt", type=Path, required=True)
    parser.add_argument("--image-id", required=True)
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        verdict = new_verdict()
        if exc.code == 0:
            verdict["status"] = "help"
        else:
            verdict["reason"] = "invalid CLI usage"
        print(json.dumps(verdict, sort_keys=True))
        return exc.code
    verdict = verify_kickoff(args.checkout, args.source_head, args.source_tree, args.build_receipt, args.image_id)
    print(json.dumps(verdict, sort_keys=True))
    return 0 if verdict["status"] == "passed" else 1


if __name__ == "__main__":
    if sys.argv[1:2] == ["project-nightly"]:
        _, _, commit, checkout, output = sys.argv
        project_hosted_nightly_checkout(commit, Path(checkout), Path(output))
    elif sys.argv[1:] == ["install-nightly-dependencies"]:
        with (TRUSTED_ROOT / "pyproject.toml").open("rb") as stream:
            dependencies = tomllib.load(stream)["project"]["dependencies"]
        os.execv(sys.executable, [sys.executable, "-I", "-m", "pip", "install", *dependencies])
    else:
        raise SystemExit(main())
