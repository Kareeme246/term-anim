#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
import ast
import io
import re
import shutil
import subprocess
import sys
import tokenize
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BASELINE_DIR = ROOT / "scripts" / "baselines"
BASE_REF = "origin/main"
SIZE_WARN = 900
SIZE_FAIL = 1200
EXCLUDE = re.compile(r"^(scripts/baselines/|gui/target/)")
SOURCE_EXTS = {".py", ".rs", ".sh"}
DESIGN_INCLUDE = re.compile(r"^gui/src/.*\.rs$")
EDITORCONFIG = """root = true

[*]
charset = utf-8
end_of_line = lf
insert_final_newline = true
trim_trailing_whitespace = true
indent_style = space
indent_size = 2

[*.{swift,py,rs}]
indent_size = 4

[{*.go,go.mod,go.sum,Makefile,*.pbxproj}]
indent_style = tab
"""

PY_SUPPRESSION = re.compile(
    r"#\s*(noqa\b|type:\s*ignore|ruff:\s*noqa|pyright:\s*ignore|fmt:\s*(off|skip))"
)
SH_SUPPRESSION = re.compile(r"#\s*shellcheck\s+disable=")
SH_DIRECTIVE = re.compile(r"#\s*shellcheck\s+(source|shell|external-sources)=")
RS_SUPPRESSION = re.compile(r"#!?\[\s*(allow|expect)\s*\(")
RS_COMMENT_SUPPRESSION = re.compile(r"rustfmt::skip|clippy::")
DESIGN_RULES = [
    re.compile(
        r"Color32::from_(rgb|rgba_unmultiplied|rgba_premultiplied|gray|black_alpha|white_alpha)\s*\("
    ),
    re.compile(r"#[0-9a-fA-F]{6}\b"),
    re.compile(r"\badd_space\(\s*[0-9]"),
    re.compile(r"\bMargin::(same|symmetric)\(\s*[0-9]"),
    re.compile(r"\.(spacing|item_spacing|inner_margin|outer_margin)\(\s*(egui::)?vec2\(\s*[0-9]"),
    re.compile(r"\bFontId::(proportional|monospace|new)\(\s*[0-9]"),
]


@dataclass(frozen=True)
class Comment:
    text: str
    kind: str


def git(*args: str) -> str:
    executable = shutil.which("git")
    if executable is None:
        raise SystemExit("guardrails: git is not on PATH")
    return subprocess.run(
        [executable, *args], cwd=ROOT, capture_output=True, text=True, check=True
    ).stdout


def tracked_files() -> list[str]:
    out = git("ls-files", "--cached", "--others", "--exclude-standard", "-z")
    return [
        path
        for path in out.split("\0")
        if path and (ROOT / path).is_file() and not EXCLUDE.match(path)
    ]


def python_comments(text: str) -> list[Comment]:
    found: list[Comment] = []
    in_script_block = False
    for token in tokenize.generate_tokens(io.StringIO(text).readline):
        if token.type != tokenize.COMMENT:
            continue
        body = token.string
        if body.strip() == "# /// script":
            in_script_block = True
        if in_script_block:
            if body.strip() == "# ///":
                in_script_block = False
            found.append(Comment(body, "directive"))
        elif token.start[0] == 1 and body.startswith("#!"):
            found.append(Comment(body, "directive"))
        elif PY_SUPPRESSION.search(body):
            found.append(Comment(body, "suppression"))
        else:
            found.append(Comment(body, "comment"))
    documented = ast.Module | ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef
    found.extend(
        Comment("docstring", "comment")
        for node in ast.walk(ast.parse(text))
        if isinstance(node, documented) and ast.get_docstring(node, clean=False) is not None
    )
    return found


def shell_comments(text: str) -> list[Comment]:
    found: list[Comment] = []
    for number, line in enumerate(text.splitlines(), start=1):
        quote = ""
        previous = " "
        for index, char in enumerate(line):
            if quote:
                if char == quote and previous != "\\":
                    quote = ""
            elif char in "'\"":
                quote = char
            elif char == "#" and previous in " \t;":
                body = line[index:]
                if number == 1 and body.startswith("#!"):
                    kind = "directive"
                elif SH_SUPPRESSION.search(body):
                    kind = "suppression"
                elif SH_DIRECTIVE.search(body):
                    kind = "directive"
                else:
                    kind = "comment"
                found.append(Comment(body, kind))
                break
            previous = char
    return found


def _block_comment_end(text: str, start: int) -> int:
    depth = 0
    j = start
    while j < len(text):
        if text.startswith("/*", j):
            depth += 1
            j += 2
        elif text.startswith("*/", j):
            depth -= 1
            j += 2
            if depth == 0:
                return j
        else:
            j += 1
    return j


