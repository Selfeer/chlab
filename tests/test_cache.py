"""Removing cached builds: everything chlab made goes, and nothing else does."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from chlab.cli import app
from chlab.core import cache as cache_module
from chlab.core.cache import Cache

runner = CliRunner()

URL_KEY = "a" * 16
PATH_KEY = "b" * 16
DOCKER_KEY = "c" * 16
PARTIAL_KEY = "d" * 16


@pytest.fixture
def lab(tmp_path: Path, monkeypatch):
    """A cache as chlab leaves it, beside files that are not chlab's."""
    root = tmp_path / "cache"
    state = tmp_path / "state"
    monkeypatch.setenv("CHLAB_CACHE_DIR", str(root))
    monkeypatch.setenv("CHLAB_STATE_DIR", str(state))
    monkeypatch.setenv("CHLAB_CONFIG_DIR", str(tmp_path / "config"))
    cache = Cache(root)

    # Your own build, and your own package: passed to chlab, never copied into the cache.
    own = tmp_path / "builds"
    own.mkdir()
    (own / "clickhouse").write_bytes(b"my build")
    (own / "pkg.deb").write_bytes(b"my package")

    def entry(key: str, kind: str, source: str, binary: bool) -> None:
        directory = cache.bin_dir(key)
        directory.mkdir(parents=True)
        if binary:
            (directory / "clickhouse").write_bytes(b"x" * 100)
        meta = {"source": source, "kind": kind, "version": f"{kind}-1", "resolved_at": 1}
        (directory / "meta.json").write_text(json.dumps(meta))

    entry(URL_KEY, "url", "https://host/pkg.deb", binary=True)
    (cache.artifact_dir(URL_KEY)).mkdir(parents=True)
    (cache.artifact_dir(URL_KEY) / "pkg.deb").write_bytes(b"y" * 50)
    entry(PATH_KEY, "path", str(own / "clickhouse"), binary=False)
    entry(DOCKER_KEY, "docker", "docker://clickhouse/clickhouse-server:24.8", binary=False)
    cache.artifact_dir(PARTIAL_KEY).mkdir(parents=True)  # an interrupted download
    (cache.artifact_dir(PARTIAL_KEY) / "pkg.deb.part").write_bytes(b"z" * 10)
    (root / "commits").mkdir()
    (root / "commits" / "build_amd_release-0743a3d.json").write_text("{}")
    (root / "jars").mkdir()
    (root / "jars" / "iceberg.jar").write_bytes(b"jar")

    # Not chlab's: something else sharing a CHLAB_CACHE_DIR, and an odd name under bin/.
    (root / "notes.txt").write_text("mine")
    (root / "bin" / "keep-me").mkdir()
    (root / "bin" / "keep-me" / "file").write_text("mine")

    return {"root": root, "cache": cache, "own": own, "state": state}


def invoke(*args, input=None):
    return runner.invoke(app, list(args), input=input)


def use(lab: dict, instance: str, key: str) -> None:
    """Make an instance that mounts the binary of cache entry ``key``, as compose.py writes it."""
    directory = lab["state"] / "instances" / instance
    directory.mkdir(parents=True)
    binary = lab["cache"].bin_dir(key) / "clickhouse"
    compose = {"services": {"clickhouse1": {"volumes": [f"{binary}:/usr/bin/clickhouse:ro"]}}}
    (directory / "docker-compose.yml").write_text(json.dumps(compose))


def test_all_removes_every_download_and_nothing_else(lab):
    result = invoke("cache", "rm", "--all", "-y")
    assert result.exit_code == 0, result.output
    cache = lab["cache"]
    assert not cache.bin_dir(URL_KEY).exists()
    assert not cache.artifact_dir(URL_KEY).exists()
    assert not cache.artifact_dir(PARTIAL_KEY).exists()
    # Records of things chlab did not download stay, and so do the things themselves.
    assert (cache.bin_dir(PATH_KEY) / "meta.json").exists()
    assert (cache.bin_dir(DOCKER_KEY) / "meta.json").exists()
    assert (lab["own"] / "clickhouse").read_bytes() == b"my build"
    assert (lab["own"] / "pkg.deb").read_bytes() == b"my package"
    # --all is about builds: lookups, jars and foreign files stay.
    assert (lab["root"] / "commits").is_dir()
    assert (lab["root"] / "jars" / "iceberg.jar").exists()
    assert (lab["root"] / "notes.txt").exists()
    assert (lab["root"] / "bin" / "keep-me" / "file").exists()


