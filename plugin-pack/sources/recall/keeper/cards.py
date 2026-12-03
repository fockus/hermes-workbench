"""Memory cards as Markdown files: ``<wiki>/wiki/memory/<section>/<id>.md`` and one ``index.md`` per section.

The files are the memory: a person may read, edit, move or delete them, and the keeper reads them afresh every time.
A card is linked by its id (``[[m0012]]``), which is its file name and never changes, so moving it breaks nothing.
``recall: off`` in the front matter (a replaced or forgotten card, every ``index.md``) keeps a file out of search.
A file that does not parse as a card is never touched.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path

TYPES = {"decision": "Решение", "mistake": "Ошибка", "outcome": "Итог", "preference": "Предпочтение", "fact": "Факт"}
PLURAL = {"decision": "Решения", "mistake": "Ошибки", "outcome": "Итоги", "preference": "Предпочтения", "fact": "Факты"}
RELS = {"because": "потому что", "caused_by": "причина", "led_to": "привело к", "fixed_by": "исправлено", "contradicts": "противоречит",
        "related": "связано"}
ACTIVE, SUPERSEDED, FORGOTTEN = "active", "superseded", "forgotten"
INBOX = "inbox"
ID = re.compile(r"m\d{4,}")
SECTION = re.compile(r"[a-z0-9][a-z0-9-]{0,40}(/[a-z0-9][a-z0-9-]{0,40})?")
_WHY, _LINKS, _SOURCES, _BEFORE = "## Почему", "## Связи", "## Источники", "## Раньше"
_LINK = re.compile(r"- (\S+) \[\[(m\d{4,})\]\]")


@dataclass
class Card:
    id: str
    type: str
    title: str
    text: str
    date: str  # YYYY-MM-DD the memory is from
    section: str
    why: str = ""
    links: list[tuple[str, str]] = field(default_factory=list)  # (rel, card id)
    sources: list[str] = field(default_factory=list)  # "date `ref`: «quote»"
    before: list[str] = field(default_factory=list)  # "date: the text it replaced"
    status: str = ACTIVE
    superseded_by: str = ""
    pinned: bool = False  # the user asked for it: the keeper may file and link it, never change or replace it
    path: Path | None = None


def write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    part = path.with_name(".%s.part" % path.name)
    part.write_text(text, encoding="utf-8")
    os.replace(part, path)


def one_line(text: str) -> str:
    return " ".join(str(text).split())


def front(text: str) -> tuple[dict[str, str], str]:
    """The flat ``key: value`` front matter and the body after it."""
    if not text.startswith("---\n"):
        return {}, text
    head, closed, body = text[4:].partition("\n---\n")
    if not closed:
        return {}, text
    return dict(line.split(": ", 1) for line in head.split("\n") if ": " in line), body


def render(card: Card, titles: dict[str, str]) -> str:
    fields = [("id", card.id), ("type", card.type), ("date", card.date), ("status", card.status)]
    if card.superseded_by:
        fields.append(("superseded_by", card.superseded_by))
    if card.pinned:
        fields.append(("pinned", "yes"))
    if card.status != ACTIVE:
        fields.append(("recall", "off"))
    out = ["---", *("%s: %s" % pair for pair in fields), "---", "# " + one_line(card.title), "",
           "%s · %s" % (TYPES[card.type], card.date), ""]
    if card.text.strip():
        out += [_plain(card.text), ""]
    if card.why.strip():
        out += [_WHY, "", _plain(card.why), ""]
    for heading, lines in ((_LINKS, ["%s [[%s]] %s" % (rel, to, titles.get(to, "")) for rel, to in card.links]),
                           (_SOURCES, card.sources), (_BEFORE, card.before)):
        if lines:
            out += [heading, "", *("- " + one_line(line) for line in lines), ""]
    return "\n".join(out)


def _plain(text: str) -> str:
    """``text`` whose lines cannot be taken for a heading of the card."""
    return "\n".join("\\" + line if line.startswith("#") else line for line in text.strip().split("\n"))


def parse(path: Path, section: str) -> Card | None:
    try:
        fields, body = front(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError):
        return None
    if fields.get("id") != path.stem or not ID.fullmatch(path.stem) or fields.get("type") not in TYPES:
        return None
    parts: dict[str, list[str]] = {"": []}
    title, where = "", ""
    for line in body.split("\n"):
        if not title and line.startswith("# "):
            title = line[2:].strip()
        elif line.strip() in (_WHY, _LINKS, _SOURCES, _BEFORE):
            where = line.strip()
            parts[where] = []
        else:
            parts[where].append(line[1:] if line.startswith("\\#") else line)
    if not title:
        return None
    text = "\n".join(parts[""]).strip()
    label, _, rest = text.partition("\n")
    if label.startswith(TYPES[fields["type"]] + " · "):
        text = rest.strip()
    items = {key: [line[2:] for line in lines if line.startswith("- ")] for key, lines in parts.items()}
    return Card(id=path.stem, type=fields["type"], title=title, text=text, date=fields.get("date", ""), section=section,
                why="\n".join(parts.get(_WHY, [])).strip(),
                links=[m.groups() for m in map(_LINK.match, parts.get(_LINKS, [])) if m],
                sources=items.get(_SOURCES, []), before=items.get(_BEFORE, []), status=fields.get("status", ACTIVE),
                superseded_by=fields.get("superseded_by", ""), pinned=fields.get("pinned") == "yes", path=path)


class Library:
    """The cards of one wiki (the user's general one or a project's)."""

    def __init__(self, root: Path):
        self.root = root  # <wiki>/wiki/memory
        self.cards: dict[str, Card] = {}
        self.sections: dict[str, tuple[str, str]] = {}  # path -> (title, about)
        self._changed: set[str] = set()
        for path in sorted(root.rglob("*.md")):
            section = path.parent.relative_to(root).as_posix()
            if path.name == "index.md":
                if section != ".":
                    fields = front(path.read_text(encoding="utf-8", errors="replace"))[0]
                    self.sections[section] = (fields.get("title", section), fields.get("about", ""))
            elif (card := parse(path, section)) is not None:
                self.cards[card.id] = card
                self.sections.setdefault(section, (section, ""))

    def active(self) -> list[Card]:
        return [c for c in self.cards.values() if c.status == ACTIVE]

    def put(self, card: Card) -> None:
        self.cards[card.id] = card
        self.sections.setdefault(card.section, (card.section, ""))
        self._changed.add(card.id)

    def describe(self, section: str, title: str, about: str) -> None:
        old = self.sections.get(section, ("", ""))
        self.sections[section] = (one_line(title) or old[0] or section, one_line(about) or old[1])
        parent = section.rpartition("/")[0]
        if parent:
            self.sections.setdefault(parent, (parent, ""))

    def save(self) -> None:
        """Write the changed cards (a moved one leaves its old place) and every table of contents."""
        titles = {c.id: c.title for c in self.cards.values()}
        for card in [self.cards[i] for i in sorted(self._changed)]:
            path = self.root / card.section / (card.id + ".md")
            write(path, render(card, titles))
            if card.path is not None and card.path != path:
                card.path.unlink(missing_ok=True)
            card.path = path
        self._changed.clear()
        for section in self.sections:
            write(self.root / section / "index.md", self._contents(section))
        write(self.root / "index.md", self._contents(""))

    def children(self, section: str) -> list[str]:
        return sorted(s for s in self.sections if s.rpartition("/")[0] == section and s != section)

    def within(self, section: str) -> list[Card]:
        """The active cards of a section and of the sections under it."""
        return [c for c in self.active() if not section or c.section == section or c.section.startswith(section + "/")]

    def _contents(self, section: str) -> str:
        title, about = self.sections.get(section, ("Память", "Решения, ошибки, итоги, предпочтения и факты по разделам."))
        out = ["---", "title: " + title, "about: " + about, "recall: off", "---", "# " + title, "", about, ""]
        if children := self.children(section):
            out += ["## Разделы", ""]
            out += ["- [%s](%s/index.md) (%d): %s" % (self.sections[s][0], s.rpartition("/")[2], len(self.within(s)),
                                                     self.sections[s][1]) for s in children] + [""]
        here = [c for c in self.cards.values() if c.section == section] if section else []
        for kind, heading in PLURAL.items():
            cards = sorted((c for c in here if c.type == kind and c.status == ACTIVE), key=lambda c: (c.date, c.id), reverse=True)
            if cards:
                out += ["## " + heading, "", *("- [%s](%s.md) %s: %s" % (c.id, c.id, c.date, c.title) for c in cards), ""]
        old = [c for c in here if c.status == SUPERSEDED]
        if old:
            out += ["## Заменённые", "", *("- [%s](%s.md) %s → %s" % (c.id, c.id, c.title, c.superseded_by) for c in old), ""]
        return "\n".join(out)


def root(home: Path, project_id: str | None) -> Path:
    base = home / "projects" / project_id if project_id else home
    return base / "llm-wiki" / "wiki" / "memory"


def all_roots(home: Path) -> list[Path]:
    """The general memory and every project's that exists."""
    return [root(home, None), *sorted((home / "projects").glob("*/llm-wiki/wiki/memory"))]


def next_id(home: Path) -> int:
    """Ids are shared by every wiki of the profile, so a digest or a reply names a card without its project."""
    used = [int(p.stem[1:]) for base in all_roots(home) for p in base.rglob("m*.md") if ID.fullmatch(p.stem)]
    return max(used, default=0) + 1
