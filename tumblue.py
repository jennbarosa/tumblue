#!/usr/bin/env python3

import argparse
import io
import logging
import os
import re
import sqlite3
import sys
import tomllib
from datetime import datetime, timezone
from pathlib import Path

import requests
from atproto import Client as BskyClient
from PIL import Image

import pytumblr2

log = logging.getLogger("tumblue")

BSKY_IMAGE_MAX_BYTES = 1_000_000
BSKY_IMAGE_MAX_DIM = 2000
BSKY_MAX_IMAGES = 4
BSKY_MAX_GRAPHEMES = 300


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

def load_config(path: str) -> dict:
    with open(path, "rb") as f:
        return tomllib.load(f)


# ---------------------------------------------------------------------------
# Database
# ---------------------------------------------------------------------------

def init_db(db_path: str) -> sqlite3.Connection:
    db_dir = os.path.dirname(db_path)
    if db_dir:
        os.makedirs(db_dir, exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.execute(
        """CREATE TABLE IF NOT EXISTS crossposts (
            source_platform TEXT NOT NULL,
            source_id       TEXT NOT NULL,
            dest_platform   TEXT NOT NULL,
            dest_id         TEXT,
            crossposted_at  TEXT NOT NULL,
            PRIMARY KEY (source_platform, source_id, dest_platform)
        )"""
    )
    conn.commit()
    return conn


def already_crossposted(conn: sqlite3.Connection, source_platform: str,
                         source_id: str, dest_platform: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM crossposts WHERE source_platform=? AND source_id=? AND dest_platform=?",
        (source_platform, source_id, dest_platform),
    ).fetchone()
    return row is not None


def record_crosspost(conn: sqlite3.Connection, source_platform: str,
                     source_id: str, dest_platform: str, dest_id: str | None):
    conn.execute(
        "INSERT OR REPLACE INTO crossposts (source_platform, source_id, dest_platform, dest_id, crossposted_at) "
        "VALUES (?, ?, ?, ?, ?)",
        (source_platform, source_id, dest_platform, dest_id,
         datetime.now(timezone.utc).isoformat()),
    )
    conn.commit()


# ---------------------------------------------------------------------------
# Image helpers
# ---------------------------------------------------------------------------

def download_image(url: str) -> bytes:
    resp = requests.get(url, timeout=30)
    resp.raise_for_status()
    return resp.content


def compress_for_bluesky(data: bytes) -> bytes:
    """Compress an image to fit within Bluesky's 1 MB / 2000x2000 limits."""
    if len(data) <= BSKY_IMAGE_MAX_BYTES:
        img = Image.open(io.BytesIO(data))
        w, h = img.size
        if w <= BSKY_IMAGE_MAX_DIM and h <= BSKY_IMAGE_MAX_DIM:
            return data

    img = Image.open(io.BytesIO(data))
    if img.mode in ("RGBA", "P"):
        img = img.convert("RGB")
    img.thumbnail((BSKY_IMAGE_MAX_DIM, BSKY_IMAGE_MAX_DIM))

    quality = 90
    while quality >= 10:
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=quality)
        if buf.tell() <= BSKY_IMAGE_MAX_BYTES:
            return buf.getvalue()
        quality -= 10

    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=10)
    return buf.getvalue()


# ---------------------------------------------------------------------------
# Bluesky helpers
# ---------------------------------------------------------------------------

def bsky_post_url(handle: str, at_uri: str) -> str:
    """Convert an at:// URI to a bsky.app web URL."""
    # at://did:plc:xxxx/app.bsky.feed.post/rkey -> rkey
    rkey = at_uri.rsplit("/", 1)[-1]
    return f"https://bsky.app/profile/{handle}/post/{rkey}"


def extract_bsky_images(post) -> list[dict]:
    """Extract image info from a Bluesky post embed. Returns list of {url, alt}."""
    embed = post.embed
    if embed is None:
        return []

    images = []

    # image embed
    if hasattr(embed, "images") and embed.images:
        for img in embed.images:
            images.append({"url": img.fullsize, "alt": getattr(img, "alt", "") or ""})

    # recordWithMedia embed (quote post with images)
    if hasattr(embed, "media") and hasattr(embed.media, "images") and embed.media.images:
        for img in embed.media.images:
            images.append({"url": img.fullsize, "alt": getattr(img, "alt", "") or ""})

    # gallery/embed
    if hasattr(embed, "items"):
        for img in embed.items:
            images.append({"url": img.fullsize, "alt": getattr(img, "alt", "") or ""})

    return images


