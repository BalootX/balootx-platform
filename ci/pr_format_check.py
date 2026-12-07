"""Check PR metadata from the GitHub Actions event without echoing its values."""

import argparse
from bisect import bisect_left
from collections import defaultdict
from html import unescape
import json
from pathlib import Path
import re
import sys


DEPENDENCY_BOTS = {"dependabot[bot]", "renovate[bot]", "app/dependabot", "app/renovate"}
TITLE_LIMIT = 70
STATUS = r"(?:wip|draft|do\s+not\s+merge|dnm|todo|blocked|in\s+progress)"
# A trailing status followed by a colon is also a tag in BalootX.
STATUS_TAG = re.compile(
    rf"^(?:[\[(]{STATUS}[\])]|{STATUS}(?:$|\s*(?::|[-–—]\s+)))"
    rf"|(?:[\[(]{STATUS}[\])]|(?:\s+[-–—|/]\s+|\s*:\s*){STATUS}|\s{STATUS}\s*:)$",
    re.I,
)
LINE_BREAK = re.compile(r"[\r\n\v\f\x85\u2028\u2029]")
ISO_DATE = re.compile(r"\b\d{4}-\d{2}-\d{2}\b")
FIELDS = ("What", "Why", "Test", "Changelog")
FIELD_NAMES = "|".join(FIELDS)
EMPHASIS = r"(?P<em>\*{1,3}|_{1,3})"
SEPARATOR = r"(?:(?P=em):|:(?P=em)?)"
FIELD = re.compile(
    rf"^(?:{EMPHASIS}(?P<formatted>{FIELD_NAMES}){SEPARATOR}|(?P<plain>{FIELD_NAMES}):)(?P<value>.*)$"
)
NO_ISSUE = re.compile(
    rf"^(?:{EMPHASIS}no issue{SEPARATOR}|no issue:)(?P<reason>.*)$", re.I
)
ISSUE = re.compile(
    r"^(?P<marks>(?:\*{1,3}|_{1,3}){0,2})(?:closes|refs)\s+(?:[\w.-]+/[\w.-]+)?#[1-9]\d*",
    re.I,
)
ISSUE_END = re.compile(r"$|[\s,;:)\]]|\.(?=$|[\s)\]])")
HTML_TAG = re.compile(r"</?[A-Za-z][A-Za-z0-9-]*(?:\s+[^<>]*)?\s*/?>")
MARKDOWN_LINK = re.compile(
    r"!?\[([^\]]*)\](?:\((?:[^()\n]|\([^()\n]*\))*\)|\[[^\]]*\])"
)
HEADING = re.compile(r"^#{1,6}(?:\s|$)")
RULE = re.compile(r"^(?:[-*_]\s*){3,}$")
FENCE = re.compile(r"(`{3,}|~{3,})(.*)")
QUOTE = re.compile(r" {0,3}>[ \t]?")
QUOTE_CONTINUATION = re.compile(r"[ \t]*>[ \t]?")
LIST_PREFIX = re.compile(r"[ \t]*(?:[-*+]|\d+[.)])[ \t]+")
CONTAINER = re.compile(r"^(?:>\s*|(?:[-*+]|\d+[.)])\s+)+")
PREFIX = re.compile(r"^(?:>\s*|(?:#{1,6}|[-*+]|\d+[.)])\s+)+")
EMPTY_LIST_MARKER = re.compile(r"^\d+[.)]$")
MARKUP = re.compile(r"<!--|`+")
BACKTICKS = re.compile(r"`+")
CODE_LINE_END = re.compile(r"[\r\n]")


