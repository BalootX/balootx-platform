"""Check PR metadata from the GitHub Actions event without echoing its values."""

import argparse
import json
from pathlib import Path
import re
import sys


DEPENDENCY_BOTS = {"dependabot[bot]", "renovate[bot]", "app/dependabot", "app/renovate"}
TITLE_LIMIT = 70
STATUS = r"(?:wip|draft|do\s+not\s+merge|dnm|todo|blocked|in\s+progress)"
STATUS_TAG = re.compile(rf"^[\[(]{STATUS}[\])]|^{STATUS}\s*:|[\[(]{STATUS}[\])]$", re.I)
ISO_DATE = re.compile(r"\b\d{4}-\d{2}-\d{2}\b")
FIELDS = ("What", "Why", "Test", "Changelog")
FIELD_NAMES = "|".join(FIELDS)
EMPHASIS = r"(?P<em>\*{1,3}|_{1,3})"
SEPARATOR = r"(?:(?P=em):|:(?P=em)?)"
FIELD = re.compile(
    rf"^(?:{EMPHASIS}(?P<formatted>{FIELD_NAMES}){SEPARATOR}|(?P<plain>{FIELD_NAMES}):)(?P<value>.*)$"
)
NO_ISSUE = re.compile(rf"^(?:{EMPHASIS}no issue{SEPARATOR}|no issue:)(?P<reason>.*)$", re.I)
ISSUE = re.compile(r"^(?:\*{1,3}|_{1,3})?(?:closes|refs)\s+(?:[\w.-]+/[\w.-]+)?#\d+\b", re.I)
HTML_COMMENT = re.compile(r"<!--.*?(?:-->|\Z)", re.S)
HEADING = re.compile(r"^#{1,6}(?:\s|$)")
RULE = re.compile(r"^(?:[-*_]\s*){3,}$")
PREFIX = re.compile(r"^(?:(?:>\s*)+|(?:(?:#{1,6}|[-*+])\s+))+")


def has_value(text):
    return bool(re.search(r"[^\s*_~`]", text))


def is_issue_link(row):
    reason = NO_ISSUE.match(row)
    return bool(ISSUE.match(row) or (reason and has_value(reason["reason"])))


def body_errors(body):
    has_link = None
    fields = set()
    pending = None
    for line in HTML_COMMENT.sub("", body).splitlines():
        line = line.strip()
        row = PREFIX.sub("", line).strip()
        if not row or RULE.fullmatch(line):
            continue
        if has_link is None:
            has_link = is_issue_link(row)
        if match := FIELD.match(row):
            name = match["formatted"] or match["plain"]
            pending = None
            if has_value(match["value"]):
                fields.add(name)
            else:
                pending = name
        elif pending:
            # An empty label can take a value on the next content line in its section.
            if HEADING.match(line) or is_issue_link(row):
                pending = None
            elif has_value(row):
                fields.add(pending)
                pending = None

    if not has_link:
        yield "Start the body with Closes #n, Refs #n, or No issue: <reason>."
    for name in FIELDS:
        if name not in fields:
            yield f"Fill in {name}: (HTML template comments do not count)."


def title_errors(title):
    cleaned = title.strip()
    if not cleaned:
        yield "PR title is empty."
    if "\n" in cleaned or "\r" in cleaned:
        yield "PR title must be a single line."
    if len(cleaned) > TITLE_LIMIT:
        yield f"PR title exceeds {TITLE_LIMIT} characters."
    if STATUS_TAG.search(cleaned):
        yield "Remove the status tag from the PR title."
    if ISO_DATE.search(cleaned):
        yield "Remove the YYYY-MM-DD date from the PR title."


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
    return pr["title"], pr["body"] or "", login.strip().lower()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--event", type=Path, required=True)
    args = parser.parse_args()
    try:
        title, body, author = load_event(args.event)
    except ValueError as error:
        print(f"PR format error: {error}", file=sys.stderr)
        return 2
    if author in DEPENDENCY_BOTS and title.strip():
        print("PR format check skipped for a dependency-update bot.")
        return 0
    errors = [*title_errors(title), *body_errors(body)]
    if errors:
        for error in errors:
            print(error, file=sys.stderr)
        print("See .github/pull_request_template.md and DELIVERY.md.", file=sys.stderr)
        return 1
    print("PR format check passed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
