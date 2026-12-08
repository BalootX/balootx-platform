"""PR metadata parser exported from the shared standard checks."""

import bisect
import html
import re
import unicodedata

PR_ISSUE_REF_NUM = r"[1-9]\d*"
PR_ISSUE_REF_BOUNDARY = r"(?=$|[\s,;:)\]]|\.(?=$|[\s)\]]))"
PR_FIELDS = ("What:", "Why:", "Test:", "Changelog:")
PR_EXEMPT_AUTHORS = {"app/dependabot", "app/renovate", "dependabot[bot]", "renovate[bot]"}
PR_EXEMPT_AUTHORS_LOWER = frozenset(a.lower() for a in PR_EXEMPT_AUTHORS)
PR_TITLE_MAX = 70
# Linear-time: no two quantifiers can read the same text, so a failed match never retries another split of it.
# A tag is its name, then `>`, `/>` or a blank and attributes; the old `\s+[^<>]*\s*/?` spelling of that same language
# was cubic on `<a` and a long blank run. A link label holds no bracket and a destination allows one level of balanced
# parentheses; is_meaningful_value runs the link pass twice, so an image inside a link, [![alt](img)](url), unwraps.
PR_HTML_TAG_RE = re.compile(r"</?[A-Za-z][A-Za-z0-9-]*(?:/|\s[^<>]*)?>")
PR_MD_LINK_RE = re.compile(r"!?\[([^\[\]\n]*)\](?:\([^()\n]*(?:\([^()\n]*\)[^()\n]*)*\)|\[[^\[\]\n]*\])")
PR_MD_LINK_PASSES = 2
PR_ORDERED_LIST_PREFIX_RE = re.compile(r"^\d+[.)](?:\s+|$)")
PR_FENCE_OPEN_RE = re.compile(r"^ {0,3}(?P<fence>`{3,}|~{3,})(?P<info>.*)$")
PR_MD_RULE_RE = re.compile(r"^(?:[-*_]\s*){3,}$")
PR_MD_PREFIX_RE = re.compile(r"^(?:>\s*|(?:#{1,6}|[-*+]|\d+[.)])\s+)+")  # one quantifier per marker run (#261)
# CommonMark block starts, matched after at most 3 columns of indentation (spec 0.31: 4.1, 4.2, 4.5, 5.2).
MD_LINE_RE = re.compile(r"[^\r\n]*(?:\r\n|\r|\n)|[^\r\n]+$")
MD_ATX_HEADING_RE = re.compile(r"#{1,6}(?:[ \t]|$)")
MD_THEMATIC_BREAK_RE = re.compile(r"(?:(?:\*[ \t]*){3,}|(?:-[ \t]*){3,}|(?:_[ \t]*){3,})$")
MD_LIST_MARKER_RE = re.compile(r"(?:[-*+]|(?P<num>\d{1,9})[.)])(?=[ \t]|$)")
MD_BLANK_RUN_RE = re.compile(r"[ \t]*")
MD_INLINE_PLAIN_RE = re.compile(r"[^\\`<!-]+")  # text _strip_inline copies as one chunk
MD_CODE_MASK = "\x00"  # stands in for code-span text, so nothing inside a span reads as a label or a reference
PR_FIELD_LINE_RE = re.compile(
    r"^(?:"
    r"(?P<em>\*{1,3}|_{1,3})(?P<f1>What|Why|Test|Changelog)(?:(?P=em):|:(?P=em)?)"
    r"|(?P<f2>What|Why|Test|Changelog):"
    r")(?P<rest>.*)$"
)
PR_LINK_NO_ISSUE_RE = re.compile(
    r"(?i)^(?:(?P<em>\*{1,3}|_{1,3})no issue(?:(?P=em):|:(?P=em)?)|no issue:)(?P<rest>.*)$"
)
# One issue-reference grammar for the PR gate's link line and the release notes' closed issues, read from text
# whose code spans are masked and whose CommonMark emphasis is resolved (issue_refs).
PR_ISSUE_REF_RE = re.compile(
    rf"(?i)(?<![\w{MD_CODE_MASK}])(?P<keyword>close[sd]?|fix(?:e[sd])?|resolve[sd]?|refs)\s+"
    rf"(?P<repo>[\w.-]+/[\w.-]+)?#(?P<num>{PR_ISSUE_REF_NUM}){PR_ISSUE_REF_BOUNDARY}"
)
PR_LINK_KEYWORDS = frozenset({"closes", "refs"})
PR_TITLE_STATUS_WORDS = r"(?:wip|draft|do\s+not\s+merge|dnm|todo|blocked|in\s+progress)"
PR_TITLE_STATUS_TAG = re.compile(
    # Leading: [WIP] / (WIP), WIP:, WIP - title, or the bare tag as the whole title.
    rf"^(?:[\[(]\s*{PR_TITLE_STATUS_WORDS}\s*[\])]|{PR_TITLE_STATUS_WORDS}\s*(?::|[\-\u2013\u2014]\s)|{PR_TITLE_STATUS_WORDS}$)"
    # Trailing: [WIP] / (WIP), a separated tag (- WIP, | WIP, / WIP, : WIP) or a word tag (DRAFT:, WIP:).
    # A search may start at the separator's last space, so no leading \s+ (which backtracks quadratically).
    rf"|(?:[\[(]\s*{PR_TITLE_STATUS_WORDS}\s*[\])]"
    rf"|(?:\s[\-\u2013\u2014|/]\s+|:\s*){PR_TITLE_STATUS_WORDS}:?"
    rf"|(?<![\w/.\-]){PR_TITLE_STATUS_WORDS}\s*:)[\s.!]*$",
    re.I,
)
PR_TITLE_LINE_BREAK = re.compile(r"[\r\n\v\f\x85\u2028\u2029]")
PR_TITLE_ISO_DATE = re.compile(r"\b\d{4}-\d{2}-\d{2}\b")


