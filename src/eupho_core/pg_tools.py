"""只准备模块私有 PostgreSQL 程序，不接触持久数据，不运行数据库。

Zonky embedded-postgres-binaries（打包工程 Apache-2.0，见同版 .pom）：
https://github.com/zonkyio/embedded-postgres-binaries
PostgreSQL License：https://www.postgresql.org/about/licence/
源码包不再分发二进制；JAR 内的 ICU、OpenSSL 等依赖仍各自适用上游许可。
两个 Linux 构建的 initdb/postgres 依赖 glibc >= 2.25、libstdc++ 和 libgcc_s。
"""

import fcntl
import hashlib
import os
import platform
import stat
import subprocess
import sys
import tarfile
import time
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import ZipFile

_VERSION = "17.12.0"
_REPOSITORY = "https://repo.maven.apache.org/maven2/io/zonky/test/postgres"


@dataclass(frozen=True)
class _Package:
    arch: str
    payload: str
    size: int
    sha256: str
    tree: str

    @property
    def name(self) -> str:
        return f"embedded-postgres-binaries-linux-{self.arch}"

    @property
    def filename(self) -> str:
        return f"{self.name}-{_VERSION}.jar"

    @property
    def url(self) -> str:
        return f"{_REPOSITORY}/{self.name}/{_VERSION}/{self.filename}"


# 长度与 .jar.sha256 核对 Maven Central；解包树摘要从已验证的 JAR 生成，
# 不信任可写缓存内的标记、校验清单或远程动态版本信息。
PACKAGES = {
    "x86_64": _Package(
        "amd64",
        "postgres-linux-x86_64.txz",
        14_966_948,
        "7a8951dc117490f2d4161600836c8b1055306aff86e0a472aad55457651e5cbd",
        "ce0f63430c072634bb49c7f2bbb4cb47a8e499bcb65b59b952bd23ba29525b26",
    ),
    "aarch64": _Package(
        "arm64v8",
        "postgres-linux-arm_64.txz",
        13_919_492,
        "b1b880df7027b711852b6fb64d8ceb4d149e1d02bc5fc7665b6af881c64d0fdc",
        "118783a4fd34dd1c36335a9f7336e45aec8a5b325bdfd883c56a72c1577d68ef",
    ),
}


def _tree_digest(root: Path) -> str:
    """逐项锁定路径、类型、权限、链接目标和内容；不跟随缓存中的链接。"""
    digest = hashlib.sha256()
    remaining = 64 << 20
    count = 0

    def visit(path: Path) -> None:
        nonlocal remaining, count
        count += 1
        info = path.lstat()
        relative = path.relative_to(root)
        if count > 1200 or len(relative.parts) > 10 or info.st_uid != os.geteuid():
            raise ValueError("PostgreSQL 缓存目录异常")
        digest.update(os.fsencode(relative) + b"\0" + info.st_mode.to_bytes(4))
        if stat.S_ISDIR(info.st_mode):
            for item in sorted(path.iterdir()):
                visit(item)
        elif stat.S_ISLNK(info.st_mode):
            digest.update(os.fsencode(os.readlink(path)) + b"\0")
        elif stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
            remaining -= info.st_size
            if remaining < 0:
                raise ValueError("PostgreSQL 缓存过大")
            with path.open("rb") as source:
                digest.update(hashlib.file_digest(source, "sha256").digest())
        else:
            raise ValueError("不支持的 PostgreSQL 缓存文件")

    visit(root)
    return digest.hexdigest()


def _installed(root: Path, package: _Package) -> bool:
    try:
        return _tree_digest(root) == package.tree
    except OSError, ValueError:
        return False


