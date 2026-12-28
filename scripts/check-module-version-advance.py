#!/usr/bin/env python3
"""Require a SemVer advance for changes to a module's tracked product files.

On a release line (`release/<major>.<minor>`, RELEASE-14-02) the version moves
once, at the cut. An ordinary PR into the line keeps `VERSION` and records
its product change as a new fragment `changelog.d/<name>.md`. The cut PR
declares `Release-Cut: X.Y.Z`, sets that version, folds every fragment into
`CHANGELOG.md` under `## X.Y.Z` and leaves `changelog.d/` with no fragments.
"""

import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path, PurePosixPath

SEMVER = re.compile(
    r"(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)"
    r"(?:-[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?"
    r"(?:\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?\Z"
)
IMPACTS = {"patch": 3, "minor": 2, "major": 1}
POLICY_FILES = {
    "scripts/check-module-version-advance.py",
    "tests/test_module_version_advance.py",
    ".github/workflows/ci.yml",
    ".github/workflows/contracts.yml",
    ".github/workflows/security.yml",
}
ROOT_DOCS = {"README", "CHANGELOG", "CONTRIBUTING", "LICENSE", "NOTICE"}
RELEASE_LINE = re.compile(r"(?:refs/heads/)?release/(0|[1-9]\d*)\.(0|[1-9]\d*)\Z")
FRAGMENTS = "changelog.d"


class VersionError(Exception):
    pass


def git(*args):
    result = subprocess.run(["git", *args], capture_output=True, check=False)
    if result.returncode:
        raise VersionError(
            result.stderr.decode(errors="replace").strip()
            or "Git cannot verify the selected baseline"
        )
    return result.stdout


def commit(ref):
    return git("rev-parse", "--verify", "--end-of-options", ref + "^{commit}").decode().strip()


def version(ref, path):
    raw = git("show", f"{ref}:{path}").decode("utf-8")
    if path.endswith(".toml"):
        try:
            import tomllib
        except ImportError as err:
            raise VersionError("TOML versions require Python 3.11 or later") from err
        try:
            raw = tomllib.loads(raw)["project"]["version"]
        except (KeyError, TypeError, ValueError) as err:
            raise VersionError(f"{path} lacks a valid project.version") from err
    elif path.endswith((".yaml", ".yml")):
        declarations = re.findall(r"(?m)^version[ \t]*:[^\r\n]*$", raw)
        if len(declarations) != 1:
            raise VersionError(f"{path} must have one top-level version")
        match = re.fullmatch(
            r"version[ \t]*:[ \t]*(?:\"([^\"]+)\"|'([^']+)'|([^\s#]+))"
            r"[ \t]*(?:#.*)?",
            declarations[0],
        )
        if not match:
            raise VersionError(f"{path} has an invalid top-level version")
        raw = next(value for value in match.groups() if value is not None)
    if not isinstance(raw, str):
        raise VersionError(f"{path} version must be text")
    raw = raw.strip()
    match = SEMVER.fullmatch(raw)
    if not match:
        raise VersionError(f"{path} is not a canonical semantic version: {raw!r}")
    return tuple(map(int, match.groups())), raw


def fragment(path, scope=""):
    base = f"{scope}/{FRAGMENTS}" if scope else FRAGMENTS
    parsed = PurePosixPath(path)
    return str(parsed.parent) == base and parsed.suffix == ".md" and parsed.name != "README.md"


def product_path(path, version_path, scope):
    # A standalone VERSION contains only the version. A project descriptor
    # can also contain production dependencies and build settings.
    if (path == version_path and PurePosixPath(path).name == "VERSION") or path in POLICY_FILES:
        return False
    if fragment(path, scope) or path == (f"{scope}/{FRAGMENTS}/README.md" if scope else f"{FRAGMENTS}/README.md"):
        return False
    if scope:
        if not path.startswith(scope + "/"):
            return False
        path = path[len(scope) + 1 :]
    parsed = PurePosixPath(path)
    if (
        len(parsed.parts) == 1
        and parsed.stem in ROOT_DOCS
        and parsed.suffix in ("", ".md", ".rst", ".txt")
    ):
        return False
    # Executable prompts, schemas, configs and unknown paths are product files.
    contract_parts = (
        "api",
        "apis",
        "contract",
        "contracts",
        "interface",
        "interfaces",
        "schema",
        "schemas",
    )
    return not (
        parsed.parts[0] == "docs"
        and parsed.suffix in (".md", ".rst", ".adoc")
        and not any(part.lower() in contract_parts for part in parsed.parts[1:-1])
        and parsed.stem.lower() not in contract_parts
    )


def precedence(display):
    core, sep, pre = display.split("+", 1)[0].partition("-")
    fields = tuple(map(int, core.split(".")))
    # SemVer: a release outranks its prereleases; numeric parts sort before
    # text parts and are compared numerically.
    parts = (
        tuple((0, int(part)) if part.isdigit() else (1, part) for part in pre.split("."))
        if sep
        else ()
    )
    return fields, not bool(sep), parts


def event_baseline(head):
    event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text(encoding="utf-8"))
    name = os.environ.get("GITHUB_EVENT_NAME")
    expected = os.environ.get("GITHUB_SHA")
    if not expected or commit(expected) != head:
        raise VersionError("GitHub checkout is not the exact event commit")
    if name == "pull_request":
        pr = event["pull_request"]
        git("merge-base", "--is-ancestor", commit(pr["head"]["sha"]), head)
        body = pr.get("body") or ""
        matches = re.findall(r"(?im)^Version-Impact:[ \t]*(patch|minor|major)[ \t]*$", body)
        if len(matches) > 1:
            raise VersionError("declare exactly one Version-Impact in the PR body")
        cuts = re.findall(r"(?im)^Release-Cut:[ \t]*(\S+)[ \t]*$", body)
        if len(cuts) > 1:
            raise VersionError("declare at most one Release-Cut in the PR body")
        line = pr["base"].get("ref", "")
        return pr["base"]["sha"], matches[0].lower() if matches else None, line, cuts[0] if cuts else None
    if name == "push" and event.get("ref", "").startswith("refs/heads/"):
        return event["before"], "patch", event["ref"], "push"
    raise VersionError("use an explicit --base for this build or release event")