def is_exempt_author(author):
    return isinstance(author, str) and author.strip().lower() in PR_EXEMPT_AUTHORS_LOWER


def _strip_inline(text):
    """Strip HTML comments from one block's inline text in O(N), giving CommonMark code spans precedence.

    A backtick run opens a code span only when an equal run closes it later in `text` (one paragraph, so a
    span may cross lines); `<!--` inside a span is literal. Backslash-escaped backticks open nothing, and
    removing a comment that leaves `<!` + `--` behind removes the synthesized comment too.
    Returns (stripped, masked, unclosed): `masked` is `stripped` with each code span's text and closing run
    replaced by MD_CODE_MASK (line breaks kept), so a masked line that starts with it starts inside a span;
    `unclosed` is True when a comment runs past the end of `text`."""
    runs = {}
    n = len(text)
    k = 0
    while k < n:
        if text[k] == "`":
            j = k
            while j < n and text[j] == "`":
                j += 1
            runs.setdefault(j - k, []).append((k, j))
            k = j
        else:
            k += 1
    next_run = {}
    out, mask = [], []

    def put(chunk, masked=None):
        out.append(chunk)
        mask.append(chunk if masked is None else masked)

    i = 0
    while i < n:
        plain = MD_INLINE_PLAIN_RE.match(text, i)
        if plain:  # the characters below are kept as single entries, which the checks on out[-3:] rely on
            put(plain.group())
            i = plain.end()
            continue
        ch = text[i]
        if ch == "\\":
            if out and out[-1] == "\\":
                out[-1] = mask[-1] = "\\\\"
            else:
                put("\\")
            i += 1
            continue
        if ch == "`":
            if out and out[-1] == "\\":
                out[-1] = mask[-1] = "\\`"
                i += 1
                continue
            j = i
            while j < n and text[j] == "`":
                j += 1
            ticks = j - i
            bucket = runs.get(ticks, ())
            pos = next_run.get(ticks, 0)
            while pos < len(bucket) and bucket[pos][0] < j:
                pos += 1
            next_run[ticks] = pos
            if pos < len(bucket):
                close_end = bucket[pos][1]
                put(text[i:close_end], text[i:j] + re.sub(r"[^\r\n]", MD_CODE_MASK, text[j:close_end]))
                i = close_end
            else:
                put(text[i:j])
                i = j
            continue
        if text.startswith("<!--", i):
            end = text.find("-->", i + 4)
            if end == -1:
                return "".join(out), "".join(mask), True
            i = end + 3
            while i < n:
                if out[-3:] == ["<", "!", "-"] and text.startswith("-", i):
                    del out[-3:], mask[-3:]
                    i += 1
                elif out[-2:] == ["<", "!"] and text.startswith("--", i):
                    del out[-2:], mask[-2:]
                    i += 2
                elif out[-1:] == ["<"] and text.startswith("!--", i):
                    del out[-1:], mask[-1:]
                    i += 3
                else:
                    break
                end = text.find("-->", i)
                if end == -1:
                    return "".join(out), "".join(mask), True
                i = end + 3
            continue
        put(ch)
        i += 1
    return "".join(out), "".join(mask), False