def extract_bsky_tags(post) -> list[str]:
    """Extract tags from a Bluesky post record and text facets."""
    tags = []

    # (app.bsky.feed.post#tags)
    record_tags = getattr(post.record, "tags", None)
    if record_tags:
        tags.extend(record_tags)

    # hashtag facets from the post text
    facets = getattr(post.record, "facets", None)
    if facets:
        for facet in facets:
            for feature in getattr(facet, "features", []):
                if hasattr(feature, "tag") and feature.tag:
                    if feature.tag not in tags:
                        tags.append(feature.tag)

    return tags


def strip_tag_dump(text: str) -> str:
    """Remove trailing lines that are mostly hashtags (tag dumps).

    A line is considered a tag dump if more than half of its words start with #.
    Walks backwards from the end, stripping tag dump lines. Stops at the first
    line that looks like real prose.
    """

    lines = text.split("\n")
    # walk backwards and find where the tag dump starts
    cut = len(lines)
    for i in range(len(lines) - 1, -1, -1):
        line = lines[i].strip()
        if not line:
            cut = i
            continue
        words = re.findall(r"\S+", line)
        if not words:
            cut = i
            continue
        hashtag_count = sum(1 for w in words if w.startswith("#"))
        if hashtag_count / len(words) > 0.5:
            cut = i
        else:
            break

    result = "\n".join(lines[:cut]).rstrip()
    return result


# ---------------------------------------------------------------------------
# Tumblr helpers
# ---------------------------------------------------------------------------

def tumblr_post_url(blog: str, post_id) -> str:
    return f"https://{blog}.tumblr.com/post/{post_id}"


def extract_tumblr_images(post: dict) -> list[dict]:
    """Extract image info from a Tumblr NPF post. Returns list of {url, alt}."""
    images = []
    for block in post.get("content", []):
        if block.get("type") == "image":
            media_list = block.get("media", [])
            if media_list:
                url = media_list[0].get("url", "")
                alt = block.get("alt_text", "") or ""
                if url:
                    images.append({"url": url, "alt": alt})
    return images


def extract_tumblr_text(post: dict) -> str:
    """Extract plain text from a Tumblr NPF post's text blocks."""
    parts = []
    for block in post.get("content", []):
        if block.get("type") == "text":
            parts.append(block.get("text", ""))
    return "\n".join(parts)


# ---------------------------------------------------------------------------
# Grapheme-aware truncation for Bluesky
# ---------------------------------------------------------------------------

def grapheme_length(text: str) -> int:
    """Approximate grapheme count. For most text, len() is fine;
    Bluesky counts Unicode grapheme clusters. This is a simple approximation."""
    # A fully correct implementation would use the grapheme library
    # but for ASCII + common unicode this is probably good enough.
    return len(text)


def truncate_to_graphemes(text: str, max_len: int, suffix: str = "...") -> str:
    if grapheme_length(text) <= max_len:
        return text
    target = max_len - grapheme_length(suffix)
    return text[:target] + suffix


# ---------------------------------------------------------------------------
# Crosspost: Bluesky -> Tumblr
# ---------------------------------------------------------------------------

