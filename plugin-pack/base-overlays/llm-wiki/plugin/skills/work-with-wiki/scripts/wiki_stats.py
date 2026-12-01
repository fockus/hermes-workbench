#!/usr/bin/env python3
"""One-shot structural health report for an LLM Wiki (index-free, stdlib only).

Counts pages, lines and words, frontmatter completeness, orphans, broken
``[[links]]`` and the tag histogram. Exit codes: 0 report produced, 1 issues
found with ``--fail-on-issues``, 2 usage or environment error.
"""

import argparse
import datetime
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import wiki_common as wiki  # noqa: E402

REQUIRED = ("type", "status", "updated", "sources")
KNOWN = REQUIRED + ("title", "tags", "summary", "aliases", "id", "updated_by")
NAV = {"wiki/index.md", "wiki/log.md"}


def build(root):
    cfg = wiki.load_config(root)
    pages = wiki.load_pages(root, cfg)
    known_targets = {page["path"] for page in pages}
    keys = {page["path"]: page["keys"] for page in pages}
    by_rel = {page["path"]: page for page in pages}

    per_page, frontmatter, orphans, broken, broken_md = [], [], [], [], []
    tags = {}
    total_lines = total_words = total_headings = 0

    for page in pages:
        rel = page["path"]
        body = page["lines"][page["offset"]:]
        words = len(" ".join(body).split())
        total_lines += len(page["lines"])
        total_words += words
        total_headings += len(page["headings"])
        per_page.append({
            "path": rel,
            "title": page["title"],
            "lines": len(page["lines"]),
            "words": words,
            "headings": len(page["headings"]),
            "status": (page["meta"].get("status") or "").strip() if isinstance(page["meta"].get("status"), str) else "",
        })
        for tag in wiki.tags_of(page["meta"]):
            tags[tag] = tags.get(tag, 0) + 1

        if rel not in NAV:
            missing = [name for name in REQUIRED if name not in page["meta"]]
            extra = [name for name in page["meta"] if name not in KNOWN]
            entry = {"path": rel, "missing": missing, "extra": extra,
                     "no_frontmatter": page["offset"] == 0}
            if page["offset"] == 0:
                entry["missing"] = list(REQUIRED)
            if missing or extra or page["offset"] == 0:
                frontmatter.append(entry)

        for link in page["links"]:
            if link["kind"] == "wikilink":
                target_keys = wiki.normalize_target(link["target"], rel)
                if any(target_keys & other for other in keys.values()):
                    continue
                if link["target"].lower() in known_targets:
                    continue
                if (root / link["target"]).exists():
                    continue
                broken.append({"path": rel, "line": link["line"], "target": link["target"]})
            else:
                target = link["target"]
                if wiki.URL.match(target) or target.startswith("//"):
                    continue
                local = target.split("#", 1)[0]
                if not local:
                    continue
                resolved = (root / rel).parent / local
                if not resolved.exists():
                    broken_md.append({"path": rel, "line": link["line"], "target": target})

    # orphans: no inbound link from any other page
    inbound = {rel: 0 for rel in keys}
    for page in pages:
        for link in page["links"]:
            for rel, page_keys in keys.items():
                if rel == page["path"]:
                    continue
                if wiki.normalize_target(link["target"], page["path"]) & page_keys:
                    inbound[rel] += 1
    for rel, count in sorted(inbound.items()):
        if count == 0 and rel not in NAV:
            orphans.append({"path": rel, "title": by_rel[rel]["title"]})

    return {
        "ok": True,
        "root": str(root),
        "generated": datetime.datetime.now(datetime.timezone.utc)
        .replace(microsecond=0).isoformat(),
        "pages": {"count": len(pages), "lines": total_lines, "words": total_words,
                  "headings": total_headings, "per_page": per_page},
        "frontmatter": {"required": list(REQUIRED), "issues": frontmatter},
        "orphans": orphans,
        "broken_links": broken,
        "broken_markdown_links": broken_md,
        "tags": dict(sorted(tags.items(), key=lambda item: (-item[1], item[0]))),
    }


def _report(data):
    pages = data["pages"]
    out = [f"root: {data['root']}",
           f"pages: {pages['count']}  lines: {pages['lines']}  words: {pages['words']}  headings: {pages['headings']}",
           "",
           "pages by size:"]
    for item in pages["per_page"]:
        out.append(f"  {item['path']}  lines={item['lines']} words={item['words']} headings={item['headings']}")
    out += ["", f"frontmatter issues ({len(data['frontmatter']['issues'])}):"]
    for item in data["frontmatter"]["issues"]:
        detail = []
        if item.get("no_frontmatter"):
            detail.append("no frontmatter")
        if item["missing"] and not item.get("no_frontmatter"):
            detail.append("missing=" + ",".join(item["missing"]))
        if item["extra"]:
            detail.append("extra=" + ",".join(item["extra"]))
        out.append(f"  {item['path']}  {'; '.join(detail)}")
    out += ["", f"orphans ({len(data['orphans'])}):"]
    out += [f"  {item['path']}" for item in data["orphans"]]
    out += ["", f"broken wikilinks ({len(data['broken_links'])}):"]
    out += [f"  {item['path']}:{item['line']}: [[{item['target']}]]" for item in data["broken_links"]]
    if data["broken_markdown_links"]:
        out += ["", f"broken markdown links ({len(data['broken_markdown_links'])}):"]
        out += [f"  {item['path']}:{item['line']}: {item['target']}" for item in data["broken_markdown_links"]]
    out += ["", f"tags ({len(data['tags'])}):"]
    for tag, count in data["tags"].items():
        out.append(f"  {tag} {count}")
    return "\n".join(out)


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="wiki_stats.py",
        description="Structural health report for wiki/*.md (index-free).",
    )
    parser.add_argument("--root", help="wiki root holding .wiki.json (default: $MB_WIKI, ~/.hermes/llm-wiki)")
    parser.add_argument("--json", action="store_true", help="machine-readable output")
    parser.add_argument("--fail-on-issues", action="store_true",
                        help="exit 1 when frontmatter, orphan or link issues exist")
    args = parser.parse_args(argv)

    try:
        root = wiki.wiki_root(args.root)
        data = build(root)
    except wiki.WikiError as exc:
        print(f"wiki_stats.py: {exc}", file=sys.stderr)
        return 2

    print(json.dumps(data, ensure_ascii=False, indent=2) if args.json else _report(data))
    issues = (bool(data["frontmatter"]["issues"]) or bool(data["orphans"])
              or bool(data["broken_links"]) or bool(data["broken_markdown_links"]))
    return 1 if (args.fail_on_issues and issues) else 0


if __name__ == "__main__":
    sys.exit(main())
