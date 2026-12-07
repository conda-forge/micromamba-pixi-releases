import os
import shutil
import requests
import rich
from pathlib import Path
import hashlib
import subprocess
import argparse

from packaging.version import Version
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

# anaconda.org can be slow or flaky: retry transient failures and timeouts.
session = requests.Session()
session.mount("https://", HTTPAdapter(max_retries=Retry(
    total=5, backoff_factor=2, status_forcelist=(429, 500, 502, 503, 504),
)))
TIMEOUT = (10, 60)  # (connect, read) seconds

cache = {}

known_subdirs = {
    "linux-64",
    "linux-ppc64le",
    "linux-aarch64",
    "linux-riscv64",
    "osx-64",
    "osx-arm64",
    "win-64",
    "win-arm64",
}


# Per-package settings: tag prefix used for GitHub releases (micromamba keeps
# its historical unprefixed tags) and whether a stable release may become the
# repository's "latest" release. Only micromamba may, since install.sh and
# install.ps1 download from releases/latest.
PACKAGES = {
    "micromamba": {
        "tag_prefix": "",
        "can_be_latest": lambda v: v.major == 2,
    },
    "pixi": {
        "tag_prefix": "pixi-",
        "can_be_latest": lambda v: False,
    },
}


def tag_exists_github(tag):
    repo = os.environ.get("GITHUB_REPOSITORY", "conda-forge/micromamba-pixi-releases")
    url = f"https://api.github.com/repos/{repo}/git/ref/tags/{tag}"
    headers = {}
    if os.environ.get("GITHUB_TOKEN"):
        headers["Authorization"] = f"Bearer {os.environ['GITHUB_TOKEN']}"
    r = session.get(url, headers=headers, timeout=TIMEOUT)
    if r.status_code == 404:
        return False
    r.raise_for_status()
    return True


def extract_with_micromamba(archive, outdir):
    subprocess.check_call(
        ["micromamba", "package", "extract", str(archive), str(outdir)]
    )


def set_output(name, value):
    if os.environ.get("GITHUB_OUTPUT"):
        with open(os.environ.get("GITHUB_OUTPUT"), "a") as fh:
            print(f"{name}={value}\n", file=fh)


def get_package(package, version, use_default_version):
    config = PACKAGES[package]
    url = f"https://api.anaconda.org/release/conda-forge/{package}/{version}"
    print("Getting Anaconda.org API")
    r = session.get(url, timeout=TIMEOUT)
    r.raise_for_status()

    rj = r.json()
    rich.print(rj)

    all_subdirs = set([d["attrs"]["subdir"] for d in rj["distributions"]])

    if not known_subdirs.issubset(all_subdirs):
        raise ValueError(f"Missing subdirs: {known_subdirs - all_subdirs}")

    all_versions = set([d["version"] for d in rj["distributions"]])
    assert len(all_versions) == 1
    version = all_versions.pop()

    v = Version(version)
    is_stable = not (v.is_devrelease or v.is_prerelease)

    if use_default_version and not is_stable:
        print(f"Skipping dev and pre releases version '{version}'")
        set_output("NEW_VERSION", "false")
        return

    all_build = set([d["attrs"]["build_number"] for d in rj["distributions"]])
    build = max(all_build)

    tag = f"{config['tag_prefix']}{version}-{build}"
    if tag_exists_github(tag):
        print(f"Tag {tag} already exists, skipping")
        set_output("NEW_VERSION", "false")
        return

    for d in rj["distributions"]:
        build_number = d["attrs"]["build_number"]
        if build_number != build:
            continue
        buildplat = d["attrs"]["subdir"]

        url = d["download_url"]
        dsum = d["sha256"]

        dplat = d["attrs"]["subdir"]

        # fetch file and extract it
        r = session.get(f"https:{url}", timeout=TIMEOUT)
        r.raise_for_status()

        path = Path(d["basename"])
        if d["basename"].endswith(".tar.bz2"):
            ext = ".tar.bz2"
        elif d["basename"].endswith(".conda"):
            ext = ".conda"
        else:
            raise ValueError(f"Unknown archive format: {d['basename']}")
        dlloc = Path(f"{package}-{version}-{build_number}-{dplat}{ext}")
        with open(dlloc, "wb") as f:
            f.write(r.content)

        # verify the sha256
        sha256 = hashlib.sha256()
        with open(dlloc, "rb") as f:
            sha256.update(f.read())
        dlsum = sha256.hexdigest()
        if dlsum != dsum:
            raise Exception(f"checksum mismatch, expected {dsum} but was {dlsum}")

        # extract the file
        extract_dir = Path(f"{package}-{version}-{build_number}-{dplat}")
        extract_with_micromamba(dlloc, extract_dir)

        # move the file to the right place
        if dplat.startswith("win-"):
            binary = extract_dir / "Library" / "bin" / f"{package}.exe"
        else:
            binary = extract_dir / "bin" / package

        outdir = Path("releases")
        outdir.mkdir(exist_ok=True)

        outfile = outdir / f"{package}-{dplat}"
        shutil.copyfile(binary, outfile)

        # On Windows, we need to add the .exe extension explicitly
        # so that the file is recognized as an executable.
        if dplat.startswith("win-"):
            shutil.copyfile(binary, outdir / f"{package}-{dplat}.exe")

        shutil.copyfile(dlloc, outdir / f"{package}-{dplat}{ext}")

        # compute the sha256
        sha256 = hashlib.sha256()
        with open(outdir / f"{package}-{dplat}", "rb") as f:
            sha256.update(f.read())

        # checksum of the archive itself (verified against anaconda.org above)
        with open(outdir / f"{package}-{dplat}{ext}.sha256", "w") as f:
            f.write(dlsum)

        print(sha256.hexdigest())
        shafile = outfile.with_suffix(".sha256")
        with open(shafile, "w") as f:
            f.write(sha256.hexdigest())

    set_output("NEW_PRERELEASE", "false" if is_stable else "true")

    if is_stable and config["can_be_latest"](v):
        set_output("LATEST", "true")
    else:
        set_output("LATEST", "false")

    set_output("NEW_VERSION", "true")
    set_output("VERSION", f"{version}-{build}")
    set_output("TAG", tag)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Mirror a conda-forge release as GitHub release artifacts"
    )
    parser.add_argument("version", nargs="?", default=None,
                        help="Version to fetch, defaults to the latest stable one")
    parser.add_argument("--package", choices=sorted(PACKAGES), default="micromamba")
    args = parser.parse_args()
    if args.version:
        get_package(args.package, args.version, False)
    else:
        get_package(args.package, "latest", True)
