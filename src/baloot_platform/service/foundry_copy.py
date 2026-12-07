from functools import cache
from pathlib import Path

import yaml


FOUNDRY_SETTINGS_COPY_PATH = Path("configs/product/foundry_settings_copy_v1.yaml")


@cache
def load_foundry_settings_copy(root: Path) -> dict[str, str]:
    """Load the served Settings additions without changing a runtime bundle."""
    path = root / FOUNDRY_SETTINGS_COPY_PATH
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or data.keys() != {"schema_version", "settings"}:
        raise ValueError(f"{path}: expected versioned Settings copy")
    settings = data["settings"]
    if (
        type(data["schema_version"]) is not int
        or data["schema_version"] != 1
        or not isinstance(settings, dict)
        or not settings
        or any(
            not isinstance(key, str)
            or not key.startswith(("profile_load_", "profile_schedule_", "unsaved_changes_"))
            or not isinstance(value, str)
            or not value.strip()
            for key, value in settings.items()
        )
    ):
        raise ValueError(f"{path}: invalid Settings copy")
    return settings