def strip_md_container_prefixes(text):
    """Iteratively strip leading blockquote, heading, unordered, and ordered list prefixes."""
    if not isinstance(text, str):
        return ""
    cur = text.strip()
    while cur:
        nxt = PR_MD_PREFIX_RE.sub("", cur).strip()
        if nxt == cur:
            break
        cur = nxt
    return cur


def is_fence_opener(text):
    """True when `text` starts a CommonMark fenced code block (` ``` ` or `~~~`)."""
    if not isinstance(text, str):
        return False
    m = PR_FENCE_OPEN_RE.match(text)
    if not m:
        return False
    fence = m.group("fence")
    return fence[0] == "~" or "`" not in m.group("info")


def _md_indent(line, pos, col):
    """(indent columns, index of the first non-blank character) for `line` from `pos` at absolute column `col`
    (tab stops of 4)."""
    end = MD_BLANK_RUN_RE.match(line, pos).end()
    if "\t" not in line[pos:end]:
        return end - pos, end
    start = col
    for ch in line[pos:end]:
        col += 1 if ch == " " else 4 - col % 4
    return col - start, end


def _md_cursor(line):
    """A line's block cursor (pos, col, ind): text resumes at line[pos], after `ind` columns of indentation that
    start at column `col`. Containers move it in O(1), never slicing the line or rescanning indentation."""
    ind, pos = _md_indent(line, 0, 0)
    return pos, 0, ind


def _md_fence(after):
    """(fence char, fence length) when `after` (indent already removed) opens a fenced code block."""
    m = PR_FENCE_OPEN_RE.match(after)
    if not m or (m.group("fence")[0] == "`" and "`" in m.group("info")):
        return None
    return m.group("fence")[0], len(m.group("fence"))


def _md_continue(width, line, cur):
    """The cursor after one open container's continuation marker, or None when the line leaves it.
    `width` 0 is a blockquote; otherwise a list item whose content starts `width` columns in."""
    pos, col, ind = cur
    n = len(line)
    if width == 0:
        if ind > 3 or pos >= n or line[pos] != ">":
            return None
        col, pos, extra = col + ind + 1, pos + 1, 0
        after = line[pos:pos + 1]
        if after == " ":
            col, pos = col + 1, pos + 1
        elif after == "\t":  # the marker's optional space is one column of the tab
            extra = 3 - col % 4
            col, pos = col + 1, pos + 1
        if line[pos:pos + 1] not in (" ", "\t"):
            return pos, col, extra
        more, pos = _md_indent(line, pos, col + extra)
        return pos, col, extra + more
    if pos >= n:
        return pos, col + ind, 0
    if ind >= width:
        return pos, col + width, ind - width
    return None


def _md_breaks_at(line, pos, cache):
    """True when line[pos:] is a thematic break; O(1) per call after one C-speed pass per marker char and line,
    kept in `cache`, so a line of many list markers is not rescanned at each one."""
    ch = line[pos]
    if ch not in "*-_":
        return False
    if ch not in cache:
        last = end = len(line)
        for _ in range(3):  # the third-last `ch`: three of them must follow `pos`
            last = line.rfind(ch, 0, end)
            if last == -1:
                break
            end = last
        cache[ch] = len(line.rstrip(" \t" + ch)), last
    first_tail, third_last = cache[ch]
    return first_tail <= pos <= third_last