def scan_inline(text, *, fold_at_depth=None):
    """Strip comments, or fold code spans within a Markdown paragraph."""
    fold_code = fold_at_depth is not None
    if "<!--" not in text and not (fold_code and "`" in text):
        return text, False
    output = []
    cursor = 0
    line_end = 0
    runs = defaultdict(list)
    while match := MARKUP.search(text, cursor):
        output.extend(text[cursor : match.start()])
        cursor = match.end()
        if match[0] == "<!--":
            if fold_code:
                end = text.find("-->", cursor)
                cursor = len(text) if end < 0 else end + 3
                output.extend(text[match.start() : cursor])
                continue
            while True:
                end = text.find("-->", cursor)
                if end < 0:
                    return "".join(output), True
                cursor = end + 3
                # Removing a comment can join two parts of another opener.
                overlap = next(
                    (
                        size
                        for size in (3, 2, 1)
                        if output[-size:] == list("<!--"[:size])
                        and text.startswith("<!--"[size:], cursor)
                    ),
                    0,
                )
                if not overlap:
                    break
                del output[-overlap:]
                cursor += 4 - overlap
            continue

        start = match.start()
        slash = len(output)
        while slash and output[slash - 1] == "\\":
            slash -= 1
        if (len(output) - slash) % 2:
            output.append("`")
            start += 1
        size = cursor - start
        if not size:
            continue
        if start >= line_end:
            newline = None if fold_code else CODE_LINE_END.search(text, start)
            line_end = newline.start() if newline else len(text)
            runs.clear()
            for run in BACKTICKS.finditer(text, start, line_end):
                runs[len(run[0])].append(run.start())
        candidates = runs[size]
        closer = bisect_left(candidates, cursor)
        if closer < len(candidates):
            cursor = candidates[closer] + size
        span = text[start:cursor]
        if fold_code and CODE_LINE_END.search(span):
            first, *rest = re.split(r"\r\n|[\r\n]", span)
            span = " ".join(
                [first, *(block_line(line, fold_at_depth, lazy=True) for line in rest)]
            )
        output.extend(span)

    output.extend(text[cursor:])
    return "".join(output), False


def opens_fence(text):
    match = FENCE.fullmatch(text)
    if match and (match[1][0] == "~" or "`" not in match[2]):
        return match[1]
    return None


def advance_columns(columns, prefix):
    offset = columns % 4
    return columns - offset + len((" " * offset + prefix).expandtabs(4))


def line_layout(line):
    depth = columns = position = 0
    while True:
        if quote := QUOTE.match(line, position):
            depth += 1
            columns = 0
            position = quote.end()
        elif item := LIST_PREFIX.match(line, position):
            columns = advance_columns(columns, item[0])
            position = item.end()
        else:
            break
    line = line[position:]
    content = line.lstrip(" \t")
    indent = advance_columns(columns, line[: len(line) - len(content)])
    return depth, columns, indent, content


def block_line(line, quote_depth, *, lazy=False):
    position = 0
    for _ in range(quote_depth):
        quote = QUOTE_CONTINUATION.match(line, position)
        if not quote:
            if not lazy:
                return None
            break
        position = quote.end()
    return line[position:].rstrip("\r\n")


def indentation(line):
    return len(line[: len(line) - len(line.lstrip(" \t"))].expandtabs(4))


def fold_paragraph(lines, start, depth, list_indent):
    # A code span may cross soft line breaks within a paragraph. A blank line
    # or the start of another block stops the search for its closing delimiter.
    end = start + 1
    while end < len(lines):
        line = block_line(lines[end], depth, lazy=True)
        indent = indentation(line) - list_indent
        text = line.lstrip(" \t")
        if not text:
            break
        if indent < 4 and (
            QUOTE.match(text)
            or LIST_PREFIX.match(text)
            or HEADING.match(text)
            or RULE.fullmatch(text)
            or opens_fence(text)
        ):
            break
        end += 1
    if end > start + 1:
        folded, _ = scan_inline("".join(lines[start:end]), fold_at_depth=depth)
        normalized = folded.splitlines(keepends=True)
        lines[start:end] = normalized
        end = start + len(normalized)
    return end


