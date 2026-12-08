"""Host-side script preparation for a sealed publishing deadline."""

import hashlib
import json
from datetime import UTC, datetime, timedelta
from importlib.resources import files


def render_cutoff_init_script(deadline_utc: str, *, uncertainty_ms: int) -> str:
    """Render a page init script from the verified handoff's canonical deadline."""
    if not isinstance(deadline_utc, str):
        raise ValueError("deadline_utc must be a canonical UTC instant")
    deadline = datetime.fromisoformat(deadline_utc)
    canonical = deadline.isoformat(timespec="seconds").replace("+00:00", "Z")
    if deadline.tzinfo != UTC or deadline_utc != canonical:
        raise ValueError("deadline_utc must be a canonical UTC instant")
    if type(uncertainty_ms) is not int or not 0 <= uncertainty_ms < 2**53:
        raise ValueError("uncertainty_ms must be a nonnegative safe integer")

    config = {
        "deadline_ms": (deadline - datetime(1970, 1, 1, tzinfo=UTC)) // timedelta(milliseconds=1),
        "deadline_sha256": hashlib.sha256(deadline_utc.encode("ascii")).hexdigest(),
        "uncertainty_ms": uncertainty_ms,
    }
    script = files(__package__).joinpath("cutoff_guard.js").read_text(encoding="utf-8")
    return f"{script}({json.dumps(config)});\n"


def cutoff_handshake_script() -> str:
    """Return a read-only collector for the Playwright host, outside any frame."""
    return files(__package__).joinpath("cutoff_handshake.js").read_text(encoding="utf-8")