def test_all_asks_first(lab):
    result = invoke("cache", "rm", "--all", input="n\n")
    assert result.exit_code != 0
    assert "Remove 2 build(s)" in result.output
    assert lab["cache"].bin_dir(URL_KEY).exists()


def test_clear_removes_what_chlab_made_and_keeps_the_rest(lab):
    result = invoke("cache", "clear", "-y")
    assert result.exit_code == 0, result.output
    root = lab["root"]
    assert not (root / "commits").exists()
    assert not (root / "jars").exists()
    for key in (URL_KEY, PATH_KEY, DOCKER_KEY, PARTIAL_KEY):
        assert not lab["cache"].bin_dir(key).exists()
        assert not lab["cache"].artifact_dir(key).exists()
    assert (root / "notes.txt").read_text() == "mine"
    assert (root / "bin" / "keep-me" / "file").read_text() == "mine"
    assert (lab["own"] / "clickhouse").exists()
    assert (lab["own"] / "pkg.deb").exists()


def test_clear_removes_the_cache_directory_once_it_is_empty(lab):
    (lab["root"] / "notes.txt").unlink()
    (lab["root"] / "bin" / "keep-me" / "file").unlink()
    (lab["root"] / "bin" / "keep-me").rmdir()
    assert invoke("cache", "clear", "-y").exit_code == 0
    assert not lab["root"].exists()


def test_builds_an_instance_runs_on_are_kept(lab):
    use(lab, "pr-fix", URL_KEY)
    result = invoke("cache", "rm", "--all", "-y")
    assert result.exit_code == 0, result.output
    assert (lab["cache"].bin_dir(URL_KEY) / "clickhouse").exists()
    assert "pr-fix runs on it" in result.output
    assert not lab["cache"].artifact_dir(PARTIAL_KEY).exists()


def test_in_use_removes_them_anyway(lab):
    use(lab, "pr-fix", URL_KEY)
    result = invoke("cache", "rm", "--all", "--in-use", "-y")
    assert result.exit_code == 0, result.output
    assert not lab["cache"].bin_dir(URL_KEY).exists()
    assert "used by pr-fix" in result.output


def test_clear_keeps_the_cache_while_an_instance_needs_it(lab):
    use(lab, "pr-fix", URL_KEY)
    assert invoke("cache", "clear", "-y").exit_code == 0
    assert (lab["cache"].bin_dir(URL_KEY) / "clickhouse").exists()
    assert (lab["root"] / "jars").exists()


def test_a_link_inside_an_entry_is_removed_not_followed(lab, tmp_path: Path):
    target = tmp_path / "elsewhere"
    target.mkdir()
    (target / "precious").write_text("mine")
    (lab["cache"].bin_dir(URL_KEY) / "link").symlink_to(target)
    (lab["cache"].artifact_dir(URL_KEY) / "file-link").symlink_to(target / "precious")

    assert invoke("cache", "rm", "--all", "-y").exit_code == 0
    assert (target / "precious").read_text() == "mine"


def test_a_linked_entry_directory_is_left_alone(lab, tmp_path: Path):
    target = tmp_path / "elsewhere"
    target.mkdir()
    (target / "clickhouse").write_text("mine")
    (lab["root"] / "bin" / ("e" * 16)).symlink_to(target, target_is_directory=True)

    assert invoke("cache", "clear", "-y").exit_code == 0
    assert (target / "clickhouse").read_text() == "mine"


def test_one_build_by_source(lab):
    result = invoke("cache", "rm", "host/pkg")
    assert result.exit_code == 0, result.output
    assert not lab["cache"].bin_dir(URL_KEY).exists()
    assert lab["cache"].bin_dir(DOCKER_KEY).exists()


@pytest.mark.parametrize("args", [(), ("url-1", "--all")])
def test_rm_needs_exactly_one_of_a_name_or_all(lab, args):
    result = invoke("cache", "rm", *args)
    assert result.exit_code != 0
    assert "or --all" in result.output


def test_ls_shows_which_instance_uses_a_build(lab):
    use(lab, "pr-fix", URL_KEY)
    payload = json.loads(invoke("cache", "ls", "--json").output)
    used = {entry.get("source"): entry["used_by"] for entry in payload}
    assert used["https://host/pkg.deb"] == ["pr-fix"]


def test_only_chlab_key_directories_are_entries(lab):
    keys = {entry.key for entry in cache_module.entries(lab["cache"])}
    assert keys == {URL_KEY, PATH_KEY, DOCKER_KEY, PARTIAL_KEY}