def _literal_end(text: str, start: int) -> int:
    if raw := re.match(r'b?r(#*)"', text[start:]):
        closing = '"' + raw.group(1)
        end = text.find(closing, start + raw.end())
        return len(text) if end == -1 else end + len(closing)
    char = text[start]
    if char == '"':
        j = start + 1
        while j < len(text) and text[j] != '"':
            j += 2 if text[j] == "\\" else 1
        return j + 1
    if char == "'":
        if text.startswith("\\", start + 1):
            return text.find("'", start + 2) + 1
        if start + 2 < len(text) and text[start + 2] == "'":
            return start + 3
    return start


def rust_scan(text: str) -> tuple[list[Comment], str]:
    comments: list[Comment] = []
    code: list[str] = []
    i = 0
    while i < len(text):
        if text.startswith("//", i):
            end = text.find("\n", i)
            end = len(text) if end == -1 else end
            body = text[i:end]
            kind = "suppression" if RS_COMMENT_SUPPRESSION.search(body) else "comment"
            comments.append(Comment(body, kind))
        elif text.startswith("/*", i):
            end = _block_comment_end(text, i)
            comments.append(Comment(text[i:end], "comment"))
        else:
            end = _literal_end(text, i)
            if end == i:
                code.append(text[i])
                i += 1
                continue
        code.append(re.sub(r"[^\n]", " ", text[i:end]))
        i = end
    return comments, "".join(code)


def comments_of(path: str, text: str) -> list[Comment]:
    suffix = Path(path).suffix
    if suffix == ".py":
        return python_comments(text)
    if suffix == ".sh":
        return shell_comments(text)
    if suffix == ".rs":
        comments, code = rust_scan(text)
        attributes = [Comment(m.group(0), "suppression") for m in RS_SUPPRESSION.finditer(code)]
        return comments + attributes
    return []


def read(path: str) -> str:
    return (ROOT / path).read_text(encoding="utf-8")


def sources(files: list[str]) -> list[str]:
    return [path for path in files if Path(path).suffix in SOURCE_EXTS]


def count_kind(files: list[str], kind: str) -> dict[str, int]:
    counts: dict[str, int] = {}
    for path in sources(files):
        total = sum(1 for c in comments_of(path, read(path)) if c.kind == kind)
        if total:
            counts[path] = total
    return counts


def count_comments(files: list[str]) -> dict[str, int]:
    return count_kind(files, "comment")


def count_suppressions(files: list[str]) -> dict[str, int]:
    return count_kind(files, "suppression")


def token_lines(code: str) -> set[int]:
    lines: set[int] = set()
    inside = False
    depth = 0
    for number, line in enumerate(code.splitlines(), start=1):
        if not inside and re.match(r"(pub(\([^)]*\))?\s+)?(const|static)\s", line):
            inside = True
            depth = 0
        if inside:
            lines.add(number)
            depth += line.count("(") + line.count("[") + line.count("{")
            depth -= line.count(")") + line.count("]") + line.count("}")
            if depth <= 0 and line.rstrip().endswith(";"):
                inside = False
    return lines


