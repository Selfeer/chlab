"""Finding a commit's CI build, against a fake GitHub API and bucket: no network."""

from __future__ import annotations

import io
import json
import urllib.error
import urllib.parse
from pathlib import Path

import pytest

from chlab.core import commits
from chlab.core import resolve as resolve_module
from chlab.core.cache import Cache
from chlab.core.commits import CommitError, find_build
from chlab.core.resolve import resolve
from tests.conftest import FAKE_VERSION

SHA = "0743a3dd7a10f49edbcc9afdcd2c5b863cc8a5bd"
DEB = "clickhouse-common-static_26.3.17.20001.altinityantalya_amd64.deb"
REPO = commits.REPOSITORY


def pull(number: int, repo: str | None = REPO) -> dict:
    return {"number": number, "head": {"repo": {"full_name": repo} if repo else None}}


class FakeNetwork:
    """GitHub's ``commits/<sha>/pulls`` and the bucket's ``ListObjectsV2``, from a key list."""

    def __init__(
        self,
        keys: list[str],
        pulls: list[dict] | None = None,
        status: int = 200,
        recorded: dict[int, list[dict]] | None = None,
    ):
        self.keys = keys
        self.pulls = pulls or []
        self.status = status
        #: ``PRs/<pr>/commits.json`` contents, by PR.
        self.recorded = recorded or {}
        self.requests: list[str] = []

    def __call__(self, url: str, *, accept: str | None = None) -> str:
        self.requests.append(url)
        if url.startswith(commits.GITHUB_API):
            if self.status != 200:
                raise urllib.error.HTTPError(url, self.status, "no", {}, io.BytesIO())
            return json.dumps(self.pulls)
        path = urllib.parse.urlsplit(url).path
        if path.endswith("/commits.json"):
            pr = int(path.split("/")[2])
            if pr not in self.recorded:
                raise urllib.error.HTTPError(url, 403, "no", {}, io.BytesIO())
            return json.dumps(self.recorded[pr])
        query = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query))
        prefix, delimiter = query["prefix"], query.get("delimiter")
        matching = [key for key in self.keys if key.startswith(prefix)]
        if delimiter:
            common = sorted(
                {prefix + key[len(prefix) :].split(delimiter, 1)[0] + delimiter for key in matching}
            )
            body = "".join(f"<CommonPrefixes><Prefix>{p}</Prefix></CommonPrefixes>" for p in common)
        else:
            body = "".join(f"<Contents><Key>{key}</Key></Contents>" for key in matching)
        return (
            '<ListBucketResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">'
            f"<Prefix>{prefix}</Prefix>{body}</ListBucketResult>"
        )


def build_keys(pr: int, sha: str = SHA, job: str = "build_amd_release") -> list[str]:
    root = f"PRs/{pr}/{sha}"
    return [
        f"{root}/{job}/clickhouse",
        f"{root}/{job}/clickhouse-common-static-dbg_26.3.17.20001.altinityantalya_amd64.deb",
        f"{root}/{job}/{DEB}",
        f"{root}/stateless_tests/job.log",
    ]


@pytest.fixture
def network(monkeypatch):
    def install(keys, pulls=None, status=200, recorded=None) -> FakeNetwork:
        fake = FakeNetwork(keys, pulls, status, recorded)
        monkeypatch.setattr(commits, "_get", fake)
        return fake

    monkeypatch.setattr(commits.platform, "machine", lambda: "x86_64")
    return install


def test_a_short_sha_finds_the_common_static_package_of_its_pr(network, cache: Cache):
    network(build_keys(2074) + build_keys(3050, sha="0743a3d" + "0" * 33), [pull(2074)])
    build = find_build("0743A3D", cache=cache)
    assert build.pr == 2074
    assert build.sha == SHA
    assert build.url == f"{commits.BUCKET_URL}/PRs/2074/{SHA}/build_amd_release/{DEB}"


def test_every_pr_of_the_commit_is_tried(network, cache: Cache):
    network(build_keys(3050), [pull(2074), pull(3050)])
    assert find_build(SHA, cache=cache).pr == 3050


def test_branch_pushes_are_found_under_pr_zero(network, cache: Cache):
    network(build_keys(0), pulls=[])
    assert find_build(SHA, cache=cache).pr == 0


def test_an_unknown_sha_is_still_looked_for_among_branch_builds(network, cache: Cache):
    network(build_keys(0), status=422)
    assert find_build(SHA, cache=cache).pr == 0


