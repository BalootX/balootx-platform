"""Publishing cutoff policy and page guard script preparation."""

import hashlib
import json
import re
import re
from datetime import UTC, datetime, timedelta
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


<<<<<<< HEAD
def render_cutoff_init_script(
    deadline_utc: str, *, uncertainty_ms: int, authorization_token: str,
) -> str:
=======
def render_cutoff_init_script(deadline_utc: str, *, uncertainty_ms: int, authorization_token: str) -> str:
>>>>>>> 5b157f2e (Bind desktop cutoff admission to Chromium targets)
    """Render a page init script from the verified handoff's canonical deadline."""
    if not isinstance(deadline_utc, str):
        raise ValueError("deadline_utc must be a canonical UTC instant")
    deadline = datetime.fromisoformat(deadline_utc)
    canonical = deadline.isoformat(timespec="seconds").replace("+00:00", "Z")
    if deadline.tzinfo != UTC or deadline_utc != canonical:
        raise ValueError("deadline_utc must be a canonical UTC instant")
    if type(uncertainty_ms) is not int or not 0 <= uncertainty_ms < 2**53:
        raise ValueError("uncertainty_ms must be a nonnegative safe integer")
    if not isinstance(authorization_token, str) or not re.fullmatch(r"[0-9a-f]{64}", authorization_token):
        raise ValueError("authorization_token must be a host-generated hexadecimal token")
<<<<<<< HEAD
=======
    if not isinstance(authorization_token, str) or not re.fullmatch(r"[0-9a-f]{64}", authorization_token):
        raise ValueError("authorization_token must be a host-generated hexadecimal token")

>>>>>>> 5b157f2e (Bind desktop cutoff admission to Chromium targets)
    config = {
        "deadline_ms": (deadline - datetime(1970, 1, 1, tzinfo=UTC)) // timedelta(milliseconds=1),
        "deadline_sha256": hashlib.sha256(deadline_utc.encode("ascii")).hexdigest(),
        "uncertainty_ms": uncertainty_ms,
        "admit_margin_ms": guard_admit_margin_ms(),
        "authorization_token": authorization_token,
    }
    script = files(__package__).joinpath("cutoff_guard.js").read_text(encoding="utf-8")
    return f"(() => {{\n{script}\ninstallCutoffGuard({json.dumps(config)});\n}})();\n"


def cutoff_handshake_script() -> str:
    """Return the Playwright host's handshake, authorization and outcome functions."""
    script = files(__package__).joinpath("cutoff_handshake.js").read_text(encoding="utf-8")
    return f"{script}({guard_admit_margin_ms()})\n"
