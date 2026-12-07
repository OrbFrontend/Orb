#!/usr/bin/env python3
"""Reject font sizes that are not a step of the type scale in frontend/css/tokens.css."""

from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FE = ROOT / "frontend"
TOKENS = FE / "css" / "tokens.css"

STEP = re.compile(r"(--fs-[\w-]+)\s*:")
# A font-size declaration in CSS or an inline style string, the font shorthand, and the DOM spellings.
DECLARATION = re.compile(r"""(?<![\w-])(font-size|font)\s*:\s*([^;"'`}\n]*)""")
DOM = re.compile(r"""\.fontSize\s*=|setProperty\(\s*["']font-size["']|["']?fontSize["']?\s*:""")
VAR = re.compile(r"var\((--[\w-]+)\)")
# Relative to the surrounding text, so they cannot leave the scale.
KEYWORDS = {"1em", "inherit"}


def sources() -> list[Path]:
    files = [*FE.rglob("*.css"), *FE.rglob("*.js"), *FE.rglob("*.html")]
    return sorted(p for p in files if "vendor" not in p.relative_to(FE).parts and p != TOKENS)


def allowed(value: str, steps: set[str]) -> bool:
    value = value.replace("!important", "").strip()
    if value in KEYWORDS:
        return True
    m = VAR.fullmatch(value)
    return bool(m) and (m.group(1) in steps or m.group(1) == "--font-prose-size")


def main() -> int:
    steps = set(STEP.findall(TOKENS.read_text(encoding="utf-8")))
    errors: list[str] = []
    files = sources()
    for path in files:
        text = path.read_text(encoding="utf-8")
        for m in DECLARATION.finditer(text):
            prop, value = m.group(1), m.group(2)
            line = text.count("\n", 0, m.start()) + 1
            where = f"{path.relative_to(ROOT)}:{line}"
            if prop == "font":
                if value.replace("!important", "").strip() != "inherit":
                    errors.append(f"{where}: font shorthand sets a size; use font-size with a --fs-* step")
            elif not allowed(value, steps):
                errors.append(f"{where}: font-size {value.strip()} is off the type scale; use a --fs-* step")
        if path.suffix == ".js":
            for m in DOM.finditer(text):
                line = text.count("\n", 0, m.start()) + 1
                errors.append(f"{path.relative_to(ROOT)}:{line}: size text with a class or a --fs-* step in CSS")
    print(f"type scale check: {len(files)} files, {len(steps)} steps")
    if errors:
        print("\nTYPE SCALE CHECK FAILED:")
        for e in errors:
            print(f"  {e}")
        return 1
    print("type scale check: OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
