#!/usr/bin/env python3
"""Decide whether a security patch release is due, and prepare it in the working tree.

Called by ``.github/workflows/security-release.yml``. Stdlib only (plus the
``git``, ``uv`` and ``gh`` CLIs), so it can be run locally for a dry run:

    python3 scripts/security_release.py

The script is idempotent. It compares the runtime dependency set (``uv export
--no-dev``) of the last stable release tag with the one on the current working
tree and decides one of three actions, written to ``$GITHUB_OUTPUT`` as
``action``:

``none``
    Nothing to do (no runtime change, a human release is in flight, or a
    release run is already in progress).
``republish``
    The last tag exists, but PyPI or the GitHub Release does not have it
    (a previous publish failed). The same tag must be dispatched again.
``release``
    The runtime dependencies changed since the last tag. The working tree is
    edited in place: patch version bump in pyproject.toml / manifest.json /
    uv.lock, raised lower bounds of the direct dependencies that were
    updated, and a CHANGELOG entry. Nothing is committed or pushed here.

If commits since the last tag include anything other than Dependabot or
github-actions[bot] work, the script refuses to release (exit 1), because the
release would silently ship unreviewed human changes as a patch.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import re
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
from pathlib import Path

PACKAGE = "apple-health-mcp-server"
RELEASE_WORKFLOW = "release.yml"
SHIPPED_PATHS = ("src/", "pyproject.toml", "uv.lock", "manifest.json")
BOT_AUTHORS = {"dependabot[bot]", "github-actions[bot]"}
_STABLE_TAG = re.compile(r"^v(\d+)\.(\d+)\.(\d+)$")
_PIN = re.compile(r"^([A-Za-z0-9._-]+)==([^\s;]+)")
_REQUIREMENT = re.compile(r"^([A-Za-z0-9._-]+)\s*(\[[^\]]*\])?\s*(.*)$")
_EXPORT = [
    "uv", "export", "--frozen", "--no-dev", "--no-emit-project",
    "--no-hashes", "--no-header", "--no-annotate",
]  # fmt: skip


def _root() -> Path:
    return Path(__file__).resolve().parent.parent


def _run(*args: str, cwd: Path | None = None) -> str:
    return subprocess.run(
        args, cwd=cwd or _root(), check=True, capture_output=True, text=True
    ).stdout


def _norm(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _vkey(version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in re.findall(r"\d+", version))


def _output(key: str, value: str) -> None:
    print(f"{key}={value}")
    path = os.environ.get("GITHUB_OUTPUT")
    if path:
        with open(path, "a", encoding="utf-8") as f:
            f.write(f"{key}={value}\n")


def last_stable_tag() -> str:
    tags = [t for t in _run("git", "tag", "--list", "v*").split() if _STABLE_TAG.match(t)]
    if not tags:
        raise SystemExit("No stable release tag (vX.Y.Z) found; run with full tag history.")
    return max(tags, key=lambda t: tuple(int(p) for p in _STABLE_TAG.match(t).groups()))  # type: ignore[union-attr]


def export_pins(project_dir: Path) -> tuple[str, dict[str, set[str]]]:
    """Return the raw ``uv export`` text and name -> {versions} for runtime dependencies."""
    text = _run(*_EXPORT, "--directory", str(project_dir))
    pins: dict[str, set[str]] = {}
    for line in text.splitlines():
        m = _PIN.match(line)
        if m:
            pins.setdefault(_norm(m.group(1)), set()).add(m.group(2))
    return text, pins


def export_at_tag(tag: str) -> tuple[str, dict[str, set[str]]]:
    with tempfile.TemporaryDirectory() as tmp:
        for name in ("pyproject.toml", "uv.lock"):
            (Path(tmp) / name).write_text(_run("git", "show", f"{tag}:{name}"), encoding="utf-8")
        return export_pins(Path(tmp))


def project_version(root: Path) -> str:
    m = re.search(r'^version = "([^"]+)"', (root / "pyproject.toml").read_text(), re.M)
    if not m:
        raise SystemExit("pyproject.toml: [project] version not found")
    return m.group(1)


def on_pypi(version: str) -> bool:
    url = f"https://pypi.org/pypi/{PACKAGE}/{version}/json"
    try:
        with urllib.request.urlopen(url, timeout=30):
            return True
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return False
        raise


def has_github_release(tag: str) -> bool:
    proc = subprocess.run(
        ["gh", "release", "view", tag], cwd=_root(), capture_output=True, text=True
    )
    if proc.returncode == 0:
        return True
    if "release not found" in proc.stderr.lower():
        return False
    raise SystemExit(f"gh release view {tag} failed: {proc.stderr.strip()}")


def release_run_active(tag: str) -> bool:
    # Every status except "completed" counts as active (queued, in_progress,
    # waiting, pending, requested).
    out = _run(
        "gh", "run", "list", "--workflow", RELEASE_WORKFLOW, "--limit", "50",
        "--json", "headBranch,status",
        "--jq", '.[] | select(.status != "completed") | .headBranch',
    )  # fmt: skip
    return tag in out.split()


def foreign_commits(tag: str) -> list[str]:
    """Return ``<sha> <author> <subject>`` of non-bot, non-merge commits since ``tag``.

    Only commits that touch files reaching users (``SHIPPED_PATHS``) count;
    docs, CI and test changes would not change what the release ships.
    """
    log = _run(
        "git", "log", "--no-merges", "--format=%h\t%an\t%s", f"{tag}..HEAD", "--", *SHIPPED_PATHS
    )
    found = []
    for line in log.splitlines():
        sha, author, subject = line.split("\t", 2)
        if author not in BOT_AUTHORS:
            found.append(f"{sha} {author} {subject}")
    return found


def raise_floors(root: Path, old: dict[str, set[str]], new: dict[str, set[str]]) -> list[str]:
    """Raise ``>=`` lower bounds of direct dependencies that this update raised.

    Mirrors #286: only direct dependencies in ``[project].dependencies`` are
    touched, the upper bound (``<2``) is kept, and a bound is only ever raised.
    """
    path = root / "pyproject.toml"
    text = path.read_text(encoding="utf-8")
    block = re.search(r"^dependencies = \[\n(.*?)^\]", text, re.M | re.S)
    if not block:
        raise SystemExit("pyproject.toml: [project].dependencies not found")
    changes = []
    for m in re.finditer(r'"([^"\n]+)"', re.sub(r"#.*", "", block.group(1))):
        spec = m.group(1)
        req = _REQUIREMENT.match(spec)
        assert req is not None
        name, extras, rest = _norm(req.group(1)), req.group(2) or "", req.group(3)
        if name not in new or name not in old:
            continue
        locked = max(new[name], key=_vkey)
        if max(old[name], key=_vkey) == locked:
            continue
        head, sep, marker = rest.partition(";")  # keep the environment marker out of the way
        tail = head[len(head.rstrip()) :] + sep + marker
        parts = [p.strip() for p in head.split(",") if p.strip()]
        for i, part in enumerate(parts):
            lower = re.match(r">=\s*(\S+)$", part)
            if lower and _vkey(lower.group(1)) < _vkey(locked):
                parts[i] = f">={locked}"
                new_spec = f"{req.group(1)}{extras}{','.join(parts)}{tail}"
                text = text.replace(f'"{spec}"', f'"{new_spec}"', 1)
                changes.append(f"{req.group(1)}: {spec} -> {new_spec}")
                break
        else:
            if any(p.startswith(">=") for p in parts):
                continue  # the existing lower bound is already at or above the locked version
            print(
                f"::warning::{req.group(1)} changed to {locked} but its specifier {spec!r} "
                "has no lower bound (>=) to raise."
            )
    path.write_text(text, encoding="utf-8")
    return changes


def bump_files(root: Path, old_version: str, new_version: str) -> None:
    for name, pattern in (
        ("pyproject.toml", rf'^version = "{re.escape(old_version)}"'),
        ("manifest.json", rf'^(\s*)"version": "{re.escape(old_version)}"'),
    ):
        path = root / name
        text = path.read_text(encoding="utf-8")
        repl = (
            f'version = "{new_version}"'
            if name == "pyproject.toml"
            else rf'\1"version": "{new_version}"'
        )
        text, count = re.subn(pattern, repl, text, count=1, flags=re.M)
        if count != 1:
            raise SystemExit(f"{name}: version {old_version} not found")
        path.write_text(text, encoding="utf-8")
    json.loads((root / "manifest.json").read_text(encoding="utf-8"))


def update_changelog(root: Path, version: str, bullet: str) -> None:
    path = root / "CHANGELOG.md"
    text = path.read_text(encoding="utf-8")
    start = text.find("## [Unreleased]\n")
    if start == -1:
        raise SystemExit("CHANGELOG.md: '## [Unreleased]' heading not found")
    # Insert before the next version heading, so the Unreleased content stays
    # under Unreleased instead of being merged into the new version.
    nxt = re.compile(r"^## \[", re.M).search(text, start + 1)
    pos = nxt.start() if nxt else len(text)
    today = dt.datetime.now(dt.UTC).date().isoformat()
    entry = f"## [{version}] - {today}\n\n### Security\n\n{bullet}\n\n"
    if not nxt:
        entry = "\n" + entry.rstrip("\n") + "\n"
    path.write_text(text[:pos] + entry + text[pos:], encoding="utf-8")


def changed_packages(old: dict[str, set[str]], new: dict[str, set[str]]) -> list[str]:
    lines = []
    for name in sorted(set(old) | set(new)):
        before = ", ".join(sorted(old.get(name, {"(none)"}), key=_vkey))
        after = ", ".join(sorted(new.get(name, {"(removed)"}), key=_vkey))
        if before != after:
            lines.append(f"`{name}` {before} -> {after}")
    return lines


def main() -> int:
    root = _root()
    tag = last_stable_tag()
    tag_version = tag.removeprefix("v")
    print(f"Last stable tag: {tag}")

    if release_run_active(tag):
        print(f"::notice::A {RELEASE_WORKFLOW} run for {tag} is already active; nothing to do.")
        _output("action", "none")
        return 0
    published = (("PyPI", on_pypi(tag_version)), ("GitHub Release", has_github_release(tag)))
    missing = [what for what, ok in published if not ok]
    if missing:
        print(f"::warning::{tag} is missing from {', '.join(missing)}; re-dispatching it.")
        _output("action", "republish")
        _output("tag", tag)
        return 0

    current = project_version(root)
    if current != tag_version:
        print(
            f"::notice::pyproject.toml is at {current}, not at the last tag {tag_version}; "
            "a manual release is in flight. Nothing to do."
        )
        _output("action", "none")
        return 0

    old_text, old_pins = export_at_tag(tag)
    new_text, new_pins = export_pins(root)
    if old_text == new_text:
        print(f"Runtime dependencies are identical to {tag}; nothing to release.")
        _output("action", "none")
        return 0

    foreign = foreign_commits(tag)
    if foreign:
        print(
            f"::error::Runtime dependencies changed since {tag}, but these non-bot commits would "
            "be shipped with an automatic patch release. Cut the release by hand "
            "(CLAUDE.md section 8):"
        )
        for line in foreign:
            print(f"  {line}")
        return 1

    major, minor, patch = (int(p) for p in tag_version.split("."))
    version = f"{major}.{minor}.{patch + 1}"
    changes = changed_packages(old_pins, new_pins)
    print(f"Runtime dependency changes since {tag}:")
    for line in changes:
        print(f"  {line}")

    floors = raise_floors(root, old_pins, new_pins)
    bump_files(root, tag_version, version)
    _run("uv", "lock", "--upgrade-package", PACKAGE)

    # The bump must not drag any unrelated dependency change along.
    after_text, _ = export_pins(root)
    if after_text != new_text:
        print("::error::The runtime dependency set changed during the version bump.")
        return 1
    _run("python3", "scripts/check_version_parity.py")

    bullet = "- Update runtime dependencies to patched releases: " + ", ".join(changes) + "."
    if floors:
        bullet += (
            " Raise the lower bound of the direct dependencies: "
            + ", ".join(f"`{c}`" for c in floors)
            + "."
        )
    update_changelog(root, version, bullet)

    _output("action", "release")
    _output("tag", f"v{version}")
    _output("version", version)
    return 0


if __name__ == "__main__":
    sys.exit(main())