def _md_open_container(line, cur, cache):
    """(width, cursor) when the line starts a blockquote or list item at `cur`, else None."""
    pos, col, ind = cur
    if ind > 3 or pos >= len(line):
        return None
    if line[pos] == ">":
        return 0, _md_continue(0, line, cur)
    m = MD_LIST_MARKER_RE.match(line, pos)
    if not m or _md_breaks_at(line, pos, cache):
        return None
    marker = m.end() - pos
    space, content = _md_indent(line, m.end(), col + ind + marker)
    if content >= len(line) or space >= 5:  # an empty item, or content that starts with indented code
        width = ind + marker + 1
        return width, (content, col + width, space - 1 if content < len(line) else 0)
    width = ind + marker + space
    return width, (content, col + width, 0)


def _md_starts_block(line, cur, in_paragraph):
    """True when the line at `cur` cannot continue a paragraph: it is blank or starts another block. With
    `in_paragraph` (every container matched) only a non-empty bullet or `1.` item interrupts the paragraph."""
    pos, _, ind = cur
    if pos >= len(line):
        return True
    if ind > 3:
        return False
    after = line[pos:]
    if (after[0] == ">" or after.startswith("<!--") or MD_ATX_HEADING_RE.match(after)
            or MD_THEMATIC_BREAK_RE.match(after) or _md_fence(after)):
        return True
    m = MD_LIST_MARKER_RE.match(after)
    if not m or not in_paragraph:
        return bool(m)
    return bool(after[m.end():].strip()) and m.group("num") in (None, "1")


def _md_continues(line, containers):
    """True when `line` continues the open paragraph inside `containers`, including a lazy continuation."""
    body = line.rstrip("\r\n")
    cur = _md_cursor(body)
    for width in containers:
        if cur[0] >= len(body):  # a blank rest ends the paragraph whatever containers remain
            return False
        nxt = _md_continue(width, body, cur)
        if nxt is None:
            return not _md_starts_block(body, cur, False)
        cur = nxt
    return not _md_starts_block(body, cur, True)


def _md_scan(lines, keep_code):
    """One CommonMark pass over `lines` (strings, or None where an earlier pass removed a code block).

    Containers (blockquotes, list items) decide where fenced and indented code blocks start and end, so an
    outdented line closes a list item's fence. Each paragraph's inline text goes to _strip_inline as a whole,
    so a code span may cross lines. An unclosed comment hides everything up to the next `-->`.
    Returns (out, rows): `out` holds prose text and one None per code block (the code itself with
    `keep_code`); `rows` holds (line, masked line, is_heading) per prose line and None per code block."""
    out, rows = [], []
    containers = []  # 0 for a blockquote, else a list item's content width
    quotes = []  # indexes of the blockquotes in `containers`, ascending
    fence = None  # (char, length) of the open fenced code block, which belongs to the current containers
    indented_code = False
    carry = None  # with an unclosed comment: the text before it on its line, rejoined after `-->`
    n = len(lines)
    i = 0

    def code(line):
        if keep_code:
            if line is not None:
                out.append(line)
        elif not out or out[-1] is not None:
            out.append(None)
            rows.append(None)

    def inline(text, heading=False):
        nonlocal carry
        stripped, masked, unclosed = _strip_inline(text)
        if unclosed:
            cut = stripped.rfind("\n") + 1
            carry, stripped, masked = stripped[cut:], stripped[:cut], masked[:cut]
        if stripped:
            out.append(stripped)
            for raw, hidden in zip(MD_LINE_RE.findall(stripped), MD_LINE_RE.findall(masked)):
                rows.append((raw.rstrip("\r\n"), hidden.rstrip("\r\n"), heading))

    def paragraph(text):
        nonlocal i
        while i < n and lines[i] is not None and _md_continues(lines[i], containers):
            text += lines[i]
            i += 1
        inline(text)

    while i < n:
        line = lines[i]
        i += 1
        if carry is not None:
            end = -1 if line is None else line.find("-->")
            if end != -1:
                text, carry = carry + line[end + 3:], None
                if text.strip():
                    paragraph(text)
                elif text:
                    out.append(text)
            continue
        body = "" if line is None else line.rstrip("\r\n")
        cur, matched = _md_cursor(body), 0
        while matched < len(containers):
            if cur[0] >= len(body):  # a blank rest continues every list item up to the next blockquote, in O(log n)
                at = bisect.bisect_left(quotes, matched)
                stop = quotes[at] if at < len(quotes) else len(containers)
                if stop > matched:
                    cur, matched = (cur[0], cur[1] + cur[2], 0), stop
                break
            nxt = _md_continue(containers[matched], body, cur)
            if nxt is None:
                break
            cur = nxt
            matched += 1
        all_matched = matched == len(containers)
        if fence is not None:
            if all_matched:
                if line is not None:
                    code(line)
                    closer = body[cur[0]:].rstrip(" \t")
                    if cur[2] <= 3 and len(closer) >= fence[1] and closer == fence[0] * len(closer):
                        fence = None
                continue
            fence = None
        if indented_code:
            if all_matched and cur[0] < len(body) and cur[2] >= 4:
                code(line)
                continue
            indented_code = False
        del containers[matched:]
        del quotes[bisect.bisect_left(quotes, matched):]
        if line is not None:
            breaks = {}
            while (opened := _md_open_container(body, cur, breaks)) is not None:
                if opened[0] == 0:
                    quotes.append(len(containers))
                containers.append(opened[0])
                cur = opened[1]
        after, ind = body[cur[0]:], cur[2]
        if line is None:
            code(None)
        elif not after:
            if line.strip():  # an empty list item or blockquote marker is still a non-empty row
                inline(line)
            else:
                out.append(line)
        elif ind >= 4:
            indented_code = True
            code(line)
        elif (opened := _md_fence(after)) is not None:
            fence = opened
            code(line)
        elif after.startswith("<!--"):  # an HTML comment block runs through the line holding its `-->`
            text = line
            if "-->" not in line[line.find("<!--") + 4:]:
                while i < n:
                    nxt = "\n" if lines[i] is None else lines[i]
                    text += nxt
                    i += 1
                    if "-->" in nxt:
                        break
            inline(text)
        elif MD_ATX_HEADING_RE.match(after):
            inline(line, heading=True)
        elif MD_THEMATIC_BREAK_RE.match(after):
            inline(line)
        else:
            paragraph(line)
    if carry:
        inline(carry)
    return out, rows