def _extract(data: bytes, package: _Package, root: Path) -> None:
    # 两个包的 bin 和 share 没有显式目录条目。所有模式固定，不依赖 umask。
    root.mkdir(mode=0o700)
    for name in ("bin", "share"):
        (root / name).mkdir(mode=0o700)
    remaining = 64 << 20
    seen: set[str] = set()

    def safe(member: tarfile.TarInfo, destination: str) -> tarfile.TarInfo:
        nonlocal remaining
        name = member.name
        remaining -= member.size
        if (
            (name.split("/", 1)[0] not in ("lib", "bin", "share"))
            or any(part in ("", ".", "..") for part in name.split("/"))
            # extractall 在最后恢复目录权限时会再次过滤目录。
            or (name in seen and not member.isdir())
            or len(seen) >= 1200
            or remaining < 0
            or member.size < 0
        ):
            raise ValueError("PostgreSQL 压缩包路径或大小异常")
        seen.add(name)
        # 仅允许 lib 下直指同目录普通库名的 SONAME 别名，无硬链接和设备。
        if member.issym():
            if (
                Path(name).parent != Path("lib")
                or not member.linkname.startswith("lib")
                or "/" in member.linkname
            ):
                raise ValueError("不安全的 PostgreSQL 库链接")
        elif not (member.isdir() or member.isreg()):
            raise ValueError("不支持的 PostgreSQL 压缩包条目")
        checked = tarfile.data_filter(member, destination)
        return checked.replace(
            mode=0o700 if member.isdir() or member.mode & 0o100 else 0o600
        )

    with ZipFile(BytesIO(data)) as jar:
        entry = jar.getinfo(package.payload)
        if entry.file_size > 16 << 20:
            raise ValueError("PostgreSQL 内层压缩包过大")
        with (
            jar.open(entry) as stream,
            tarfile.open(fileobj=stream, mode="r|xz") as txz,
        ):
            txz.extractall(root, filter=safe)


def _archive(path: Path, package: _Package) -> bytes | None:
    try:
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_size != package.size:
            return None
        with path.open("rb") as source:
            data = source.read(package.size + 1)
    except FileNotFoundError:
        return None
    if len(data) == package.size and hashlib.sha256(data).hexdigest() == package.sha256:
        return data
    return None


def _download(part: Path, package: _Package) -> bytes:
    script = Path(__file__).with_name("_pg_download.py")
    with part.open("xb") as output:
        subprocess.run(
            [sys.executable, "-IBS", script, package.url, str(package.size)],
            check=True,
            timeout=90,
            stdin=subprocess.DEVNULL,
            stdout=output,
        )
    data = _archive(part, package)
    if data is None:
        raise ValueError("PostgreSQL 下载长度或 SHA-256 校验失败")
    return data


def _prepare(folder: Path, package: _Package) -> Path:
    root = folder / f"{_VERSION}-{package.arch}"
    archive = folder / package.filename
    if _installed(root, package):
        return root / "bin"
    with TemporaryDirectory(dir=folder, prefix=".prepare-") as tmp:
        stage = Path(tmp)
        data = _archive(archive, package)
        if data is None:
            part = stage / "download"
            data = _download(part, package)
            part.replace(archive)
        prepared = stage / "install"
        _extract(data, package, prepared)
        if not _installed(prepared, package):
            raise ValueError("PostgreSQL 解包校验失败")
        if root.exists(follow_symlinks=False):
            root.rename(stage / "invalid")
        prepared.rename(root)
    return root / "bin"


def _check_directory(path: Path) -> None:
    info = path.lstat()
    if (
        not stat.S_ISDIR(info.st_mode)
        or info.st_uid != os.geteuid()
        or info.st_mode & 0o022
        or path.resolve() != path
    ):
        raise ValueError("需要 Tenon 模块专属缓存绝对目录")


def prepare_postgres(cache: Path) -> Path:
    """从 Tenon 模块缓存复用、重建或下载固定版本，返回其 bin 目录。"""
    arch = platform.machine()
    if sys.platform != "linux" or arch not in PACKAGES:
        raise RuntimeError("PostgreSQL 仅支持 Linux x86_64 / aarch64")
    _check_directory(cache)
    folder = cache / "postgresql"
    folder.mkdir(mode=0o700, exist_ok=True)
    _check_directory(folder)
    fd = os.open(folder, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        deadline = time.monotonic() + 105
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise TimeoutError("等待 PostgreSQL 预热锁超时") from None
                time.sleep(0.1)
        binary = _prepare(folder, PACKAGES[arch])
        if not all(
            os.access(binary / name, os.X_OK) for name in ("initdb", "postgres")
        ):
            raise PermissionError("PostgreSQL 模块缓存不允许执行程序")
        return binary
    finally:
        os.close(fd)


if __name__ == "__main__":
    prepare_postgres(Path(os.environ["TENON_MODULE_CACHE"]))
