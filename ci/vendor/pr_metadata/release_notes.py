"""Deterministic GitHub Release Notes generator (BOARD.md 'Releases and milestones').

Produces standardized Markdown sections:
  ## Highlights
  ## Added
  ## Fixed
  ## Breaking & Upgrade Notes
  ## Security
  ## Milestone & Full Diff

Modes:
  1. Offline deterministic JSON input:
       python -I tools/release_notes.py --input release.json [--output notes.md]
  2. Live GitHub fetch under the org's App-token helper (requires GH_TOKEN):
       app-run.py --org <org> --repo <repo> --permissions contents=read,issues=read,pull_requests=read \
         python -I tools/release_notes.py --repo <org/repo> --milestone v0.2.0 --tag v0.2.0 [--prev-tag v0.1.0]
"""

import argparse
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from urllib.parse import quote

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from standard_checks import (  # noqa: E402
    PR_MD_RULE_RE,
    is_exempt_author,
    is_fence_opener,
    is_meaningful_value,
    pr_body_issue_refs,
    pr_field_values,
    strip_comments_and_fences,
    strip_html_comments,
    strip_md_container_prefixes,
)


REPO_RE = re.compile(r"^[\w.-]+/[\w.-]+$")
NONE_CHANGELOG_RE = re.compile(
    r"^(?:(?:none|n/a|na|nil)(?:\s*[\(\[\-\u2013\u2014:].*)?\.?|-)$",
    re.I,
)
OUTER_EMPHASIS_MARKS = {"*": 3, "_": 3, "`": None}  # mark: its longest run, None for any length
MD_BULLET_PREFIX_RE = re.compile(r"^[-*+]\s+")
# The goal runs from its first to its last non-blank character on the line. Leading blanks stay on their line and the
# lazy `(.+?)\s*$` is spelled greedily: both re-read blank runs, quadratic on long ones.
GOAL_LINE_RE = re.compile(r"(?im)^[^\S\n]*(?:[-*]\s+)?(?:\*{0,2})Goal(?:\*{0,2})\s*:\s*(\S(?:[^\n]*\S)?)")

IGNORE_RELEASE_LABELS = frozenset({"ignore-for-release"})
SECURITY_LABELS = frozenset({"security", "vulnerability", "cve"})
BREAKING_LABELS = frozenset({"breaking", "breaking-change", "breaking change", "migration", "upgrade", "deprecation"})
FIXED_LABELS = frozenset({"bug", "fix", "bugfix", "defect", "regression", "hotfix"})

SECURITY_TEXT_RE = re.compile(
    r"(?i)\b(?:cve-\d{4}-\d+|vulnerabilit(?:y|ies)|security|xss|csrf|ssrf|sql\s+injection|"
    r"secret\s+leak|credential\s+rotation|token\s+leak)\b"
)
BREAKING_TEXT_RE = re.compile(
    r"(?i)(?:^[a-z]+(?:\([^)]+\))?!:|\b(?:breaking\s+changes?|requires?\s+(?:a\s+)?migration|"
    r"migration\s+required|upgrade\s+notes?|manual\s+migration)\b)"
)
FIXED_TITLE_RE = re.compile(r"(?i)^(?:fix(?:es|ed)?|revert)(?:\([^)]+\))?[:\s]")
FIXED_CHANGELOG_RE = re.compile(
    r"(?i)^(?:fix(?:es|ed)?|resolv(?:e|es|ed)|prevent(?:s|ed)?|repair(?:s|ed)?|correct(?:s|ed)?)\b"
)

OPTIONAL_SECTIONS = (
    ("added", "Added"),
    ("fixed", "Fixed"),
    ("breaking", "Breaking & Upgrade Notes"),
    ("security", "Security"),
)
HIGHLIGHT_PRIORITY = ("security", "breaking", "added", "fixed")
COMPARE_PER_PAGE = 250
COMPARE_MAX_PAGES = 20
PR_PER_PAGE = 100
DEFAULT_MAX_PR_PAGES = 10