def release_line(args, base, head, old_display, new_display, changed, cut):
    """RELEASE-14-02: no per-PR version bump; fragments until the one cut."""
    scope = args.scope.strip("/")
    ref = "" if args.staged else head
    if cut == "push":
        # A merge into the line was checked as a PR; recheck its shape only.
        cut = new_display if new_display != old_display else None
    if cut is None:
        if new_display != old_display:
            raise VersionError(
                f"on a release line only the cut PR changes the version ({old_display} -> {new_display}); "
                f"declare Release-Cut: {new_display} or keep {old_display}"
            )
        added = git("diff", "--name-only", "--no-renames", "-z", "--diff-filter=A", base, head) \
            if not args.staged else git("diff", "--name-only", "--no-renames", "-z", "--diff-filter=A", "--cached", head)
        fragments = [p for p in added.decode("utf-8", errors="surrogateescape").split("\0") if p and fragment(p, scope)]
        if changed and not fragments:
            raise VersionError(
                f"product changes on a release line need a new {FRAGMENTS}/<name>.md entry; "
                f"changed: {', '.join(changed[:5])}"
            )
        print(f"release line: {old_display} kept; {len(changed)} product paths; "
              f"{len(fragments)} new changelog fragments; PASS")
        return 0
    if not SEMVER.fullmatch(cut) or cut != new_display or precedence(new_display) <= precedence(old_display):
        raise VersionError(f"Release-Cut {cut} must be the new, higher version ({old_display} -> {new_display})")
    where = (scope + "/" if scope else "") + FRAGMENTS
    listing = git("ls-files", "-z", "--", where) if args.staged else git("ls-tree", "-r", "--name-only", "-z", ref, "--", where)
    left = [p for p in listing.decode("utf-8", errors="surrogateescape").split("\0") if p and fragment(p, scope)]
    if left:
        raise VersionError(f"the cut must fold every fragment into CHANGELOG.md; left: {', '.join(left[:5])}")
    log = (scope + "/" if scope else "") + "CHANGELOG.md"
    text = git("show", f"{ref}:{log}").decode("utf-8", errors="replace") if not args.staged \
        else git("show", f":{log}").decode("utf-8", errors="replace")
    if not re.search(rf"(?m)^## {re.escape(cut)}(?:\s|$)", text):
        raise VersionError(f"{log} lacks a '## {cut}' section for the cut")
    print(f"release cut: {old_display} -> {new_display}; fragments folded; PASS")
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--base", help="exact target or previous release Git commit")
    mode.add_argument("--staged", action="store_true", help="compare the staged commit to HEAD")
    mode.add_argument("--github-event", action="store_true", help="use exact PR merge/push event")
    parser.add_argument("--head", default="HEAD")
    parser.add_argument("--impact", choices=IMPACTS)
    parser.add_argument("--version-path", default="VERSION")
    parser.add_argument("--scope", default="", help="component subtree in a monorepo")
    parser.add_argument("--target", default="", help="target branch; release/X.Y uses the release-line rule")
    parser.add_argument("--release-cut", default=None, help="the cut version, on a release line only")
    args = parser.parse_args()
    try:
        head = commit(args.head)
        if args.staged and head != commit("HEAD"):
            raise VersionError("staged mode must compare the index to actual HEAD")
        impact = args.impact or "patch"
        target, cut = args.target, args.release_cut
        if args.github_event:
            base, declared, target, cut = event_baseline(head)
            if args.impact and declared and args.impact != declared:
                raise VersionError("explicit impact disagrees with the PR declaration")
            impact = declared or args.impact
        else:
            base = head if args.staged else args.base
        base = commit(base)
        git("merge-base", "--is-ancestor", base, head)
        old, old_display = version(base, args.version_path)
        new, new_display = version("" if args.staged else head, args.version_path)
        diff_args = ["diff", "--name-only", "--no-renames", "-z"]
        if args.staged:
            diff_args.extend(["--cached", head])
        else:
            diff_args.extend([base, head])
        paths = git(*diff_args).decode("utf-8", errors="surrogateescape").split("\0")
        changed = [
            path
            for path in paths
            if path and product_path(path, args.version_path, args.scope.strip("/"))
        ]
        if precedence(new_display) < precedence(old_display):
            raise VersionError(f"version regressed: {old_display} -> {new_display}")
        if RELEASE_LINE.fullmatch(target or ""):
            return release_line(args, base, head, old_display, new_display, changed, cut)
        if cut not in (None, "push"):
            raise VersionError("Release-Cut is only for a PR into a release/X.Y line")
        if changed:
            if impact is None:
                raise VersionError(
                    "product changes require a PR body line: Version-Impact: patch|minor|major"
                )
            size = IMPACTS[impact]
            if new[:size] <= old[:size]:
                sample = ", ".join(changed[:5])
                raise VersionError(
                    f"{impact} advance required ({old_display} -> {new_display}); changed: {sample}"
                )
        print(
            f"module version advance: {old_display} -> {new_display}; "
            f"{len(changed)} product paths; PASS"
        )
        return 0
    except (VersionError, KeyError, OSError, UnicodeError, ValueError) as err:
        print(f"module version advance: {err}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
