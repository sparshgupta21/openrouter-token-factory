from pathlib import Path

import ortf


def test_package_version_matches_version_file() -> None:
    version_file = Path(__file__).resolve().parents[1] / "VERSION"
    assert ortf.__version__ == version_file.read_text(encoding="utf-8").strip()