def _md_fixed_point(text, keep_code):
    """_md_scan repeated until stable, so text that comment removal joins together (`<!` + `--`, merged
    backtick runs, a new fence) is read again. Returns the stable pass's (out, rows)."""
    if not isinstance(text, str) or not text:
        return [], []
    items = MD_LINE_RE.findall(text)
    while True:
        out, rows = _md_scan(items, keep_code)
        nxt, prose = [], []
        for item in out + [None]:
            if item is None:
                nxt.extend(MD_LINE_RE.findall("".join(prose)))
                prose.clear()
                nxt.append(None)
            else:
                prose.append(item)
        nxt.pop()
        if nxt == items:
            return out, rows
        items = nxt


def strip_html_comments(text):
    """Strip closed, unclosed, and boundary-synthesized HTML comments to an idempotent fixed point. Code spans
    (including ones that cross lines in a paragraph) and fenced or indented code blocks keep `<!--` literally."""
    if not isinstance(text, str) or not text:
        return ""
    if "<!--" not in text:
        return text
    return "".join(_md_fixed_point(text, keep_code=True)[0])


def strip_comments_and_fences(text):
    """Strip HTML comments and fenced and indented code blocks to an idempotent fixed point. Each removed
    code block leaves a blank line, so the prose on either side stays in separate paragraphs."""
    res = ""
    gap = False
    for item in _md_fixed_point(text, keep_code=False)[0]:
        if item is None:
            gap = bool(res)
            continue
        if gap:
            if not res.endswith(("\n", "\r")):
                res += "\n"
            if res[:-1].rstrip("\r").rsplit("\n", 1)[-1].strip():
                res += "\n"
            gap = False
        res += item
    if gap and not res.endswith(("\n", "\r")):
        res += "\n"
    return res


def _md_is_punct(ch):
    return unicodedata.category(ch)[0] in "PS"


