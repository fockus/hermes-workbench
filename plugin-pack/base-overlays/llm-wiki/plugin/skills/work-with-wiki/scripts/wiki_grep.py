#!/usr/bin/env python3
"""Structural search over an LLM Wiki: headings, frontmatter, tags, links, text.

Exit codes: 0 matches found, 1 no matches, 2 usage or environment error.
Everything is stdlib-only; ``.index/`` is never opened.
"""

import argparse
import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import wiki_common as wiki  # noqa: E402


def _regex(pattern, ignore_case=False):
    try:
        return re.compile(pattern, re.IGNORECASE if ignore_case else 0)
    except re.error as exc:
        raise wiki.WikiError(f"bad regex {pattern!r}: {exc}") from None


def _section(pages, rx):
    matches = []
    for page in pages:
        for head in page["headings"]:
            if rx.search(head["title"]):
                matches.append({"path": page["path"], "line": head["line"],
                                "level": head["level"], "title": head["title"]})
    return matches


def _field(pages, name, rx):
    matches = []
    for page in pages:
        values = wiki.field_values(page["meta"], name)
        if not values:
            continue
        if rx is not None:
            values = [value for value in values if rx.search(value)]
            if not values:
                continue
        matches.append({
            "path": page["path"],
            "line": page["key_lines"].get(name, 1),
            "field": name,
            "value": ", ".join(values),
            "values": values,
        })
    return matches


def _tag(pages, rx):
    matches = []
    for page in pages:
        tags = [tag for tag in wiki.tags_of(page["meta"]) if rx.search(tag)]
        if not tags:
            continue
        matches.append({
            "path": page["path"],
            "line": page["key_lines"].get("tags", 1),
            "field": "tags",
            "value": ", ".join(tags),
            "values": tags,
        })
    return matches


def _link(pages, rx):
    matches = []
    for page in pages:
        for link in page["links"]:
            if rx.search(link["target"]) or rx.search(link["text"]):
                matches.append({"path": page["path"], "line": link["line"],
                                "kind": link["kind"], "target": link["target"],
                                "text": link["text"]})
    return matches


def _backlinks(pages, page):
    keys = page["keys"]
    matches = []
    for other in pages:
        if other["path"] == page["path"]:
            continue
        for link in other["links"]:
            if wiki.normalize_target(link["target"], other["path"]) & keys:
                matches.append({"path": other["path"], "line": link["line"],
                                "kind": link["kind"], "target": link["target"],
                                "text": link["text"]})
    return matches


def _text(pages, rx, context):
    matches = []
    for page in pages:
        hits = [n for n, line in enumerate(page["lines"], 1) if rx.search(line)]
        for number in hits:
            item = {"path": page["path"], "line": number,
                    "text": page["lines"][number - 1]}
            if context:
                low = max(1, number - context)
                high = min(len(page["lines"]), number + context)
                item["before"] = [page["lines"][i - 1] for i in range(low, number)]
                item["after"] = [page["lines"][i - 1] for i in range(number + 1, high + 1)]
            matches.append(item)
    return matches


def _outline(page):
    return [{"path": page["path"], "line": head["line"],
             "level": head["level"], "title": head["title"]}
            for head in page["headings"]]


