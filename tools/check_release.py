"""Verify a release commit and the source archives generated from its tag."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import date
import io
from pathlib import PurePosixPath
import re
import subprocess
import tarfile
from urllib.request import Request, urlopen
import zipfile


REPOSITORY = "https://github.com/Ilia-Shakeri/Matrix-User-Manager"
SIZE_LIMIT = 16 * 1024 * 1024
REQUIRED = (
    "README.md", "CHANGELOG.md", "LICENSE", "SECURITY.md", "matrix_user_manager.sh",
    "matrix_manager/__init__.py", "docs/operations.md", "assets/whiptail-menu.png",
    "assets/whiptail-menu2.png",
)


def git(*args):
    return subprocess.check_output(["git", *args])


def release_section(changelog, version):
    pattern = rf"^## \[{re.escape(version)}\] - (\d{{4}}-\d{{2}}-\d{{2}})\r?\n"
    dates = re.findall(pattern, changelog, re.M)
    if len(dates) != 1:
        raise ValueError("The changelog needs exactly one dated heading for the release.")
    return date.fromisoformat(dates[0])


def check_members(members, commit_files):
    seen = set()
    root = None
    for member, size, read in members:
        parts = PurePosixPath(member).parts
        if len(parts) < 2:
            raise ValueError(f"Unexpected source archive member: {member}")
        if root is None:
            root = parts[0]
        path = "/".join(parts[1:])
        if root != parts[0] or path in seen or path not in commit_files:
            raise ValueError(f"Unexpected source archive member: {member}")
        expected = commit_files[path]
        if size != len(expected) or read() != expected:
            raise ValueError(f"Archive differs from the release commit for {path}")
        seen.add(path)
    if seen != commit_files.keys():
        raise ValueError("Archive is missing files from the release commit.")


def check_archive(data, kind, commit_files):
    if kind == "zip":
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            check_members(((info.filename, info.file_size, lambda: archive.read(info))
                           for info in archive.infolist() if not info.is_dir()), commit_files)
    else:
        with tarfile.open(fileobj=io.BytesIO(data), mode="r|gz") as archive:
            check_members(((member.name, member.size, lambda: archive.extractfile(member).read())
                           for member in archive if not member.isdir()), commit_files)


def check_download(version, commit_files, kind):
    url = f"{REPOSITORY}/archive/refs/tags/v{version}.{kind}"
    request = Request(url, headers={"User-Agent": "matrix-manager-release-verification"})
    with urlopen(request, timeout=20) as response:
        data = response.read(SIZE_LIMIT + 1)
    if len(data) > SIZE_LIMIT:
        raise ValueError("The source archive exceeded the verification limit.")
    check_archive(data, kind, commit_files)
    print(f"{kind}: all tracked files match the release commit")


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("version", help="Version without the v prefix")
    parser.add_argument("commit", help="Verified release commit")
    parser.add_argument("--archives", action="store_true", help="Check both GitHub tag downloads")
    args = parser.parse_args()
    if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", args.version):
        parser.error("Use a numeric major.minor.patch version.")
    commit = git("rev-parse", "--verify", args.commit + "^{commit}").decode().strip()
    files = {path: git("show", f"{commit}:{path}") for path in REQUIRED}
    if f'__version__ = "{args.version}"'.encode() not in files["matrix_manager/__init__.py"]:
        raise ValueError("The source version differs from the release version.")
    release_date = release_section(files["CHANGELOG.md"].decode(), args.version)
    if args.archives:
        if git("rev-parse", "--verify", f"refs/tags/v{args.version}^{{commit}}").decode().strip() != commit:
            raise ValueError("The local tag points to another commit.")
        paths = git("ls-tree", "-r", "--name-only", "-z", commit).decode().split("\0")
        files.update((path, git("show", f"{commit}:{path}")) for path in paths if path and path not in files)
        with ThreadPoolExecutor(max_workers=2) as pool:
            tuple(pool.map(lambda kind: check_download(args.version, files, kind), ("zip", "tar.gz")))
    print(f"v{args.version}: verified {commit} ({release_date})")


if __name__ == "__main__":
    main()
