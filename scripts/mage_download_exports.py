#!/usr/bin/env python3
# /// script
# requires-python = ">=3.10"
# dependencies = ["pillow", "requests"]
# ///
"""Download images from Mage JSON exports, with embedding-free metadata sidecars."""

import argparse
import hashlib
import json
import re
import time
from collections import defaultdict
from pathlib import Path
from urllib.parse import urlparse

import requests
from PIL import Image


def read_exports(paths):
    records = {}
    for path in paths:
        for row in json.loads(path.read_text())["creations"]:
            if row["type"] != "image":
                continue
            key = row["hash"]
            if not re.fullmatch(r"[a-fA-F0-9]{32,64}", key):
                raise ValueError(f"Invalid image hash in {path}: {key}")
            if key in records and records[key] != row:
                raise ValueError(f"Conflicting metadata for image {key}")
            records[key] = row
    return list(records.values())


def group_images(records, catalog=None):
    directories = {}
    if catalog:
        for group in catalog["groups"]:
            directory = Path(group["directory"])
            if directory.is_absolute() or ".." in directory.parts or directory == Path("."):
                raise ValueError(f"Unsafe group directory: {directory}")
            prompt = group["prompt"]
            if prompt in directories and directories[prompt] != directory:
                raise ValueError("A prompt has multiple group directories")
            directories[prompt] = directory
        if len(set(directories.values())) != len(directories):
            raise ValueError("Different prompts must use different group directories")
    groups = defaultdict(list)
    for row in records:
        prompt = row["architecture_config"]["prompt"]
        if not isinstance(prompt, str) or not prompt.strip():
            raise ValueError(f"Missing prompt for image {row['hash']}")
        groups[prompt].append(row)
    result = []
    for prompt, rows in groups.items():
        directory = directories.get(prompt)
        if directory is None:
            directory = Path("by-prompt") / hashlib.sha256(prompt.encode()).hexdigest()
        result.append((directory, prompt, rows))
    return result


def image_path(output, directory, row):
    url = urlparse(row["url"])
    suffix = Path(url.path).suffix.lower()
    if url.scheme != "https" or url.hostname != "cdn3.mage.space":
        raise ValueError(f"Unexpected image URL for {row['hash']}")
    if suffix not in {".jpg", ".jpeg", ".png", ".webp"}:
        raise ValueError(f"Unsupported image extension: {suffix}")
    target = output / directory / (row["hash"] + suffix)
    if not target.resolve().is_relative_to(output.resolve()):
        raise ValueError(f"Image path escapes output directory: {target}")
    return target


def download_image(row, target):
    metadata = {key: value for key, value in row.items() if key != "embedding"}
    sidecar = target.with_suffix(".json")
    if sidecar.exists() and json.loads(sidecar.read_text()) != metadata:
        raise ValueError(f"Existing sidecar differs: {sidecar}")
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists():
        with Image.open(target) as image:
            image.verify()
    else:
        partial = target.with_suffix(target.suffix + ".part")
        for attempt in range(3):
            try:
                with requests.get(row["url"], stream=True, timeout=(15, 90)) as response:
                    response.raise_for_status()
                    if not response.headers.get("Content-Type", "").lower().startswith("image/"):
                        raise ValueError("Response is not an image")
                    with partial.open("wb") as stream:
                        for chunk in response.iter_content(256 * 1024):
                            stream.write(chunk)
                with Image.open(partial) as image:
                    image.verify()
                partial.replace(target)
                break
            except (requests.RequestException, OSError, ValueError):
                partial.unlink(missing_ok=True)
                if attempt == 2:
                    raise
                time.sleep(2 ** attempt)
    if not sidecar.exists():
        with sidecar.open("x", encoding="utf-8") as stream:
            stream.write(json.dumps(metadata, indent=2, ensure_ascii=False) + "\n")


def make_index(groups, catalog=None):
    index = dict(catalog or {})
    entries = {group["prompt"]: dict(group) for group in index.get("groups", [])}
    for directory, prompt, rows in groups:
        group = entries.setdefault(prompt, {})
        hashes = list(dict.fromkeys(group.get("hashes", []) + [row["hash"] for row in rows]))
        group.update(directory=str(directory), prompt=prompt, image_count=len(hashes), hashes=hashes)
    index.update(groups=list(entries.values()), distinct_prompt_count=len(entries),
                 image_count=sum(group["image_count"] for group in entries.values()))
    return index


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("exports", nargs="+", type=Path, help="Mage JSON export files")
    parser.add_argument("--output", type=Path, default=Path("mage-archive"))
    parser.add_argument("--groups", type=Path, help="Existing groups.json with prompt-to-topic folders")
    args = parser.parse_args()
    index_path = args.output / "groups.json"
    catalog_path = args.groups or index_path
    catalog = json.loads(catalog_path.read_text()) if catalog_path.exists() else None
    if args.groups and catalog is None:
        parser.error(f"Group catalog does not exist: {args.groups}")
    records = read_exports(args.exports)
    groups = group_images(records, catalog)
    jobs = [(row, image_path(args.output, directory, row))
            for directory, _, rows in groups for row in rows]
    # Do not let an output sidecar replace one of the source exports.
    sources = {path.resolve() for path in args.exports}
    if sources & {target.with_suffix(".json").resolve() for _, target in jobs}:
        raise ValueError("Output sidecars overlap source exports")
    args.output.mkdir(parents=True, exist_ok=True)
    index = make_index(groups, catalog)
    if index_path.resolve() in sources:
        raise ValueError("Group index would overwrite a source export")
    index_path.write_text(json.dumps(index, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"{len(records)} unique images, {len(groups)} distinct prompts", flush=True)
    failures = 0
    for number, (row, target) in enumerate(jobs, 1):
        try:
            download_image(row, target)
            print(f"{number}/{len(jobs)} {target}", flush=True)
        except (requests.RequestException, OSError, ValueError) as error:
            failures += 1
            print(f"{number}/{len(jobs)} FAILED {row['hash']}: {error}", flush=True)
    print(f"Finished: {len(jobs) - failures} images verified, {failures} failed", flush=True)
    if failures:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