def _render(mode, matches, args):
    out = []
    if mode in ("field", "tag"):
        for m in matches:
            out.append(f"{m['path']}:{m['line']}: {m['field']}: {m['value']}")
    elif mode == "section":
        for m in matches:
            out.append(f"{m['path']}:{m['line']}: {m['title']}")
    elif mode == "link":
        for m in matches:
            label = f"[[{m['target']}]]" if m["kind"] == "wikilink" else f"[{m['text']}]({m['target']})"
            out.append(f"{m['path']}:{m['line']}: {label}")
    elif mode == "backlinks":
        for m in matches:
            label = f"[[{m['target']}]]" if m["kind"] == "wikilink" else f"[{m['text']}]({m['target']})"
            out.append(f"{m['path']}:{m['line']}: {label}")
    elif mode == "outline":
        if matches:
            out.append(f"# {matches[0]['path']}")
        for m in matches:
            out.append("  " * (m["level"] - 1) + m["title"])
    elif mode == "text":
        last = None
        for m in matches:
            if last and (m["path"] != last[0] or m["line"] > last[1] + 1):
                out.append("--")
            for offset, line in enumerate(m.get("before", []), 1):
                out.append(f"{m['path']}-{m['line'] - len(m['before']) + offset - 1}- {line}")
            out.append(f"{m['path']}:{m['line']}: {m['text']}")
            for offset, line in enumerate(m.get("after", []), 1):
                out.append(f"{m['path']}-{m['line'] + offset}- {line}")
            last = (m["path"], m["line"] + len(m.get("after", [])))
    return "\n".join(out)


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="wiki_grep.py",
        description="Structural search over wiki/*.md (headings, frontmatter, tags, links, text).",
    )
    parser.add_argument("--root", help="wiki root holding .wiki.json (default: $MB_WIKI, ~/.hermes/llm-wiki)")
    parser.add_argument("--json", action="store_true", help="machine-readable output")
    parser.add_argument("-i", "--ignore-case", action="store_true", help="case-insensitive regex")
    parser.add_argument("-C", "--context", type=int, default=0, help="context lines for --text")
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--section", metavar="REGEX", help="search headings only")
    action.add_argument("--field", metavar="NAME", help="search one frontmatter key")
    action.add_argument("--tag", metavar="REGEX", help="search frontmatter tags (alias of --field tags)")
    action.add_argument("--link", metavar="REGEX", help="search [[wiki-links]] and markdown links")
    action.add_argument("--backlinks", metavar="PAGE", help="pages linking to PAGE")
    action.add_argument("--text", metavar="REGEX", help="full-text content search")
    action.add_argument("--outline", metavar="PAGE", help="indented heading tree of one page")
    parser.add_argument("--value", metavar="REGEX", help="value filter for --field")
    args = parser.parse_args(argv)

    try:
        if args.context < 0 or args.context > 20:
            raise wiki.WikiError("-C expects 0..20")
        if args.value and not args.field:
            raise wiki.WikiError("--value requires --field")
        root = wiki.wiki_root(args.root)
        cfg = wiki.load_config(root)
        pages = wiki.load_pages(root, cfg)
        if not pages:
            raise wiki.WikiError(f"no markdown pages under {root / 'wiki'}")

        if args.section:
            mode, query = "section", args.section
            matches = _section(pages, _regex(args.section, args.ignore_case))
        elif args.field:
            mode, query = "field", args.field
            value = _regex(args.value, args.ignore_case) if args.value else None
            matches = _field(pages, args.field, value)
        elif args.tag:
            mode, query = "tag", args.tag
            matches = _tag(pages, _regex(args.tag, args.ignore_case))
        elif args.link:
            mode, query = "link", args.link
            matches = _link(pages, _regex(args.link, args.ignore_case))
        elif args.backlinks:
            mode, query = "backlinks", args.backlinks
            matches = _backlinks(pages, wiki.resolve_page(pages, args.backlinks))
        elif args.text:
            mode, query = "text", args.text
            matches = _text(pages, _regex(args.text, args.ignore_case), args.context)
        else:
            mode, query = "outline", args.outline
            matches = _outline(wiki.resolve_page(pages, args.outline))
    except wiki.WikiError as exc:
        print(f"wiki_grep.py: {exc}", file=sys.stderr)
        return 2

    if args.json:
        payload = {"ok": True, "root": str(root), "mode": mode, "query": query,
                   "count": len(matches), "matches": matches}
        if mode in ("outline", "backlinks"):
            payload["page"] = matches[0]["path"] if matches else query
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    elif matches:
        print(_render(mode, matches, args))
    if not matches:
        print(f"wiki_grep.py: no matches for --{mode} {query}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
