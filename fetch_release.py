import os
import re
import json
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

# conda-forge builds embed the build-time host prefix (e.g.
# /home/conda/feedstock_root/build_artifacts/micromamba_<id>/_h_env_placehold...)
# in some binaries, for instance as the OPENSSLDIR of micromamba's statically
# linked OpenSSL. conda replaces it with the install prefix when the package is
# installed, but a bare binary is never relocated, so it would look up files
# such as openssl.cnf under a path that any local user named `conda` (or
# `runner` on macOS) could create. Point those paths at a directory that only
# root can create instead.
UNRELOCATED_PREFIX = "/opt/conda-forge-unrelocated-prefix"

# Placeholders under these directories already point to a location that only
# root can create, so they are left alone. conda-forge builds in /conda-bld on
# Linux and /Library/conda-bld on macOS (conda-forge/conda-smithy#2822), and
# before that in /opt/conda-bld.
ROOT_OWNED_PREFIXES = ("/usr/", "/opt/", "/conda-bld/", "/Library/conda-bld/")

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


def binary_replace(data, search, replacement):
    """Replace `search` in NUL-terminated strings, padding with NULs so that
    the file size and all offsets stay the same (as conda does on install)."""

    def replace(match):
        occurrences = match.group().count(search)
        padding = (len(search) - len(replacement)) * occurrences
        if padding < 0:
            raise ValueError("replacement prefix is longer than the placeholder")
        return match.group().replace(search, replacement) + b"\0" * padding

    pattern = re.compile(re.escape(search) + rb"[^\0]*\0")
    return pattern.sub(replace, data)


def relocate_binary(extract_dir, binary, dplat):
    """Rewrite the prefix placeholder recorded for `binary` in the package's
    info/paths.json to UNRELOCATED_PREFIX, unless it is already under one of
    ROOT_OWNED_PREFIXES."""
    relpath = binary.relative_to(extract_dir).as_posix()
    with open(extract_dir / "info" / "paths.json") as f:
        paths = json.load(f)["paths"]
    entry = next(p for p in paths if p["_path"] == relpath)
    placeholder = entry.get("prefix_placeholder")
    if placeholder is None:
        print(f"{relpath}: no prefix placeholder recorded")
        return
    if placeholder.startswith(ROOT_OWNED_PREFIXES):
        print(f"{relpath}: keeping root-owned placeholder {placeholder}")
        return

    search = placeholder.encode()
    replacement = UNRELOCATED_PREFIX.encode()
    data = binary.read_bytes()
    if entry.get("file_mode", "text") == "binary":
        new_data = binary_replace(data, search, replacement)
        assert len(new_data) == len(data)
    else:
        new_data = data.replace(search, replacement)
    if search in new_data:
        raise RuntimeError(f"{relpath}: placeholder still present after relocation")
    print(f"{relpath}: replaced {data.count(search)} occurrences of {placeholder}")
    binary.write_bytes(new_data)

    # Modifying the binary invalidates its ad-hoc code signature, which macOS
    # enforces on arm64. conda re-signs in the same way after relocating.
    if dplat == "osx-arm64":
        codesign_ad_hoc(binary)


def codesign_ad_hoc(binary):
    """Ad-hoc sign a Mach-O binary with sigtool's `codesign`, which works on
    Linux but needs cctools' `codesign_allocate` (target-prefixed when it
    comes from conda-forge's cctools_osx-arm64)."""
    codesign = shutil.which("codesign")
    if codesign is None:
        raise RuntimeError("codesign not found, install sigtool")
    env = dict(os.environ)
    if "CODESIGN_ALLOCATE" not in env and shutil.which("codesign_allocate") is None:
        bindir = Path(codesign).parent
        candidates = sorted(bindir.glob("*-apple-darwin*-codesign_allocate"))
        if not candidates:
            raise RuntimeError("codesign_allocate not found, install cctools_osx-arm64")
        env["CODESIGN_ALLOCATE"] = str(candidates[0])
    subprocess.check_call([codesign, "-s", "-", "-f", str(binary)], env=env)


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

        relocate_binary(extract_dir, binary, dplat)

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