def prose_blocks(body):
    """Yield prose with comments removed and None for each code block."""
    block = None
    paragraph = False
    quote_depth = 0
    lists = []
    comment = False
    prefix = ""
    visible = []
    lines = body.splitlines(keepends=True)
    position = folded_until = 0
    while position < len(lines):
        start = position
        line = lines[position]
        position += 1
        if block:
            depth, min_indent, max_indent, marker = block
            candidate = block_line(line, depth)
            if candidate is not None and (
                not candidate.strip() or indentation(candidate) >= min_indent
            ):
                content = candidate.lstrip(" \t")
                if (
                    marker
                    and indentation(candidate) <= max_indent
                    and content.startswith(marker)
                    and not content.lstrip(marker[0]).strip(" \t")
                ):
                    block = None
                continue
            block = None

        if comment:
            end = line.find("-->")
            if end < 0:
                continue
            line = line[end + 3 :]
            if prefix.endswith(("<", "!", "-", "\\")) or "`" in prefix:
                line = prefix + line
            else:
                visible.append(prefix)
            prefix = ""
        else:
            depth, item_indent, indent, content = line_layout(line.rstrip("\r\n"))
            if depth != quote_depth and line.strip():
                quote_depth = depth
                lists.clear()
                paragraph = False
            quoted = block_line(line, depth)
            leading = indentation(quoted if quoted is not None else line)
            if content.strip():
                while lists and leading < lists[-1]:
                    lists.pop()
                    paragraph = False
            list_indent = lists[-1] if lists else 0
            if content.strip() and leading >= list_indent + 4 and not paragraph:
                block = depth, list_indent + 4, 0, None
            else:
                if item_indent:
                    lists.append(item_indent)
                    list_indent = item_indent
                if marker := opens_fence(content):
                    max_indent = 3 if list_indent == 0 and indent <= 3 else indent + 3
                    block = depth, list_indent, max_indent, marker
            if block:
                if visible:
                    yield "".join(visible)
                    visible.clear()
                paragraph = False
                yield None
                continue
            if (
                start >= folded_until
                and "`" in line
                and content
                and not HEADING.match(content)
            ):
                folded_until = fold_paragraph(lines, start, depth, list_indent)
                line = lines[start]
            paragraph = bool(
                content.strip()
                and not HEADING.match(content)
                and not RULE.fullmatch(content)
            )

        cleaned, comment = scan_inline(line)
        if comment:
            prefix = cleaned
        elif cleaned:
            visible.append(cleaned)
    if visible or prefix:
        yield "".join(visible) + prefix


def active_blocks(body):
    # Removing a comment can expose a new delimiter. Keep fence boundaries so
    # removing an example cannot turn the prose on its two sides into one value.
    pending = [body] if body else []
    while pending:
        block = pending.pop()
        if block is None:
            yield None
            continue
        parts = list(prose_blocks(block))
        if parts == [block]:
            yield block
        else:
            pending.extend(reversed(parts))


def has_value(text):
    for block in active_blocks(text):
        if block is None:
            continue
        for line in block.splitlines():
            line = line.strip()
            row = PREFIX.sub("", line).strip()
            if (
                not row
                or RULE.fullmatch(line)
                or RULE.fullmatch(row)
                or EMPTY_LIST_MARKER.fullmatch(row)
            ):
                continue
            if opens_fence(row):
                continue
            visible = MARKDOWN_LINK.sub(r"\1", row)
            visible = unescape(HTML_TAG.sub(" ", visible))
            if any(char.isalnum() for char in visible):
                return True
    return False


def is_issue_link(row):
    if match := ISSUE.match(row):
        tail = row[match.end() :]
        closing = match["marks"][::-1]
        if closing:
            for ending in (closing, "." + closing):
                if tail.startswith(ending) and ISSUE_END.match(tail[len(ending) :]):
                    return True
        return bool(ISSUE_END.match(tail))
    reason = NO_ISSUE.match(row)
    return bool(reason and has_value(reason["reason"]))


def body_metadata(body):
    has_link = None
    fields = {}
    pending = None
    for block in active_blocks(body):
        if block is None:
            if has_link is None:
                has_link = False
            pending = None
            continue
        for line in block.splitlines():
            line = line.strip()
            row = PREFIX.sub("", line).strip()
            if not row or RULE.fullmatch(line) or RULE.fullmatch(row):
                continue
            if has_link is None:
                has_link = is_issue_link(row)
            if match := FIELD.match(row):
                name = match["formatted"] or match["plain"]
                value = match["value"].strip()
                pending = None
                if has_value(value):
                    fields.setdefault(name, value)
                else:
                    pending = name
            elif pending:
                if HEADING.match(CONTAINER.sub("", line).strip()) or is_issue_link(row):
                    pending = None
                elif has_value(row):
                    fields.setdefault(pending, row)
                    pending = None
    return has_link, fields


def body_errors(body):
    has_link, fields = body_metadata(body)
    if not has_link:
        yield "Start the body with Closes #n, Refs #n, or No issue: <reason>."
    for name in FIELDS:
        if name not in fields:
            yield f"Fill in {name}: (HTML template comments do not count)."


def title_errors(title):
    cleaned = title.strip()
    if not cleaned:
        yield "PR title is empty."
        return
    if LINE_BREAK.search(title):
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
