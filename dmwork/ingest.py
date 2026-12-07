import re
from dataclasses import dataclass, replace
from datetime import datetime, timezone

import ijson

from .core import pack


@dataclass
class Message:
    number: int
    author: str
    aliases: tuple[str, ...]
    timestamp: str
    text: str


def timestamp(value, custom=""):
    value = value.strip()
    if not custom:
        try:
            dt = datetime.fromisoformat(value)
        except ValueError:
            dt = None
    else:
        dt = None
    for fmt in ([custom] if custom else [
        "%d-%b-%y %I:%M %p", "%d-%b-%y %H:%M", "%d-%b-%Y %H:%M",
        "%m/%d/%Y %I:%M %p", "%m/%d/%Y %H:%M", "%Y. %m. %d. %H:%M",
        "%Y-%m-%d %p %I:%M", "%Y. %m. %d. %p %I:%M",
    ]):
        if dt:
            break
        try:
            dt = datetime.strptime(value.replace("오전", "AM").replace("오후", "PM"), fmt)
        except ValueError:
            continue
    if dt is None:
        raise ValueError("TXT 날짜를 해석할 수 없습니다. txt_time_format을 지정하세요.")
    if dt.tzinfo:
        dt = dt.astimezone(timezone.utc)
    return dt.isoformat()


HEADER = re.compile(r"^\[([^\]]+)\]\s+(.+?)\s*$")
META = {"{Attachments}", "{Embed}", "{Reactions}", "{Stickers}", "{Sticker}", "{Forwarded Message}"}


def read_messages(path, fmt=""):
    if path.suffix.lower() == ".json":
        with path.open("rb") as f:
            if f.read(3) != b"\xef\xbb\xbf":
                f.seek(0)
            for i, row in enumerate(ijson.items(f, "messages.item"), 1):
                if row.get("type", "Default") not in {"Default", "Reply"}:
                    continue
                a = row["author"]
                if a.get("isBot"):
                    continue
                aliases = {str(a[k]) for k in ("name", "nickname", "id") if a.get(k)}
                if a.get("discriminator") not in (None, "", "0000", "0"):
                    aliases.add(f"{a['name']}#{a['discriminator']}")
                yield Message(i, str(a["id"]), tuple(sorted(aliases)),
                              timestamp(row["timestamp"]), row.get("content") or "")
        return
    if path.suffix.lower() != ".txt":
        raise ValueError("TXT 또는 JSON 내보내기 파일을 지정하세요.")
    with path.open(encoding="utf-8-sig") as f:
        current = None
        lines = []
        skip = False
        number = 0
        for line in f:
            line = line.rstrip("\r\n")
            header = HEADER.match(line)
            if header and re.search(r"\d", header[1]) and re.search(r"\d[:시]\s*\d", header[1]):
                if current:
                    yield replace(current, text="\n".join(lines).strip())
                author = header[2].removesuffix(" (pinned)")
                number += 1
                current = Message(number, author, (author,), timestamp(header[1], fmt), "")
                lines, skip = [], False
            elif line in META or line == "=" * 62:
                skip = True
            elif current and not skip:
                lines.append(line)
        if current:
            yield replace(current, text="\n".join(lines).strip())


def participants(path, fmt):
    people = {}
    for m in read_messages(path, fmt):
        people.setdefault(m.author, set()).update(m.aliases)
    if not people:
        raise ValueError("읽을 수 있는 메시지가 없습니다. JSON 또는 날짜 형식을 확인하세요.")
    return people


def resolve(people, target):
    if target in people:
        return target
    matches = [key for key, names in people.items() if target in names]
    if len(matches) != 1:
        raise ValueError("대상 사용자 없음 또는 동명이인입니다. authors로 정확한 ID/이름을 확인하세요.")
    return matches[0]


