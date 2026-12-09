"""Find the CI build of an Altinity/ClickHouse commit.

``--clickhouse commit://0743a3d`` (or just ``0743a3d``) saves digging through a PR's CI report
for the package URL. Altinity's CI uploads each commit's builds to a public bucket:

    https://altinity-build-artifacts.s3.amazonaws.com/PRs/<pr>/<full sha>/build_amd_release/
        clickhouse-common-static_<version>_amd64.deb

so a commit needs two things to become a URL: the PR it was built for, which GitHub's public
API gives, and its full SHA, which a prefix listing of the bucket gives. Pushes to branches
rather than PRs are filed under PR ``0``, which is tried last.

Fork PRs are not covered: their CI has no bucket credentials and keeps builds as GitHub
Actions artifacts, which need a GitHub login to download. The error says so.
"""

from __future__ import annotations

import json
import platform
import re
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from collections.abc import Callable
from dataclasses import dataclass

from .cache import Cache
from .errors import ChlabError

REPOSITORY = "Altinity/ClickHouse"
BUCKET_URL = "https://altinity-build-artifacts.s3.amazonaws.com"
GITHUB_API = "https://api.github.com"
#: Where CI files builds of commits pushed outside a PR.
NO_PR = 0
TIMEOUT = 30
USER_AGENT = "chlab"

COMMIT_PATTERN = re.compile(r"^[0-9a-f]{7,40}$")
_S3 = "{http://s3.amazonaws.com/doc/2006-03-01/}"

EventCallback = Callable[[str], None]


class CommitError(ChlabError):
    pass


@dataclass(frozen=True)
class CommitBuild:
    sha: str
    pr: int
    url: str

    @property
    def describe(self) -> str:
        where = f"PR {self.pr}" if self.pr != NO_PR else "a branch push"
        return f"commit {self.sha[:10]}, built for {where}"


def is_commit(text: str) -> bool:
    return bool(COMMIT_PATTERN.match(text.lower()))


def build_dir(machine: str | None = None) -> str:
    """The CI job whose packages run on this host: ``build_amd_release`` or ``build_arm_release``."""
    machine = (machine or platform.machine()).lower()
    if machine in {"x86_64", "amd64"}:
        return "build_amd_release"
    if machine in {"aarch64", "arm64"}:
        return "build_arm_release"
    raise CommitError(f"CI builds ClickHouse for x86_64 and aarch64, not for {machine}")


def find_build(
    ref: str,
    *,
    cache: Cache,
    force: bool = False,
    notify: EventCallback | None = None,
) -> CommitBuild:
    """The common-static package CI built for commit ``ref`` (a full or abbreviated SHA)."""
    notify = notify or (lambda _message: None)
    ref = ref.lower()
    if not is_commit(ref):
        raise CommitError(f"{ref!r} is not a commit SHA: expected 7 to 40 hexadecimal digits")
    job = build_dir()

    record = cache.root / "commits" / f"{job}-{ref}.json"
    if not force:
        try:
            return CommitBuild(**json.loads(record.read_text()))
        except (OSError, ValueError, TypeError):
            pass

    notify(f"looking up the CI build of commit {ref}")
    pulls = _pull_requests(ref)
    forks = [number for number, head in pulls if head != REPOSITORY]
    candidates = [number for number, head in pulls if head == REPOSITORY]
    candidates.append(NO_PR)

    missing_build = []
    for pr in candidates:
        sha = _full_sha(pr, ref)
        if sha is None:
            continue
        url = _package_url(pr, sha, job)
        if url is None:
            missing_build.append(pr)
            continue
        build = CommitBuild(sha=sha, pr=pr, url=url)
        record.parent.mkdir(parents=True, exist_ok=True)
        record.write_text(json.dumps(build.__dict__, indent=2) + "\n")
        return build

    if missing_build:
        raise CommitError(
            f"CI has results for commit {ref} (PR {', '.join(map(str, missing_build))}) but no "
            f"{job} package; the build may still be running or may have failed"
        )
    if forks:
        raise CommitError(
            f"commit {ref} is in PR {', '.join(map(str, forks))}, from a fork. Fork PRs keep "
            "their builds as GitHub Actions artifacts, not in the bucket chlab reads: download "
            "the binary with `gh run download` and pass its path"
        )
    if pulls:
        raise CommitError(_not_built(ref, [pr for pr in candidates if pr != NO_PR]))
    raise CommitError(
        f"no CI build of commit {ref} was found: it is not in any open or merged PR of "
        f"{REPOSITORY}, nor among branch builds. Check the SHA, or pass the package URL"
    )


#: How many built commits the error lists, newest first.
SUGGESTIONS = 5


