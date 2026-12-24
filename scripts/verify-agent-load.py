#!/usr/bin/env python3
"""Prove that each agent can actually load the skill from its own directory.

This is the acceptance path for the mirroring work. A mirror that exists
on disk is not the same as a mirror the agent will find, so each agent is
checked against the directory it really scans, and the skill is parsed
the way the loader parses it.

The agent scan paths were read out of the installed binaries, not assumed:

    claude   ~/.local/share/mise/installs/claude/*/claude
             contains the literal ".claude/skills" and the
             "skills-dir plugins" auto-load source type.
    codex    ~/.local/share/mise/installs/codex/*/bin/codex
             contains the literal ".codex/skills".
    cursor   ~/.local/share/mise/installs/cursor-agent/*/dist-package/index.js
             contains the literal ".cursor/skills".
    jcode    ~/.jcode/builds/versions/*/jcode-linux-*.bin
             contains ".jcode/skills" and ".agents/skills".
    opencode reads its config from ~/.config/opencode, whose skills
             directory is ~/.config/opencode/skills.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys

HOME = os.path.expanduser("~")
SKILL_NAME = "android-scrcpy-control"
SOURCE = os.path.join(HOME, ".agents", "skills", SKILL_NAME)

# The directory each agent really scans.
AGENTS = {
    "claude": os.path.join(HOME, ".claude", "skills"),
    "codex": os.path.join(HOME, ".codex", "skills"),
    "opencode": os.path.join(HOME, ".config", "opencode", "skills"),
    "jcode": os.path.join(HOME, ".jcode", "skills"),
    "cursor": os.path.join(HOME, ".cursor", "skills"),
}

failures: list[str] = []
passed = 0


def check(label: str, ok: bool, detail: str = "") -> None:
    global passed
    if ok:
        passed += 1
        print(f"  PASS  {label}")
    else:
        failures.append(label)
        print(f"  FAIL  {label}" + (f" - {detail}" if detail else ""))


def parse_frontmatter(text: str) -> tuple[dict, str]:
    """Split a SKILL.md into its YAML frontmatter and its body.

    The loader needs the frontmatter to open and close with a line of
    three dashes, and needs a name and a description inside it.
    """
    if not text.startswith("---\n"):
        return {}, text
    end = text.find("\n---\n", 3)
    if end == -1:
        return {}, text
    block = text[4:end + 1]
    body = text[end + 5:]

    data: dict = {}
    key = None
    for line in block.splitlines():
        if not line.strip():
            continue
        if line.startswith((" ", "\t", "-")) and key:
            # A continuation of the previous key.
            value = data.get(key)
            if isinstance(value, list):
                value.append(line.strip().lstrip("- ").strip().strip('"'))
            elif isinstance(value, str) and value:
                data[key] = f"{value} {line.strip().strip(chr(34))}".strip()
            continue
        match = re.match(r"^([A-Za-z0-9_-]+):\s*(.*)$", line)
        if not match:
            continue
        key = match.group(1)
        raw = match.group(2).strip()
        if raw.startswith("[") and raw.endswith("]"):
            data[key] = [v.strip().strip('"') for v in raw[1:-1].split(",") if v.strip()]
        elif raw.startswith('"') and raw.endswith('"'):
            data[key] = raw[1:-1]
        elif raw:
            data[key] = raw
        else:
            data[key] = ""
    return data, body


def main() -> int:
    print("agent skill loading")
    print()

    source_skill = os.path.join(SOURCE, "SKILL.md")
    check("the source skill has a SKILL.md", os.path.isfile(source_skill), source_skill)
    if not os.path.isfile(source_skill):
        print(f"\nFAILED: {len(failures)} of {passed + len(failures)} checks failed")
        return 1

    with open(source_skill) as handle:
        source_text = handle.read()
    source_meta, source_body = parse_frontmatter(source_text)
    check("the source frontmatter has a name",
          source_meta.get("name") == SKILL_NAME,
          f"got {source_meta.get('name')!r}")
    check("the source frontmatter has a description",
          bool(source_meta.get("description")),
          "the description is empty")
    check("the source frontmatter has a compatibility note",
          bool(source_meta.get("compatibility")),
          "compatibility is empty")

    # The scripts the skill tells an agent to run have to be there and
    # executable, or the loaded skill would tell the agent to run
    # something it cannot run.
    for script in ("android_cli.py", "adb_connect.py", "adb_discover.py",
                   "adb_pair.py", "android_camera.py", "install",
                   "android-mirror", "android-watch"):
        path = os.path.join(SOURCE, "scripts", script)
        check(f"the source ships an executable {script}",
              os.path.isfile(path) and os.access(path, os.X_OK),
              path)

    for agent, skills_dir in AGENTS.items():
        print(f"  -- {agent} ({skills_dir})")
        skill_dir = os.path.join(skills_dir, SKILL_NAME)

        if os.path.islink(skill_dir):
            resolved = os.path.realpath(skill_dir)
            check(f"{agent}: the mirror resolves to the source",
                  resolved == os.path.realpath(SOURCE),
                  f"{resolved}")
        else:
            check(f"{agent}: the mirror directory exists",
                  os.path.isdir(skill_dir), skill_dir)

        check(f"{agent}: the mirror has a SKILL.md",
              os.path.isfile(os.path.join(skill_dir, "SKILL.md")),
              skill_dir)

        skill_md = os.path.join(skill_dir, "SKILL.md")
        if not os.path.isfile(skill_md):
            continue

        with open(skill_md) as handle:
            text = handle.read()
        meta, body = parse_frontmatter(text)

        check(f"{agent}: the frontmatter parses",
              bool(meta), "no frontmatter found")
        check(f"{agent}: the name is {SKILL_NAME}",
              meta.get("name") == SKILL_NAME,
              f"got {meta.get('name')!r}")
        check(f"{agent}: the description is present",
              bool(meta.get("description")), "the description is empty")
        check(f"{agent}: the description names the triggers",
              "scrcpy" in (meta.get("description") or "").lower(),
              "the description does not mention scrcpy")
        check(f"{agent}: the body is not empty",
              len(body.strip()) > 500,
              f"the body is {len(body.strip())} characters")
        check(f"{agent}: the body is the same as the source",
              body == source_body, "the body differs from the source")
        check(f"{agent}: the description is the same as the source",
              meta.get("description") == source_meta.get("description"),
              "the description differs from the source")

        # The CLI the skill instructs the agent to call must run from
        # the mirror. This is the command the skill actually names.
        cli = os.path.join(skill_dir, "scripts", "android_cli.py")
        if os.path.isfile(cli):
            result = subprocess.run(
                [sys.executable, cli, "--help"],
                capture_output=True, text=True, timeout=60,
            )
            check(f"{agent}: the CLI in the mirror runs",
                  result.returncode == 0 and "webcam" in result.stdout,
                  f"rc={result.returncode}")
            check(f"{agent}: the CLI offers every subcommand",
                  all(word in result.stdout for word in
                      ("discover", "connect", "pair", "mirror", "webcam",
                       "camera", "wait", "shell", "push", "pull", "doctor",
                       "watch", "status")),
                  "a subcommand is missing from the help")

    print()
    if failures:
        print(f"FAILED: {len(failures)} of {passed + len(failures)} checks failed")
        for item in failures:
            print(f"  - {item}")
        return 1
    print(f"OK: all {passed} checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
