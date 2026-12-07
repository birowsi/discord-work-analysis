import hashlib
import json
from collections import Counter
from pathlib import Path

import ijson

from .ingest import read_messages, resolve, timestamp


def _author_aliases(author):
    aliases = {str(author[k]) for k in ("name", "nickname", "id") if author.get(k)}
    if author.get("discriminator") not in (None, "", "0000", "0"):
        aliases.add(f"{author['name']}#{author['discriminator']}")
    return sorted(aliases)


def _iter_json_records(path):
    """Stream normalized message records and channel metadata from a DiscordChatExporter JSON file."""
    channel_label = path.stem
    with path.open("rb") as f:
        if f.read(3) != b"\xef\xbb\xbf":
            f.seek(0)
        head = f.read(4096).decode("utf-8", errors="ignore")
        # Extract lightweight channel/guild header if present near file start.
        try:
            f.seek(0)
            if f.read(3) != b"\xef\xbb\xbf":
                f.seek(0)
            # Use ijson kvitems only on top-level non-messages keys if small, else fast parse on messages.
            for k, v in ijson.kvitems(f, ""):
                if k == "channel" and isinstance(v, dict):
                    channel_label = v.get("name") or v.get("id") or channel_label
                elif k == "guild" and isinstance(v, dict) and v.get("name"):
                    channel_label = f"{v['name']} / {channel_label}"
                elif k == "messages":
                    break
        except Exception:
            pass

    with path.open("rb") as f:
        if f.read(3) != b"\xef\xbb\xbf":
            f.seek(0)
        for idx, row in enumerate(ijson.items(f, "messages.item"), 1):
            if row.get("type", "Default") not in {"Default", "Reply"}:
                continue
            author = row.get("author") or {}
            if author.get("isBot"):
                continue
            author_id = str(author.get("id") or "")
            if not author_id:
                continue
            ts = timestamp(row["timestamp"])
            content = row.get("content") or ""
            ref = (row.get("reference") or {}).get("messageId")
            msg_id = str(row.get("id") or f"json-{path.stem}-{idx}")
            yield {
                "id": msg_id,
                "type": row.get("type", "Default"),
                "timestamp": ts,
                "author": {
                    "id": author_id,
                    "name": author.get("name") or author_id,
                    "nickname": author.get("nickname") or author.get("name") or author_id,
                    "discriminator": author.get("discriminator") or "0000",
                    "isBot": False,
                },
                "content": content,
                "attachments": [],
                "reference_id": str(ref) if ref else None,
                "channel_label": channel_label,
                "aliases": _author_aliases(author),
            }


def _iter_records(path, txt_time_format=""):
    path = Path(path)
    if path.suffix.lower() == ".json":
        yield from _iter_json_records(path)
        return
    if path.suffix.lower() == ".txt":
        for m in read_messages(path, txt_time_format):
            digest_key = hashlib.sha256(f"{m.timestamp}\0{m.author}\0{m.text}".encode()).hexdigest()[:16]
            yield {
                "id": f"txt-{digest_key}",
                "type": "Default",
                "timestamp": m.timestamp,
                "author": {
                    "id": m.author,
                    "name": m.author,
                    "nickname": m.author,
                    "discriminator": "0000",
                    "isBot": False,
                },
                "content": m.text,
                "attachments": [],
                "reference_id": None,
                "channel_label": path.stem,
                "aliases": list(m.aliases),
            }
        return
    raise ValueError(f"지원하지 않는 파일 형식입니다: {path.name}")


def inspect_exports(paths, txt_time_format=""):
    """Inspect one or more Discord JSON/TXT exports and return summary statistics without writing files."""
    seen_ids = set()
    authors = {}
    counts = Counter()
    channels = Counter()
    total_raw = 0
    dedup_count = 0
    min_ts = None
    max_ts = None

    for raw_path in paths:
        for rec in _iter_records(raw_path, txt_time_format):
            total_raw += 1
            if rec["id"] in seen_ids:
                continue
            seen_ids.add(rec["id"])
            dedup_count += 1
            aid = rec["author"]["id"]
            authors.setdefault(aid, set()).update(rec["aliases"])
            counts[aid] += 1
            channels[rec["channel_label"]] += 1
            ts = rec["timestamp"]
            if min_ts is None or ts < min_ts:
                min_ts = ts
            if max_ts is None or ts > max_ts:
                max_ts = ts

    return {
        "files": [str(Path(p)) for p in paths],
        "total_raw": total_raw,
        "unique_messages": dedup_count,
        "duplicates_removed": total_raw - dedup_count,
        "channels": dict(channels),
        "date_start": min_ts,
        "date_end": max_ts,
        "is_multi_author": len(authors) > 2,
        "authors": {
            aid: {"aliases": sorted(aliases), "count": counts[aid]}
            for aid, aliases in sorted(authors.items(), key=lambda kv: -counts[kv[0]])
        },
    }