def _not_built(ref: str, prs: list[int]) -> str:
    """Why a commit of a PR has no build, and which commits of that PR do."""
    lines = [
        f"CI did not build commit {ref}. It usually builds only the newest commit of a "
        "push, so one pushed together with later commits has no build of its own."
    ]
    for pr in prs:
        built = _built_commits(pr)
        if not built:
            lines.append(f"PR {pr} has no builds at all yet.")
            continue
        lines.append(f"Commits of PR {pr} that were built, newest first:")
        for sha, message in built[:SUGGESTIONS]:
            lines.append(f"  {sha[:10]}  {message}".rstrip())
        if len(built) > SUGGESTIONS:
            lines.append(f"  … and {len(built) - SUGGESTIONS} older")
    lines.append("Pass one of those, or build the commit yourself and pass the binary's path.")
    return "\n".join(lines)


def _built_commits(pr: int) -> list[tuple[str, str]]:
    """Commits of ``pr`` that CI ran on, newest first, with their subject lines.

    CI keeps ``PRs/<pr>/commits.json``, oldest first, beside one directory per commit it ran
    on. The directories are what count; the file only adds order and messages.
    """
    shas = [
        prefix.split("/")[2]
        for prefix in _list(f"PRs/{pr}/", delimiter="/")[1]
        if re.fullmatch(r"[0-9a-f]{40}", prefix.split("/")[2])
    ]
    try:
        recorded = json.loads(_get(f"{BUCKET_URL}/PRs/{pr}/commits.json"))
        messages = {
            str(entry["sha"]): str(entry.get("message") or "").splitlines()[0][:72]
            if entry.get("message")
            else ""
            for entry in recorded
        }
    except (urllib.error.HTTPError, CommitError, ValueError, KeyError, TypeError):
        messages = {}
    ordered = [sha for sha in messages if sha in shas]
    ordered += [sha for sha in shas if sha not in messages]
    return [(sha, messages.get(sha, "")) for sha in reversed(ordered)]


def _pull_requests(ref: str) -> list[tuple[int, str | None]]:
    """The PRs containing ``ref``, each with the repository its branch lives in."""
    url = f"{GITHUB_API}/repos/{REPOSITORY}/commits/{ref}/pulls"
    try:
        payload = _get(url, accept="application/vnd.github+json")
    except urllib.error.HTTPError as error:
        if error.code in (404, 422):
            # An unknown SHA: it may still be a branch build, so look there before giving up.
            return []
        if error.code in (403, 429):
            raise CommitError(
                "GitHub's API refused the lookup, probably its hourly limit for anonymous "
                "requests; try again later, or pass the package URL"
            ) from error
        raise CommitError(f"GitHub's API answered {error.code} for {url}") from error
    pulls = json.loads(payload)
    return [
        (int(pull["number"]), ((pull.get("head") or {}).get("repo") or {}).get("full_name"))
        for pull in pulls
    ]


def _full_sha(pr: int, ref: str) -> str | None:
    """The full SHA under ``PRs/<pr>/`` that starts with ``ref``, if CI ran on it."""
    prefixes = _list(f"PRs/{pr}/{ref}", delimiter="/")[1]
    shas = sorted({prefix.split("/")[2] for prefix in prefixes})
    if len(shas) > 1:
        raise CommitError(
            f"{ref} matches several commits of PR {pr} ({', '.join(s[:12] for s in shas)}); "
            "give more of the SHA"
        )
    return shas[0] if shas else None


def _package_url(pr: int, sha: str, job: str) -> str | None:
    keys = _list(f"PRs/{pr}/{sha}/{job}/")[0]
    for key in keys:
        name = key.rsplit("/", 1)[-1]
        if name.startswith("clickhouse-common-static_") and name.endswith(".deb"):
            return f"{BUCKET_URL}/{urllib.parse.quote(key)}"
    return None


def _list(prefix: str, *, delimiter: str | None = None) -> tuple[list[str], list[str]]:
    """Keys and common prefixes under ``prefix`` in the public bucket."""
    query = {"list-type": "2", "prefix": prefix}
    if delimiter:
        query["delimiter"] = delimiter
    url = f"{BUCKET_URL}/?{urllib.parse.urlencode(query)}"
    try:
        root = ET.fromstring(_get(url))
    except urllib.error.HTTPError as error:
        raise CommitError(f"the build bucket answered {error.code} for {url}") from error
    except ET.ParseError as error:
        raise CommitError(
            f"the build bucket returned something other than a listing: {url}"
        ) from error
    keys = [element.text or "" for element in root.iter(f"{_S3}Key")]
    # The listing echoes the requested prefix in a top-level <Prefix>; only these are results.
    common = [
        prefix.text or ""
        for group in root.iter(f"{_S3}CommonPrefixes")
        for prefix in group.iter(f"{_S3}Prefix")
    ]
    return keys, common


def _get(url: str, *, accept: str | None = None) -> str:
    headers = {"User-Agent": USER_AGENT}
    if accept:
        headers["Accept"] = accept
    request = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
            return response.read().decode()
    except urllib.error.HTTPError:
        raise
    except (urllib.error.URLError, TimeoutError, OSError) as error:
        raise CommitError(f"could not reach {url.split('?', 1)[0]}: {error}") from error
