"""Screen committed source for URL and IP literals outside the policy exclusions."""

from bisect import bisect_right
from contextlib import contextmanager
from functools import lru_cache
from heapq import merge
from html import unescape
from html.entities import html5, name2codepoint
from html.parser import HTMLParser
import io
import ipaddress
from itertools import chain
import json
import os
from pathlib import Path, PurePosixPath
from queue import Empty, Queue
import re
from string import ascii_letters
import subprocess
from threading import Thread
import tokenize
from urllib.parse import urlsplit

from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError, ValidationError
from referencing.jsonschema import specification_with


POLICY_PATH = "ci/source-literal-allowlist.json"
SCHEMA_PATH = "ci/source-literal-allowlist.schema.json"
SHA = re.compile(r"[0-9a-f]{40}")
TREE_RECORD = re.compile(rb"(100644 blob|100755 blob|120000 blob|160000 commit) ([0-9a-f]{40})")
SOURCE_SUFFIXES = frozenset(
    ".bash .c .cc .cjs .cmake .cpp .css .cts .go .h .hpp .html .js .json .jsx .mjs .mts .proto "
    ".ps1 .py .sh .sql .svg .ts .tsx .wit .xml".split()
)
SOURCE_NAMES = {"CMakeLists.txt", "Dockerfile", "Dockerfile.buildkit", "Makefile"}
TEST_PARTS = {"tests", "testdata", "fixtures", "__tests__", "__snapshots__", "e2e"}
TEST_NAME = re.compile(r"^test_|_test\.(?:go|py)$|\.(?:test|spec)\.")
CONFIG_NAME = re.compile(r"^(?:package|tsconfig(?:\.[\w.-]+)?)\.json$|\.config\.")
# FFmpeg protocol names come from libavformat/protocols.c and doc/protocols.texi.
NETWORK_SCHEMES = frozenset(
    "amqp amqps dns dtls ffrtmpcrypt ffrtmphttp ftp ftps git git+http git+https git+ssh "
    "gopher gophers grpc grpcs gs http httpproxy https icecast imap imaps ipfs ipns ldap ldaps libcurl mariadb "
    "mmsh mmst mongodb mongodb+srv mqtt mqtts mysql nats nfs pop3 pop3s postgres postgresql prompeg "
    "redis rediss rist rsync rtmp rtmpe rtmps rtmpt rtmpte rtmpts rtp rtsp rtsps "
    "s3 sap sctp sftp smb smtp smtps srt srtp ssh tcp telnet tftp tls udp udplite ws wss zmq".split()
)
FFMPEG_WRAPPER = r"(?:(?:async|cache|crypto|libcurl|shared|zmq):(?!//)|crypto\+)"
FFMPEG_COMPOUND = re.compile(r"(concatf?|tee):", re.IGNORECASE)
FFMPEG_PREFIX = re.compile(FFMPEG_WRAPPER + "*+", re.IGNORECASE)
FFMPEG_MEMBER_PREFIX = re.compile(rf"(?:{FFMPEG_WRAPPER}|concatf:)*+", re.IGNORECASE)
FFMPEG_SPLIT = re.compile(r"(concat|tee):", re.IGNORECASE)
FFMPEG_PIPE = re.compile(r"\|")
FFMPEG_TEE_META = re.compile(r"""[\\'|]""")
FFMPEG_TEE_TOKENS = re.compile(r"""\\[\s\S]|'[^']*(?:'|\Z)|\|""")
FFMPEG_TEE_OPTIONS_END = re.compile(r"""\\[\s\S]|'[^']*(?:'|\Z)|\]""")
FFMPEG_SPACE = " \t\r\n"
DOCUMENTATION_NETWORKS = tuple(
    ipaddress.ip_network(network)
    for network in ("192.0.2.0/24", "198.51.100.0/24", "203.0.113.0/24", "2001:db8::/32")
)
SPECIAL_DOMAINS = ("localhost", "test", "example", "invalid", "example.com", "example.net", "example.org")
URI_DELIMITER = re.compile(r"""[\s"'\x60<>\\{}]""")
URI_CONTENT = re.compile(r"(?:\\[^\r\n]|[^\s<>{}\\])*", re.ASCII)
PROTOCOL_RELATIVE = re.compile(r"(?P<uri>//)")
LITERAL = re.compile(
    r"""(?P<uri>
        (?<![\w.+-])(?:
            """ + FFMPEG_WRAPPER + "|" + FFMPEG_COMPOUND.pattern + r""" |
            [a-z][a-z0-9+.-]*:/+ |
            (?:about|blob|data|file|geo|javascript|mailto|tag|tel|urn):
        )[^\s"'\x60<>\\{}()]* |
        (?<=["'\x60(])//[^\s"'\x60<>\\{}()]*
    ) | (?P<ip>
        (?<![\w.:])
        (?:
            (?:[0-9]{1,3}\.){3}[0-9]{1,3}(?=(?::[0-9]+)?(?![\w:]|\.[\w.])) |
            [0-9a-f.]*:[0-9a-f.]*:[0-9a-f:.]*(?![\w:]|\.[\w.])
        )
    )""",
    re.ASCII | re.IGNORECASE | re.VERBOSE,
)
SCHEMA_IDENTIFIERS = frozenset(("$id", "$ref", "$schema"))
ATTESTATION_IDENTIFIERS = frozenset(("_type", "predicateType"))
JSON_STRING = re.compile(r'"(?:[^"\\]|\\.)*"')
URI_UNESCAPED = r"[a-z0-9._~!$&'()*+,;=-]"
URI_ATOM = rf"(?:{URI_UNESCAPED}|%[a-f0-9]{{2}})"
URI_PATH_CHAR = rf"(?:{URI_ATOM}|[:@])"
IPV_FUTURE = rf"v[a-f0-9]+\.(?:{URI_UNESCAPED}|:)+"
IDENTIFIER_URI = re.compile(
    rf"[a-z][a-z0-9+.-]*://(?:(?:{URI_ATOM}|:)*@)?"
    rf"(?:{URI_ATOM}+|\[(?:(?P<ipvfuture>{IPV_FUTURE})|(?!v)(?:{URI_ATOM}|:)+)\])(?::[0-9]*)?"
    rf"(?:/{URI_PATH_CHAR}*)*(?:\?(?:{URI_PATH_CHAR}|[/?])*)?(?:#(?:{URI_PATH_CHAR}|[/?])*)?",
    re.ASCII | re.IGNORECASE,
)
MARKUP_SUFFIXES = {".html", ".svg", ".xml"}
MARKUP_ATTRIBUTE = re.compile(
    r"""\s+(?P<name>[^\s/="'<>]+)(?:\s*=\s*(?P<value>"[^"]*"|'[^']*'|[^\s>]+))?""", re.ASCII
)
HTML_SPACE = " \t\n\f\r"
HTML_REFERENCE = re.compile(r"&(?:#[xX][0-9a-fA-F]+;?|#[0-9]+;?|[a-zA-Z][a-zA-Z0-9]*;?)")
HTML_NAMESPACE_ATTRIBUTES = {"xmlns", "xmlns:xlink"}
JSX_NAMESPACE_ATTRIBUTES = {"xmlns", "xmlnsXlink"}
XML_REFERENCES = {"amp;", "apos;", "gt;", "lt;", "quot;"}
SVG_NAMESPACE = "http://www.w3.org/2000/svg"
MARKUP_ELEMENT_NAME = re.compile(r"[^ \t\n\f\r/>]+")
JAVASCRIPT_MIME_TYPES = frozenset(
    "application/ecmascript application/javascript application/x-ecmascript application/x-javascript "
    "text/ecmascript text/javascript text/javascript1.0 text/javascript1.1 text/javascript1.2 "
    "text/javascript1.3 text/javascript1.4 text/javascript1.5 text/jscript text/livescript "
    "text/x-ecmascript text/x-javascript".split()
)
SRCSET_URL = re.compile(r"[^, \t\n\f\r][^ \t\n\f\r]*")
SRCSET_DESCRIPTORS = re.compile(r"(?:[^,(]|\([^)]*(?:\)|\Z))*,?")
# XML 1.0 NameStartChar and NameChar, with colon omitted for an NCName.
XML_NAME_START = (
    r"A-Za-z_\u00C0-\u00D6\u00D8-\u00F6\u00F8-\u02FF\u0370-\u037D\u037F-\u1FFF"
    r"\u200C-\u200D\u2070-\u218F\u2C00-\u2FEF\u3001-\uD7FF\uF900-\uFDCF\uFDF0-\uFFFD"
    r"\U00010000-\U000EFFFF"
)
XML_NAMESPACE = re.compile(rf"xmlns(?::[{XML_NAME_START}][{XML_NAME_START}0-9.\u00B7\u0300-\u036F\u203F-\u2040-]*)?")
XML_TAG_START = re.compile(rf"(</?)([{XML_NAME_START}])")
HTML_RAW_TEXT = {"iframe", "noembed", "noframes", "plaintext", "script", "style", "textarea", "title", "xmp"}
HTML_VOID_TAGS = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}
SVG_INTEGRATION_POINTS = {"desc", "foreignobject", "title"}
MATH_TEXT_POINTS = {"mi", "mn", "mo", "ms", "mtext"}
FOREIGN_BREAKOUT_TAGS = frozenset(
    "b big blockquote body br center code dd div dl dt em embed h1 h2 h3 h4 h5 h6 head hr i img li "
    "listing menu meta nobr ol p pre ruby s small span strong strike sub sup table tt u ul var".split()
)
JAVASCRIPT_SUFFIXES = frozenset(".cjs .cts .js .jsx .mjs .mts .ts .tsx".split())
JAVASCRIPT_LINE_END = r"\r\n|[\r\n\u2028\u2029]"
JAVASCRIPT_IDENTITY_ESCAPE = re.compile(r"\\([^a-zA-Z0-9\r\n\u2028\u2029])")
CMAKE_LINE_END = r"\r?\n"
PYTHON_LINE_END = r"\r\n?|\n"
PYTHON_STRING_START = re.compile(r"""([bfrtu]*)(\"{3}|'{3}|\"|')""", re.IGNORECASE)
JS_EXCHANGE_TIMEOUT = 10
JS_CLEANUP_TIMEOUT = 2
JS_REQUEST_LIMIT = 16 * 1024 * 1024
JS_RESPONSE_LIMIT = 32 * 1024 * 1024
JS_STARTUP_ERROR = "Could not initialize the trusted JavaScript parser."
JS_PARSE_ERROR = "Could not parse a committed JavaScript source file."
JS_TIMEOUT_ERROR = "The JavaScript parser exchange timed out."
JS_CLEANUP_ERROR = "The JavaScript parser did not shut down cleanly."
QUOTED = (
    r"""'(?:\\(?:\r\n|[\s\S])|[^'\\\r\n])*'|"(?:\\(?:\r\n|[\s\S])|[^"\\\r\n])*"|"""
    r"""`(?:\\[\s\S]|[^`\\])*`"""
)
SOURCE_QUOTES = re.compile(f"(?P<quoted>{QUOTED})")
CMAKE_DOUBLE_QUOTED = r'"(?:\\[\s\S]|[^"\\])*"'
CMAKE_UNQUOTED = r'(?:\$\([A-Za-z0-9_]*\)|\\[^\r\n]|[^ \t\r\n()#"\\])'
CMAKE_LEGACY_QUOTE = rf'"(?:{CMAKE_UNQUOTED}|[ \t])*"'
CMAKE_LEGACY_QUOTES = re.compile(rf"(?P<quoted>{CMAKE_LEGACY_QUOTE})|\\[^\r\n]")
CMAKE_IDENTITY_ESCAPE = re.compile(r"\\([^a-zA-Z0-9\r\n])")
CMAKE_TOKENS = re.compile(
    r"(?P<bracket>(?P<comment_hash>#)?\[(?P<equals>=*)\[)|(?P<comment>#[^\r\n]*)"
    rf"|(?P<quoted>{CMAKE_DOUBLE_QUOTED})"
    rf"|(?P<argument>{CMAKE_UNQUOTED}(?:{CMAKE_UNQUOTED}|{CMAKE_LEGACY_QUOTE})*)"
    r'|(?P<open_quote>")'
)
SLASH_COMMENTS = r"//[^\r\n]*|/\*[\s\S]*?\*/"
COMMENTS = {
    **dict.fromkeys(".c .cc .cpp .go .h .hpp .proto .wit".split(), SLASH_COMMENTS),
    ".css": r"/\*[\s\S]*?\*/",
    ".sql": r"--[^\r\n]*|/\*[\s\S]*?\*/",
    **dict.fromkeys((".bash", ".sh", ".txt", "Dockerfile", "Dockerfile.buildkit", "Makefile"),
                    r"(?<![^\s;|&()])#[^\r\n]*"),
    ".ps1": r"<#[\s\S]*?#>|(?<!\S)#[^\r\n]*",
}


