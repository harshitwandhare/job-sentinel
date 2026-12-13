#!/usr/bin/env python3
"""
Fail if any installed dependency uses a strong-copyleft license (GPL/AGPL).

LGPL and permissive licenses (MIT/BSD/Apache/ISC/…) are allowed — LGPL is fine
as a dynamically-linked dependency for an MIT project, and permissive licenses
are unconditionally fine. Strong copyleft (GPL/AGPL) would impose relicensing
obligations on this project, so it is blocked.

Only the license a package declares is checked. Some packages paste their whole
license file into the metadata, and that prose often names the GPL in passing
(numpy and pandas both do, for code they bundle or stay compatible with).

Run:  python scripts/check_licenses.py [--write]
  --write   also emit THIRD_PARTY_LICENSES.md (an inventory of dep licenses)

Exits non-zero if a blocked license is found. Used as a CI supply-chain gate.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

# GPL or AGPL at a word boundary; the boundary means "LGPL" is NOT matched
# (no boundary between the L and G), which is exactly what we want. The second
# half catches the spelled-out name, minus the Lesser and Library variants.
_STRONG_COPYLEFT = re.compile(
    r"\bA?GPL|(?<!Lesser )(?<!Library )General Public License", re.IGNORECASE
)

# Where a package can declare its license, most precise first.
_LICENSE_FIELDS = ("License-Expression", "License-Classifier", "License-Metadata")


def _dependency_licenses() -> list[dict[str, str]]:
    # Invoke via the current interpreter (`-m piplicenses`) so it works whether
    # or not the console script is on PATH — same on Windows and CI.
    out = subprocess.run(
        [sys.executable, "-m", "piplicenses", "--format=json", "--from=all"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    return json.loads(out)


def declared_licenses(pkg: dict[str, str]) -> list[str]:
    """Return the license names a package declares, most precise first.

    A field holding a full license text is cut to its first line, which is the
    title when there is one.
    """
    names = []
    for field in _LICENSE_FIELDS:
        value = pkg.get(field, "").strip()
        if value and value != "UNKNOWN":
            names.append(value.splitlines()[0].strip())
    return names


def strong_copyleft(pkg: dict[str, str]) -> str | None:
    """Return the GPL/AGPL license a package declares, or None."""
    return next((lic for lic in declared_licenses(pkg) if _STRONG_COPYLEFT.search(lic)), None)


def main() -> int:
    packages = _dependency_licenses()
    blocked: list[tuple[str, str]] = []
    for pkg in packages:
        lic = strong_copyleft(pkg)
        if lic is not None:
            blocked.append((pkg.get("Name", "?"), lic))

    print(f"Audited {len(packages)} dependencies for license compliance.")
    if blocked:
        print("\nBLOCKED — strong-copyleft (GPL/AGPL) licenses found:")
        for name, lic in blocked:
            print(f"  [BLOCKED] {name}: {lic}")
        print("\nReplace these or vendor an exception before shipping.")
        return 1

    if "--write" in sys.argv:
        lines = ["# Third-party licenses\n", "| Package | Version | License |", "|---|---|---|"]
        lines += [
            f"| {p.get('Name', '')} | {p.get('Version', '')} "
            f"| {next(iter(declared_licenses(p)), 'UNKNOWN')} |"
            for p in sorted(packages, key=lambda p: p.get("Name", "").lower())
        ]
        Path("THIRD_PARTY_LICENSES.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
        print("Wrote THIRD_PARTY_LICENSES.md")

    print("OK: no strong-copyleft licenses.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
