"""Build the recording release's private Linux x86-64 decoder (build host only)."""

from __future__ import annotations

import argparse
import hashlib
import os
import platform
import shutil
import subprocess
import tarfile
import tempfile
import urllib.request
from pathlib import Path

# FFmpeg's signed 7.1 maintenance line preserves EAR's strict packet timeline contract.
# Release signing fingerprint: FCF986EA15E6E293A5644F10B4322F04D67658D8.
FFMPEG = "ffmpeg-7.1.6.tar.xz"
MUSL = "musl-1.2.6.tar.gz"
SOURCES = {
    FFMPEG: (
        f"https://ffmpeg.org/releases/{FFMPEG}",
        "d1406dea139dba8b99409d78222272fe25fe30cc5dad7e11c70874f45e4ed17f",
    ),
    MUSL: (
        f"https://musl.libc.org/releases/{MUSL}",
        "d585fd3b613c66151fc3249e8ed44f77020cb5e6c1e635a616d3f9f82460512a",
    ),
}
TOOLS = ("ffmpeg", "ffprobe")
FLAGS = (
    "--cc=musl-gcc",
    "--host-cc=gcc",  # Build-time helper bin2c must run before the private toolchain is installed.
    "--disable-iconv",
    "--prefix=/ear-decoder",
    "--arch=x86_64",
    "--cpu=x86-64",
    "--disable-autodetect",
    "--disable-everything",
    "--disable-shared",
    "--enable-static",
    "--extra-ldflags=-static",
    "--disable-network",
    "--disable-x86asm",
    "--disable-doc",
    "--disable-debug",
    "--disable-avdevice",
    "--disable-swscale",
    "--disable-ffplay",
    "--enable-ffmpeg",
    "--enable-ffprobe",
    "--enable-protocol=fd,pipe",
    "--enable-demuxer=mov,wav",
    "--enable-decoder=aac,alac,pcm_s16le",
    "--enable-encoder=pcm_s16le",
    "--enable-muxer=pcm_s16le,wav",
    "--enable-filter=aresample,aformat,anull",
)


def source(name: str, archives: Path, cache: Path | None) -> Path:
    url, expected = SOURCES[name]
    path = archives / name
    with (
        (
            urllib.request.urlopen(url, timeout=120) if cache is None else (cache / name).open("rb")
        ) as src,
        path.open("xb") as dst,
    ):
        digest = hashlib.sha256()
        while block := src.read(1 << 20):
            if dst.tell() + len(block) > 32 << 20:
                raise ValueError(f"oversized archive: {name}")
            digest.update(block)
            dst.write(block)
    if digest.hexdigest() != expected:
        raise ValueError(f"SHA-256 mismatch: {name}")
    return path


def verify(binary: Path) -> None:
    def get(*cmd: str | Path) -> str:
        return subprocess.check_output(cmd, text=True, env={"PATH": os.defpath, "LC_ALL": "C"})

    elf = get("readelf", "-hW", binary)
    headers = get("readelf", "-lW", binary)
    if (
        "Advanced Micro Devices X86-64" not in elf
        or "INTERP" in headers
        or "DYNAMIC" in headers
        or "LOAD" not in headers
    ):
        raise ValueError(f"not a static x86-64 ELF: {binary.name}")
    protocols = get(binary, "-hide_banner", "-protocols").split()
    if protocols != [
        "Supported",
        "file",
        "protocols:",
        "Input:",
        "fd",
        "pipe",
        "Output:",
        "fd",
        "pipe",
    ]:
        raise ValueError(f"unexpected protocols: {protocols}")


def build(output: Path, cache: Path | None) -> None:
    if platform.system() != "Linux" or platform.machine() != "x86_64":
        raise ValueError("requires a Linux x86_64 release builder")
    output = output.absolute()
    if output.is_symlink() or (output.exists() and (not output.is_dir() or any(output.iterdir()))):
        raise ValueError("output must be new or an empty directory")
    output.parent.mkdir(parents=True, exist_ok=True)
    with (
        tempfile.TemporaryDirectory(prefix="ear-decoder-src-", dir="/var/tmp") as working,
        tempfile.TemporaryDirectory(prefix=".ear-decoder-stage-", dir=output.parent) as staging,
    ):
        work, stage = Path(working), Path(staging) / "decoder"
        archives = stage / "share" / "source"
        archives.mkdir(parents=True)
        for name in SOURCES:
            with tarfile.open(source(name, archives, cache)) as src:
                src.extractall(work, filter="data")
        musl = work / MUSL.removesuffix(".tar.gz")
        ffmpeg = work / FFMPEG.removesuffix(".tar.xz")
        toolchain = work / "toolchain"
        # Do not inherit native CFLAGS, dependency lookup paths or make parallelism.
        env = {"PATH": os.defpath, "LC_ALL": "C", "HOME": working, "TMPDIR": working}

        def run(cwd: Path, *cmd: str) -> None:
            subprocess.run(cmd, cwd=cwd, env=env, check=True)

        run(musl, "./configure", "--disable-shared", f"--prefix={toolchain}", "CC=gcc")
        run(musl, "make", "-j2")
        run(musl, "make", "install")
        env["PATH"] = f"{toolchain}/bin:{os.defpath}"
        run(ffmpeg, "./configure", *FLAGS)
        run(ffmpeg, "make", "-j2", *TOOLS)
        bindir = stage / "bin"
        bindir.mkdir()
        for tool in TOOLS:
            binary = bindir / tool
            shutil.copy2(ffmpeg / tool, binary)
            verify(binary)
        notices = stage / "share" / "licenses"
        notices.mkdir()
        for name in ("LICENSE.md", "COPYING.LGPLv2.1"):
            shutil.copyfile(ffmpeg / name, notices / f"FFmpeg-{name}")
        shutil.copyfile(musl / "COPYRIGHT", notices / "musl-COPYRIGHT")
        shutil.copyfile(Path(__file__), archives / "build_decoder.py")
        (notices / "NOTICE.txt").write_text(
            "FFmpeg: Copyright the FFmpeg developers. LGPL 2.1 or later (no GPL or nonfree "
            "components enabled). musl: Copyright its authors; see musl-COPYRIGHT. "
            "Unmodified corresponding source archives and the build script accompany these "
            "executables. Rebuild from share/source with Python 3.12+: "
            "python build_decoder.py --sources . --output /path/to/new/decoder\n",
            encoding="utf-8",
        )
        (archives / "SHA256SUMS").write_text(
            "".join(f"{sha}  {name}\n" for name, (_, sha) in SOURCES.items()), encoding="ascii"
        )
        # Publish both tools and sources together; rename refuses nonempty destinations.
        stage.rename(output)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path, help="new or empty bundle directory")
    parser.add_argument(
        "--sources", type=Path, help="offline directory of the exact pinned archives"
    )
    args = parser.parse_args()
    build(args.output, args.sources)
