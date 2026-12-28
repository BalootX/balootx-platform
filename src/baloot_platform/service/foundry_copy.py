from functools import cache
from pathlib import Path

import yaml


FOUNDRY_SETTINGS_COPY_PATH = Path("configs/product/foundry_settings_copy_v1.yaml")
_SERVED_GROUPS: dict[str, tuple[str, ...]] = {
    "settings": ("profile_schedule_",),
    "helpers": ("research_scenario_exact_state_filter_",),
}


@cache
def load_foundry_served_copy(root: Path) -> dict[str, dict[str, str]]:
    """Load served Foundry copy additions without changing a runtime bundle."""
    path = root / FOUNDRY_SETTINGS_COPY_PATH
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    expected_keys = {"schema_version", *_SERVED_GROUPS}
    if not isinstance(data, dict) or data.keys() != expected_keys:
        raise ValueError(f"{path}: expected versioned served Foundry copy")
    if type(data["schema_version"]) is not int or data["schema_version"] != 1:
        raise ValueError(f"{path}: invalid served Foundry copy schema_version")
    loaded: dict[str, dict[str, str]] = {}
    for group, prefixes in _SERVED_GROUPS.items():
        entries = data[group]
        if (
            not isinstance(entries, dict)
            or not entries
            or any(
                not isinstance(key, str)
                or not key.startswith(prefixes)
                or not isinstance(value, str)
                or not value.strip()
                for key, value in entries.items()
            )
        ):
            raise ValueError(f"{path}: invalid served Foundry {group} copy")
        loaded[group] = entries
    return loaded


def load_foundry_settings_copy(root: Path) -> dict[str, str]:
    """Load the served Settings additions without changing a runtime bundle."""
    return load_foundry_served_copy(root)["settings"]