PATTERNS = [
    (r"(?i)(?:https?://|www\.)[^\s<>]+", "[링크]"),
    (r"[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}", "[메일]"),
    (r"<(?:@!?|@&|#)\d+>|<a?:\w+:\d+>", "[멘션]"),
    (r"(?<!\w)@[\w.-]+", "[멘션]"),
    (r"(?<!\d)\d{6}[- ]?[1-8]\d{6}(?!\d)", "[개인번호]"),
    (r"(?<!\d)(?:\+82[- .]?\d{1,2}|0\d{1,2})[- .]?\d{3,4}[- .]?\d{4}(?!\d)", "[전화]"),
    (r"(?<!\d)(?:\+1[- .]?)?\(?\d{3}\)?[- .]\d{3}[- .]\d{4}(?!\d)", "[전화]"),
    (r"(?<!\d)\d{15,20}(?!\d)", "[식별자]"),
    (r"\b(?:\d{1,3}\.){3}\d{1,3}\b", "[주소]"),
]


def masker(people, terms):
    names = {s for aliases in people.values() for s in aliases if s}
    names.update(s for s in terms if s.strip())
    private = re.compile("|".join(re.escape(s) for s in sorted(names, key=len, reverse=True)), re.I) if names else None
    rules = [(re.compile(p), repl) for p, repl in PATTERNS]

    def mask(value):
        for pattern, repl in rules:
            value = pattern.sub(repl, value)
        return private.sub("[비공개]", value) if private else value

    return mask


def segments(text, count, limit):
    """Split on Unicode character boundaries and preserve every source character."""
    while text:
        hi = min(len(text), 4 * limit)
        if count(text[:hi]) > limit:
            lo = 1
            while lo < hi:
                mid = (lo + hi + 1) // 2
                if count(text[:mid]) <= limit:
                    lo = mid
                else:
                    hi = mid - 1
            hi = lo
            space = max(text.rfind(" ", hi // 2, hi), text.rfind("\n", hi // 2, hi))
            if space >= 0:
                hi = space + 1
        yield text[:hi]
        text = text[hi:]


def chunks(messages, target, mask, enc, limit, overlap):
    # Each JSON record includes local source location. Timestamps stay local.
    def count(value):
        return len(enc.encode_ordinary(value))

    def size(row):
        return count(pack(wire(row))) + 1

    history, sizes, used = [], [], 2
    overlap_limit = int(limit * overlap)
    fresh = False
    for msg in messages:
        content = mask(msg.text).strip()
        offset = 0
        for part in segments(content, count, max(32, overlap_limit - 40)):
            row = dict(message=msg.number, role="target" if msg.author == target else "other",
                       text=part, offset=offset, timestamp=msg.timestamp)
            offset += len(part)
            weight = size(row)
            if used + weight > limit and history:
                yield merge_parts(history)
                # Keep the suffix nearest the configured token overlap, clipping
                # one long record when it straddles the overlap boundary.
                tail, tail_sizes, left = [], [], overlap_limit
                for prev, prev_size in zip(reversed(history), reversed(sizes)):
                    if prev_size <= left:
                        tail.append(prev)
                        tail_sizes.append(prev_size)
                        left -= prev_size
                        continue
                    if left > 24:
                        lo, hi = 0, len(prev["text"])
                        while lo < hi:
                            n = (lo + hi + 1) // 2
                            if size({**prev, "text": prev["text"][-n:]}) <= left:
                                lo = n
                            else:
                                hi = n - 1
                        if lo:
                            clipped = {**prev, "text": prev["text"][-lo:],
                                       "offset": prev["offset"] + len(prev["text"]) - lo}
                            tail.append(clipped)
                            tail_sizes.append(size(clipped))
                    break
                history, sizes = tail[::-1], tail_sizes[::-1]
                used = sum(sizes) + 2
                fresh = False
            history.append(row)
            sizes.append(weight)
            used += weight
            fresh = True
    if fresh:
        yield merge_parts(history)


def merge_parts(rows):
    merged = []
    for row in rows:
        if merged and merged[-1]["message"] == row["message"]:
            merged[-1]["text"] += row["text"]
        else:
            merged.append(row.copy())
    return merged


def wire(row):
    return {k: row[k] for k in ("message", "role", "text")}