def count_design(files: list[str]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for path in files:
        if not DESIGN_INCLUDE.match(path):
            continue
        _, code = rust_scan(read(path))
        tokens = token_lines(code)
        total = 0
        for number, line in enumerate(code.splitlines(), start=1):
            if number in tokens:
                continue
            total += sum(len(rule.findall(line)) for rule in DESIGN_RULES)
        if total:
            counts[path] = total
    return counts


def count_sizes(files: list[str]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for path in sources(files):
        lines = len(read(path).splitlines())
        if lines > SIZE_WARN:
            counts[path] = lines
    return counts


@dataclass(frozen=True)
class Ratchet:
    count: Callable[[list[str]], dict[str, int]]
    what: str
    exact: bool = False


RATCHETS = {
    "comments": Ratchet(count_comments, "code comments (decisions belong in docs)"),
    "suppressions": Ratchet(count_suppressions, "lint suppressions"),
    "design": Ratchet(count_design, "raw design values (use named constants)"),
    "size": Ratchet(count_sizes, "lines", exact=True),
}


def parse_baseline(text: str) -> dict[str, int]:
    entries: dict[str, int] = {}
    for line in text.splitlines():
        if line.strip():
            path, count = line.split("\t")
            entries[path] = int(count)
    return entries


def read_baseline(name: str) -> dict[str, int]:
    path = BASELINE_DIR / f"{name}.txt"
    return parse_baseline(path.read_text(encoding="utf-8")) if path.exists() else {}


def write_baseline(name: str, counts: dict[str, int]) -> None:
    BASELINE_DIR.mkdir(parents=True, exist_ok=True)
    lines = [f"{path}\t{count}\n" for path, count in sorted(counts.items())]
    (BASELINE_DIR / f"{name}.txt").write_text("".join(lines), encoding="utf-8")


def check_ratchet(name: str, files: list[str], *, write: bool) -> list[str]:
    ratchet = RATCHETS[name]
    current = ratchet.count(files)
    tracked = {p: c for p, c in current.items() if c > SIZE_FAIL} if name == "size" else current
    if write:
        write_baseline(name, tracked)
        print(f"{name}: baseline written ({len(tracked)} files)")
        return []
    baseline = read_baseline(name)
    errors: list[str] = []
    for path, count in sorted(tracked.items()):
        allowed = baseline.get(path)
        if allowed is None:
            if name == "size":
                errors.append(f"{path}: {count} lines, over the {SIZE_FAIL}-line cap")
            else:
                errors.append(f"{path}: {count} {ratchet.what}, none allowed")
        elif count > allowed:
            errors.append(f"{path}: {count} {ratchet.what}, baseline allows {allowed}")
        elif count < allowed:
            stale = "" if ratchet.exact else " (stale entry)"
            errors.append(
                f"{path}: {count} {ratchet.what}, baseline says {allowed}{stale}; "
                "run with --write-baseline"
            )
    errors.extend(
        f"{path}: stale baseline entry ({allowed}); run with --write-baseline"
        for path, allowed in sorted(baseline.items())
        if path not in tracked
    )
    if name == "size":
        for path, count in sorted(current.items()):
            if count <= SIZE_FAIL:
                print(
                    f"warning: {path} has {count} lines "
                    f"(warns over {SIZE_WARN}, fails over {SIZE_FAIL})",
                    file=sys.stderr,
                )
    return [f"{name}: {error}" for error in errors]


def check_shrink_only() -> list[str]:
    try:
        base = git("merge-base", "HEAD", BASE_REF).strip()
    except subprocess.CalledProcessError:
        return [f"baselines: cannot find the merge base with {BASE_REF}; fetch it first"]
    errors: list[str] = []
    for name in RATCHETS:
        try:
            before = parse_baseline(git("show", f"{base}:scripts/baselines/{name}.txt"))
        except subprocess.CalledProcessError:
            continue
        for path, count in read_baseline(name).items():
            was = before.get(path)
            if was is None:
                errors.append(
                    f"baselines: {name} gained a new entry for {path}; fix the code instead"
                )
            elif count > was:
                errors.append(
                    f"baselines: {name} grew for {path} ({was} -> {count}); "
                    "baselines may only shrink"
                )
    return errors


def check_tools() -> list[str]:
    errors: list[str] = []
    ruff = (ROOT / "ruff.toml").read_text(encoding="utf-8")
    if not re.search(r'^required-version = "==\d+\.\d+\.\d+"$', ruff, re.MULTILINE):
        errors.append("tools: ruff.toml must pin required-version to one exact release")
    toolchain = (ROOT / "gui" / "rust-toolchain.toml").read_text(encoding="utf-8")
    if not re.search(r'^channel = "\d+\.\d+\.\d+"$', toolchain, re.MULTILINE):
        errors.append("tools: gui/rust-toolchain.toml must pin channel to one exact release")
    verify = (ROOT / "scripts" / "verify.sh").read_text(encoding="utf-8")
    errors.extend(
        f"tools: scripts/verify.sh must pin {tool} to one exact release"
        for tool in ("RUFF_VERSION", "SHELLCHECK_VERSION")
        if not re.search(rf'^{tool}="\d+(\.\d+)+"$', verify, re.MULTILINE)
    )
    pinned = re.search(r'^RUFF_VERSION="([\d.]+)"$', verify, re.MULTILINE)
    if pinned and f'required-version = "=={pinned.group(1)}"' not in ruff:
        errors.append("tools: ruff.toml required-version and RUFF_VERSION disagree")
    return errors


def check_editorconfig() -> list[str]:
    path = ROOT / ".editorconfig"
    if not path.exists() or path.read_text(encoding="utf-8") != EDITORCONFIG:
        return [".editorconfig: must match the fleet standard file byte for byte"]
    return []


CHECKS: dict[str, Callable[[], list[str]]] = {
    "baselines": check_shrink_only,
    "tools": check_tools,
    "editorconfig": check_editorconfig,
}
ALL = [*RATCHETS, *CHECKS]


def run(selected: list[str], *, write: bool) -> list[str]:
    files = tracked_files()
    errors: list[str] = []
    for name in selected:
        if name in RATCHETS:
            errors.extend(check_ratchet(name, files, write=write))
        elif not write:
            errors.extend(CHECKS[name]())
    return errors


def main() -> int:
    args = sys.argv[1:]
    write = "--write-baseline" in args
    names = [a for a in args if not a.startswith("--")]
    selected = ALL if not names or "all" in names else names
    unknown = [n for n in selected if n not in ALL]
    if unknown:
        print(f"unknown check: {', '.join(unknown)}", file=sys.stderr)
        print(f"usage: guardrails.py [{'|'.join(ALL)}|all] [--write-baseline]", file=sys.stderr)
        return 2
    errors = run(selected, write=write)
    for error in errors:
        print(error, file=sys.stderr)
    if errors:
        print(f"guardrails: {len(errors)} problem(s)", file=sys.stderr)
        return 1
    if not write:
        print(f"guardrails: {', '.join(selected)} ok")
    return 0


if __name__ == "__main__":
    sys.exit(main())
