#!/usr/bin/env python3
"""Sync the LTX catalogue from msinc1228/my-ltx-hub and rebuild our runtime.

The upstream snapshot is fetched from a pinned GitHub commit (not a mutable
branch URL) and checked against its Git blob hash before it can replace our
tracked data/movies.json.gz. The canonical import stays gzip-compressed so it
does not exceed Cloudflare Pages' per-asset limit; the browser-facing runtime
is rebuilt separately. New local covers are verified the same way.
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CANONICAL = ROOT / "data" / "movies.json.gz"
LEGACY_CANONICAL = ROOT / "data" / "movies.json"
RUNTIME = ROOT / "data" / "movies.app.json"
BUILD_SCRIPT = ROOT / "scripts" / "build_app_data.py"
COVER_DIR = ROOT / "img" / "pack" / "covers"
COVER_URL_PREFIX = "/img/pack/covers/"

UPSTREAM_REPO = "msinc1228/my-ltx-hub"
UPSTREAM_BRANCH = "main"
# Upstream stopped publishing the uncompressed JSON (Pages size limits), then
# switched to a tracked gzip snapshot. Prefer gzip but keep accepting legacy
# raw JSON so a transient migration cannot break the schedule.
UPSTREAM_DATA_PATHS = ("data/movies.json.gz", "data/movies.json")
API = "https://api.github.com"
RAW = "https://raw.githubusercontent.com"
USER_AGENT = "my-ltx-site-sync/1.0"

# The fork's current snapshot is the safety floor. A bad upstream edit must
# never silently reduce what the site has already imported.
MIN_ITEMS = 17_491
MIN_LINK_ENTRIES = 18_250
MIN_COVERED = 17_226
MAX_CANDIDATE_BYTES = 96 * 1024 * 1024
MAX_COVER_BYTES = 8 * 1024 * 1024
MAX_API_BYTES = 16 * 1024 * 1024
LOCAL_COVER_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*\.webp$")
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
ALLOWED_LINK_PREFIXES = ("ed2k:", "magnet:")


class SyncError(RuntimeError):
    """A validation or download failure which must abort the sync."""


def log(message: str) -> None:
    print(f"[sync] {message}", flush=True)


def _error_body(exc: urllib.error.HTTPError) -> str:
    try:
        return exc.read(2048).decode("utf-8", "replace")
    except Exception:
        return ""


def http_get(
    url: str,
    *,
    headers: dict[str, str] | None = None,
    max_bytes: int,
    timeout: int = 90,
    attempts: int = 3,
) -> bytes:
    """Download a bounded response, retrying transient GitHub failures."""
    request_headers = {"User-Agent": USER_AGENT, "Accept-Encoding": "gzip"}
    request_headers.update(headers or {})
    last_error = ""
    for attempt in range(1, attempts + 1):
        try:
            request = urllib.request.Request(url, headers=request_headers)
            with urllib.request.urlopen(request, timeout=timeout) as response:
                encoding = (response.headers.get("Content-Encoding") or "").lower()
                if encoding == "gzip":
                    stream = gzip.GzipFile(fileobj=response)
                elif encoding in ("", "identity"):
                    stream = response
                else:
                    raise SyncError(f"unsupported Content-Encoding: {encoding!r}")
                chunks: list[bytes] = []
                total = 0
                try:
                    while True:
                        chunk = stream.read(256 * 1024)
                        if not chunk:
                            break
                        total += len(chunk)
                        if total > max_bytes:
                            raise SyncError(
                                f"download exceeded {max_bytes} bytes: {url}"
                            )
                        chunks.append(chunk)
                finally:
                    if stream is not response:
                        stream.close()
                return b"".join(chunks)
        except SyncError:
            raise
        except urllib.error.HTTPError as exc:
            transient = exc.code in (408, 429, 500, 502, 503, 504)
            last_error = f"HTTP {exc.code}: {_error_body(exc)[:300]}"
            if not transient or attempt == attempts:
                raise SyncError(f"GET {url} failed ({last_error})") from exc
        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as exc:
            last_error = repr(exc)
            if attempt == attempts:
                raise SyncError(f"GET {url} failed ({last_error})") from exc
        wait = min(20, 2 ** attempt)
        log(f"transient download failure ({last_error}); retrying in {wait}s")
        time.sleep(wait)
    raise SyncError(f"GET {url} failed ({last_error})")


def github_api(path: str, token: str | None) -> dict | list:
    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    raw = http_get(API + path, headers=headers, max_bytes=MAX_API_BYTES, timeout=45)
    try:
        return json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise SyncError(f"GitHub API returned invalid JSON for {path}") from exc


def git_blob_sha1(data: bytes) -> str:
    digest = hashlib.sha1()
    digest.update(b"blob " + str(len(data)).encode("ascii") + b"\0")
    digest.update(data)
    return digest.hexdigest()


def parse_timestamp(value: object, label: str) -> datetime:
    if not isinstance(value, str) or not value:
        raise SyncError(f"{label} is missing or not a string")
    normalized = value[:-1] + "+00:00" if value.endswith("Z") else value
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError as exc:
        raise SyncError(f"{label} is not a valid timestamp: {value!r}") from exc
    if parsed.tzinfo is None:
        raise SyncError(f"{label} has no timezone: {value!r}")
    return parsed.astimezone(timezone.utc)


def parse_snapshot(raw: bytes, label: str) -> tuple[dict, dict]:
    if len(raw) > MAX_CANDIDATE_BYTES:
        raise SyncError(f"{label} exceeds the {MAX_CANDIDATE_BYTES} byte limit")
    try:
        obj = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise SyncError(f"{label} is not valid UTF-8 JSON: {exc}") from exc
    if not isinstance(obj, dict):
        raise SyncError(f"{label} top level is not an object")
    items = obj.get("items")
    if not isinstance(items, list) or not items:
        raise SyncError(f"{label} has no items array")
    updated_at = obj.get("updated_at")
    updated_dt = parse_timestamp(updated_at, f"{label} updated_at")

    codes: set[str] = set()
    links_count = 0
    covered = 0
    local_covers: set[str] = set()
    for index, item in enumerate(items):
        if not isinstance(item, dict):
            raise SyncError(f"{label} item #{index} is not an object")
        code = item.get("code")
        if not isinstance(code, str) or not code.strip():
            raise SyncError(f"{label} item #{index} has no code")
        if code in codes:
            raise SyncError(f"{label} has duplicate code: {code!r}")
        codes.add(code)

        links = item.get("links")
        if not isinstance(links, list) or not links:
            raise SyncError(f"{label} item {code!r} has no download links")
        for link in links:
            if not isinstance(link, str) or not link.startswith(ALLOWED_LINK_PREFIXES):
                raise SyncError(
                    f"{label} item {code!r} has an unsupported link: {str(link)[:80]!r}"
                )
        links_count += len(links)

        cover = item.get("cover") or ""
        if not isinstance(cover, str):
            raise SyncError(f"{label} item {code!r} has a non-string cover")
        if cover:
            covered += 1
            if cover.startswith("/"):
                if cover.startswith("/api/img?"):
                    # Already routed through our site's image proxy.
                    pass
                elif not cover.startswith(COVER_URL_PREFIX):
                    raise SyncError(
                        f"{label} item {code!r} uses an unknown local cover path: {cover!r}"
                    )
                else:
                    name = cover[len(COVER_URL_PREFIX):]
                    if not LOCAL_COVER_NAME.fullmatch(name):
                        raise SyncError(
                            f"{label} item {code!r} has an unsafe local cover name: {name!r}"
                        )
                    local_covers.add(name)

    if len(items) < MIN_ITEMS:
        raise SyncError(f"{label} item count {len(items)} is below the safe floor {MIN_ITEMS}")
    if links_count < MIN_LINK_ENTRIES:
        raise SyncError(
            f"{label} link count {links_count} is below the safe floor {MIN_LINK_ENTRIES}"
        )
    if covered < MIN_COVERED:
        raise SyncError(f"{label} covered count {covered} is below the safe floor {MIN_COVERED}")
    stats = {
        "items": len(items),
        "links": links_count,
        "covered": covered,
        "local_covers": local_covers,
        "updated_at": updated_at,
        "updated_dt": updated_dt,
        "codes": codes,
    }
    return obj, stats


def validate_not_a_downgrade(current: dict, candidate: dict) -> None:
    for key, label in (
        ("items", "item count"),
        ("links", "link count"),
        ("covered", "covered item count"),
    ):
        if candidate[key] < current[key]:
            raise SyncError(
                f"refusing downgrade: {label} would fall from {current[key]} to {candidate[key]}"
            )
    missing_codes = current["codes"] - candidate["codes"]
    if missing_codes:
        sample = ", ".join(sorted(missing_codes)[:8])
        raise SyncError(
            f"refusing downgrade: candidate drops {len(missing_codes)} existing codes ({sample})"
        )
    if candidate["updated_dt"] < current["updated_dt"]:
        raise SyncError(
            "refusing downgrade: candidate updated_at is older than the local snapshot "
            f"({candidate['updated_at']} < {current['updated_at']})"
        )


def describe_changes(old: dict, new: dict) -> dict:
    old_items = {item["code"]: item for item in old["items"]}
    new_items = {item["code"]: item for item in new["items"]}
    added = sorted(new_items.keys() - old_items.keys())
    changed = 0
    fields: Counter[str] = Counter()
    for code in new_items.keys() & old_items.keys():
        before, after = old_items[code], new_items[code]
        if before == after:
            continue
        changed += 1
        for key in before.keys() | after.keys():
            if before.get(key) != after.get(key):
                fields[key] += 1
    return {
        "added": len(added),
        "changed": changed,
        "changed_fields": dict(fields.most_common()),
    }


def validate_cover_paths(local_covers: set[str]) -> None:
    for name in local_covers:
        if not LOCAL_COVER_NAME.fullmatch(name):
            # parse_snapshot already checks this; keep the invariant local to
            # the filesystem-writing path as a second line of defence.
            raise SyncError(f"unsafe local cover filename: {name!r}")


def decompress_gzip_bounded(payload: bytes, label: str) -> bytes:
    """Expand a verified gzip blob with a hard limit on decompressed size."""
    chunks: list[bytes] = []
    total = 0
    try:
        with gzip.GzipFile(fileobj=io.BytesIO(payload)) as stream:
            while True:
                chunk = stream.read(256 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if total > MAX_CANDIDATE_BYTES:
                    raise SyncError(
                        f"{label} expands beyond the {MAX_CANDIDATE_BYTES} byte limit"
                    )
                chunks.append(chunk)
    except SyncError:
        raise
    except (OSError, EOFError) as exc:
        raise SyncError(f"{label} is not a valid gzip file: {exc}") from exc
    return b"".join(chunks)


def fetch_upstream(token: str | None) -> dict:
    branch = github_api(
        f"/repos/{UPSTREAM_REPO}/branches/{UPSTREAM_BRANCH}", token
    )
    if not isinstance(branch, dict) or not isinstance(branch.get("commit"), dict):
        raise SyncError(f"cannot read {UPSTREAM_REPO}/{UPSTREAM_BRANCH}")
    commit = branch["commit"]
    commit_sha = commit.get("sha")
    if not isinstance(commit_sha, str) or not SHA_RE.fullmatch(commit_sha):
        raise SyncError("GitHub API returned an invalid source commit SHA")
    commit_date = ((commit.get("commit") or {}).get("committer") or {}).get("date")

    tree = github_api(
        f"/repos/{UPSTREAM_REPO}/git/trees/{commit_sha}?recursive=1", token
    )
    if not isinstance(tree, dict) or tree.get("truncated"):
        raise SyncError("upstream tree response is missing or truncated")
    entries = tree.get("tree")
    if not isinstance(entries, list):
        raise SyncError("upstream tree response has no entries")
    files = {
        entry["path"]: entry
        for entry in entries
        if isinstance(entry, dict) and isinstance(entry.get("path"), str)
    }
    data_path = next(
        (
            path
            for path in UPSTREAM_DATA_PATHS
            if files.get(path, {}).get("type") == "blob"
        ),
        None,
    )
    if data_path is None:
        raise SyncError(
            "upstream tree has no data snapshot blob "
            f"(looked for {', '.join(UPSTREAM_DATA_PATHS)})"
        )
    data_entry = files[data_path]
    expected_size = data_entry.get("size")
    if not isinstance(expected_size, int) or expected_size > MAX_CANDIDATE_BYTES:
        raise SyncError(f"upstream {data_path} has an invalid size")

    url = (
        f"{RAW}/{UPSTREAM_REPO}/{commit_sha}/"
        + urllib.parse.quote(data_path, safe="/")
    )
    log(
        f"downloading {UPSTREAM_REPO}@{commit_sha[:12]} {data_path} "
        f"({expected_size:,} bytes)"
    )
    downloaded = http_get(url, max_bytes=MAX_CANDIDATE_BYTES, timeout=120)
    if len(downloaded) != expected_size:
        raise SyncError(
            f"{data_path} size mismatch: downloaded {len(downloaded)}, "
            f"tree says {expected_size}"
        )
    actual_blob = git_blob_sha1(downloaded)
    if actual_blob != data_entry.get("sha"):
        raise SyncError(
            f"{data_path} does not match the pinned commit blob "
            f"(got {actual_blob}, expected {data_entry.get('sha')})"
        )
    if data_path.endswith(".gz"):
        raw = decompress_gzip_bounded(downloaded, data_path)
        log(f"verified gzip blob; decompressed snapshot is {len(raw):,} bytes")
    else:
        raw = downloaded
    return {
        "commit": commit_sha,
        "commit_date": commit_date,
        "data_path": data_path,
        "raw": raw,
        "files": files,
    }


def fetch_missing_covers(
    local_covers: set[str], files: dict, commit_sha: str
) -> dict[str, bytes]:
    missing = sorted(
        name for name in local_covers if not (COVER_DIR / name).is_file()
    )
    if not missing:
        return {}
    payloads: dict[str, bytes] = {}
    for name in missing:
        path = COVER_URL_PREFIX.lstrip("/") + name
        entry = files.get(path)
        if not entry or entry.get("type") != "blob":
            raise SyncError(f"upstream is missing referenced cover: {path}")
        size = entry.get("size")
        if not isinstance(size, int) or size <= 0 or size > MAX_COVER_BYTES:
            raise SyncError(f"invalid upstream size for cover {path}")
        url = f"{RAW}/{UPSTREAM_REPO}/{commit_sha}/" + urllib.parse.quote(path, safe="/")
        log(f"downloading new cover {name} ({size:,} bytes)")
        raw = http_get(url, max_bytes=MAX_COVER_BYTES, timeout=60)
        if len(raw) != size:
            raise SyncError(f"cover size mismatch for {name}: {len(raw)} != {size}")
        if git_blob_sha1(raw) != entry.get("sha"):
            raise SyncError(f"cover hash mismatch for {name}")
        if len(raw) < 12 or raw[:4] != b"RIFF" or raw[8:12] != b"WEBP":
            raise SyncError(f"downloaded cover is not a WebP file: {name}")
        payloads[name] = raw
    return payloads


def atomic_write(target: Path, data: bytes) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(
        prefix=f".{target.name}.", suffix=".tmp", dir=target.parent
    )
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, target)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def read_local_snapshot() -> bytes:
    """Read the tracked gzip snapshot, or a legacy raw snapshot while migrating."""
    if CANONICAL.is_file():
        return decompress_gzip_bounded(
            CANONICAL.read_bytes(), "local data/movies.json.gz"
        )
    if LEGACY_CANONICAL.is_file():
        return LEGACY_CANONICAL.read_bytes()
    raise SyncError("local snapshot is missing (data/movies.json.gz)")


def emit_output(name: str, value: object) -> None:
    path = os.environ.get("GITHUB_OUTPUT")
    if path:
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(f"{name}={value}\n")


def append_summary(lines: list[str]) -> None:
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a", encoding="utf-8") as handle:
            handle.write("\n".join(lines) + "\n")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="fetch and validate the candidate but do not modify any local files",
    )
    args = parser.parse_args(argv)
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    try:
        current_bytes = read_local_snapshot()
        current_obj, current = parse_snapshot(current_bytes, "local snapshot")
        upstream = fetch_upstream(token)
        candidate_obj, candidate = parse_snapshot(upstream["raw"], "upstream snapshot")
        validate_not_a_downgrade(current, candidate)
        validate_cover_paths(candidate["local_covers"])
        changes = describe_changes(current_obj, candidate_obj)
        new_covers = sorted(
            name
            for name in candidate["local_covers"]
            if not (COVER_DIR / name).is_file()
        )
        log(
            f"validated: items {current['items']} -> {candidate['items']}, "
            f"links {current['links']} -> {candidate['links']}, "
            f"updated_at {current['updated_at']} -> {candidate['updated_at']}"
        )
        log(
            f"changes: added={changes['added']} changed={changes['changed']} "
            f"changed_fields={json.dumps(changes['changed_fields'], ensure_ascii=False)}"
        )
        log(
            f"source commit: {upstream['commit']} ({upstream['commit_date']}); "
            f"local covers already present: {len(candidate['local_covers']) - len(new_covers)}; "
            f"new local covers: {len(new_covers)}"
        )

        emit_output("source_commit", upstream["commit"])
        emit_output("updated_at", candidate["updated_at"])
        emit_output("items", candidate["items"])
        emit_output("links", candidate["links"])
        emit_output("new_covers", len(new_covers))
        emit_output("candidate_changed", str(upstream["raw"] != current_bytes).lower())

        summary = [
            "## LTX upstream sync",
            "",
            f"- Upstream commit: `{upstream['commit']}`",
            f"- Snapshot timestamp: `{current['updated_at']}` → `{candidate['updated_at']}`",
            f"- Items: `{current['items']}` → `{candidate['items']}`",
            f"- Link entries: `{current['links']}` → `{candidate['links']}`",
            f"- Changed existing items: `{changes['changed']}`; added: `{changes['added']}`",
            f"- Changed fields: `{json.dumps(changes['changed_fields'], ensure_ascii=False)}`",
            f"- New local covers: `{len(new_covers)}`",
            f"- Dry run: `{str(args.dry_run).lower()}`",
        ]
        append_summary(summary)

        if args.dry_run:
            log("dry run complete; no files changed")
            return 0

        # Download and verify every new cover before touching the working tree.
        new_cover_payloads = fetch_missing_covers(
            candidate["local_covers"], upstream["files"], upstream["commit"]
        )
        for name, payload in new_cover_payloads.items():
            atomic_write(COVER_DIR / name, payload)
        if new_cover_payloads:
            log(f"wrote {len(new_cover_payloads)} new cover files")

        # Track only a compact, deterministic gzip snapshot. Cloudflare Pages
        # rejects a single asset above 25 MiB, and the expanded catalogue is now
        # larger than that. The browser runtime is still emitted uncompressed
        # by build_app_data.py below; this canonical file is for the workflow.
        if upstream["raw"] != current_bytes or not CANONICAL.is_file():
            # Only re-encode when the logical JSON changed (or when migrating
            # from the legacy raw file). Recompressing an unchanged snapshot
            # can differ across zlib builds and would create pointless commits.
            atomic_write(
                CANONICAL, gzip.compress(upstream["raw"], compresslevel=9, mtime=0)
            )
            if upstream["raw"] != current_bytes:
                log("upstream data changed; refreshed data/movies.json.gz")
            else:
                log("stored canonical snapshot as data/movies.json.gz")
        else:
            log("upstream snapshot already matches; canonical gzip left untouched")
        if LEGACY_CANONICAL.exists():
            LEGACY_CANONICAL.unlink()
            log("removed obsolete uncompressed data/movies.json from the working tree")

        log("rebuilding data/movies.app.json and data/app/*.json")
        subprocess.run([sys.executable, str(BUILD_SCRIPT)], check=True)
        # Confirm the generated runtime agrees with the canonical snapshot.
        subprocess.run([sys.executable, str(BUILD_SCRIPT), "--check"], check=True)
        if not RUNTIME.is_file():
            raise SyncError("runtime payload was not generated")
        log("rebuild and runtime check complete")
        return 0
    except SyncError as exc:
        print(f"[sync] ERROR: {exc}", file=sys.stderr, flush=True)
        append_summary(["## LTX upstream sync", "", f"FAILED: {exc}"])
        return 1
    except Exception as exc:  # unexpected failures must fail the workflow loudly
        print(f"[sync] UNEXPECTED ERROR: {exc!r}", file=sys.stderr, flush=True)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