def _is_positive_int(value):
    return type(value) is int and value > 0


def _parse_iso_timestamp(value):
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)


def _normalize_labels(raw_labels, *, context="item"):
    if raw_labels is None:
        return set()
    if not isinstance(raw_labels, list):
        raise ValueError(f"{context} labels must be a list")
    out = set()
    for item in raw_labels:
        if isinstance(item, str):
            if item.strip():
                out.add(item.strip().lower())
        elif isinstance(item, dict):
            name = item.get("name")
            if name is not None and not isinstance(name, str):
                raise ValueError(f"{context} label name must be a string")
            if isinstance(name, str) and name.strip():
                out.add(name.strip().lower())
        else:
            raise ValueError(f"{context} labels must contain strings or objects")
    return out


def _is_exempt_pr_author(pr):
    for key in ("user", "author"):
        actor = pr.get(key)
        if actor is None:
            continue
        if not isinstance(actor, dict):
            raise ValueError(f"PR '{key}' must be an object or null")
        login = actor.get("login")
        if login is not None and not isinstance(login, str):
            raise ValueError(f"PR '{key}.login' must be a string or null")
        if is_exempt_author(login):
            return True
    return False


def _is_unmerged_pr(pr):
    state = pr.get("state")
    if state is not None:
        if not isinstance(state, str):
            raise ValueError("PR 'state' must be a string or null")
        if state.strip().lower() == "open":
            return True
    if pr.get("merged") is False:
        return True
    if "merged_at" in pr and not pr["merged_at"]:
        return True
    if "mergedAt" in pr and not pr["mergedAt"]:
        return True
    return False


def _sanitize_markdown_line(text):
    """Normalize text to a single safe Markdown line without raw HTML comments or code-fence openers."""
    cleaned = strip_html_comments(strip_comments_and_fences(text))
    cleaned = " ".join(cleaned.split()).strip()
    if not cleaned or strip_html_comments(cleaned) != cleaned:
        return ""
    unprefixed = strip_md_container_prefixes(cleaned)
    if not unprefixed or is_fence_opener(cleaned) or is_fence_opener(unprefixed) or PR_MD_RULE_RE.fullmatch(unprefixed):
        return ""
    return cleaned