def merge_exports(paths, output_json_path, *, target=None, context_window=3, txt_time_format=""):
    """Merge multiple Discord JSON/TXT exports chronologically with optional server-channel context filtering."""
    records = []
    seen_ids = set()
    authors = {}
    channels = Counter()
    total_raw = 0

    for raw_path in paths:
        for rec in _iter_records(raw_path, txt_time_format):
            total_raw += 1
            if rec["id"] in seen_ids:
                continue
            seen_ids.add(rec["id"])
            aid = rec["author"]["id"]
            authors.setdefault(aid, set()).update(rec["aliases"])
            channels[rec["channel_label"]] += 1
            records.append(rec)

    if not records:
        raise ValueError("병합할 메시지가 없습니다. Discord JSON 또는 TXT 파일을 확인하세요.")

    records.sort(key=lambda r: (r["timestamp"], r["id"]))
    is_multi_author = len(authors) > 2

    kept_indices = set(range(len(records)))
    resolved_target = None
    if target:
        resolved_target = resolve(authors, target)
        if is_multi_author and context_window >= 0:
            id_to_idx = {r["id"]: idx for idx, r in enumerate(records)}
            channel_positions = {}
            for idx, rec in enumerate(records):
                channel_positions.setdefault(rec["channel_label"], []).append(idx)
            pos_in_channel = {}
            for ch, idxs in channel_positions.items():
                for pos, idx in enumerate(idxs):
                    pos_in_channel[idx] = (ch, pos)

            kept_indices = set()
            for idx, rec in enumerate(records):
                if rec["author"]["id"] != resolved_target:
                    continue
                ch, pos = pos_in_channel[idx]
                idxs = channel_positions[ch]
                lo = max(0, pos - context_window)
                hi = min(len(idxs), pos + context_window + 1)
                kept_indices.update(idxs[lo:hi])
                ref_id = rec.get("reference_id")
                if ref_id and ref_id in id_to_idx:
                    kept_indices.add(id_to_idx[ref_id])

    final_records = [records[idx] for idx in sorted(kept_indices)]
    kept_counts = Counter(r["author"]["id"] for r in final_records)
    kept_authors = {
        aid: {"aliases": sorted(authors[aid]), "count": kept_counts[aid]}
        for aid in sorted(kept_counts.keys(), key=lambda k: -kept_counts[k])
    }

    payload = {
        "channel": {
            "type": "MergedMultiAuthor" if is_multi_author else "DirectTextChat",
            "name": ", ".join(channels.keys()),
        },
        "merge_stats": {
            "source_files": len(paths),
            "total_raw": total_raw,
            "unique_messages": len(records),
            "kept_messages": len(final_records),
            "is_multi_author": is_multi_author,
            "context_window": context_window if is_multi_author else None,
            "target": resolved_target,
        },
        "messages": [
            {
                "id": r["id"],
                "type": r["type"],
                "timestamp": r["timestamp"],
                "author": r["author"],
                "content": r["content"],
                "attachments": r["attachments"],
            }
            for r in final_records
        ],
    }

    out_path = Path(output_json_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    return {
        "output_path": out_path,
        "total_raw": total_raw,
        "unique_messages": len(records),
        "kept_messages": len(final_records),
        "duplicates_removed": total_raw - len(records),
        "channels": dict(channels),
        "is_multi_author": is_multi_author,
        "target": resolved_target,
        "authors": kept_authors,
        "date_start": final_records[0]["timestamp"] if final_records else None,
        "date_end": final_records[-1]["timestamp"] if final_records else None,
    }