class ScreenError(ValueError):
    """A diagnostic safe to print without source contents."""


def git(*args, input=None):
    return subprocess.run(
        ["git", "--no-replace-objects", *args],
        input=input,
        env={**os.environ, "GIT_ATTR_NOSYSTEM": "1"},
        capture_output=True,
        check=True,
        timeout=30,
    ).stdout


def commit_sha(value):
    if not isinstance(value, str) or value == "0" * 40 or not SHA.fullmatch(value):
        raise ScreenError("The event needs a full commit SHA.")
    return value


def event_base(event_name, event, candidate):
    candidate = commit_sha(candidate)
    parents = git("rev-list", "--parents", "-n", "1", "HEAD").decode("ascii").split()
    if not parents or parents[0] != candidate:
        raise ScreenError("The checkout must match the event commit.")
    if event_name == "pull_request":
        pr = event["pull_request"]
        base = commit_sha(pr["base"]["sha"])
        if parents != [candidate, base, commit_sha(pr["head"]["sha"])]:
            raise ScreenError("The checkout must match both pull request merge parents.")
        return base
    if event_name == "merge_group":
        group = event["merge_group"]
        base = commit_sha(group["base_sha"])
        if candidate != commit_sha(group["head_sha"]) or base == candidate:
            raise ScreenError("The checkout must match the merge group head and follow its base.")
        git("merge-base", "--is-ancestor", base, candidate)
        return base
    raise ScreenError("Source literal screening requires a pull request or merge group event.")