def _plain_inline(text):
    """One line with its matched CommonMark emphasis delimiters (`*`, `_`) removed and unmatched ones kept,
    so `****Closes #4****` reads `Closes #4` and `**Closes #4_**` keeps its stray `_`."""
    parts = []  # literal strings and delimiter runs [char, count left, original count, can open, can close]
    stack = []  # runs that may still open
    bottom = {}  # (char, closer can open, closer length % 3) -> stack height already searched in vain
    n = len(text)
    i = start = 0
    while i < n:
        ch = text[i]
        if ch == "\\":
            i += 2
            continue
        if ch not in "*_":
            i += 1
            continue
        j = i
        while j < n and text[j] == ch:
            j += 1
        before = text[i - 1] if i else " "
        after = text[j] if j < n else " "
        left = not after.isspace() and (not _md_is_punct(after) or before.isspace() or _md_is_punct(before))
        right = not before.isspace() and (not _md_is_punct(before) or after.isspace() or _md_is_punct(after))
        if ch == "*":
            can_open, can_close = left, right
        else:
            can_open = left and (not right or _md_is_punct(before))
            can_close = right and (not left or _md_is_punct(after))
        parts.append(text[start:i])
        run = [ch, j - i, j - i, can_open, can_close]
        parts.append(run)
        i = start = j
        if can_close:
            key = (ch, can_open, run[2] % 3)
            k = len(stack) - 1
            while run[1] and k >= bottom.get(key, 0):
                opener = stack[k]
                if opener[0] != ch or ((opener[4] or can_open) and (opener[2] + run[2]) % 3 == 0
                                       and (opener[2] % 3 or run[2] % 3)):
                    k -= 1
                    continue
                used = 2 if opener[1] >= 2 and run[1] >= 2 else 1
                opener[1] -= used
                run[1] -= used
                del stack[k + 1:]
                if not opener[1]:
                    del stack[k]
                k = len(stack) - 1
                bottom = {key_: min(height, len(stack)) for key_, height in bottom.items()}
            if run[1]:
                bottom[key] = len(stack)
        if run[1] and can_open:
            stack.append(run)
    parts.append(text[start:])
    return "".join(p if isinstance(p, str) else p[0] * p[1] for p in parts)


def issue_refs(masked_line):
    """[(keyword, repo or None, number, start)] for each issue reference in one masked prose line (a row from
    _md_scan), read after CommonMark emphasis; `start` is the offset in the emphasis-free text."""
    return [(m.group("keyword").lower(), m.group("repo"), int(m.group("num")), m.start())
            for m in PR_ISSUE_REF_RE.finditer(_plain_inline(masked_line))]


def pr_body_issue_refs(body):
    """Issue references in a PR body's prose, outside code blocks, code spans and HTML comments; the PR gate
    and release_notes.py read them through issue_refs alike."""
    return [ref for row in _md_fixed_point(body, keep_code=False)[1] if row for ref in issue_refs(row[1])]


def is_meaningful_value(text):
    """True when `text` has real alphanumeric content outside HTML comments/tags, code, and markup-only placeholders."""
    if not isinstance(text, str):
        return False
    cleaned = strip_comments_and_fences(text.strip()).strip()
    if not cleaned:
        return False
    for line in cleaned.splitlines():
        raw = line.strip()
        if not raw or PR_MD_RULE_RE.fullmatch(raw) or is_fence_opener(raw):
            continue
        unprefixed = strip_md_container_prefixes(raw)
        if not unprefixed or PR_MD_RULE_RE.fullmatch(unprefixed) or is_fence_opener(unprefixed):
            continue
        visible = PR_ORDERED_LIST_PREFIX_RE.sub("", unprefixed)
        for _ in range(PR_MD_LINK_PASSES):
            visible = PR_MD_LINK_RE.sub(r"\1", visible)
        visible = PR_HTML_TAG_RE.sub(" ", visible)
        visible = html.unescape(visible)
        if any(ch.isalnum() for ch in visible):
            return True
    return False


def _strip_md_prefix(line):
    stripped = line.strip()
    if not stripped or PR_MD_RULE_RE.fullmatch(stripped):
        return ""
    norm = strip_md_container_prefixes(stripped)
    if not norm or PR_MD_RULE_RE.fullmatch(norm):
        return ""
    return norm