def strip_outer_emphasis(text):
    r"""`text` without one run of emphasis or code marks around all of it, as
    re.sub(r"^(\*{1,3}|_{1,3}|`+)(.+?)\1$", r"\2", text) gives it, in linear time: that pattern tried every opening
    run length against every closing position, cubic on a long backtick run. The run is the longest the text opens and
    closes with that leaves a character inside; nothing inside is a line break, and a final line break stays."""
    end = len(text) - text.endswith("\n")
    mark = text[:1]
    if mark not in OUTER_EMPHASIS_MARKS or "\n" in text[:end]:
        return text
    opening, closing = len(text) - len(text.lstrip(mark)), end - len(text[:end].rstrip(mark))
    run = min(opening, closing, OUTER_EMPHASIS_MARKS[mark] or opening, (end - 1) // 2)
    return text[run:end - run] + text[end:] if run > 0 else text


def extract_changelog(body):
    """Return the cleaned user-facing Changelog line from a PR body, or None if absent/none."""
    _, values = pr_field_values(body)
    raw = values.get("Changelog")
    if not raw:
        return None
    cleaned = _sanitize_markdown_line(raw)
    if not cleaned:
        return None
    cleaned = MD_BULLET_PREFIX_RE.sub("", cleaned).strip()
    unprefixed = strip_md_container_prefixes(cleaned)
    if (
        not cleaned
        or not unprefixed
        or strip_html_comments(cleaned) != cleaned
        or is_fence_opener(cleaned)
        or is_fence_opener(unprefixed)
        or PR_MD_RULE_RE.fullmatch(unprefixed)
        or not is_meaningful_value(cleaned)
    ):
        return None
    plain = strip_outer_emphasis(cleaned).strip()
    if NONE_CHANGELOG_RE.fullmatch(cleaned) or NONE_CHANGELOG_RE.fullmatch(plain):
        return None
    return cleaned


def extract_closed_issues(body, repo):
    """Return sorted unique same-repo issue numbers closed by a PR body. The references come from the PR
    gate's own parser (standard_checks.pr_body_issue_refs), so code and comments never close an issue."""
    repo_lower = repo.lower()
    return sorted({num for keyword, ref_repo, num, _ in pr_body_issue_refs(body)
                   if keyword != "refs" and (not ref_repo or ref_repo.lower() == repo_lower)})


def extract_milestone_goal(description):
    """Return the Goal: line from a BOARD.md milestone description, or ''."""
    cleaned = strip_comments_and_fences(description)
    for match in GOAL_LINE_RE.finditer(cleaned):
        goal = _sanitize_markdown_line(match.group(1))
        if goal and is_meaningful_value(goal):
            return goal
    return ""


def classify_entry(pr, linked_issues, changelog):
    """Classify a PR changelog entry into security, breaking, fixed, or added."""
    labels = _normalize_labels(pr.get("labels"), context="PR")
    kinds = set()
    pr_kind = (pr.get("kind") or "").strip().lower() if isinstance(pr.get("kind"), str) else ""
    if pr_kind:
        kinds.add(pr_kind)
    for issue in linked_issues:
        labels.update(_normalize_labels(issue.get("labels"), context="issue"))
        issue_kind = (issue.get("kind") or "").strip().lower() if isinstance(issue.get("kind"), str) else ""
        if issue_kind:
            kinds.add(issue_kind)

    title = (pr.get("title") or "").strip() if isinstance(pr.get("title"), str) else ""
    combined = f"{title}\n{changelog}"

    if (
        labels & SECURITY_LABELS
        or any(lbl.startswith(("security:", "security/")) for lbl in labels)
        or SECURITY_TEXT_RE.search(combined)
    ):
        return "security"

    if (
        labels & BREAKING_LABELS
        or any(lbl.startswith(("breaking:", "breaking/")) for lbl in labels)
        or BREAKING_TEXT_RE.search(title)
        or BREAKING_TEXT_RE.search(changelog)
    ):
        return "breaking"

    if (
        labels & FIXED_LABELS
        or "bug" in kinds
        or FIXED_TITLE_RE.search(title)
        or FIXED_CHANGELOG_RE.search(changelog)
    ):
        return "fixed"

    return "added"


def _format_entry(entry):
    refs = []
    if entry["number"] is not None:
        refs.append(f"#{entry['number']}")
    if entry["closed_issues"]:
        issue_list = ", ".join(f"#{n}" for n in entry["closed_issues"])
        refs.append(f"closes {issue_list}")
    suffix = f" ({', '.join(refs)})" if refs else ""
    return f"- {entry['changelog']}{suffix}"


def _valid_repo(repo):
    if not isinstance(repo, str) or not REPO_RE.fullmatch(repo.strip()):
        raise ValueError(f"invalid repo '{repo}'; expected '<org>/<repo>'")
    return repo.strip()


def _valid_tag(tag, label="tag"):
    if not isinstance(tag, str) or not tag.strip() or any(ch.isspace() for ch in tag.strip()):
        raise ValueError(f"invalid {label} '{tag}'")
    return tag.strip()


def render_release_notes(data, *, include_empty=False, host="github.com"):
    """Deterministically render standardized GitHub Release Notes Markdown from structured data."""
    if not isinstance(data, dict):
        raise ValueError("release input must be a JSON object")
    repo = _valid_repo(data.get("repo"))
    tag = _valid_tag(data.get("tag"), "tag")
    prev_tag = _valid_tag(data["prev_tag"], "prev_tag") if data.get("prev_tag") else None

    raw_milestone = data.get("milestone")
    if raw_milestone is not None and not isinstance(raw_milestone, dict):
        raise ValueError("'milestone' must be an object or null")
    milestone = raw_milestone or {}

    raw_issues = data.get("issues")
    if raw_issues is None:
        raw_issues = []
    elif not isinstance(raw_issues, list):
        raise ValueError("'issues' must be a list")

    issues_by_num = {}
    closed_issues = {}
    for idx, item in enumerate(raw_issues):
        if not isinstance(item, dict):
            raise ValueError(f"'issues[{idx}]' must be an object")
        if "pull_request" in item:
            continue
        num = item.get("number")
        if not _is_positive_int(num):
            raise ValueError(f"'issues[{idx}].number' must be a positive integer")
        issues_by_num[num] = item
        raw_state = item.get("state")
        if raw_state is not None and not isinstance(raw_state, str):
            raise ValueError(f"'issues[{idx}].state' must be a string or null")
        state = (raw_state or "closed").strip().lower()
        if state == "closed":
            closed_issues[num] = item

    if "prs" in data and data["prs"] is not None:
        raw_prs = data["prs"]
    elif "merged_prs" in data and data["merged_prs"] is not None:
        raw_prs = data["merged_prs"]
    else:
        raw_prs = []
    if not isinstance(raw_prs, list):
        raise ValueError("'prs' must be a list")

    deduped_prs = {}
    unnumbered_prs = []
    for idx, pr in enumerate(raw_prs):
        if not isinstance(pr, dict):
            raise ValueError(f"'prs[{idx}]' must be an object")
        if _is_unmerged_pr(pr):
            continue
        if _is_exempt_pr_author(pr):
            continue
        pr_labels = _normalize_labels(pr.get("labels"), context=f"prs[{idx}]")
        if pr_labels & IGNORE_RELEASE_LABELS:
            continue
        num = pr.get("number")
        if num is None:
            unnumbered_prs.append(pr)
        elif _is_positive_int(num):
            deduped_prs.setdefault(num, pr)
        else:
            raise ValueError(f"'prs[{idx}].number' must be a positive integer or null")

    ordered_prs = [deduped_prs[n] for n in sorted(deduped_prs)] + unnumbered_prs

    buckets = {key: [] for key, _ in OPTIONAL_SECTIONS}
    for pr in ordered_prs:
        changelog = extract_changelog(pr.get("body"))
        if not changelog:
            continue
        linked_nums = extract_closed_issues(pr.get("body"), repo)
        linked_objs = [issues_by_num[n] for n in linked_nums if n in issues_by_num]
        category = classify_entry(pr, linked_objs, changelog)
        raw_title = pr.get("title")
        title = raw_title.strip() if isinstance(raw_title, str) else ""
        buckets[category].append({
            "number": pr.get("number") if _is_positive_int(pr.get("number")) else None,
            "title": title,
            "changelog": changelog,
            "closed_issues": linked_nums,
        })

    for entries in buckets.values():
        entries.sort(
            key=lambda e: (
                0 if e["number"] is not None else 1,
                e["number"] or 0,
                e["changelog"].lower(),
                e["title"].lower(),
            )
        )

    sections = []

    # 1. Highlights
    goal = extract_milestone_goal(milestone.get("description"))
    top_entries = []
    for key in HIGHLIGHT_PRIORITY:
        for entry in buckets[key]:
            if len(top_entries) < 3:
                top_entries.append(entry)
    highlight_lines = ["## Highlights"]
    if goal:
        highlight_lines.append("")
        highlight_lines.append(goal)
    if top_entries:
        highlight_lines.append("")
        highlight_lines.extend(_format_entry(entry) for entry in top_entries)
    elif not goal:
        highlight_lines.append("")
        highlight_lines.append(f"- Maintenance release for `{tag}`.")
    sections.append("\n".join(highlight_lines))

    # 2-5. Added, Fixed, Breaking & Upgrade Notes, Security
    for key, heading in OPTIONAL_SECTIONS:
        entries = buckets[key]
        if not entries and not include_empty:
            continue
        block = [f"## {heading}", ""]
        if entries:
            block.extend(_format_entry(entry) for entry in entries)
        else:
            block.append("- None.")
        sections.append("\n".join(block))

    # 6. Milestone & Full Diff
    footer = ["## Milestone & Full Diff", ""]
    m_title = _sanitize_markdown_line(milestone.get("title")) if isinstance(milestone.get("title"), str) else ""
    raw_m_url = milestone.get("html_url") or milestone.get("url")
    m_url = raw_m_url.strip() if isinstance(raw_m_url, str) else ""
    if m_title and m_url:
        footer.append(f"- Milestone: [{m_title}]({m_url})")
    elif m_title:
        footer.append(f"- Milestone: {m_title}")

    if closed_issues:
        issue_links = []
        for num in sorted(closed_issues):
            raw_url = closed_issues[num].get("html_url") or closed_issues[num].get("url")
            url = raw_url.strip() if isinstance(raw_url, str) and raw_url.strip() else f"https://{host}/{repo}/issues/{num}"
            issue_links.append(f"[#{num}]({url})")
        footer.append(f"- Closed issues ({len(closed_issues)}): {', '.join(issue_links)}")
    else:
        footer.append("- Closed issues: 0")

    if prev_tag:
        compare_url = f"https://{host}/{repo}/compare/{quote(prev_tag, safe='')}...{quote(tag, safe='')}"
        footer.append(f"- Full Diff: [{prev_tag}...{tag}]({compare_url})")

    sections.append("\n".join(footer))
    return "\n\n".join(sections) + "\n"


def _gh_api(endpoint, *, host="github.com", paginate=False, timeout=60):
    cmd = [os.environ.get("APP_RUN_GH", "gh"), "api", "--hostname", host]
    if paginate:
        cmd.extend(["--paginate", "--slurp"])
    cmd.append(endpoint)
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout)
    except (subprocess.TimeoutExpired, OSError) as exc:
        raise RuntimeError(f"gh api {endpoint} failed: {exc}") from None
    if proc.returncode != 0:
        detail = (proc.stderr or "").strip().splitlines()
        msg = detail[-1][:200] if detail else f"exit {proc.returncode}"
        raise RuntimeError(f"gh api {endpoint} failed: {msg}")
    try:
        parsed = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"gh api {endpoint} returned invalid JSON: {exc}") from None
    if paginate and isinstance(parsed, list):
        flattened = []
        for page in parsed:
            if isinstance(page, list):
                flattened.extend(page)
            elif page is not None:
                flattened.append(page)
        return flattened
    return parsed


