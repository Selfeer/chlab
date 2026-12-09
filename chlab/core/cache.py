"""On-disk cache layout.

    $XDG_CACHE_HOME/chlab/            (default ~/.cache/chlab)
      artifacts/<key>/<filename>      downloaded .deb / .tgz / raw binary
      bin/<key>/clickhouse            extracted, executable
      bin/<key>/meta.json             {source, version, resolved_at}
      commits/<job>-<sha>.json        where a commit's CI build is (see commits.py)
      jars/                           Spark's Iceberg runtime

``entries``, ``remove`` and ``remove_other`` delete only those, by name, never the directory
itself: it may be shared with other files through ``CHLAB_CACHE_DIR``.

The key is derived from the source string. For local paths the file's size and mtime (in nanoseconds)
are mixed in, so rebuilding a binary in place invalidates its entry instead of serving a stale version.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
from dataclasses import dataclass
from pathlib import Path

from .sources import Source, SourceKind

KEY_LENGTH = 16
ENV_CACHE_DIR = "CHLAB_CACHE_DIR"


def default_cache_dir() -> Path:
    override = os.environ.get(ENV_CACHE_DIR)
    if override:
        return Path(override).expanduser()
    xdg = os.environ.get("XDG_CACHE_HOME")
    base = Path(xdg).expanduser() if xdg else Path.home() / ".cache"
    return base / "chlab"


def cache_key(source: Source) -> str:
    """Stable identifier for a source, sensitive to local file mutation."""
    parts = [source.kind.value, source.value]
    if source.kind is SourceKind.PATH:
        try:
            stat = Path(source.value).stat()
            parts += [str(stat.st_size), str(stat.st_mtime_ns)]
        except OSError:
            # Missing file: resolution will fail with a better message than we can give here.
            pass
    digest = hashlib.sha256("\0".join(parts).encode()).hexdigest()
    return digest[:KEY_LENGTH]


@dataclass(frozen=True)
class Cache:
    root: Path

    @classmethod
    def default(cls) -> Cache:
        return cls(default_cache_dir())

    def artifact_dir(self, key: str) -> Path:
        return self.root / "artifacts" / key

    def bin_dir(self, key: str) -> Path:
        return self.root / "bin" / key

    def meta_path(self, key: str) -> Path:
        return self.bin_dir(key) / "meta.json"

    def read_meta(self, key: str) -> dict | None:
        path = self.meta_path(key)
        try:
            with path.open() as handle:
                return json.load(handle)
        except (OSError, json.JSONDecodeError):
            return None

    def write_meta(self, key: str, meta: dict) -> None:
        path = self.meta_path(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".json.part")
        with tmp.open("w") as handle:
            json.dump(meta, handle, indent=2, sort_keys=True)
            handle.write("\n")
        tmp.replace(path)


# --- what chlab put here, and taking it away -----------------------------------------------

#: Every directory chlab makes under ``bin/`` and ``artifacts/`` is named by ``cache_key``.
_KEY = re.compile(rf"^[0-9a-f]{{{KEY_LENGTH}}}$")
#: Other things chlab downloads into the cache: commit lookups, Spark's Iceberg jars.
OTHER_DIRS = ("commits", "jars")


@dataclass(frozen=True)
class Entry:
    """One resolved source, and the directories chlab made for it."""

    key: str
    #: ``meta.json``, or ``{}`` when it is missing: an interrupted download or extraction.
    meta: dict
    #: chlab's directories for it: ``bin/<key>`` and ``artifacts/<key>``, those that exist.
    dirs: tuple[Path, ...]
    size: int

    @property
    def downloaded(self) -> bool:
        """Whether chlab holds a build for it, rather than only a record.

        A local binary is used where it lies and a Docker image lives in Docker, so for those
        ``bin/<key>`` holds just ``meta.json``. Anything more is a download or something chlab
        unpacked.
        """
        return any(
            path.name != "meta.json" for directory in self.dirs for path in _files(directory)
        )

    @property
    def label(self) -> str:
        return self.meta.get("version") or f"{self.key} (incomplete)"


def entries(cache: Cache) -> list[Entry]:
    """Everything resolved into ``cache``, newest first."""
    keys: set[str] = set()
    for parent in (cache.root / "bin", cache.root / "artifacts"):
        if _owned_dir(parent):
            keys |= {path.name for path in parent.iterdir() if _KEY.match(path.name)}
    found = []
    for key in keys:
        dirs = tuple(d for d in (cache.bin_dir(key), cache.artifact_dir(key)) if _owned_dir(d))
        if not dirs:
            continue
        size = sum(path.stat(follow_symlinks=False).st_size for d in dirs for path in _files(d))
        found.append(Entry(key, cache.read_meta(key) or {}, dirs, size))
    return sorted(found, key=lambda entry: entry.meta.get("resolved_at") or 0, reverse=True)


def in_use(cache: Cache, compose_files: list[Path]) -> dict[str, list[str]]:
    """Cache keys whose binary an instance mounts, with the instances, from their compose files.

    Removing one of those would leave the instance unable to start again.
    """
    import yaml

    bin_root = (cache.root / "bin").resolve()
    users: dict[str, list[str]] = {}
    for compose_file in compose_files:
        try:
            document = yaml.safe_load(compose_file.read_text()) or {}
        except (OSError, yaml.YAMLError):
            continue
        for service in (document.get("services") or {}).values():
            for volume in (service or {}).get("volumes") or []:
                host = Path(str(volume).split(":", 1)[0])
                try:
                    relative = host.resolve().relative_to(bin_root)
                except ValueError:
                    continue
                instance = compose_file.parent.name
                if relative.parts and instance not in users.setdefault(relative.parts[0], []):
                    users[relative.parts[0]].append(instance)
    return users


def remove(entry: Entry) -> None:
    """Delete chlab's directories for ``entry``: never what a symlink in them points to."""
    for directory in entry.dirs:
        if _owned_dir(directory):
            shutil.rmtree(directory)


def remove_other(cache: Cache) -> list[Path]:
    """Delete chlab's other downloads, and the cache directory if nothing else is left in it."""
    removed = []
    for name in OTHER_DIRS:
        directory = cache.root / name
        if _owned_dir(directory):
            shutil.rmtree(directory)
            removed.append(directory)
    for name in ("bin", "artifacts", ""):
        try:
            (cache.root / name).rmdir()  # only if empty: anything else in it is not ours
        except OSError:
            pass
    return removed


def _owned_dir(path: Path) -> bool:
    """A real directory, not a link chlab would follow out of the cache."""
    return path.is_dir() and not path.is_symlink()


def _files(directory: Path):
    """Every file and link under ``directory``, without descending into linked directories."""
    for parent, subdirs, names in os.walk(directory, followlinks=False):
        for name in (*names, *(d for d in subdirs if (Path(parent) / d).is_symlink())):
            yield Path(parent) / name
