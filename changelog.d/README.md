# Changelog fragments (release lines)

On a release line (`release/X.Y`), a PR does not change `VERSION` or the other
version files. A product change adds one fragment here instead:
`changelog.d/<short-name>.md`, holding one or a few `- ` bullets that say what
changed for operators and integrators.

The version moves once, in the cut PR:

1. From a `bunker-ops` checkout run
   `python3 scripts/release-cut.py X.Y.Z --root <path to this repository>`.
   It folds every fragment into `CHANGELOG.md` under `## X.Y.Z — DATE`, removes
   them and writes `VERSION`. Then set the same version in the other places that
   this repository's version check compares.
2. The PR body carries `Release-Cut: X.Y.Z`. CI
   (`scripts/check-module-version-advance.py`) checks that the version is new and
   higher, no fragment is left and `CHANGELOG.md` has the section.

On `develop` and `main` the old rule stays: `Version-Impact:` and a bump per PR.
