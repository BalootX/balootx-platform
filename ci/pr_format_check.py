"""Check PR metadata from the GitHub Actions event without echoing its values."""

import argparse
from bisect import bisect_left
from html import unescape
import json
from pathlib import Path
import re
import sys
import unicodedata


DEPENDENCY_BOTS = {"dependabot[bot]", "renovate[bot]", "app/dependabot", "app/renovate"}
TITLE_LIMIT = 70
STATUS = r"(?:wip|draft|do\s+not\s+merge|dnm|todo|blocked|in\s+progress)"
STATUS_TAG = re.compile(
    rf"^(?:[\[(]\s*{STATUS}\s*[\])]|{STATUS}\s*(?::|[-\u2013\u2014]\s)|{STATUS}$)"
    rf"|(?:[\[(]\s*{STATUS}\s*[\])]"
    rf"|(?:\s[-\u2013\u2014|/]\s+|:\s*){STATUS}:?"
    rf"|(?<![\w/.-]){STATUS}\s*:)[\s.!]*$",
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
CODE_MASK = "\x00"
ISSUE_REF = re.compile(
    rf"(?i)(?<![\w{CODE_MASK}])(?P<keyword>close[sd]?|fix(?:e[sd])?|resolve[sd]?|refs)\s+"
    r"(?:[\w.-]+/[\w.-]+)?#[1-9]\d*(?=$|[\s,;:)\]]|\.(?=$|[\s)\]]))"
)
LINK_KEYWORDS = frozenset({"closes", "refs"})
HTML_TAG = re.compile(r"</?[A-Za-z][A-Za-z0-9-]*(?:/|\s[^<>]*)?>")
MARKDOWN_LINK = re.compile(
    r"!?\[([^\[\]\n]*)\](?:\([^()\n]*(?:\([^()\n]*\)[^()\n]*)*\)|\[[^\[\]\n]*\])"
)
ORDERED_PREFIX = re.compile(r"^\d+[.)](?:\s+|$)")
PREFIX = re.compile(r"^(?:>\s*|(?:#{1,6}|[-*+]|\d+[.)])\s+)+")
RULE = re.compile(r"^(?:[-*_]\s*){3,}$")
FENCE = re.compile(r"^ {0,3}(?P<marker>`{3,}|~{3,})(?P<info>.*)$")
LINE_CHUNK = re.compile(r"[^\r\n]*(?:\r\n|\r|\n)|[^\r\n]+$")
ATX_HEADING = re.compile(r"#{1,6}(?:[ \t]|$)")
THEMATIC_BREAK = re.compile(r"(?:(?:\*[ \t]*){3,}|(?:-[ \t]*){3,}|(?:_[ \t]*){3,})$")
LIST_MARKER = re.compile(r"(?:[-*+]|(?P<digits>\d{1,9})[.)])(?=[ \t]|$)")
BLANK_RUN = re.compile(r"[ \t]*")
INLINE_SAFE = re.compile(r"[^\\`<!-]+")
NON_LINE_BREAK = re.compile(r"[^\r\n]")


def strip_prefixes(text):
    """Remove leading blockquote, heading, and list markers repeatedly."""
    current = text.strip()
    while current:
        trimmed = PREFIX.sub("", current).strip()
        if trimmed == current:
            break
        current = trimmed
    return current


def normalize_row(line):
    stripped = line.strip()
    if not stripped or RULE.fullmatch(stripped):
        return ""
    cleaned = strip_prefixes(stripped)
    if not cleaned or RULE.fullmatch(cleaned):
        return ""
    return cleaned


def opens_fence(text):
    match = FENCE.match(text)
    if not match:
        return None
    marker = match["marker"]
    if marker[0] == "`" and "`" in match["info"]:
        return None
    return marker[0], len(marker)


def scan_inline(text):
    """Remove HTML comments and mask inline code spans in a single linear pass."""
    backtick_runs = {}
    length = len(text)
    index = 0
    while index < length:
        if text[index] == "`":
            end = index
            while end < length and text[end] == "`":
                end += 1
            backtick_runs.setdefault(end - index, []).append((index, end))
            index = end
        else:
            index += 1

    run_offsets = {}
    visible = []
    masked = []

    def emit(raw, hidden=None):
        visible.append(raw)
        masked.append(raw if hidden is None else hidden)

    cursor = 0
    while cursor < length:
        plain = INLINE_SAFE.match(text, cursor)
        if plain:
            emit(plain.group())
            cursor = plain.end()
            continue

        char = text[cursor]
        if char == "\\":
            if visible and visible[-1] == "\\":
                visible[-1] = masked[-1] = "\\\\"
            else:
                emit("\\")
            cursor += 1
            continue

        if char == "`":
            if visible and visible[-1] == "\\":
                visible[-1] = masked[-1] = "\\`"
                cursor += 1
                continue
            end = cursor
            while end < length and text[end] == "`":
                end += 1
            width = end - cursor
            candidates = backtick_runs.get(width, ())
            offset = run_offsets.get(width, 0)
            while offset < len(candidates) and candidates[offset][0] < end:
                offset += 1
            run_offsets[width] = offset
            if offset < len(candidates):
                close_end = candidates[offset][1]
                emit(
                    text[cursor:close_end],
                    text[cursor:end]
                    + NON_LINE_BREAK.sub(CODE_MASK, text[end:close_end]),
                )
                cursor = close_end
            else:
                emit(text[cursor:end])
                cursor = end
            continue

        if text.startswith("<!--", cursor):
            close = text.find("-->", cursor + 4)
            if close < 0:
                return "".join(visible), "".join(masked), True
            cursor = close + 3
            while cursor < length:
                if visible[-3:] == ["<", "!", "-"] and text.startswith("-", cursor):
                    del visible[-3:], masked[-3:]
                    cursor += 1
                elif visible[-2:] == ["<", "!"] and text.startswith("--", cursor):
                    del visible[-2:], masked[-2:]
                    cursor += 2
                elif visible[-1:] == ["<"] and text.startswith("!--", cursor):
                    del visible[-1:], masked[-1:]
                    cursor += 3
                else:
                    break
                close = text.find("-->", cursor)
                if close < 0:
                    return "".join(visible), "".join(masked), True
                cursor = close + 3
            continue

        emit(char)
        cursor += 1

    return "".join(visible), "".join(masked), False


def measure_indent(line, pos, col):
    end = BLANK_RUN.match(line, pos).end()
    if "\t" not in line[pos:end]:
        return end - pos, end
    start = col
    for char in line[pos:end]:
        col += 1 if char == " " else 4 - col % 4
    return col - start, end


def start_cursor(line):
    indent, pos = measure_indent(line, 0, 0)
    return pos, 0, indent


def advance_container(width, line, cursor):
    pos, col, indent = cursor
    length = len(line)
    if width == 0:
        if indent > 3 or pos >= length or line[pos] != ">":
            return None
        col += indent + 1
        pos += 1
        extra = 0
        next_char = line[pos : pos + 1]
        if next_char == " ":
            col += 1
            pos += 1
        elif next_char == "\t":
            extra = 3 - col % 4
            col += 1
            pos += 1
        if line[pos : pos + 1] not in (" ", "\t"):
            return pos, col, extra
        more, pos = measure_indent(line, pos, col + extra)
        return pos, col, extra + more
    if pos >= length:
        return pos, col + indent, 0
    if indent >= width:
        return pos, col + width, indent - width
    return None


def is_thematic_break(line, pos, cache):
    char = line[pos]
    if char not in "*-_":
        return False
    if char not in cache:
        found = end = len(line)
        for _ in range(3):
            found = line.rfind(char, 0, end)
            if found < 0:
                break
            end = found
        cache[char] = (len(line.rstrip(" \t" + char)), found)
    tail_start, third_last = cache[char]
    return tail_start <= pos <= third_last


def open_container(line, cursor, break_cache):
    pos, col, indent = cursor
    length = len(line)
    if indent > 3 or pos >= length:
        return None
    if line[pos] == ">":
        return 0, advance_container(0, line, cursor)
    match = LIST_MARKER.match(line, pos)
    if not match or is_thematic_break(line, pos, break_cache):
        return None
    marker_len = match.end() - pos
    gap, content_pos = measure_indent(line, match.end(), col + indent + marker_len)
    if content_pos >= length or gap >= 5:
        width = indent + marker_len + 1
        return width, (content_pos, col + width, gap - 1 if content_pos < length else 0)
    width = indent + marker_len + gap
    return width, (content_pos, col + width, 0)


def starts_new_block(line, cursor, in_paragraph):
    pos, _, indent = cursor
    if pos >= len(line):
        return True
    if indent > 3:
        return False
    rest = line[pos:]
    if (
        rest[0] == ">"
        or rest.startswith("<!--")
        or ATX_HEADING.match(rest)
        or THEMATIC_BREAK.match(rest)
        or opens_fence(rest) is not None
    ):
        return True
    marker = LIST_MARKER.match(rest)
    if not marker or not in_paragraph:
        return bool(marker)
    return bool(rest[marker.end() :].strip()) and marker["digits"] in (None, "1")


def continues_paragraph(line, containers):
    body = line.rstrip("\r\n")
    cursor = start_cursor(body)
    for width in containers:
        if cursor[0] >= len(body):
            return False
        advanced = advance_container(width, body, cursor)
        if advanced is None:
            return not starts_new_block(body, cursor, False)
        cursor = advanced
    return not starts_new_block(body, cursor, True)


def scan_pass(lines):
    """Run one CommonMark-aware pass over lines and code-block sentinels."""
    output = []
    rows = []
    containers = []
    quote_indexes = []
    fence = None
    indented_code = False
    carry = None
    total = len(lines)
    idx = 0

    def emit_code_boundary():
        if not output or output[-1] is not None:
            output.append(None)
            rows.append(None)

    def emit_inline(text, heading=False):
        nonlocal carry
        visible, masked, unclosed = scan_inline(text)
        if unclosed:
            cut = visible.rfind("\n") + 1
            carry = visible[cut:]
            visible = visible[:cut]
            masked = masked[:cut]
        if visible:
            output.append(visible)
            for raw, hidden in zip(
                LINE_CHUNK.findall(visible), LINE_CHUNK.findall(masked)
            ):
                rows.append((raw.rstrip("\r\n"), hidden.rstrip("\r\n"), heading))

    def emit_paragraph(text):
        nonlocal idx
        chunks = [text]
        while (
            idx < total
            and lines[idx] is not None
            and continues_paragraph(lines[idx], containers)
        ):
            chunks.append(lines[idx])
            idx += 1
        emit_inline("".join(chunks))

    while idx < total:
        line = lines[idx]
        idx += 1

        if carry is not None:
            close = -1 if line is None else line.find("-->")
            if close >= 0:
                rejoined = carry + line[close + 3 :]
                carry = None
                if rejoined.strip():
                    emit_paragraph(rejoined)
                elif rejoined:
                    output.append(rejoined)
            continue

        body = "" if line is None else line.rstrip("\r\n")
        cursor = start_cursor(body)
        matched = 0
        while matched < len(containers):
            if cursor[0] >= len(body):
                at = bisect_left(quote_indexes, matched)
                stop = quote_indexes[at] if at < len(quote_indexes) else len(containers)
                if stop > matched:
                    cursor = (cursor[0], cursor[1] + cursor[2], 0)
                    matched = stop
                break
            advanced = advance_container(containers[matched], body, cursor)
            if advanced is None:
                break
            cursor = advanced
            matched += 1

        all_matched = matched == len(containers)
        if fence is not None:
            if all_matched:
                if line is not None:
                    emit_code_boundary()
                    closer = body[cursor[0] :].rstrip(" \t")
                    if (
                        cursor[2] <= 3
                        and len(closer) >= fence[1]
                        and closer == fence[0] * len(closer)
                    ):
                        fence = None
                continue
            fence = None

        if indented_code:
            if all_matched and cursor[0] < len(body) and cursor[2] >= 4:
                emit_code_boundary()
                continue
            indented_code = False

        del containers[matched:]
        del quote_indexes[bisect_left(quote_indexes, matched) :]

        if line is not None:
            break_cache = {}
            while (opened := open_container(body, cursor, break_cache)) is not None:
                if opened[0] == 0:
                    quote_indexes.append(len(containers))
                containers.append(opened[0])
                cursor = opened[1]

        rest = body[cursor[0] :]
        indent = cursor[2]
        if line is None:
            emit_code_boundary()
        elif not rest:
            if line.strip():
                emit_inline(line)
            else:
                output.append(line)
        elif indent >= 4:
            indented_code = True
            emit_code_boundary()
        elif (opened_fence := opens_fence(rest)) is not None:
            fence = opened_fence
            emit_code_boundary()
        elif rest.startswith("<!--"):
            chunks = [line]
            if "-->" not in line[line.find("<!--") + 4 :]:
                while idx < total:
                    nxt = "\n" if lines[idx] is None else lines[idx]
                    chunks.append(nxt)
                    idx += 1
                    if "-->" in nxt:
                        break
            emit_inline("".join(chunks))
        elif ATX_HEADING.match(rest):
            emit_inline(line, heading=True)
        elif THEMATIC_BREAK.match(rest):
            emit_inline(line)
        else:
            emit_paragraph(line)

    if carry:
        emit_inline(carry)
    return output, rows


def scan_document(text):
    """Iterate scan_pass until comment removal exposes no new delimiters."""
    if not text:
        return [], []
    items = LINE_CHUNK.findall(text)
    while True:
        output, rows = scan_pass(items)
        rebuilt = []
        prose = []
        for piece in (*output, None):
            if piece is None:
                if prose:
                    rebuilt.extend(LINE_CHUNK.findall("".join(prose)))
                    prose.clear()
                rebuilt.append(None)
            else:
                prose.append(piece)
        rebuilt.pop()
        if rebuilt == items:
            return output, rows
        items = rebuilt


def is_punctuation(char):
    return unicodedata.category(char)[0] in "PS"


def resolve_emphasis(text):
    """Strip matched CommonMark * and _ emphasis delimiters in linear time."""
    pieces = []
    openers = []
    floor = {}
    length = len(text)
    index = segment_start = 0
    while index < length:
        char = text[index]
        if char == "\\":
            index += 2
            continue
        if char not in "*_":
            index += 1
            continue
        end = index
        while end < length and text[end] == char:
            end += 1
        before = text[index - 1] if index else " "
        after = text[end] if end < length else " "
        left_flanking = not after.isspace() and (
            not is_punctuation(after) or before.isspace() or is_punctuation(before)
        )
        right_flanking = not before.isspace() and (
            not is_punctuation(before) or after.isspace() or is_punctuation(after)
        )
        if char == "*":
            can_open, can_close = left_flanking, right_flanking
        else:
            can_open = left_flanking and (not right_flanking or is_punctuation(before))
            can_close = right_flanking and (not left_flanking or is_punctuation(after))

        pieces.append(text[segment_start:index])
        run = [char, end - index, end - index, can_open, can_close]
        pieces.append(run)
        index = segment_start = end

        if can_close:
            key = (char, can_open, run[2] % 3)
            pos = len(openers) - 1
            while run[1] and pos >= floor.get(key, 0):
                opener = openers[pos]
                if opener[0] != char or (
                    (opener[4] or can_open)
                    and (opener[2] + run[2]) % 3 == 0
                    and (opener[2] % 3 or run[2] % 3)
                ):
                    pos -= 1
                    continue
                consumed = 2 if opener[1] >= 2 and run[1] >= 2 else 1
                opener[1] -= consumed
                run[1] -= consumed
                del openers[pos + 1 :]
                if not opener[1]:
                    del openers[pos]
                pos = len(openers) - 1
                floor = {k: min(height, len(openers)) for k, height in floor.items()}
            if run[1]:
                floor[key] = len(openers)
        if run[1] and can_open:
            openers.append(run)

    pieces.append(text[segment_start:])
    return "".join(
        part if isinstance(part, str) else part[0] * part[1] for part in pieces
    )


def strip_markdown_links(text):
    for _ in range(2):
        updated = MARKDOWN_LINK.sub(r"\1", text)
        if updated == text:
            break
        text = updated
    return text


def has_value(text):
    """Return True when text holds alphanumeric content outside comments, code, and markup."""
    stripped = text.strip()
    if not stripped:
        return False
    _, rows = scan_document(stripped)
    for row in rows:
        if row is None:
            continue
        raw = row[0].strip()
        if not raw or RULE.fullmatch(raw) or opens_fence(raw) is not None:
            continue
        cleaned = strip_prefixes(raw)
        if not cleaned or RULE.fullmatch(cleaned) or opens_fence(cleaned) is not None:
            continue
        visible = ORDERED_PREFIX.sub("", cleaned)
        visible = strip_markdown_links(visible)
        visible = unescape(HTML_TAG.sub(" ", visible))
        if any(char.isalnum() for char in visible):
            return True
    return False


def is_issue_link(entry):
    visible_row, masked_row, _ = entry
    plain = resolve_emphasis(masked_row)
    match = ISSUE_REF.search(plain)
    if match and match.start() == 0 and match["keyword"].lower() in LINK_KEYWORDS:
        return True
    reason = NO_ISSUE.match(visible_row)
    return bool(reason and NO_ISSUE.match(masked_row) and has_value(reason["reason"]))


def match_field(entry):
    visible_row, masked_row, _ = entry
    if not FIELD.match(masked_row):
        return None, ""
    match = FIELD.match(visible_row)
    return match["formatted"] or match["plain"], match["value"].strip()


def extend_code_span(entries, idx, value):
    parts = [value]
    for nxt in entries[idx + 1 :]:
        if nxt is None or not nxt[1].startswith(CODE_MASK):
            break
        parts.append(nxt[0])
    return " ".join(parts)


def body_metadata(body):
    entries = []
    for row in scan_document(body)[1]:
        if row is None:
            entries.append(None)
            continue
        visible_row = normalize_row(row[0])
        if visible_row:
            entries.append((visible_row, normalize_row(row[1]), row[2]))

    first = entries[0] if entries else None
    has_link = bool(first is not None and is_issue_link(first))
    fields = {}
    for idx, entry in enumerate(entries):
        if entry is None:
            continue
        name, rest = match_field(entry)
        if not name:
            continue
        value = extend_code_span(entries, idx, rest)
        if has_value(value):
            fields.setdefault(name, value)
            continue
        for nxt_idx in range(idx + 1, len(entries)):
            nxt = entries[nxt_idx]
            if nxt is None or nxt[2] or nxt[1].startswith(CODE_MASK):
                break
            if match_field(nxt)[0] or is_issue_link(nxt):
                break
            candidate = extend_code_span(entries, nxt_idx, nxt[0])
            if has_value(candidate):
                fields.setdefault(name, candidate)
                break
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
