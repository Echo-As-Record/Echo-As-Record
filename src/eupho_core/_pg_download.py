"""由 pg_tools 限时运行的单次下载；隔离可能阻塞的 DNS、代理握手和慢速响应。"""

import sys
from http.client import HTTPResponse
from typing import cast
from urllib.request import HTTPRedirectHandler, build_opener


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args: object, **kwargs: object) -> None:
        return None


def download(url: str, size: int) -> bytes:
    opener = build_opener(_NoRedirect)
    with cast(HTTPResponse, opener.open(url, timeout=15)) as response:
        if response.status != 200 or response.getheader("Content-Length") != str(size):
            raise ValueError("PostgreSQL 下载响应或长度不符")
        data = response.read(size + 1)
        if len(data) != size:
            raise ValueError("PostgreSQL 下载不完整")
        return data


if __name__ == "__main__":
    sys.stdout.buffer.write(download(sys.argv[1], int(sys.argv[2])))
