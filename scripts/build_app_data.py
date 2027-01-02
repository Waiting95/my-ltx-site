#!/usr/bin/env python3
"""Build the compact browser payload from canonical data/movies.json.gz.

The canonical snapshot keeps every field from the upstream dataset. The
browser does not need upstream-only cache/bookkeeping fields and recomputes
derived fields (link/linkPending/linkType/size/score) while booting, so we
omit those duplicates from data/movies.app.json to reduce transfer and parse
time. No records or download links are removed.
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import math
import os
import tempfile
import urllib.parse
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SOURCE = ROOT / "data" / "movies.json.gz"
LEGACY_SOURCE = ROOT / "data" / "movies.json"
TARGET = ROOT / "data" / "movies.app.json"
CHUNK_DIR = ROOT / "data" / "app"
CHUNK_COUNT = 4

# Fields consumed by the page after its boot-time normalisation step.
KEEP_FIELDS = (
    "code",
    "title",
    "title_zh",
    "actors",
    "maker",
    "genres",
    "date",
    "added_at",
    "pending",
    "score",
    "votes",
    "cover",
    "shot",
    "subtitle",
    "url",
    "links",
    "director",
    "series",
    "missing",
    "waiting",
)

# These hosts are known to block direct hotlinking from some regions. Their
# images are already available through our /api/img allow-list, so route the
# runtime value through that proxy and use the portrait crop there.
PROXY_COVER_HOSTS = {
    "c0.jdbstatic.com", "c1.jdbstatic.com", "c2.jdbstatic.com",
    "c3.jdbstatic.com", "c4.jdbstatic.com", "c5.jdbstatic.com",
    "pic.duga.jp",
}


def runtime_cover(url: str) -> str:
    if not url:
        return url
    if url.startswith("/api/img?"):
        # Wide package jackets are a front+back spread. The proxy must crop
        # from the right to keep the portrait front cover rather than the
        # centre spine/back cover that wsrv returns with its default gravity.
        if not any(part.split("=", 1)[0] == "a" for part in url.split("?", 1)[1].split("&")):
            return url + "&a=right"
        return url
    if url.startswith("/"):
        return url
    try:
        parsed = urllib.parse.urlsplit(url)
    except ValueError:
        return url
    if parsed.scheme in ("http", "https") and parsed.hostname in PROXY_COVER_HOSTS:
        return "/api/img?w=360&h=500&a=right&u=" + urllib.parse.quote(url, safe="")
    return url


def build(source: Path) -> tuple[bytes, dict]:
    if source.suffix == ".gz":
        with gzip.open(source, "rb") as stream:
            source_bytes = stream.read()
    else:
        source_bytes = source.read_bytes()
    obj = json.loads(source_bytes.decode("utf-8"))
    items = obj["items"]
    projected = []
    for item in items:
        projected.append({key: item[key] for key in KEEP_FIELDS if key in item})
        if projected[-1].get("cover"):
            projected[-1]["cover"] = runtime_cover(projected[-1]["cover"])

    # These invariants guard against accidentally dropping records or links.
    if len(projected) != len(items):
        raise SystemExit("item count changed while building runtime data")
    count_in = sum(len(item.get("links") or []) for item in items)
    count_out = sum(len(item.get("links") or []) for item in projected)
    if count_in != count_out:
        raise SystemExit(f"link count changed: {count_in} -> {count_out}")
    if any(not item.get("links") for item in projected):
        raise SystemExit("a record without links reached the runtime payload")

    out = dict(obj)
    out["items"] = projected
    # The source timestamp does not change when only derived cover URLs/crops
    # change. A content fingerprint lets already-cached browsers invalidate
    # their IndexedDB copy and pick up this rebuilt runtime payload.
    fingerprint_input = json.dumps(out, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    out["runtime_version"] = hashlib.sha256(fingerprint_input).hexdigest()[:16]
    raw = json.dumps(out, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    stats = {
        "source_bytes": len(source_bytes),
        "runtime_bytes": len(raw),
        "items": len(projected),
        "link_entries": count_out,
        "sha256": hashlib.sha256(raw).hexdigest(),
    }
    return raw, stats


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--check", action="store_true", help="verify target is up to date without writing")
    args = parser.parse_args()
    source = SOURCE if SOURCE.exists() else LEGACY_SOURCE
    raw, stats = build(source)
    print(json.dumps(stats, ensure_ascii=False))
    if args.check:
        if not TARGET.exists() or TARGET.read_bytes() != raw:
            raise SystemExit("data/movies.app.json is not up to date")
        return
    TARGET.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".movies.app.", suffix=".tmp", dir=TARGET.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, TARGET)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)

    # Split on raw UTF-8 byte boundaries. Concatenating the parts reconstructs
    # the exact JSON document; each part is independently compressible/cacheable
    # and can be downloaded concurrently by the browser.
    CHUNK_DIR.mkdir(parents=True, exist_ok=True)
    chunk_size = math.ceil(len(raw) / CHUNK_COUNT)
    for index in range(CHUNK_COUNT):
        part = raw[index * chunk_size:(index + 1) * chunk_size]
        target = CHUNK_DIR / f"{index:02d}.json"
        fd, tmp = tempfile.mkstemp(prefix=".chunk.", suffix=".tmp", dir=CHUNK_DIR)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(part)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, target)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)
        print(json.dumps({"chunk": target.name, "bytes": len(part), "sha256": hashlib.sha256(part).hexdigest()}))
    reconstructed = b"".join((CHUNK_DIR / f"{index:02d}.json").read_bytes() for index in range(CHUNK_COUNT))
    if reconstructed != raw:
        raise SystemExit("chunk reconstruction mismatch")


if __name__ == "__main__":
    main()
