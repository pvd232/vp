"""Validate vp argument names, help examples, and documentation."""

import argparse
import ast
import contextlib
import io
import re
import shlex
import sys
import tomllib
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from vp import nomenclature
from vp.cli import parse_cli
from vp.examples import EXAMPLES

ROOT = Path(__file__).resolve().parents[1]
EXTERNAL_DOC_OPTIONS = frozenset(
    {
        "--cask",
        "--git-protocol",
        "--no-launch-browser",
        "--no-progress-bar",
        "--python",
        "--reinstall",
        "--select",
        "--sha256",
        "--unshallow",
        "--web",
    }
)
OPTION_TOKEN = re.compile(r"(?<![\w-])--[a-z][a-z0-9-]*")
INLINE = re.compile(r"`([^`\n]+)`")
FENCED = re.compile(r"^\s*(?:\$\s+)?(vp(?:\s|$).*)$", re.MULTILINE)
BAD_TERMS = re.compile(r"\b(?:instance name|worker name)\b", re.IGNORECASE)


def walk(parser, path=()):
    """Enumerate the entire argparse tree, including nested command aliases."""
    yield path, parser
    for name, child in parser.operations.items():
        yield from walk(child, (*path, name))
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            for name, child in action.choices.items():
                yield from walk(child, (*path, name))


def inventory():
    """Collect argument declarations from the parser tree."""
    cli, _ = parse_cli(["cpu"])
    return list(walk(cli))


def audit_parser():
    """Require every declared value argument to use one canonical metavar."""
    errors = []
    rows = inventory()
    for path, parser in rows:
        for action in parser._actions:
            if isinstance(action, argparse._SubParsersAction):
                continue
            is_value = action.nargs != 0
            if action.option_strings and not is_value:
                continue
            names = tuple(action.option_strings) or (action.dest,)
            expected = nomenclature.argument_metavar(parser.prog, names)
            if expected is None and is_value:
                errors.append(
                    f"{' '.join(path) or 'root'}: unregistered argument {names}"
                )
            elif expected is not None and action.metavar != expected:
                errors.append(
                    f"{' '.join(path)}: {names} uses {action.metavar!r}, expected {expected!r}"
                )
    return errors


def documented_commands(text):
    """Extract inline commands and shell-code lines."""
    for item in INLINE.findall(text):
        item = item.strip()
        if item.startswith("vp ") and not re.match(r"vp\s+\d", item):
            yield item
        if item.startswith("TZ=") and " vp " in item:
            yield "vp " + item.split(" vp ", 1)[1]  # TZ override
    for item in FENCED.findall(text):
        yield item.strip()


def parse_documented(command):
    """Validate documented command syntax using the parser."""
    words = shlex.split(command)
    if not words or words[0] != "vp":
        return
    if len(words) == 2 and words[1] == "--version":
        return
    normalized = [nomenclature.PLACEHOLDERS.get(w, w) for w in words[1:]]
    with (
        contextlib.redirect_stderr(io.StringIO()) as errors,
        contextlib.redirect_stdout(io.StringIO()),
    ):
        try:
            parse_cli(normalized)
        except SystemExit as exc:
            if exc.code == 0:
                return  # help and --version are valid commands
            paths = {path for path, _ in inventory()}
            if (
                tuple(normalized) in paths
                and "the following arguments are required" in errors.getvalue()
            ):
                return  # Accept abbreviated command references
            raise ValueError(
                f"{command}: parse exit {exc.code}: {errors.getvalue().strip()}"
            ) from None


def audit_preview(guide):
    """Check the installer independently of the CLI under test."""
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]
    repo = project["urls"]["Repository"]
    expected = ["uv", "tool", "install", "--reinstall", f"git+{repo}.git@main"]
    commands = [
        shlex.split(line, comments=True)
        for block in re.findall(r"(?ms)^```sh[ \t]*\n(.*?)^```[ \t]*$", guide)
        for line in block.splitlines()
        if line.lstrip().startswith("uv tool install")
    ]
    errors = []
    if commands != [expected]:
        errors.append(f"docs/first-worker.md: expected {shlex.join(expected)}")
    if f"{repo}/commit/" in guide:
        errors.append("docs/first-worker.md: preview links must follow main")
    if f"`vp {project['version']}`" not in guide:
        errors.append("docs/first-worker.md: expected the current preview version")
    return errors


def audit_text():
    """Scan every Markdown doc, Python docstring and CLI example for name drift."""
    errors = []
    all_options = {
        word
        for _, parser in inventory()
        for action in parser._actions
        for word in action.option_strings
    }
    entries = [
        (f"help:{topic}", command)
        for topic, rows in EXAMPLES.items()
        for command, _ in rows
    ]
    for file in [ROOT / "README.md", *sorted((ROOT / "docs").rglob("*.md"))]:
        content = file.read_text()
        if file == ROOT / "docs/first-worker.md":
            errors.extend(audit_preview(content))
        for flag in OPTION_TOKEN.findall(content):
            if flag not in all_options | EXTERNAL_DOC_OPTIONS | {"--check"}:
                errors.append(f"{file.relative_to(ROOT)}: undocumented option {flag}")
        # Scan descriptions of full VM names.
        for match in BAD_TERMS.finditer(content):
            errors.append(f"{file.relative_to(ROOT)}: obsolete {match.group(0)!r}")
        for command in documented_commands(content):
            entries.append(
                (str(file.relative_to(ROOT)), command.removeprefix("vp "))
            )
    # Include package, test, and tooling docstrings.
    for file in sorted(
        path
        for directory in ("vp", "tests", "tools")
        for path in (ROOT / directory).rglob("*.py")
    ):
        tree = ast.parse(file.read_text(), filename=str(file))
        for node in ast.walk(tree):
            if not isinstance(
                node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)
            ):
                continue
            docstring = ast.get_docstring(node) or ""
            for match in BAD_TERMS.finditer(docstring):
                errors.append(
                    f"{file.relative_to(ROOT)}: obsolete {match.group(0)!r} in docstring"
                )
            for flag in OPTION_TOKEN.findall(docstring):
                if flag not in all_options | EXTERNAL_DOC_OPTIONS | {"--check"}:
                    errors.append(
                        f"{file.relative_to(ROOT)}: unknown documented CLI option {flag}"
                    )
            for command in documented_commands(docstring):
                entries.append(
                    (
                        f"{file.relative_to(ROOT)} docstring",
                        command.removeprefix("vp "),
                    )
                )
    for source, cmd in entries:
        try:
            parse_documented("vp " + cmd)
        except (ValueError, IndexError) as exc:
            errors.append(f"{source}: {exc}")
    return errors, len(entries), len(all_options)


def main():
    """Report parser, example, and documentation drift through the exit code."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--check",
        action="store_true",
        help="Check parser and documentation consistency",
    )
    parser.parse_args()
    errors = audit_parser()
    text_errors, commands, flags = audit_text()
    errors.extend(text_errors)
    if errors:
        for message in errors:
            print("FAIL " + message)
        raise SystemExit(1)
    print(
        f"PASS: {len(inventory())} command routes, {flags} options, "
        f"{commands} documented examples; all metavariables and docs match."
    )


if __name__ == "__main__":
    main()
