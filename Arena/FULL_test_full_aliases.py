"""Every shipped source file must have a byte-identical FULL copy.

The FULL_* / *_FULL aliases are how this project keeps a reviewable copy of each
file next to the live one. That convention drifted: live_engine.py and
paper_engine.py shipped inside the installer for releases without ever having an
alias, so their "full file" could not be found or reviewed. This test makes the
gap impossible to reintroduce.
"""
import hashlib
import re
import unittest
from pathlib import Path

ARENA = Path(__file__).resolve().parent
INSTALLER_BUILDER = ARENA.parent / "build_installer.py"
INSTALLER = ARENA.parent / "Mahadev_Continuation_COMPLETE.command"


def _shipped_files():
    """The authoritative payload list, read from the installer builder."""
    if not INSTALLER_BUILDER.exists():
        raise unittest.SkipTest("installer builder not present")
    source = INSTALLER_BUILDER.read_text(encoding="utf-8")
    block = re.search(r"FILES = \[(.*?)\]", source, re.S).group(1)
    return re.findall(r"'([^']+)'", block)


def _alias_for(relative):
    path = Path(relative)
    if path.suffix == ".py":
        return path.with_name(path.stem + "_FULL.py")
    return path.with_name("FULL_" + path.name)


def _digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


class FullAliasTests(unittest.TestCase):
    def test_every_shipped_file_has_a_full_alias(self):
        missing = [name for name in _shipped_files()
                   if not name.endswith("_FULL.py") and not (ARENA / _alias_for(name)).exists()]
        self.assertEqual(missing, [], "shipped without a FULL copy: %s" % missing)

    def test_every_full_alias_is_byte_identical(self):
        drifted = []
        for name in _shipped_files():
            if name.endswith("_FULL.py"):
                continue
            original = ARENA / name
            alias = ARENA / _alias_for(name)
            if not alias.exists():
                continue                      # reported by the test above
            if _digest(original) != _digest(alias):
                drifted.append(f"{name} != {_alias_for(name)}")
        self.assertEqual(drifted, [], "FULL copies out of date: %s" % drifted)

    def test_the_fingerprint_tables_ship_with_their_aliases(self):
        # Regression guard for the exact report: these two were the files that
        # had no FULL copy at all.
        for name in ("live_engine.py", "paper_engine.py"):
            self.assertTrue((ARENA / _alias_for(name)).exists(), name)
            self.assertEqual(_digest(ARENA / name), _digest(ARENA / _alias_for(name)), name)


if __name__ == "__main__":
    unittest.main()