def is_source(path):
    source = PurePosixPath(path)
    if source.suffix not in SOURCE_SUFFIXES and source.name not in SOURCE_NAMES:
        return False
    return not (
        TEST_PARTS.intersection(source.parts[:-1])
        or TEST_NAME.search(source.name)
        or source.name == "conftest.py"
        or path.startswith(("configs/", "src/baloot_platform/resources/configs/"))
        or (source.suffix == ".json" and path.startswith(("ci/", ".github/")))
        or CONFIG_NAME.search(source.name)
    )


def is_screened_ip(value):
    try:
        address = ipaddress.ip_address(value.rstrip("."))
    except ValueError:
        return False
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        address = address.ipv4_mapped
    return not (address.is_loopback or address.is_unspecified or any(
        address in network for network in DOCUMENTATION_NETWORKS
    ))


def ffmpeg_compound(value, start=0):
    return FFMPEG_COMPOUND.match(value, FFMPEG_PREFIX.match(value, start).end())


def tee_destination(value, start, stop):
    while start < stop and value[start] in FFMPEG_SPACE:
        start += 1
    while start < stop and value[stop - 1] in FFMPEG_SPACE:
        stop -= 1
    if start < stop and value[start] == "[":
        for token in FFMPEG_TEE_OPTIONS_END.finditer(value, start + 1, stop):
            if token[0] == "]":
                return value, token.end(), stop
        start = stop
    return value, start, stop


def tee_members(value, start, stop):
    pieces = []
    end = start
    for token in FFMPEG_TEE_TOKENS.finditer(value, start, stop):
        if token[0] == "|":
            if pieces:
                cooked = "".join(pieces) + value[end:token.start()]
                yield tee_destination(cooked, 0, len(cooked))
            else:
                yield tee_destination(value, start, token.start())
            pieces.clear()
            start = token.end()
        else:
            pieces.append(value[end:token.start()])
            if token[0].startswith("'"):
                pieces.append(token[0][1:].removesuffix("'"))
            else:
                pieces.append(token[0][1:])
        end = token.end()
    if pieces:
        cooked = "".join(pieces) + value[end:stop]
        yield tee_destination(cooked, 0, len(cooked))
    else:
        yield tee_destination(value, start, stop)


def is_screened_uri(value):
    members = [(value, 0, len(value))]
    while members:
        value, start, stop = members.pop()
        pipe = special = None
        while start < stop:
            start = FFMPEG_MEMBER_PREFIX.match(value, start, stop).end()
            compound = FFMPEG_SPLIT.match(value, start, stop)
            if compound is None:
                if is_screened_endpoint(value[start:stop]):
                    return True
                break
            start = compound.end()
            if compound[1].lower() == "tee":
                if special is None or special < start:
                    match = FFMPEG_TEE_META.search(value, start, stop)
                    special = match.start() if match else stop
                if special < stop:
                    members.extend(tee_members(value, start, stop))
                    break
                _, start, stop = tee_destination(value, start, stop)
            else:
                if pipe is None or pipe < start:
                    index = value.find("|", start, stop)
                    pipe = index if index >= 0 else stop
                if pipe < stop:
                    for separator in FFMPEG_PIPE.finditer(value, pipe, stop):
                        members.append((value, start, separator.start()))
                        start = separator.end()
                    members.append((value, start, stop))
                    break
    return False


def is_screened_endpoint(value):
    scheme = value.partition(":")[0].lower()
    if not value.startswith("//") and scheme not in NETWORK_SCHEMES:
        return False
    try:
        host = urlsplit(value).hostname
    except ValueError:
        return True
    if not host:
        return False
    host = host.lower().rstrip(".")
    if any(host == domain or host.endswith("." + domain) for domain in SPECIAL_DOMAINS):
        return False
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return True
    return is_screened_ip(host)


def blank(value):
    return re.sub(r"[^\r\n]", " ", value)


def mask_spans(source, spans, *, offset=0):
    pieces = []
    end = 0
    for start, stop in spans:
        start, stop = start - offset, stop - offset
        pieces.extend((source[end:start], blank(source[start:stop])))
        end = stop
    pieces.append(source[end:])
    return "".join(pieces)


def javascript_command():
    return ["node", Path(__file__).resolve().with_name("source_literal_js.mjs")]


def javascript_exchange(process, request, result, *, startup):
    try:
        if startup:
            if process.stdout.readline(16) != b'"ready"\n':
                result.put_nowait(JS_STARTUP_ERROR)
                return
            startup = False
        remaining = memoryview(request)
        while remaining:
            written = process.stdin.write(remaining)
            if not written:
                raise OSError("Parser input pipe closed.")
            remaining = remaining[written:]
        response = process.stdout.readline(JS_RESPONSE_LIMIT + 1)
        if len(response) <= JS_RESPONSE_LIMIT and response.endswith(b"\n"):
            result.put_nowait(json.loads(response))
            return
    except (OSError, ValueError, RecursionError):
        pass
    result.put_nowait(JS_STARTUP_ERROR if startup else None)


