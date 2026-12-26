"""Locate bundled runtime assets in a wheel or an editable source checkout."""

from pathlib import Path


def runtime_resource_root(name: str) -> Path:
    """Return the runtime resource directory adjacent to the installed Python code.

    Wheels contain both resource trees inside the package. In a source checkout
    they live at the repository root. Never depend on the current directory.
    """
    if name not in {"frontend", "migrations"}:
        raise ValueError(f"Unknown runtime resource: {name}")
    package_root = Path(__file__).resolve().parent
    source_root = package_root.parent.parent
    source = source_root / name
    if (
        package_root.parent.name == "src"
        and (source_root / "pyproject.toml").is_file()
        and source.is_dir()
    ):
        return source

    installed = package_root / name
    if installed.is_dir():
        return installed

    raise RuntimeError(f"Missing bundled runtime resource: {name}")
