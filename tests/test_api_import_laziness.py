import subprocess
import sys


def test_api_import_does_not_construct_runtime_container(root):
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import baloot_platform.service.api as api; "
                "assert api.CONTAINER._value is None; "
                "print('lazy')"
            ),
        ],
        cwd=root,
        env={"PYTHONPATH": str(root / "src")},
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "lazy"
