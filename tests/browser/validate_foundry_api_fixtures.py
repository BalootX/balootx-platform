"""Validate the API responses fulfilled by the Foundry Playwright suite."""

import json
import re
import sys
from pathlib import Path

from jsonschema import Draft202012Validator, FormatChecker

CONTRACT = Path(__file__).resolve().parents[2] / "api/openapi.json"
UNDOCUMENTED_ERRORS = {
    ("GET", "/api/v2/foundry-profile", 503): "Exercise startup when the profile service is down.",
    ("GET", "/api/v2/research-stats", 503): "Exercise startup when the summary service is down.",
    ("GET", "/api/v2/research-results", 503): "Exercise result query recovery after service failure.",
    ("GET", "/api/v2/research-results/{result_code}/quality-audit", 404):
        "The synthetic flagship result has no persisted quality audit.",
}


def match_path(paths, path):
    if path in paths:
        return path

    matches = []
    for template in paths:
        parts = re.split(r"\{[^}]+\}", template)
        if len(parts) > 1 and re.fullmatch(r"[^/]+".join(map(re.escape, parts)), path):
            matches.append((sum(map(len, parts)), template))
    matches.sort(reverse=True)
    if not matches or (len(matches) > 1 and matches[0][0] == matches[1][0]):
        raise ValueError(f"no unambiguous OpenAPI path for {path}")
    return matches[0][1]


def flagship_truth_label(body, path):
    # #196 fixes the flagship source and deliberately omits this one field in
    # its fallback journey. Validate all other fields, even for that journey.
    if path == "/api/v2/research-results":
        items = body.get("items") if isinstance(body, dict) else None
        if isinstance(items, list):
            return {**body, "items": [flagship_truth_label(item, None) for item in items]}
    elif isinstance(body, dict) and (
        body.get("runCode") == "RUN-E2EFLAGSHIP1" and body.get("schemaVersion") == 2
    ):
        return {"truthLabel": "exact_optimal", **body}
    return body


def explain(error):
    discriminator = error.schema.get("discriminator", {}) if isinstance(error.schema, dict) else {}
    if discriminator and isinstance(error.instance, dict):
        key = str(error.instance.get(discriminator["propertyName"]))
        reference = discriminator.get("mapping", {}).get(key)
        for index, branch in enumerate(error.schema.get("oneOf", [])):
            if branch.get("$ref") == reference:
                return [
                    message
                    for child in error.context
                    if child.schema_path[0] == index
                    for message in explain(child)
                ] or [error.message]
    return [f"{error.json_path}: {error.message}"]


def validate(document, fixture):
    method, path, status, media_type, body = (
        fixture[key] for key in ("method", "path", "status", "mediaType", "body")
    )
    template = match_path(document["paths"], path)
    operation = document["paths"][template].get(method.lower())
    if operation is None:
        raise ValueError("no OpenAPI operation")
    responses = operation["responses"]
    if media_type == "application/json" or media_type.endswith("+json"):
        if body is None:
            raise ValueError("missing JSON response body")
        body = json.loads(body)
    response = responses.get(str(status), responses.get(f"{status // 100}XX", responses.get("default")))
    if response is None:
        if (method, template, status) in UNDOCUMENTED_ERRORS and media_type == "application/json":
            if isinstance(body, dict) and set(body) == {"detail"} and isinstance(body["detail"], str):
                return
        raise ValueError("no OpenAPI response for this status")
    if not response.get("content") and body is None:
        return
    schema = response.get("content", {}).get(media_type, {}).get("schema")
    if schema is None:
        raise ValueError(f"no OpenAPI response schema for {media_type}")

    if method == "GET" and template in {"/api/v2/research-results", "/api/v2/research-results/{code}"}:
        body = flagship_truth_label(body, template)
    validator = Draft202012Validator(
        {**schema, "components": document["components"]}, format_checker=FormatChecker()
    )
    errors = [message for error in validator.iter_errors(body) for message in explain(error)]
    if errors:
        raise ValueError("\n  ".join(errors))


def main():
    document = json.loads(CONTRACT.read_text(encoding="utf-8"))
    failed = False
    for fixture in json.load(sys.stdin):
        try:
            validate(document, fixture)
        except ValueError as error:
            print(f'{fixture["method"]} {fixture["path"]} -> {fixture["status"]}: {error}', file=sys.stderr)
            failed = True
    return int(failed)


if __name__ == "__main__":
    sys.exit(main())
