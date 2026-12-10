"""Load the shared publishing cutoff policy."""

import json
from importlib.resources import files


def guard_admit_margin_ms() -> int:
    """Read the versioned margin used by both the host and page admission checks."""
    config = json.loads(files(__package__).joinpath("cutoff_policy.json").read_text(encoding="utf-8"))
    if not isinstance(config, dict) or set(config) != {"schema_version", "admit_margin_ms"}:
        raise ValueError("invalid cutoff policy fields")
    version, margin = config["schema_version"], config["admit_margin_ms"]
    if type(version) is not int or version != 1 or type(margin) is not int or not 1 <= margin <= 30_000:
        raise ValueError("invalid cutoff policy version or admission margin")
    return margin