def _commit_dates(commit_obj):
    dates = []
    inner = commit_obj.get("commit") if isinstance(commit_obj, dict) else None
    if not isinstance(inner, dict):
        return dates
    for role in ("author", "committer"):
        actor = inner.get(role)
        if isinstance(actor, dict):
            ts = _parse_iso_timestamp(actor.get("date"))
            if ts is not None:
                dates.append(ts)
    return dates


def _fetch_compare_commits(repo, prev_tag, tag, *, host="github.com"):
    """Paginate compare commits and fail loud if GitHub truncates commits below total_commits."""
    shas = set()
    dates = []
    total_commits = None
    ref_range = f"{quote(prev_tag, safe='')}...{quote(tag, safe='')}"

    for page in range(1, COMPARE_MAX_PAGES + 1):
        resp = _gh_api(
            f"repos/{repo}/compare/{ref_range}?per_page={COMPARE_PER_PAGE}&page={page}",
            host=host,
            paginate=False,
        )
        if not isinstance(resp, dict):
            raise RuntimeError(f"compare {prev_tag}...{tag} returned non-object response")
        if total_commits is None and "total_commits" in resp:
            if type(resp["total_commits"]) is not int or resp["total_commits"] < 0:
                raise RuntimeError(f"compare {prev_tag}...{tag} returned invalid total_commits")
            total_commits = resp["total_commits"]
        if page == 1:
            dates.extend(_commit_dates(resp.get("base_commit")))
        commits = resp.get("commits")
        if not isinstance(commits, list):
            raise RuntimeError(f"compare {prev_tag}...{tag} returned invalid commits list")
        before = len(shas)
        for commit in commits:
            if isinstance(commit, dict) and isinstance(commit.get("sha"), str) and commit["sha"]:
                shas.add(commit["sha"])
                dates.extend(_commit_dates(commit))
        if not commits or len(commits) < COMPARE_PER_PAGE:
            break
        if type(total_commits) is int and len(shas) >= total_commits:
            break
        if len(shas) == before:
            break

    if type(total_commits) is int and total_commits > len(shas):
        raise RuntimeError(
            f"compare {prev_tag}...{tag} truncated: fetched {len(shas)} of {total_commits} commits"
        )
    return shas, dates


