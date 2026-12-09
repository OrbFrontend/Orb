"""Probe required runtime imports without loading Orb, its database or models.

Used by both launchers after pip fails. This checks usability of the installed
packages, not their pinned versions, so an existing offline install can run.
ML packages in requirements-onnx.txt deliberately do not participate.

With ``--stamp FILE`` (the launchers' every-start gate) the probe runs only when
site-packages changed after FILE was written, and a passing probe refreshes it.
Importing the runtime costs ~0.4 s, most of a warm start's budget.
"""

from __future__ import annotations

import importlib
import os
import site
import sys

# requirements.txt distributions and their import surfaces. Import Image as well
# as PIL to exercise Pillow's native extension; socksio covers httpx[socks].
_RUNTIME_IMPORTS = (
    ("fastapi", "fastapi"),
    ("uvicorn", "uvicorn"),
    ("aiosqlite", "aiosqlite"),
    ("httpx", "httpx"),
    ("httpx[socks]", "socksio"),
    ("pydantic", "pydantic"),
    ("Pillow", "PIL.Image"),
    ("python-multipart", "python_multipart"),
    ("edge-tts", "edge_tts"),
    ("regex", "regex"),
    ("jsonschema", "jsonschema"),
)


def _runtime_dependency_errors() -> list[str]:
    """Return missing or broken required imports; never import application code."""
    errors = []
    for distribution, module in _RUNTIME_IMPORTS:
        try:
            importlib.import_module(module)
        except Exception as exc:
            errors.append(f"{distribution} ({module}): {exc}")
    return errors


def _unchanged_since(stamp: str) -> bool:
    """Whether neither site-packages nor the interpreter changed after *stamp* was written.

    Installing, upgrading or removing a distribution adds or removes entries directly
    in site-packages, which moves its mtime; an upgraded system Python, which a venv
    links to, can break native extensions. Otherwise a probe that passed still holds.
    """
    try:
        verified = os.stat(stamp).st_mtime_ns
        watched = [os.path.realpath(sys.executable), *filter(os.path.isdir, site.getsitepackages())]
        return all(os.stat(path).st_mtime_ns <= verified for path in watched)
    except OSError:
        return False


def main(argv: list[str]) -> int:
    stamp = argv[argv.index("--stamp") + 1] if "--stamp" in argv else None
    if stamp is not None and _unchanged_since(stamp):
        return 0
    errors = _runtime_dependency_errors()
    if errors:
        print("Required runtime dependencies are unavailable:", file=sys.stderr)
        for error in errors:
            print(f"  {error}", file=sys.stderr)
        return 1
    if stamp is not None:
        os.utime(stamp)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
