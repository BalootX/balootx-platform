"""Screen committed source for URL and IP literals outside the policy exclusions."""

from functools import lru_cache
from html.parser import HTMLParser
import io
import ipaddress
import json
import os
from pathlib import Path, PurePosixPath
import re
import subprocess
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
    ".bash .c .cc .cjs .cpp .css .go .h .hpp .html .js .json .jsx .mjs .mts .proto "
    ".ps1 .py .sh .sql .svg .ts .tsx .wit .xml".split()
)
SOURCE_NAMES = {"CMakeLists.txt", "Dockerfile", "Dockerfile.buildkit", "Makefile"}
TEST_PARTS = {"tests", "testdata", "fixtures", "__tests__", "__snapshots__", "e2e"}
TEST_NAME = re.compile(r"^test_|_test\.(?:go|py)$|\.(?:test|spec)\.")
CONFIG_NAME = re.compile(r"^(?:package|tsconfig(?:\.[\w.-]+)?)\.json$|\.config\.")
NETWORK_SCHEMES = frozenset(
    "amqp amqps dns ftp ftps git git+http git+https git+ssh grpc grpcs gs http https "
    "imap imaps ldap ldaps mariadb mongodb mongodb+srv mqtt mqtts mysql nats nfs "
    "pop3 pop3s postgres postgresql redis rediss rsync rtsp rtsps s3 sftp smb smtp "
    "smtps ssh tcp telnet tftp tls udp ws wss".split()
)
DOCUMENTATION_NETWORKS = tuple(
    ipaddress.ip_network(network)
    for network in ("192.0.2.0/24", "198.51.100.0/24", "203.0.113.0/24", "2001:db8::/32")
)
SPECIAL_DOMAINS = ("localhost", "test", "example", "invalid", "example.com", "example.net", "example.org")
LITERAL = re.compile(
    r"""(?P<uri>
        (?<![\w.+-])[a-z][a-z0-9+.-]*:/+[^\s"'\x60<>\\{}()]* |
        (?<![\w.+-])(?:about|blob|data|file|geo|javascript|mailto|tag|tel|urn):[^\s"'\x60<>\\{}()]* |
        (?<=["'\x60(])//[^\s"'\x60<>\\{}()]+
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
MARKUP_ATTRIBUTE = re.compile(r"""\s+(?P<name>[^\s/="'<>]+)(?:\s*=\s*(?P<value>"[^"]*"|'[^']*'|[^\s>]+))?""")
XML_NAMESPACE = re.compile(r"xmlns(?::[A-Za-z_][\w.-]*)?")
QUOTED = r"""'(?:\\.|[^'\\\r\n])*'|"(?:\\.|[^"\\\r\n])*"|`(?:\\.|[^`\\])*`"""
SLASH_COMMENTS = r"//[^\r\n]*|/\*[\s\S]*?\*/"
COMMENTS = {
    **dict.fromkeys(".c .cc .cjs .cpp .go .h .hpp .js .jsx .mjs .mts .proto .ts .tsx .wit".split(), SLASH_COMMENTS),
    ".css": r"/\*[\s\S]*?\*/",
    ".sql": r"--[^\r\n]*|/\*[\s\S]*?\*/",
    **dict.fromkeys(MARKUP_SUFFIXES, r"<!--[\s\S]*?-->"),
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


def is_screened_literal(match):
    if match["ip"] is not None:
        return is_screened_ip(match["ip"])
    value = match["uri"]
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


@lru_cache
def comment_tokens(syntax):
    return re.compile(f"(?P<quoted>{QUOTED})|{syntax}")


def without_comments(path, source):
    file = PurePosixPath(path)
    if file.suffix == ".py":
        stream = io.StringIO(source)
        lines = stream.readlines()
        stream.seek(0)
        for token in tokenize.generate_tokens(stream.readline):
            if token.type == tokenize.COMMENT:
                row, column = token.start
                line = lines[row - 1]
                lines[row - 1] = line[:column] + blank(line[column:])
        return "".join(lines)
    syntax = COMMENTS.get(file.name, COMMENTS.get(file.suffix))
    if syntax:
        return comment_tokens(syntax).sub(
            lambda match: match[0] if match["quoted"] is not None else blank(match[0]), source
        )
    return source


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


class NamespaceSpans(HTMLParser):
    def __init__(self, source, *, html):
        super().__init__(convert_charrefs=False)
        self.html = html
        self.spans = []
        self.line_starts = [0, *(line.end() for line in re.finditer("\n", source))]
        self.feed(source)
        self.close()

    def handle_starttag(self, tag, attrs):
        if self.html and tag not in {"svg", "math"}:
            return
        line, column = self.getpos()
        offset = self.line_starts[line - 1] + column
        for match in MARKUP_ATTRIBUTE.finditer(self.get_starttag_text()):
            value = match["value"]
            if (
                value and value[0] in {'"', "'"}
                and XML_NAMESPACE.fullmatch(match["name"]) and is_identifier_uri(value[1:-1])
            ):
                start, end = match.span("value")
                self.spans.append((offset + start, offset + end))


def without_identifiers(path, source):
    suffix = PurePosixPath(path).suffix
    if suffix == ".json" and ('"$schema"' in source or '"_type"' in source):
        spans = json_identifier_spans(source)
    elif suffix in MARKUP_SUFFIXES and "xmlns" in source:
        spans = NamespaceSpans(source, html=suffix == ".html").spans
    else:
        return source
    sections = []
    end = 0
    for start, stop in spans:
        sections.extend((source[end:start], blank(source[start:stop])))
        end = stop
    sections.append(source[end:])
    return "".join(sections)


def find_literals(path, source):
    source = without_identifiers(path, without_comments(path, source))
    line, offset = 1, 0
    for match in LITERAL.finditer(source):
        if is_screened_literal(match):
            line += source.count("\n", offset, match.start())
            offset = match.start()
            yield line, match[0]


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
        for path, literal in allowed:
            source_path = PurePosixPath(path)
            entry = LITERAL.fullmatch(literal)
            if (
                source_path.is_absolute() or ".." in source_path.parts or str(source_path) != path
                or "\\" in path or "\0" in path or not is_source(path)
                or entry is None or not is_screened_literal(entry)
            ):
                raise ValueError("Allowlist entries must name source paths and screened literals.")
        return allowed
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
    allowed = load_allowlist(base, candidate)
    found = False
    for path, source in source_blobs(base, candidate):
        try:
            for line, literal in find_literals(path, source):
                if (path, literal) not in allowed:
                    location = LITERAL.sub("[redacted]", path.replace(literal, "[redacted]"))
                    label = json.dumps(location, ensure_ascii=True)
                    print(f"Network literal in {label}:{line}.")
                    found = True
        except (AssertionError, SyntaxError, tokenize.TokenError) as exc:
            raise ScreenError("Could not parse a committed source file.") from exc
    if found:
        raise ScreenError("Move source network literals to configuration or record a reviewed exception.")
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