def _fetch_relevant_prs(
    repo,
    m_num,
    closed_issue_nums,
    milestone_pr_nums,
    compare_shas,
    window_since,
    *,
    host="github.com",
    max_pr_pages=DEFAULT_MAX_PR_PAGES,
):
    """Fetch merged PRs relevant to the milestone or compare range using bounded page-by-page reads."""
    selected = {}

    if compare_shas or closed_issue_nums:
        exhausted_in_window = False
        for page in range(1, max_pr_pages + 1):
            page_prs = _gh_api(
                f"repos/{repo}/pulls?state=closed&sort=updated&direction=desc&per_page={PR_PER_PAGE}&page={page}",
                host=host,
                paginate=False,
            )
            if not isinstance(page_prs, list):
                raise RuntimeError(f"closed PR page {page} returned non-list response")
            if not page_prs:
                break

            oldest_updated = None
            for pr in page_prs:
                if not isinstance(pr, dict):
                    continue
                updated_ts = _parse_iso_timestamp(pr.get("updated_at"))
                if updated_ts is not None and (oldest_updated is None or updated_ts < oldest_updated):
                    oldest_updated = updated_ts
                if not pr.get("merged_at"):
                    continue
                pr_num = pr.get("number")
                if not _is_positive_int(pr_num):
                    continue
                pr_milestone = pr.get("milestone") if isinstance(pr.get("milestone"), dict) else {}
                in_milestone = pr_milestone.get("number") == m_num or pr_num in milestone_pr_nums
                closes_milestone_issue = bool(set(extract_closed_issues(pr.get("body"), repo)) & closed_issue_nums)
                in_compare = bool(compare_shas and pr.get("merge_commit_sha") in compare_shas)
                if in_milestone or closes_milestone_issue or in_compare:
                    selected[pr_num] = pr

            if len(page_prs) < PR_PER_PAGE:
                break
            if window_since is not None and oldest_updated is not None and oldest_updated < window_since:
                break
            if page == max_pr_pages:
                exhausted_in_window = True

        if exhausted_in_window:
            raise RuntimeError(
                f"closed PR scan hit bound ({max_pr_pages} pages of {PR_PER_PAGE}) "
                "before leaving the release window"
            )

    for pr_num in sorted(milestone_pr_nums):
        if pr_num in selected:
            continue
        pr = _gh_api(f"repos/{repo}/pulls/{pr_num}", host=host, paginate=False)
        if isinstance(pr, dict) and pr.get("merged_at"):
            selected[pr_num] = pr

    return [selected[n] for n in sorted(selected)]