def _is_pr_link(row):
    """BOARD.md's link line: `Closes #n`, `Refs #n` (emphasis allowed) or `No issue: <reason>`."""
    norm, masked, _ = row
    refs = issue_refs(masked)
    if refs and refs[0][3] == 0 and refs[0][0] in PR_LINK_KEYWORDS:
        return True
    m = PR_LINK_NO_ISSUE_RE.match(norm)
    return bool(m and PR_LINK_NO_ISSUE_RE.match(masked) and is_meaningful_value(m.group("rest")))


def _match_pr_field(row):
    """(field name, text after the label) for a label row, else (None, ''). The label is read from the masked
    row, so a label inside a code span is none; the text comes from the row itself."""
    norm, masked, _ = row
    if not PR_FIELD_LINE_RE.match(masked):
        return None, ""
    m = PR_FIELD_LINE_RE.match(norm)
    return m.group("f1") or m.group("f2"), m.group("rest").strip()


def _with_open_span(entries, idx, text):
    """`text` from entries[idx] plus the rows that continue a code span it leaves open, joined by spaces as
    CommonMark renders a span's line breaks, so a span holding `<!--` never truncates a value."""
    for nxt in entries[idx + 1:]:
        if nxt is None or not nxt[1].startswith(MD_CODE_MASK):
            break
        text += " " + nxt[0]
    return text


def _parse_pr_body(body):
    entries = []  # (row, masked row, is_heading) per prose line; None per code block
    for row in _md_fixed_point(body, keep_code=False)[1]:
        if row is None:
            entries.append(None)
            continue
        norm = _strip_md_prefix(row[0])
        if norm:
            entries.append((norm, _strip_md_prefix(row[1]), row[2]))

    rows = [entry[0] for entry in entries if entry is not None]
    first = entries[0] if entries else None  # None too when a code block comes first
    values = {}
    for idx, entry in enumerate(entries):
        if entry is None:
            continue
        name, rest = _match_pr_field(entry)
        if not name:
            continue
        value = _with_open_span(entries, idx, rest)
        if is_meaningful_value(value):
            values.setdefault(name, value)
            continue
        for at in range(idx + 1, len(entries)):
            nxt = entries[at]
            # A value never comes from past a code block or heading, or from inside a multi-line code span.
            if nxt is None or nxt[2] or nxt[1].startswith(MD_CODE_MASK):
                break
            if _match_pr_field(nxt)[0] or _is_pr_link(nxt):
                break
            value = _with_open_span(entries, at, nxt[0])
            if is_meaningful_value(value):
                values.setdefault(name, value)
                break
    return rows, values, first


def pr_field_values(body):
    """Extract normalized non-empty rows and {field: value} from a PR body.
    HTML comments, fenced and indented code blocks and code spans are ignored so placeholders and code
    examples do not pass as labels or values; Markdown syntax is stripped only from the label prefix."""
    rows, values, _ = _parse_pr_body(body)
    return rows, values


def pr_title_gaps(title):
    """BOARD.md PR/squash-commit title gaps: non-empty single line, <=70 chars, no leading or trailing status
    tags ([WIP], WIP:, DRAFT:, Title [WIP], Title DRAFT:) or YYYY-MM-DD dates."""
    if not isinstance(title, str) or not title.strip():
        return ["title is empty"]
    cleaned = title.strip()
    gaps = []
    if PR_TITLE_LINE_BREAK.search(title):
        gaps.append("title must be a single line")
    if len(cleaned) > PR_TITLE_MAX:
        gaps.append(f"title exceeds {PR_TITLE_MAX} characters ({len(cleaned)})")
    if PR_TITLE_STATUS_TAG.search(cleaned):
        gaps.append("title contains a status tag (e.g. [WIP], WIP:, DRAFT:)")
    if PR_TITLE_ISO_DATE.search(cleaned):
        gaps.append("title contains a YYYY-MM-DD date")
    return gaps


def pr_format_gaps(body):
    """The parts of BOARD.md's PR body a body lacks: 'link' (first line Closes/Refs #n or 'No issue: <reason>')
    and each required field with a non-empty value."""
    _, values, first = _parse_pr_body(body)
    gaps = [] if first is not None and _is_pr_link(first) else ["link"]
    return gaps + [f[:-1] for f in PR_FIELDS if f[:-1] not in values]
