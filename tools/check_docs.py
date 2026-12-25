"""Check the repository's inline Markdown links and fenced JSON, offline."""

import json
import re
import subprocess
import sys
import unicodedata
from pathlib import Path
from urllib.parse import unquote, urlsplit

ROOT = Path(__file__).resolve().parents[1]
LINK = re.compile(r"\]\((<[^>]+>|[^)\s]+)(?:\s+\"[^\"]*\")?\)")
HEADER = re.compile(r"^#{1,6}\s+(.+?)\s*$")


def slug(title: str) -> str:
    return "".join(
        ch
        for ch in title.strip().lower().replace(" ", "-")
        if ch in "-_" or unicodedata.category(ch)[0] in "LN"
    )


def check(root: Path, files: set[Path]) -> list[str]:
    errors: list[str] = []
    anchors: dict[Path, set[str]] = {}
    links: list[tuple[Path, int, str]] = []
    examples = 0
    for path in sorted(files):
        if path.suffix.lower() != ".md":
            continue
        if path.is_symlink() or not path.is_file():
            errors.append(f"{path.relative_to(root)}: missing or linked document")
            continue
        headings = anchors[path] = set[str]()
        fence = ""
        snippet: list[str] = []
        start = 0
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if fence:
                if line.strip() == fence:
                    fence = ""
                    if start:
                        examples += 1
                        try:
                            json.loads("\n".join(snippet))
                        except ValueError as error:
                            errors.append(f"{path.relative_to(root)}:{start}: {error}")
                elif start:
                    snippet.append(line)
                continue
            if match := re.fullmatch(r"(`{3,}|~{3,})(.*)", line.strip()):
                fence = match[1]
                start = number if match[2].strip().lower() == "json" else 0
                snippet = []
                continue
            if header := HEADER.match(line):
                key = slug(header[1])
                anchor = key
                serial = 0
                while anchor in headings:
                    serial += 1
                    anchor = f"{key}-{serial}"
                headings.add(anchor)
            links.extend((path, number, m[1].strip("<>")) for m in LINK.finditer(line))
        if fence:
            errors.append(f"{path.relative_to(root)}: unclosed code fence")

    directories = {p for file in files for p in file.parents if p.is_relative_to(root)}
    navigation: dict[Path, set[Path]] = {p: set() for p in anchors}
    local = 0
    for source, number, url in links:
        parts = urlsplit(url)
        if parts.scheme in {"https", "http", "mailto"}:
            continue
        local += 1
        target = (
            (source.parent / unquote(parts.path)).resolve() if parts.path else source
        )
        if (
            parts.scheme
            or parts.netloc
            or parts.path.startswith("/")
            or (target not in files and target not in directories)
            or not target.exists()
            or (
                parts.fragment
                and target in anchors
                and unquote(parts.fragment) not in anchors[target]
            )
        ):
            errors.append(f"{source.relative_to(root)}:{number}: {url}")
        elif target in anchors:
            navigation[source].add(target)
    # A closed cycle of otherwise valid guides is still invisible to users.
    home = root / "README.md"
    if home in anchors:
        reachable = {home}
        pending = [home]
        while pending:
            for page in navigation[pending.pop()] - reachable:
                reachable.add(page)
                pending.append(page)
        for page in sorted(anchors.keys() - reachable):
            if page.is_relative_to(root / "docs"):
                errors.append(f"{page.relative_to(root)}: not reachable from README.md")
    print(f"Markdown: {len(anchors)}, local links: {local}, JSON examples: {examples}")
    return errors


if __name__ == "__main__":
    tracked = (
        subprocess.check_output(["git", "ls-files", "-z"], cwd=ROOT)
        .decode()
        .split("\0")
    )
    issues = check(ROOT, {ROOT / name for name in tracked if name})
    for issue in issues:
        print(issue, file=sys.stderr)
    sys.exit(bool(issues))