def fetch_github_data(repo, milestone_title, tag, prev_tag=None, *, host="github.com", max_pr_pages=DEFAULT_MAX_PR_PAGES):
    """Fetch milestone, closed issues and merged PRs via gh api under the caller's App helper token."""
    if not os.environ.get("GH_TOKEN"):
        raise RuntimeError(
            "refused: no GH_TOKEN; run under the org's App-token wrapper (BOARD.md, API budget). "
            "The owner login is never used."
        )
    repo = _valid_repo(repo)
    tag = _valid_tag(tag, "tag")
    prev_tag = _valid_tag(prev_tag, "prev_tag") if prev_tag else None

    milestones = _gh_api(f"repos/{repo}/milestones?state=all&per_page=100", host=host, paginate=True)
    if not isinstance(milestones, list):
        raise RuntimeError(f"milestones lookup for {repo} returned non-list response")
    milestone = next((m for m in milestones if isinstance(m, dict) and m.get("title") == milestone_title), None)
    if milestone is None:
        raise RuntimeError(f"milestone '{milestone_title}' not found in {repo}")
    m_num = milestone.get("number")
    if not _is_positive_int(m_num):
        raise RuntimeError(f"milestone '{milestone_title}' has invalid number")

    issues = _gh_api(
        f"repos/{repo}/issues?milestone={m_num}&state=closed&per_page=100",
        host=host,
        paginate=True,
    )
    if not isinstance(issues, list):
        raise RuntimeError(f"milestone issues lookup for {repo} returned non-list response")

    closed_issue_nums = set()
    milestone_pr_nums = set()
    window_dates = []
    for item in issues:
        if not isinstance(item, dict) or not _is_positive_int(item.get("number")):
            continue
        if "pull_request" in item:
            milestone_pr_nums.add(item["number"])
        else:
            closed_issue_nums.add(item["number"])
            for field in ("created_at", "closed_at"):
                ts = _parse_iso_timestamp(item.get(field))
                if ts is not None:
                    window_dates.append(ts)

    compare_shas = set()
    if prev_tag:
        compare_shas, compare_dates = _fetch_compare_commits(repo, prev_tag, tag, host=host)
        window_dates.extend(compare_dates)

    window_since = (min(window_dates) - timedelta(days=1)) if window_dates else None
    selected_prs = _fetch_relevant_prs(
        repo,
        m_num,
        closed_issue_nums,
        milestone_pr_nums,
        compare_shas,
        window_since,
        host=host,
        max_pr_pages=max_pr_pages,
    )

    return {
        "repo": repo,
        "tag": tag,
        "prev_tag": prev_tag,
        "milestone": {
            "title": milestone.get("title", ""),
            "description": milestone.get("description") or "",
            "html_url": milestone.get("html_url") or "",
        },
        "issues": issues,
        "prs": selected_prs,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description="Generate standardized GitHub Release Notes.")
    parser.add_argument("--input", type=Path, help="Offline JSON input file with milestone, issues, and merged PRs.")
    parser.add_argument("--repo", help="Repository in '<org>/<repo>' format.")
    parser.add_argument("--milestone", help="Milestone title to fetch in live mode.")
    parser.add_argument("--tag", help="Release tag (e.g. v0.2.0).")
    parser.add_argument("--prev-tag", help="Previous release tag for Full Diff compare link.")
    parser.add_argument("--include-empty", action="store_true", help="Include empty optional sections.")
    parser.add_argument("--host", default=os.environ.get("GH_HOST", "github.com"), help="GitHub host.")
    parser.add_argument("--output", type=Path, help="Write Markdown output to this UTF-8 file instead of stdout.")
    args = parser.parse_args(argv)

    try:
        if args.input is not None:
            try:
                data = json.loads(args.input.read_text(encoding="utf-8"))
            except (OSError, UnicodeError, json.JSONDecodeError) as exc:
                raise ValueError(f"cannot read input JSON {args.input}: {exc}") from None
            if not isinstance(data, dict):
                raise ValueError("input JSON root must be an object")
            if args.repo:
                data["repo"] = args.repo
            if args.tag:
                data["tag"] = args.tag
            if args.prev_tag:
                data["prev_tag"] = args.prev_tag
        else:
            if not (args.repo and args.milestone and args.tag):
                raise ValueError("live mode requires --repo, --milestone, and --tag (or pass --input <json>)")
            data = fetch_github_data(args.repo, args.milestone, args.tag, args.prev_tag, host=args.host)

        notes = render_release_notes(data, include_empty=args.include_empty, host=args.host)
    except (ValueError, RuntimeError) as exc:
        print(f"release_notes error: {exc}", file=sys.stderr)
        return 1

    if args.output is not None:
        try:
            args.output.write_text(notes, encoding="utf-8", newline="\n")
        except OSError as exc:
            print(f"release_notes error: cannot write output file {args.output}: {exc}", file=sys.stderr)
            return 1
    else:
        sys.stdout.write(notes)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
