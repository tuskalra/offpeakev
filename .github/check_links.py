"""Every relative link in the Markdown files points to a file, and to a heading if it names one."""

import pathlib
import re
import sys

root = pathlib.Path(__file__).resolve().parent.parent
LINK = re.compile(r"\]\((?!https?:|mailto:)([^)\s]+)\)")


def anchors(p):
    text = re.sub(r"```.*?```", "", p.read_text(encoding="utf-8"), flags=re.S)
    heads = re.findall(r"^#+ (.+)$", text, re.M)
    return {re.sub(r"[^\w\- ]", "", h.lower()).strip().replace(" ", "-") for h in heads}


bad = []
for md in [p for p in root.rglob("*.md") if not {".venv", "node_modules"} & set(p.parts)]:
    for link in LINK.findall(md.read_text(encoding="utf-8")):
        name, _, frag = link.partition("#")
        target = (md.parent / name).resolve() if name else md
        if not target.exists():
            bad.append(f"{md.relative_to(root)}: {link}: no such file")
        elif frag and frag not in anchors(target):
            bad.append(f"{md.relative_to(root)}: {link}: no such heading")
print("\n".join(bad) or "all links OK")
sys.exit(bool(bad))