def verify_javascript_spans(spans, source_length):
    if not isinstance(spans, list):
        raise ScreenError(JS_PARSE_ERROR)
    previous = 0
    for span in spans:
        if not isinstance(span, list) or len(span) < 3 or any(type(item) is not int for item in span[:3]):
            raise ScreenError(JS_PARSE_ERROR)
        start, end, kind = span[:3]
        if not previous <= start <= end <= source_length or kind not in {0, 1, 2}:
            raise ScreenError(JS_PARSE_ERROR)
        if len(span) != (3, 5, 8)[kind] or kind and (
            any(type(item) is not int for item in span[3:5]) or not start <= span[3] <= span[4] <= end
        ):
            raise ScreenError(JS_PARSE_ERROR)
        if kind == 2 and (not isinstance(span[5], str) or type(span[6]) is not bool or not isinstance(span[7], str)):
            raise ScreenError(JS_PARSE_ERROR)
        previous = end
    return spans


def close_javascript(process, exchange, *, abort):
    try:
        if abort:
            process.kill()
        else:
            process.stdin.close()
        status = process.wait(timeout=JS_CLEANUP_TIMEOUT)
    except subprocess.TimeoutExpired:
        try:
            process.kill()
            process.wait(timeout=JS_CLEANUP_TIMEOUT)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise ScreenError(JS_CLEANUP_ERROR) from exc
        raise ScreenError(JS_CLEANUP_ERROR) from None
    except OSError as exc:
        raise ScreenError(JS_CLEANUP_ERROR) from exc
    finally:
        if exchange is not None:
            exchange.join(timeout=JS_CLEANUP_TIMEOUT)
            if exchange.is_alive():
                raise ScreenError(JS_CLEANUP_ERROR)
        close_failed = False
        for pipe in (process.stdin, process.stdout):
            try:
                pipe.close()
            except OSError:
                close_failed = True
        if close_failed and not abort:
            raise ScreenError(JS_CLEANUP_ERROR)
    if status != 0 and not abort:
        raise ScreenError(JS_CLEANUP_ERROR)


