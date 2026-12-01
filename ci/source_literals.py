"""Screen committed source for URL and IP literals outside the policy exclusions."""

from functools import lru_cache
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


POLICY_PATH = "ci/source-literal-allowlist.json"
SCHEMA_PATH = "ci/source-literal-allowlist.schema.json"
SHA = re.compile(r"[0-9a-f]{40}")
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
        (?:(?:[0-9]{1,3}\.){3}[0-9]{1,3}|[0-9a-f.]*:[0-9a-f.]*:[0-9a-f:.]*)
        (?![\w:]|\.[\w.])
    )""",
    re.ASCII | re.IGNORECASE | re.VERBOSE,
)
IDENTIFIER = re.compile(
    r"""(?:
        (?:["'](?:\$(?:id|schema|ref)|_type|predicateType)["']|\$(?:id|schema|ref))\s*:\s* |
        (?<![\w.:-])xmlns(?::[\w.-]+)?\s*=\s*
    )(?P<quote>["'])[a-zA-Z][a-zA-Z0-9+.-]*:[^\s"']+(?P=quote)""",
    re.VERBOSE,
)
QUOTED = r"""'(?:\\.|[^'\\\r\n])*'|"(?:\\.|[^"\\\r\n])*"|`(?:\\.|[^`\\])*`"""
SLASH_COMMENTS = r"//[^\r\n]*|/\*[\s\S]*?\*/"
COMMENTS = {
    **dict.fromkeys(".c .cc .cjs .cpp .go .h .hpp .js .jsx .mjs .mts .proto .ts .tsx .wit".split(), SLASH_COMMENTS),
    ".css": r"/\*[\s\S]*?\*/",
    ".sql": r"--[^\r\n]*|/\*[\s\S]*?\*/",
    **dict.fromkeys((".html", ".svg", ".xml"), r"<!--[\s\S]*?-->"),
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


def find_literals(path, source):
    source = without_comments(path, source)
    source = IDENTIFIER.sub(lambda match: blank(match[0]), source)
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
    blobs = {}
    for record in git("ls-tree", "-r", "-z", "--full-tree", candidate).split(b"\0")[:-1]:
        meta, path = record.split(b"\t", 1)
        mode, _, oid = meta.split()
        if mode in {b"100644", b"100755"} and is_source(path.decode("utf-8")):
            blobs[path] = oid
    if not blobs:
        return
    # A candidate cannot exempt its own source by marking it generated.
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
        offset = start + int(size) + 1
        if actual != blobs[path] or kind != b"blob" or batch[offset - 1:offset] != b"\n":
            raise ScreenError("Git returned an invalid source blob.")
        yield path.decode("utf-8"), batch[start:offset - 1].decode("utf-8")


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
        except (SyntaxError, tokenize.TokenError) as exc:
            raise ScreenError("Could not tokenize a committed source file.") from exc
    if found:
        raise ScreenError("Move source network literals to configuration or record a reviewed exception.")
    print(f"Source literal screening passed for commit {candidate}.")


def main():
    try:
        event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_bytes())
        screen(os.environ["GITHUB_EVENT_NAME"], event, os.environ["GITHUB_SHA"])
    except ScreenError as exc:
        raise SystemExit(str(exc)) from None
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        raise SystemExit("Source literal screening could not read or verify the Git event inputs.") from None


if __name__ == "__main__":
    main()