def test_arm_hosts_get_the_arm_build(network, cache: Cache, monkeypatch):
    network(build_keys(2074, job="build_arm_release"), [pull(2074)])
    monkeypatch.setattr(commits.platform, "machine", lambda: "aarch64")
    assert "/build_arm_release/" in find_build(SHA, cache=cache).url


def test_a_lookup_is_remembered(network, cache: Cache):
    fake = network(build_keys(2074), [pull(2074)])
    first = find_build("0743a3d", cache=cache)
    fake.requests.clear()
    assert find_build("0743a3d", cache=cache) == first
    assert fake.requests == []
    find_build("0743a3d", cache=cache, force=True)
    assert fake.requests


def test_a_build_not_uploaded_yet_says_so(network, cache: Cache):
    network([f"PRs/2074/{SHA}/config_workflow/job.log"], [pull(2074)])
    with pytest.raises(CommitError, match="still be running"):
        find_build(SHA, cache=cache)


def test_an_unbuilt_commit_lists_the_commits_of_its_pr_that_were_built(network, cache: Cache):
    older, newer = "a" * 40, "b" * 40
    network(
        build_keys(2977, sha=older) + build_keys(2977, sha=newer) + ["PRs/2977/32297501840/x"],
        [pull(2977)],
        recorded={
            2977: [{"sha": older, "message": "first\nbody"}, {"sha": newer, "message": "second"}]
        },
    )
    with pytest.raises(CommitError) as failure:
        find_build("189feba", cache=cache)
    message = str(failure.value)
    assert "newest commit of a push" in message
    assert message.index(f"{newer[:10]}  second") < message.index(f"{older[:10]}  first")
    assert "body" not in message and "3229750184" not in message


def test_built_commits_are_listed_without_commits_json(network, cache: Cache):
    network(build_keys(2977), [pull(2977)])
    with pytest.raises(CommitError, match=SHA[:10]):
        find_build("189feba", cache=cache)


def test_a_pr_without_builds_says_so(network, cache: Cache):
    network([], [pull(2977)])
    with pytest.raises(CommitError, match="PR 2977 has no builds at all yet"):
        find_build("189feba", cache=cache)


def test_fork_prs_point_at_github_artifacts(network, cache: Cache):
    network([], [pull(2900, repo="someone/ClickHouse")])
    with pytest.raises(CommitError, match="fork"):
        find_build(SHA, cache=cache)


def test_an_unknown_commit_says_where_it_looked(network, cache: Cache):
    network([], pulls=[])
    with pytest.raises(CommitError, match="not in any open or merged PR"):
        find_build(SHA, cache=cache)


def test_an_ambiguous_short_sha_asks_for_more(network, cache: Cache):
    network(build_keys(2074) + build_keys(2074, sha="0743a3d" + "f" * 33), [pull(2074)])
    with pytest.raises(CommitError, match="several commits"):
        find_build("0743a3d", cache=cache)


def test_the_github_rate_limit_is_explained(network, cache: Cache):
    network([], status=403)
    with pytest.raises(CommitError, match="hourly limit"):
        find_build(SHA, cache=cache)


def test_resolve_downloads_the_package_a_commit_names(
    network, cache: Cache, fake_deb: Path, monkeypatch
):
    network(build_keys(2074), [pull(2074)])
    fetched, probed = [], []

    def download(url, dest, **_options):
        fetched.append(url)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(fake_deb.read_bytes())
        return dest

    run_binary = resolve_module._host_probe

    def container_probe(binary):
        probed.append(binary)
        return run_binary(binary)  # the fake binary is a shell script, fine to run here

    monkeypatch.setattr(resolve_module, "download", download)
    monkeypatch.setattr(resolve_module, "_docker_available", lambda: True)
    monkeypatch.setattr(resolve_module, "_container_probe", container_probe)
    monkeypatch.setattr(
        resolve_module, "_host_probe", lambda _: pytest.fail("a CI build ran on the host")
    )

    resolved = resolve(f"commit://{SHA[:7]}", cache=cache)

    assert fetched == [f"{commits.BUCKET_URL}/PRs/2074/{SHA}/build_amd_release/{DEB}"]
    assert resolved.source.raw == f"commit://{SHA[:7]}"
    assert resolved.version == FAKE_VERSION
    assert probed, "the downloaded binary must only be run inside a container"