def bsky_to_tumblr(mapping: dict, conn: sqlite3.Connection, dry_run: bool, limit: int = 0, no_skip: bool = False, oldest_first: bool = False):
    log.info("Processing bsky_to_tumblr: %s -> %s", mapping["bsky_handle"], mapping["tumblr_blog"])

    bsky = BskyClient()
    login_handle = mapping.get("bsky_login_handle", mapping["bsky_handle"])
    login_password = mapping.get("bsky_login_password", mapping.get("bsky_app_password", ""))
    bsky.login(login_handle, login_password)
    handle = mapping["bsky_handle"]

    tumblr = pytumblr2.TumblrRestClient(
        mapping["tumblr_consumer_key"],
        mapping["tumblr_consumer_secret"],
        mapping["tumblr_oauth_token"],
        mapping["tumblr_oauth_secret"],
    )
    blog = mapping["tumblr_blog"]
    extra_tags = mapping.get("tags", [])

    # paginate through the feed
    feed = []
    cursor = None
    while True:
        kwargs = dict(actor=handle, filter="posts_no_replies", limit=100)
        if cursor:
            kwargs["cursor"] = cursor
        response = bsky.get_author_feed(**kwargs)
        feed.extend(response.feed)
        cursor = getattr(response, "cursor", None)
        if not cursor:
            break
        log.debug("Fetched %d posts so far, continuing...", len(feed))

    if oldest_first:
        feed = list(reversed(feed))

    crossposted = 0
    for feed_view in feed:
        if limit and crossposted >= limit:
            break

        # TODO: reposts are skipped by default.
        if feed_view.reason is not None:
            continue

        post = feed_view.post
        source_id = post.uri

        if not no_skip and already_crossposted(conn, "bluesky", source_id, "tumblr"):
            continue

        images = extract_bsky_images(post)

        source_tags = extract_bsky_tags(post)
        tags = list(dict.fromkeys(source_tags + extra_tags))  # dedupe, preserve order

        post_text = strip_tag_dump(post.record.text or "")
        source_url = bsky_post_url(handle, post.uri)

        if not images and not post_text:
            continue

        log.info("Crossposting bsky post %s (%d images, tags: %s)", source_id, len(images), tags)

        if dry_run:
            log.info("[DRY RUN] Would crosspost to Tumblr: %s | Source: %s", post_text, source_url)
            crossposted += 1
            continue

        # build NPF content blocks
        content_blocks = []
        media_sources = {}
        tmp_paths = []

        for i, img_info in enumerate(images):
            img_data = download_image(img_info["url"])
            identifier = f"img_{i}"

            tmp_path = f"/tmp/tumblue_{identifier}.jpg"
            with open(tmp_path, "wb") as f:
                f.write(img_data)

            content_blocks.append({
                "type": "image",
                "media": [{"type": "image/jpeg", "identifier": identifier}],
                **({"alt_text": img_info["alt"]} if img_info["alt"] else {}),
            })
            media_sources[identifier] = tmp_path
            tmp_paths.append(tmp_path)

        if images:
            content_blocks.append({
                "type": "text",
                "text": "Original post",
                "formatting": [{"start": 0, "end": 13, "type": "link", "url": source_url}],
            })
        if post_text:
            content_blocks.append({"type": "text", "text": post_text})

        try:
            post_state = "draft" if mapping.get("tumblr_draft", False) else "published"
            create_kwargs = dict(
                content=content_blocks,
                state=post_state,
            )
            if tags:
                create_kwargs["tags"] = tags
            if media_sources:
                create_kwargs["media_sources"] = media_sources
            result = tumblr.create_post(blog, **create_kwargs)
            if isinstance(result, dict) and "errors" in result:
                log.error("Tumblr API error for post %s: %s", source_id, result["errors"])
                continue
            dest_id = str(result.get("id", "")) if isinstance(result, dict) else None
            record_crosspost(conn, "bluesky", source_id, "tumblr", dest_id)
            log.info("Crossposted to Tumblr: %s", dest_id)
            crossposted += 1
        except Exception:
            log.exception("Failed to crosspost bsky post %s to Tumblr", source_id)
        finally:
            for path in tmp_paths:
                try:
                    os.unlink(path)
                except OSError:
                    pass



# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(description="tumblue - Bluesky/Tumblr crossposting tool")
    parser.add_argument(
        "--config", "-c",
        default=os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.toml"),
        help="Path to config.toml (default: config.toml in script directory)",
    )
    parser.add_argument("--dry-run", "-n", action="store_true", help="Show what would be done without posting")
    parser.add_argument("--limit", "-l", type=int, default=0, help="Max number of posts to crosspost (0 = no limit)")
    parser.add_argument("--no-skip", action="store_true", help="Ignore database and process posts even if already crossposted")
    parser.add_argument("--oldest-first", action="store_true", help="Process oldest posts first (useful for backfilling)")
    parser.add_argument("--verbose", "-v", action="store_true", help="Enable debug logging")
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    if not os.path.exists(args.config):
        log.error("Config file not found: %s", args.config)
        log.error("Copy config.example.toml to config.toml and fill in your credentials.")
        sys.exit(1)

    config = load_config(args.config)
    db_path = os.path.expanduser(config.get("state_db", "~/.local/share/tumblue/state.db"))
    conn = init_db(db_path)

    mappings = config.get("mapping", [])
    if not mappings:
        log.warning("No mappings defined in config. Nothing to do.")
        sys.exit(0)

    for mapping in mappings:
        direction = mapping.get("direction", "")
        try:
            if direction == "bsky_to_tumblr":
                bsky_to_tumblr(mapping, conn, args.dry_run, args.limit, args.no_skip, args.oldest_first)
            else:
                log.error("Unknown direction '%s' in mapping, skipping.", direction)
        except Exception:
            log.exception("Error processing mapping with direction '%s'", direction)

    conn.close()
    log.info("Done.")


if __name__ == "__main__":
    main()
