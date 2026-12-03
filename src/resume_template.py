"""Reorder complete bullet commands inside owner-supplied résumé sections."""
from dataclasses import dataclass
import re


_DOCUMENT = re.compile(r"(?m)^[ \t]*\\(begin|end)[ \t]*\{document\}")
_TOKEN = re.compile(r"%[^\r\n]*|\\[A-Za-z@]+|\\[^\r\n]|[{}]")
_TRIVIA = re.compile(r"(?:\s|%[^\r\n]*)*")
_ITEM = re.compile(r"\\resumeItem(?![A-Za-z@])")
_ERROR = (
    "Unsupported LaTeX bullet layout. Use resumeItemListStart/End groups of resumeItem{...} "
    "in Experience or Projects, or use the explicit accomplishment marker."
)


@dataclass(frozen=True)
class Bullet:
    id: str
    start: int
    end: int
    text: str


def _argument(source, start, end):
    opening = _TRIVIA.match(source, start, end).end()
    if opening == end or source[opening] != "{":
        raise ValueError(_ERROR)
    depth = 1
    for match in _TOKEN.finditer(source, opening + 1, end):
        token = match[0]
        if token == "{":
            depth += 1
        elif token == "}":
            depth -= 1
            if not depth:
                return source[opening + 1:match.start()], match.end()
    raise ValueError(_ERROR)


def _commands(source, start, end):
    depth = 0
    for match in _TOKEN.finditer(source, start, end):
        token = match[0]
        if token == "{":
            depth += 1
        elif token == "}":
            depth -= 1
            if depth < 0:
                raise ValueError(_ERROR)
        elif not depth and token.startswith("\\"):
            yield match
    if depth:
        raise ValueError(_ERROR)


def _bullet_text(markup):
    """Project ordinary formatting to plain text for ranking; never render this projection."""
    parts = []
    cursor = 0
    for match in _TOKEN.finditer(markup):
        if match.start() < cursor:
            continue
        parts.append(markup[cursor:match.start()])
        cursor = match.end()
        command = match[0]
        if command in {r"\href", r"\url", r"\nolinkurl"}:
            _, cursor = _argument(markup, cursor, len(markup))
        elif len(command) == 2 and command[0] == "\\" and command[1] in "%&#_{}$":
            parts.append(command[1])
    parts.append(markup[cursor:])
    return " ".join("".join(parts).replace("~", " ").split())


def _list_bullets(source, start, end, number):
    bullets = []
    start = _TRIVIA.match(source, start, end).end()
    while start < end:
        command = _ITEM.match(source, start, end)
        if command is None:
            raise ValueError(_ERROR)
        markup, close = _argument(source, command.end(), end)
        text = _bullet_text(markup)
        if not text:
            raise ValueError(_ERROR)
        bullets.append(Bullet(f"group-{number}-item-{len(bullets) + 1}", start, close, text))
        start = _TRIVIA.match(source, close, end).end()
    if not bullets:
        raise ValueError(_ERROR)
    return bullets


def original_bullet_groups(source):
    """Find reorderable Experience and Projects lists in the document body only."""
    bounds = list(_DOCUMENT.finditer(source))
    if [match[1] for match in bounds] != ["begin", "end"]:
        raise ValueError(_ERROR)
    start, end = bounds[0].end(), bounds[1].start()
    groups = {}
    number = 0
    list_start = None
    eligible = False
    for match in _commands(source, start, end):
        if match[0] == r"\section":
            if list_start is not None:
                raise ValueError(_ERROR)
            position = match.end()
            if source[position:position + 1] == "*":
                position += 1
            section, _ = _argument(source, position, end)
            eligible = bool(re.search(r"\b(?:experience|projects)\b", _bullet_text(section), re.IGNORECASE))
        elif match[0] == r"\resumeItemListStart":
            if list_start is not None:
                raise ValueError(_ERROR)
            number += 1
            list_start = match.end()
        elif match[0] == r"\resumeItemListEnd":
            if list_start is None:
                raise ValueError(_ERROR)
            if eligible:
                bullets = _list_bullets(source, list_start, match.start(), number)
                if len(bullets) > 1:
                    groups[number] = bullets
            list_start = None
    if list_start is not None or not groups:
        raise ValueError(_ERROR)
    return groups


def prioritize_original_bullets(source, groups, selected):
    """Move whole commands only within their existing list and keep all other source spans."""
    ranks = {identity: rank for rank, identity in enumerate(selected)}
    pieces = []
    changes = []
    cursor = 0
    for number, bullets in groups.items():
        ordered = sorted(bullets, key=lambda bullet: ranks.get(bullet.id, len(ranks)))
        if ordered == bullets:
            continue
        changes.append({"group": number, "before_ids": [bullet.id for bullet in bullets],
                        "after_ids": [bullet.id for bullet in ordered]})
        for slot, bullet in zip(bullets, ordered, strict=True):
            pieces.extend((source[cursor:slot.start], source[bullet.start:bullet.end]))
            cursor = slot.end
    pieces.append(source[cursor:])
    return "".join(pieces), changes
