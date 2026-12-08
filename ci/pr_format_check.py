"""Validate the live PR record and pass its metadata to the shared format checker."""

import argparse
import json
from pathlib import Path
import sys

# Isolated mode omits the script directory. Use the snapshot beside this base-owned script.
sys.path.insert(0, str(Path(__file__).resolve().parent / "vendor/pr_metadata"))
from pr_format_check import check_pr  # noqa: E402


def load_event(path):
    try:
        event = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        raise ValueError("Cannot read the GitHub Actions event as JSON.") from None
    pr = event.get("pull_request") if isinstance(event, dict) else None
    if not isinstance(pr, dict):
        raise ValueError("Event must contain a pull_request object.")
    if not isinstance(pr.get("title"), str):
        raise ValueError("pull_request.title must be a string.")
    if "body" not in pr or (pr["body"] is not None and not isinstance(pr["body"], str)):
        raise ValueError("pull_request.body must be a string or null.")
    user = pr.get("user")
    login = user.get("login") if isinstance(user, dict) else None
    if not isinstance(login, str) or not login.strip():
        raise ValueError("pull_request.user.login must be a non-empty string.")
    return pr["title"], pr["body"] or "", login


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--event", type=Path, required=True)
    args = parser.parse_args()
    try:
        title, body, author = load_event(args.event)
    except ValueError as error:
        print(f"PR format error: {error}", file=sys.stderr)
        return 2

    # A missing live title fails even for an otherwise exempt dependency bot.
    exempt, errors = check_pr(title, body, author if title.strip() else "")
    if exempt:
        print("PR format check skipped for a dependency-update bot.")
        return 0
    if errors:
        for error in errors:
            print(error, file=sys.stderr)
        print("See .github/pull_request_template.md and DELIVERY.md.", file=sys.stderr)
        return 1
    print("PR format check passed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
