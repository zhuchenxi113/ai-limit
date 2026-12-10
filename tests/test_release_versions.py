from pathlib import Path
import re


ROOT = Path(__file__).resolve().parents[1]


def _match(path: Path, pattern: str) -> str:
    match = re.search(pattern, path.read_text(encoding="utf-8"), re.MULTILINE)
    assert match is not None
    return match.group(1)


def test_macos_release_versions_match() -> None:
    application_version = _match(
        ROOT / "usage.py", r'^__version__ = "([^"]+)"$'
    )
    macos_versions = re.findall(
        r'"CFBundle(?:ShortVersionString|Version)": "([^"]+)"',
        (ROOT / "menubar" / "setup.py").read_text(encoding="utf-8"),
    )

    assert macos_versions == [application_version, application_version]
