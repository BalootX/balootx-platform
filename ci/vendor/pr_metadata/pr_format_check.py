"""Pre-merge PR title and body contract enforcer (BOARD.md 'Pull requests').

Reuses is_exempt_author, pr_format_gaps and pr_title_gaps from standard_checks.py.
Supports GitHub Actions event JSON (--event "$GITHUB_EVENT_PATH") with zero API calls,
or explicit --title, --body-file and --author flags for local/unit verification.
Exits 0 on pass or exempt author, 1 on format violations, 2 on invalid invocation/input.
"""

import argparse
import json
import os
from pathlib import Path
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from standard_checks import is_exempt_author, pr_format_gaps, pr_title_gaps  # noqa: E402


def check_pr(title, body, author=""):
    """Return (exempt, errors) for one PR."""
    if is_exempt_author(author):
        return True, []
    errors = [f"PR title: {gap}" for gap in pr_title_gaps(title)]
    for gap in pr_format_gaps(body):
        if gap == "link":
            errors.append(
                "PR body missing link: first non-empty line must start with "
                "'Closes #n', 'Refs #n', or 'No issue: <reason>'."
            )
        else:
            errors.append(
                f"PR body missing field: '{gap}:' must be present with a non-empty value "
                "(HTML template comments are ignored)."
            )
    return False, errors


def load_pr_from_event(event_path):
    try:
        payload = json.loads(Path(event_path).read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"cannot read event JSON {event_path}: {exc}") from None
    if not isinstance(payload, dict) or not isinstance(payload.get("pull_request"), dict):
        raise ValueError(f"event JSON {event_path} does not contain a pull_request object")
    pr = payload["pull_request"]
    title = pr.get("title")
    body = pr.get("body")
    if title is not None and not isinstance(title, str):
        raise ValueError(f"event JSON {event_path}: pull_request.title must be a string or null")
    if body is not None and not isinstance(body, str):
        raise ValueError(f"event JSON {event_path}: pull_request.body must be a string or null")
    user = pr.get("user")
    if user is not None and not isinstance(user, dict):
        raise ValueError(f"event JSON {event_path}: pull_request.user must be an object or null")
    login = (user or {}).get("login", "")
    if login is not None and not isinstance(login, str):
        raise ValueError(f"event JSON {event_path}: pull_request.user.login must be a string or null")
    return title, body, login or ""


def main(argv=None):
    parser = argparse.ArgumentParser(description="Enforce BOARD.md PR title and body format.")
    parser.add_argument("--event", type=Path, help="Path to GitHub Actions pull_request event JSON.")
    parser.add_argument("--title", help="PR title (overrides --event title when both are passed).")
    parser.add_argument("--body-file", type=Path, help="Path to UTF-8 PR body file (overrides --event body).")
    parser.add_argument("--author", help="PR author login (overrides --event user.login).")
    args = parser.parse_args(argv)

    if args.event is None and args.title is None and args.body_file is None:
        print("Provide --event <path> or --title and --body-file.", file=sys.stderr)
        return 2

    title = None
    body = None
    author = ""
    if args.event is not None:
        try:
            title, body, author = load_pr_from_event(args.event)
        except ValueError as exc:
            print(f"PR format check error: {exc}", file=sys.stderr)
            return 2

    if args.title is not None:
        title = args.title
    if args.body_file is not None:
        try:
            body = args.body_file.read_text(encoding="utf-8")
        except (OSError, UnicodeError) as exc:
            print(f"PR format check error: cannot read body file {args.body_file}: {exc}", file=sys.stderr)
            return 2
    if args.author is not None:
        author = args.author

    exempt, errors = check_pr(title, body, author)
    if exempt:
        print(f"PR format check skipped for exempt author: {author.strip()}")
        return 0
    if not errors:
        print("PR format check passed.")
        return 0

    print("PR format check failed:", file=sys.stderr)
    for err in errors:
        print(f"  - {err}", file=sys.stderr)
    print("See .github/pull_request_template.md and BOARD.md ('Pull requests').", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