@contextmanager
def javascript_tokenizer():
    process = None
    exchange = None
    abort = True

    def spans(source, suffix, mode=None):
        nonlocal process, exchange
        if len(source) > JS_REQUEST_LIMIT:
            raise ScreenError(JS_PARSE_ERROR)
        request = json.dumps((source, suffix, mode)).encode("ascii") + b"\n"
        if len(request) > JS_REQUEST_LIMIT:
            raise ScreenError(JS_PARSE_ERROR)
        startup = process is None
        if startup:
            try:
                process = subprocess.Popen(
                    javascript_command(), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                    bufsize=0, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
                process.stdout = io.BufferedReader(process.stdout)
            except OSError as exc:
                raise ScreenError(JS_STARTUP_ERROR) from exc
        result = Queue(maxsize=1)
        # A pipe write can block before a read timeout applies, including on Windows.
        exchange = Thread(
            target=javascript_exchange, args=(process, request, result), kwargs={"startup": startup}, daemon=True,
        )
        exchange.start()
        try:
            response = result.get(timeout=JS_EXCHANGE_TIMEOUT)
        except Empty:
            raise ScreenError(JS_TIMEOUT_ERROR) from None
        if response == JS_STARTUP_ERROR:
            raise ScreenError(JS_STARTUP_ERROR)
        return verify_javascript_spans(response, len(source))

    try:
        yield spans
        abort = False
    finally:
        if process is not None:
            close_javascript(process, exchange, abort=abort)


@lru_cache
def comment_tokens(syntax):
    return re.compile(f"(?P<quoted>{QUOTED})|{syntax}")


def mask_comments(source, syntax):
    return comment_tokens(syntax).sub(
        lambda match: match[0] if match["quoted"] is not None else blank(match[0]), source
    )


def without_comments(path, source):
    file = PurePosixPath(path)
    syntax = COMMENTS.get(file.name, COMMENTS.get(file.suffix))
    return mask_comments(source, syntax) if syntax else source


def is_identifier_uri(value):
    # Only absolute URIs with an authority need masking to exclude a network literal.
    match = IDENTIFIER_URI.fullmatch(value)
    if match is None:
        return False
    if match["ipvfuture"] is not None:
        # urlsplit can reject the uppercase version flag that the RFC permits.
        return True
    try:
        return bool(urlsplit(value).hostname)
    except ValueError:
        return False


def json_identifier_fields(document):
    dialect = document.get("$schema")
    if isinstance(dialect, str):
        specification = specification_with(dialect, default=None)
        if specification is not None:
            fields = {}
            schemas = [document]
            while schemas:
                schema = schemas.pop()
                if isinstance(schema, dict):
                    fields[id(schema)] = SCHEMA_IDENTIFIERS
                    schemas.extend(specification.subresources_of(schema))
            return fields

    statement = document.get("_type")
    if isinstance(statement, str) and isinstance(document.get("subject"), list):
        parts = urlsplit(statement)
        if (
            parts.scheme == "https" and parts.netloc == "in-toto.io"
            and parts.path in {"/Statement/v0.1", "/Statement/v1"} and not (parts.query or parts.fragment)
        ):
            return {id(document): ATTESTATION_IDENTIFIERS}
    return {}


def json_string_flags(value, fields):
    if isinstance(value, dict):
        names = fields.get(id(value), ())
        for key, child in value.items():
            yield False
            if isinstance(child, str):
                yield key in names and is_identifier_uri(child)
            else:
                yield from json_string_flags(child, fields)
    elif isinstance(value, list):
        for child in value:
            yield from json_string_flags(child, fields)
    elif isinstance(value, str):
        yield False


def json_identifier_spans(source):
    try:
        document = json.loads(source, object_pairs_hook=unique_keys)
        if not isinstance(document, dict):
            return []
        fields = json_identifier_fields(document)
    except (AttributeError, TypeError, ValueError):
        return []
    if not fields:
        return []
    return [
        match.span() for match, is_identifier in zip(
            JSON_STRING.finditer(source), json_string_flags(document, fields), strict=True
        ) if is_identifier
    ]


def character_references(raw, syntax, protected):
    protected = iter(protected)
    span = next(protected, None)
    for reference in HTML_REFERENCE.finditer(raw):
        while span is not None and reference.start() >= span[1]:
            span = next(protected, None)
        if span is not None and reference.end() > span[0]:
            continue
        name = reference[0][1:]
        numeric = name.startswith("#")
        if syntax in {"html", "html-text"}:
            if syntax == "html" and not numeric and (
                name not in html5 or not name.endswith(";") and raw[reference.end():reference.end() + 1] == "="
            ):
                continue
        elif not name.endswith(";") or not (
            numeric or name in XML_REFERENCES or syntax == "jsx" and name[:-1] in name2codepoint
        ):
            continue
        if numeric and syntax in {"jsx", "xml"}:
            if name.startswith("#X"):
                continue
            hexadecimal = name.startswith("#x")
            digits = (name[2:-1] if hexadecimal else name[1:-1]).lstrip("0")
            if len(digits) > 7:
                continue
            codepoint = int(digits or "0", 16 if hexadecimal else 10)
            if codepoint > 0x10ffff or syntax == "xml" and not (
                codepoint in {9, 10, 13} or 0x20 <= codepoint <= 0xd7ff
                or 0xe000 <= codepoint <= 0xfffd or codepoint >= 0x10000
            ):
                continue
            decoded = chr(codepoint)
        elif syntax == "jsx" and name != "apos;":
            # Babel uses the XHTML entity table for JSX.
            decoded = chr(name2codepoint[name[:-1]])
        else:
            decoded = unescape(reference[0])
        if decoded != reference[0]:
            yield reference.start(), reference.end(), decoded


def markup_text_value(raw, syntax, *, omitted=(), literal=()):
    pieces = []
    spans = []
    end = 0
    protected = merge(omitted, literal)
    deletions = ((start, stop, "") for start, stop in omitted)
    edits = merge(character_references(raw, syntax, protected), deletions, key=lambda edit: edit[0])
    for start, stop, decoded in edits:
        pieces.extend((raw[end:start], decoded))
        spans.extend((index, index + 1) for index in range(end, start))
        spans.extend([(start, stop)] * len(decoded))
        end = stop
    if not pieces:
        return raw, None
    pieces.append(raw[end:])
    spans.extend((index, index + 1) for index in range(end, len(raw)))
    return "".join(pieces), spans


def raw_span(first, last, spans):
    if spans is None:
        return first, last
    return spans[first][0], spans[last - 1][1]


def script_mode(attributes, *, html):
    type_value = attributes.get("type")
    language = attributes.get("language", "") if html else ""
    if type_value == "" or type_value is None and language == "":
        return "script"
    if type_value is None:
        return "script" if ("text/" + language).lower() in JAVASCRIPT_MIME_TYPES else None
    if type_value.strip(HTML_SPACE).lower() in JAVASCRIPT_MIME_TYPES:
        return "script"
    return "module" if type_value.lower() == "module" else None


def srcset_urls(value):
    offset = 0
    while (url := SRCSET_URL.search(value, offset)) is not None:
        end = url.start() + len(url[0].rstrip(","))
        yield url.start(), end
        if end < url.end():
            offset = url.end()
        else:
            offset = SRCSET_DESCRIPTORS.match(value, url.end()).end()


def attribute_literals(value, spans, name):
    if name.lower() in {"srcset", "imagesrcset"}:
        urls = srcset_urls(value)
    else:
        urls = [(len(value) - len(value.lstrip(HTML_SPACE)), len(value.rstrip(HTML_SPACE)))]
    for first, last in urls:
        url = value[first:last]
        if any(c in url for c in HTML_SPACE) and ffmpeg_compound(url) is None:
            continue
        entry = PROTOCOL_RELATIVE.match(url) or LITERAL.match(url)
        if entry is None:
            continue
        uri = entry["uri"] is not None
        if not uri:
            last = first + entry.end()
            url = entry[0]
        first, last = raw_span(first, last, spans)
        yield first, last, url, uri


class MarkupSpans(HTMLParser):
    CDATA_CONTENT_ELEMENTS = ()
    RCDATA_CONTENT_ELEMENTS = ()

    def __init__(self, source, *, suffix, js_spans):
        super().__init__(convert_charrefs=False)
        self.source = source
        self.html = suffix == ".html"
        self.js_spans = js_spans
        self.script = None
        self.script_cdata = []
        self.masked = []
        self.literals = []
        self.foreign_elements = []
        self.xml_elements = []
        self.xml_namespaces = {}
        self.line_starts = [0, *(line.end() for line in re.finditer("\n", source))]
        if not self.html:
            # HTMLParser dispatches tags on an ASCII first letter. Keep XML offsets intact.
            source = XML_TAG_START.sub(lambda tag: tag[0] if tag[2] in ascii_letters else tag[1] + "x", source)
        self.feed(source)
        self.close()
        if self.script is not None:
            self.close_script(len(source))

    def source_offset(self):
        line, column = self.getpos()
        return self.line_starts[line - 1] + column

    def parse_comment(self, i, report=True):
        # Retain the parser's exact closing position, including alternate comment closes.
        end = super().parse_comment(i, report)
        if end >= 0:
            start = self.source_offset()
            self.masked.append((start, start + end - i))
        return end

    def parse_pi(self, i):
        if self.html:
            return super().parse_pi(i)
        close = self.rawdata.find("?>", i + 2)
        if close < 0:
            return -1
        end = close + 2
        if self.script is not None:
            start = self.source_offset()
            self.masked.append((start, start + end - i))
        return end

    def unknown_decl(self, data):
        if self.script is not None and data.startswith("CDATA["):
            start = self.source_offset()
            close = start + 3 + len(data)
            if self.source.startswith("]]>", close):
                self.masked.extend(((start, start + 9), (close, close + 3)))
                self.script_cdata.append((start + 9, close))

    def handle_starttag(self, tag, attrs):
        self.start_tag(tag, attrs, self_closing=False)

    def handle_startendtag(self, tag, attrs):
        self.start_tag(tag, attrs, self_closing=True)

    def handle_endtag(self, tag):
        if not self.html:
            name = MARKUP_ELEMENT_NAME.match(self.source, self.source_offset() + 2)
            if name is None:
                return
            tag = name[0]
            for index in range(len(self.xml_elements) - 1, -1, -1):
                if self.xml_elements[index][0] == tag:
                    for _, declarations in reversed(self.xml_elements[index:]):
                        for prefix, previous in declarations.items():
                            if previous is None:
                                self.xml_namespaces.pop(prefix)
                            else:
                                self.xml_namespaces[prefix] = previous
                    del self.xml_elements[index:]
                    break
        if self.script is not None and self.script[0] == tag:
            self.close_script(self.source_offset())
        if not self.html:
            return
        if tag in {"br", "p"} and self.foreign_elements and self.foreign_elements[-1][1] is not None:
            self.exit_foreign_content()
            return
        for index in range(len(self.foreign_elements) - 1, -1, -1):
            name, namespace, _ = self.foreign_elements[index]
            if namespace is not None and (self.cdata_elem == tag or tag in {"br", "p"}):
                break
            if name == tag:
                del self.foreign_elements[index:]
                break

    def set_cdata_mode(self, elem, **kwargs):
        # The base parser also enters plaintext mode automatically.
        if self.html and not self.foreign_elements:
            super().set_cdata_mode(elem)

    def element_namespace(self, tag):
        if not self.html:
            return "xml"
        if self.foreign_elements and self.foreign_elements[-1][1] is not None:
            parent, namespace, integrates_html = self.foreign_elements[-1]
            if not integrates_html or (
                parent in MATH_TEXT_POINTS and tag in {"mglyph", "malignmark"}
            ):
                return "svg" if parent == "annotation-xml" and tag == "svg" else namespace
        return tag if tag in {"svg", "math"} else None

    def exit_foreign_content(self):
        while self.foreign_elements and self.foreign_elements[-1][1] is not None and not self.foreign_elements[-1][2]:
            self.foreign_elements.pop()

    def start_tag(self, tag, attrs, *, self_closing):
        namespace = self.element_namespace(tag)
        if self.html and namespace is not None and (
            tag in FOREIGN_BREAKOUT_TAGS
            or tag == "font" and any(name in {"color", "face", "size"} for name, _ in attrs)
        ):
            self.exit_foreign_content()
            namespace = self.element_namespace(tag)
        if self.html and namespace and not self_closing:
            integrates_html = (
                tag in SVG_INTEGRATION_POINTS if namespace == "svg" else
                tag in MATH_TEXT_POINTS or tag == "annotation-xml" and any(
                    name == "encoding" and value and value.lower() in {"text/html", "application/xhtml+xml"}
                    for name, value in attrs
                )
            )
            self.foreign_elements.append((tag, namespace, integrates_html))
        elif namespace is None:
            if self.foreign_elements and tag not in HTML_VOID_TAGS:
                self.foreign_elements.append((tag, None, False))
            if tag in HTML_RAW_TEXT:
                # A self-closing flag does not close an HTML raw-text or RCDATA element.
                super().set_cdata_mode(tag)

        offset = self.source_offset()
        raw_tag = self.source[offset:offset + len(self.get_starttag_text())]
        attributes = {}
        xml_declarations = {}
        if self.html:
            for name, value in attrs:
                attributes.setdefault(name, value or "")
        else:
            tag = MARKUP_ELEMENT_NAME.match(raw_tag, 1)[0]
        for match in MARKUP_ATTRIBUTE.finditer(raw_tag):
            raw = match["value"]
            if not raw:
                continue
            name = match["name"].lower() if self.html else match["name"]
            start, end = match.span("value")
            quoted = raw[0] in {'"', "'"}
            if quoted:
                raw, start, end = raw[1:-1], start + 1, end - 1
            value, spans = markup_text_value(raw, "html" if self.html else "xml")
            namespace_declaration = (
                name in HTML_NAMESPACE_ATTRIBUTES if self.html else XML_NAMESPACE.fullmatch(name) is not None
            )
            if not self.html and quoted:
                attributes.setdefault(name, value)
                if namespace_declaration:
                    xml_declarations.setdefault(name.partition(":")[2], value)
            if (
                namespace is not None and (self.html or quoted)
                and namespace_declaration and is_identifier_uri(value)
            ):
                self.masked.append((offset + start, offset + end))
            elif self.html or quoted:
                self.literals.extend(
                    (offset + start + first, offset + start + last, url, uri)
                    for first, last, url, uri in attribute_literals(value, spans, name)
                )

        if self.html:
            data_syntax = "html-text" if namespace == "svg" else None
            script_element = tag == "script" and (namespace is None or namespace == "svg" and not self_closing)
        else:
            prefix, _, local_name = tag.rpartition(":")
            bound = xml_declarations.get(prefix, self.xml_namespaces.get(prefix))
            data_syntax = "xml"
            script_element = local_name == "script" and bound == SVG_NAMESPACE and not self_closing
            if not self_closing:
                self.xml_elements.append((tag, {prefix: self.xml_namespaces.get(prefix) for prefix in xml_declarations}))
                self.xml_namespaces.update(xml_declarations)
        if script_element and self.script is None:
            mode = script_mode(attributes, html=namespace is None)
            self.script = (tag, offset + len(raw_tag), len(self.masked), mode, data_syntax)

    def close_script(self, end):
        _, start, mask_index, mode, data_syntax = self.script
        self.script = None
        raw = self.source[start:end]
        positions = None
        if data_syntax is not None:
            omitted = [(first - start, last - start) for first, last in self.masked[mask_index:]]
            cdata = [(first - start, last - start) for first, last in self.script_cdata]
            source, positions = markup_text_value(raw, data_syntax, omitted=omitted, literal=cdata)
        else:
            source = mask_spans(raw, self.masked[mask_index:], offset=start)
        self.script_cdata.clear()
        del self.masked[mask_index:]
        self.masked.append((start, end))
        matches = javascript_literals(source, self.js_spans, ".html", mode) if mode else lexical_literals(source)
        for first, last, value, uri in matches:
            first, last = raw_span(first, last, positions)
            self.literals.append((start + first, start + last, value, uri))

    def handle_data(self, data):
        if self.html and self.cdata_elem in {"textarea", "title"}:
            start = self.source_offset()
            self.masked.extend(
                (start + pos, start + end)
                for pos, end, value, uri in lexical_literals(data) if uri and value.startswith("//")
            )


def literal_source(path, source, js_spans):
    suffix = PurePosixPath(path).suffix
    literals = ()
    if suffix == ".json" and ('"$schema"' in source or '"_type"' in source):
        spans = json_identifier_spans(source)
    elif suffix in MARKUP_SUFFIXES:
        markup = MarkupSpans(source, suffix=suffix, js_spans=js_spans)
        spans = markup.masked
        literals = sorted(markup.literals, key=lambda item: item[0])
    else:
        return source, literals
    return mask_spans(source, spans), literals


def uri_end(source, start, end, *, boundary=None, wrapped=False):
    if boundary is not None:
        if ffmpeg_compound(source, start) is not None:
            return boundary
        return URI_CONTENT.match(source, end, boundary).end()
    if end == len(source) or source[end] not in "()":
        return end
    delimiter = URI_DELIMITER.search(source, end)
    stop = delimiter.start() if delimiter else len(source)
    if not wrapped:
        return stop
    depth = 0
    for index in range(end, stop):
        if source[index] == "(":
            depth += 1
        elif source[index] == ")":
            if depth == 0:
                return index
            depth -= 1
    return stop


def literal_match(value):
    entry = PROTOCOL_RELATIVE.match(value) or LITERAL.match(value)
    if entry is None:
        return None
    end = uri_end(value, 0, entry.end(), boundary=len(value)) if entry["uri"] is not None else entry.end()
    return entry if end == len(value) else None


def lexical_literals(source, *, quote_tokens=SOURCE_QUOTES, bounded=False):
    quotes = iter(()) if quote_tokens is None else (
        match for match in quote_tokens.finditer(source) if match["quoted"] is not None
    )
    quoted = next(quotes, None)
    previous_end = 0
    matches = LITERAL.finditer(source)
    if bounded and (relative := PROTOCOL_RELATIVE.match(source)) is not None:
        matches = chain((relative,), matches)
    for match in matches:
        start, end = match.span()
        if start < previous_end:
            continue
        while quoted is not None and quoted.end() <= start:
            quoted = next(quotes, None)
        if match["uri"] is not None:
            boundary = len(source) if bounded else None
            if quoted is not None and quoted.start() < start:
                boundary = quoted.end() - 1
            wrapped = boundary is None and start > 0 and source[start - 1] == "("
            end = uri_end(source, start, end, boundary=boundary, wrapped=wrapped)
        previous_end = end
        yield start, end, source[start:end], match["uri"] is not None


def continued_literals(source, line_end):
    if not re.search(rf"\\(?:{line_end})", source):
        yield from lexical_literals(source, quote_tokens=None, bounded=True)
        return

    escapes = re.compile(rf"\\(?:(?P<continuation>{line_end})|[\s\S])")
    pieces = []
    starts = []
    removed = [0]
    previous = 0
    for escape in escapes.finditer(source):
        if escape["continuation"] is None:
            continue
        first, last = escape.span()
        pieces.append(source[previous:first])
        starts.append(first - removed[-1])
        removed.append(removed[-1] + last - first)
        previous = last
    pieces.append(source[previous:])
    for start, end, value, uri in lexical_literals("".join(pieces), quote_tokens=None, bounded=True):
        # Adjacent continuations have the same offset in the joined text.
        raw_start = start + removed[bisect_right(starts, start)]
        raw_end = end + removed[bisect_right(starts, end)]
        yield raw_start, raw_end, value, uri


def javascript_literals(source, js_spans, suffix, mode=None):
    spans = js_spans(source, suffix, mode)
    literals = []
    for start, _, kind, *body in spans:
        if kind == 0:
            continue
        body_start, body_end = body[:2]
        content = source[body_start:body_end]
        if kind == 1:
            matches = continued_literals(content, JAVASCRIPT_LINE_END)
        else:
            name, foreign, parsed_value = body[2:]
            value, positions = markup_text_value(content, "jsx")
            if value != parsed_value:
                raise ScreenError(JS_PARSE_ERROR)
            if foreign and name in JSX_NAMESPACE_ATTRIBUTES and is_identifier_uri(value):
                continue
            matches = attribute_literals(value, positions, name)
        for first, last, value, uri in matches:
            if uri and kind == 1:
                value = JAVASCRIPT_IDENTITY_ESCAPE.sub(r"\1", value)
            literals.append((body_start + first, body_start + last, value, uri))
    masked = mask_spans(source, ((start, end) for start, end, *_ in spans))
    yield from merge(literals, lexical_literals(masked, quote_tokens=None), key=lambda item: item[0])


def python_literals(source):
    lines = [0, *(end.end() for end in re.finditer(PYTHON_LINE_END, source))]
    starts = {getattr(tokenize, name, None) for name in ("FSTRING_START", "TSTRING_START")}
    middles = {getattr(tokenize, name, None) for name in ("FSTRING_MIDDLE", "TSTRING_MIDDLE")}
    ends = {getattr(tokenize, name, None) for name in ("FSTRING_END", "TSTRING_END")}
    string_or_comment = starts | middles | ends | {tokenize.STRING, tokenize.COMMENT}
    masked = []
    literals = []
    raw_strings = []
    for token in tokenize.generate_tokens(io.StringIO(source, newline=None).readline):
        if token.type not in string_or_comment:
            continue
        row, col = token.start
        start = lines[row - 1] + col
        row, col = token.end
        end = lines[row - 1] + col
        masked.append((start, end))
        if token.type in starts:
            raw_strings.append("r" in PYTHON_STRING_START.match(token.string)[1].lower())
            continue
        if token.type in ends:
            raw_strings.pop()
            continue
        if token.type == tokenize.COMMENT:
            continue
        if token.type == tokenize.STRING:
            opening = PYTHON_STRING_START.match(token.string)
            start += opening.end()
            end -= len(opening[2])
            raw = "r" in opening[1].lower()
        else:
            raw = raw_strings[-1]
        content = source[start:end]
        matches = lexical_literals(content, quote_tokens=None, bounded=True) if raw else (
            continued_literals(content, PYTHON_LINE_END)
        )
        literals.extend((start + first, start + last, value, uri) for first, last, value, uri in matches)
    yield from merge(literals, lexical_literals(mask_spans(source, masked), quote_tokens=None), key=lambda item: item[0])


def cmake_literals(source):
    offset = 0
    while (token := CMAKE_TOKENS.search(source, offset)) is not None:
        offset = token.end()
        if token["comment"] is not None:
            continue
        if token["open_quote"] is not None:
            raise ScreenError("Could not parse a CMake quoted argument.")
        if token["bracket"] is not None:
            start = offset
            closing = "]" + token["equals"] + "]"
            end = source.find(closing, offset)
            if end < 0:
                raise ScreenError("Could not parse a CMake bracket argument or comment.")
            offset = end + len(closing)
            if token["comment_hash"] is not None:
                continue
            if source.startswith("\r\n", start):
                start += 2
            elif source.startswith("\n", start):
                start += 1
            matches = lexical_literals(source[start:end], quote_tokens=None, bounded=True)
            escaped = False
        elif token["quoted"] is not None:
            start, end = token.start() + 1, token.end() - 1
            matches = continued_literals(source[start:end], CMAKE_LINE_END)
            escaped = True
        else:
            start, end = token.span()
            matches = lexical_literals(source[start:end], quote_tokens=CMAKE_LEGACY_QUOTES, bounded=True)
            escaped = True
        for first, last, value, uri in matches:
            if escaped and uri:
                value = CMAKE_IDENTITY_ESCAPE.sub(r"\1", value)
            yield start + first, start + last, value, uri


def is_cmake(file):
    return file.name == "CMakeLists.txt" or file.suffix == ".cmake"


def find_literals(path, source, *, js_spans=None):
    if js_spans is None:
        with javascript_tokenizer() as js_spans:
            yield from find_literals(path, source, js_spans=js_spans)
        return
    file = PurePosixPath(path)
    if is_cmake(file):
        matches = cmake_literals(source)
    elif file.suffix == ".py":
        matches = python_literals(source)
    elif file.suffix in JAVASCRIPT_SUFFIXES:
        matches = javascript_literals(source, js_spans, file.suffix)
    else:
        masked, markup_literals = literal_source(path, without_comments(path, source), js_spans)
        matches = merge(markup_literals, lexical_literals(masked), key=lambda item: item[0])
    line_ends = re.finditer(
        JAVASCRIPT_LINE_END if file.suffix in JAVASCRIPT_SUFFIXES else PYTHON_LINE_END, source,
    )
    line_end = next(line_ends, None)
    line = 1
    literal_end = 0
    for start, end, value, uri in matches:
        if start < literal_end:
            continue
        literal_end = end
        screened = is_screened_uri(value) if uri else is_screened_ip(value)
        if screened:
            while line_end is not None and line_end.end() <= start:
                line += 1
                line_end = next(line_ends, None)
            yield line, source[start:end]


def unique_keys(pairs):
    if len({key for key, _ in pairs}) != len(pairs):
        raise ValueError("Duplicate JSON keys.")
    return dict(pairs)


def load_allowlist(base, candidate):
    try:
        schema = json.loads(git("show", f"{base}:{SCHEMA_PATH}"), object_pairs_hook=unique_keys)
        policy = json.loads(git("show", f"{candidate}:{POLICY_PATH}"), object_pairs_hook=unique_keys)
        Draft202012Validator.check_schema(schema)
        Draft202012Validator(schema).validate(policy)
        rows = policy["allowlist"]
        allowed = {(row["path"], row["literal"]) for row in rows}
        if len(rows) != len(allowed):
            raise ValueError("Duplicate allowlist pairs.")
        needs_source_context = set()
        for path, literal in allowed:
            source_path = PurePosixPath(path)
            if (
                source_path.is_absolute() or ".." in source_path.parts or str(source_path) != path
                or "\\" in path or "\0" in path or not is_source(path)
            ):
                raise ValueError("Allowlist entries must name source paths and screened literals.")
            if is_cmake(source_path):
                line_end = CMAKE_LINE_END
            elif source_path.suffix == ".py":
                line_end = PYTHON_LINE_END
            elif source_path.suffix in JAVASCRIPT_SUFFIXES or source_path.suffix in {".html", ".svg"}:
                line_end = JAVASCRIPT_LINE_END
            else:
                line_end = None
            if line_end and (
                re.search(rf"\\(?:{line_end})", literal)
                or "\\" in literal and ffmpeg_compound(literal) is not None
            ):
                needs_source_context.add((path, literal))
                continue
            entry = literal_match(literal)
            if entry is not None and (is_screened_uri(literal) if entry["uri"] is not None else is_screened_ip(literal)):
                continue
            if source_path.suffix in MARKUP_SUFFIXES or source_path.suffix in {".js", ".jsx", ".tsx"} and "&" in literal:
                needs_source_context.add((path, literal))
            else:
                raise ValueError("Allowlist entries must name source paths and screened literals.")
        return allowed, needs_source_context
    except (ValueError, SchemaError, ValidationError, subprocess.SubprocessError) as exc:
        raise ScreenError("The source literal allowlist or its base schema is invalid.") from exc


def source_blobs(base, candidate):
    *records, terminator = git("ls-tree", "-r", "-z", "--full-tree", candidate).split(b"\0")
    if terminator:
        raise ScreenError("Git returned an unterminated source tree record.")
    entries = {}
    for record in records:
        meta, _, path = record.partition(b"\t")
        entry = TREE_RECORD.fullmatch(meta)
        if not path or entry is None or entry[2] == b"0" * 40:
            raise ScreenError("Git returned an invalid source tree record.")
        if path in entries:
            raise ScreenError("Git returned a duplicate source tree path.")
        entries[path] = entry.groups()
    blobs = {
        path: oid for path, (kind, oid) in entries.items()
        if kind in {b"100644 blob", b"100755 blob"} and is_source(path.decode("utf-8"))
    }
    if not blobs:
        return
    # CI must use fresh Git metadata so local attributes cannot override the base tree.
    *attrs, terminator = git(
        "-c", f"core.attributesFile={os.devnull}", "check-attr", f"--source={base}",
        "-z", "--stdin", "linguist-generated", input=b"\0".join(blobs) + b"\0",
    ).split(b"\0")
    if terminator:
        raise ScreenError("Git returned unterminated source attributes.")
    paths = []
    for path, attribute, value, expected_path in zip(attrs[::3], attrs[1::3], attrs[2::3], blobs, strict=True):
        if path != expected_path or attribute != b"linguist-generated":
            raise ScreenError("Git returned source attributes for the wrong path.")
        if value not in {b"set", b"true"}:
            paths.append(path)
    if not paths:
        return
    batch = git("cat-file", "--batch", input=b"".join(blobs[path] + b"\n" for path in paths))
    offset = 0
    for path in paths:
        end = batch.index(b"\n", offset)
        actual, kind, size = batch[offset:end].split()
        start = end + 1
        if actual != blobs[path] or kind != b"blob" or not size.isdigit():
            raise ScreenError("Git returned an invalid source blob.")
        offset = start + int(size) + 1
        if batch[offset - 1:offset] != b"\n":
            raise ScreenError("Git returned an invalid source blob.")
        yield path.decode("utf-8"), batch[start:offset - 1].decode("utf-8")
    if offset != len(batch):
        raise ScreenError("Git returned unexpected trailing source blob data.")


def screen(event_name, event, candidate):
    base = event_base(event_name, event, candidate)
    allowed, needs_source_context = load_allowlist(base, candidate)
    found = False
    with javascript_tokenizer() as js_spans:
        for path, source in source_blobs(base, candidate):
            try:
                for line, literal in find_literals(path, source, js_spans=js_spans):
                    if (path, literal) not in allowed:
                        location = LITERAL.sub("[redacted]", path.replace(literal, "[redacted]"))
                        label = json.dumps(location, ensure_ascii=True)
                        print(f"Network literal in {label}:{line}.")
                        found = True
                    else:
                        needs_source_context.discard((path, literal))
            except (AssertionError, SyntaxError, tokenize.TokenError) as exc:
                raise ScreenError("Could not parse a committed source file.") from exc
    if found:
        raise ScreenError("Move source network literals to configuration or record a reviewed exception.")
    if needs_source_context:
        raise ScreenError("A source literal allowlist entry has no matching screened source span.")
    print(f"Source literal screening passed for commit {candidate}.")


def main():
    try:
        event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_bytes(), object_pairs_hook=unique_keys)
        screen(os.environ["GITHUB_EVENT_NAME"], event, os.environ["GITHUB_SHA"])
    except ScreenError as exc:
        raise SystemExit(str(exc)) from None
    except (OSError, ValueError, KeyError, TypeError, RecursionError, subprocess.SubprocessError):
        raise SystemExit("Source literal screening could not read or verify the Git event inputs.") from None


if __name__ == "__main__":
    main()

