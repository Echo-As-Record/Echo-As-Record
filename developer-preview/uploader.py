"""Preview one frozen, synthetic conversation. No network unless --upload is given."""

import argparse
import getpass
import hashlib
import json
import re
import secrets
import sys
import warnings
from contextlib import closing
from datetime import datetime
from http.client import HTTPException, HTTPSConnection
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

SAMPLE = Path(__file__).resolve().parent / "fixtures/conversations/basic.json"
SAMPLE_SHA256 = "3b61add1862096d53e8f13f3b6666791d1f46b8abb1bc54f1f7f9541af9576c0"
SAMPLE_ID = "019b0000-0000-7a41-a9fc-74d128026141"
PREVIEW_DEVICE = "019b0000-0000-72f2-b900-0c92061ac183"
VERSION = "dev0-1"
API = f"/api/{VERSION}"
UUID7 = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}")


def _utc(value: object) -> datetime:
    if not isinstance(value, str) or not re.fullmatch(
        r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?Z", value
    ):
        raise ValueError("expected UTC RFC 3339 timestamp with Z")
    return datetime.fromisoformat(value)


def make_metadata(payload: bytes, raw_id: str, device_id: str, file_name: str) -> dict:
    """Build the 14 capture fields; hash the original bytes, never a JSON re-encoding."""
    if not UUID7.fullmatch(raw_id) or not UUID7.fullmatch(device_id):
        raise ValueError("expected lowercase UUIDv7 IDs")
    if (
        not file_name.strip()
        or file_name in (".", "..")
        or len(file_name) > 255
        or re.search(r"[/\\:\x00-\x1f\x7f-\x9f]", file_name)
    ):
        raise ValueError("expected a file name without a path")
    data = json.loads(payload.decode("utf-8"))
    if not isinstance(data, dict) or "timezone" not in data:
        raise ValueError("expected a conversation object with timezone")
    start, end, zone = data.get("started_at"), data.get("ended_at"), data["timezone"]
    if _utc(start) >= _utc(end):
        raise ValueError("expected a nonempty, closed conversation segment")
    # No timezone conversion needed; the demo also works without a system tzdb.
    if zone is not None and zone not in ("UTC", "Asia/Shanghai"):
        if not isinstance(zone, str) or not 1 <= len(zone) <= 255:
            raise ValueError("invalid timezone")
        try:
            ZoneInfo(zone)
        except ZoneInfoNotFoundError:
            raise ValueError("unknown timezone or missing IANA database") from None
    return {
        "id": raw_id,
        "type": "agent_conversation",
        "source_type": None,
        "source_id": None,
        "capture_device_id": device_id,
        "started_at": start,
        "ended_at": end,
        "timezone": zone,
        "file_name": file_name,
        "media_type": "application/json",
        "format": "demo.conversation.v1",
        "file_size_bytes": len(payload),
        "sha256": hashlib.sha256(payload).hexdigest(),
        "capture_note": None,
    }


def _multipart(metadata: dict, payload: bytes) -> tuple[str, bytes]:
    boundary = secrets.token_hex(24)
    body = (
        (
            f'--{boundary}\r\nContent-Disposition: form-data; name="metadata"\r\n'
            "Content-Type: text/plain; charset=utf-8\r\n\r\n"
            f"{json.dumps(metadata, ensure_ascii=False)}\r\n"
            f"--{boundary}\r\n"
            'Content-Disposition: form-data; name="file"; filename="basic.json"\r\n'
            "Content-Type: application/json\r\n\r\n"
        ).encode()
        + payload
        + f"\r\n--{boundary}--\r\n".encode()
    )
    return f"multipart/form-data; boundary={boundary}", body


class PreviewError(Exception):
    """Only local diagnostics, never server text, credentials or conversation content."""


def _request(
    conn: HTTPSConnection,
    method: str,
    path: str,
    *,
    token: str | None = None,
    content_type: str | None = None,
    body: bytes | None = None,
) -> dict:
    headers = {}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if content_type:
        headers["Content-Type"] = content_type
    # http.client neither follows redirects nor automatically replays requests.
    conn.request(method, path, body, headers)
    with conn.getresponse() as response:
        if response.status != 200 and not (method == "PUT" and response.status == 201):
            raise PreviewError(f"{method} {path}: HTTP {response.status}")
        limit = 1024 * 1024
        raw = response.read(limit + 1)
        if len(raw) > limit:
            raise PreviewError("响应过大")
        result = json.loads(raw.decode("utf-8"))
        if not isinstance(result, dict):
            raise PreviewError("响应不是 JSON 对象")
        return result


def _check(actual: object, expected: dict, label: str) -> None:
    # Ignore future extensions, but never treat missing as null or true as user 1.
    if not isinstance(actual, dict) or any(
        key not in actual or type(actual[key]) is not type(value) or actual[key] != value
        for key, value in expected.items()
    ):
        raise PreviewError(f"{label}核对失败")


def _upload(args: argparse.Namespace, metadata: dict, payload: bytes) -> None:
    if metadata["sha256"] != SAMPLE_SHA256:
        raise PreviewError("合成样例已变化，拒绝上传")
    url = urlsplit(args.upload)
    if (
        url.scheme != "https"
        or not url.hostname
        or url.port == 0
        or url.path not in ("", "/")
        or re.search(r"[\s\x00-\x1f\x7f@?#\\%]", args.upload)
    ):
        raise PreviewError("仅接受不含凭据、路径和参数的 HTTPS 来源")
    if (
        not UUID7.fullmatch(args.instance_id)
        or args.user_id < 1
        or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{2,31}", args.username)
    ):
        raise PreviewError("请核对授权测试实例和账号参数")
    with closing(HTTPSConnection(url.hostname, url.port, timeout=15)) as conn:
        info = _request(conn, "GET", "/info")
        _check(info, {"instance_id": args.instance_id, "mode": "normal"}, "实例或模式")
        versions = info.get("api_versions")
        if (
            not isinstance(versions, list)
            or VERSION not in versions
            or not isinstance(info.get("server_version"), str)
        ):
            raise PreviewError("无法确认 dev0-1 支持")
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)  # Refuse echoed input.
            password = getpass.getpass("授权测试账号密码: ")
        credentials = {"username": args.username, "password": password, "device_id": args.device_id}
        login = _request(
            conn,
            "POST",
            f"{API}/auth/login",
            content_type="application/json",
            body=json.dumps(credentials).encode(),
        )
        account = {"id": args.user_id, "username": args.username.lower()}
        _check(login.get("user"), account, "登录身份")
        _utc(login.get("expires_at"))
        token = login.get("access_token")
        if not isinstance(token, str) or not re.fullmatch(r"[!-~]+", token):
            raise PreviewError("无有效令牌")
        _check(_request(conn, "GET", f"{API}/users/me", token=token), account, "当前账号")

        path = f"{API}/raw-data/{metadata['id']}"
        media, body = _multipart(metadata, payload)
        receipt = _request(conn, "PUT", path, token=token, content_type=media, body=body)
        _check(receipt, {k: metadata[k] for k in ("id", "file_size_bytes", "sha256")}, "回执")
        _utc(receipt.get("uploaded_at"))
        expected = dict(metadata, user_id=args.user_id, uploaded_at=receipt["uploaded_at"])
        for field in ("started_at", "ended_at"):
            expected[field] = (
                _utc(metadata[field]).isoformat(timespec="microseconds").replace("+00:00", "Z")
            )
        _check(_request(conn, "GET", path, token=token), expected, "原始数据详情")


class _Parser(argparse.ArgumentParser):
    def error(self, message: str):
        # argparse's default diagnostic can echo an accidentally supplied secret.
        self.exit(2, "参数有误，请查看 --help；不要在命令行传密码或令牌。\n")


def main(argv: list[str] | None = None) -> int:
    parser = _Parser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--upload", metavar="HTTPS_ORIGIN", help="仅上传固定合成样例到授权测试实例")
    parser.add_argument("--instance-id")
    parser.add_argument("--user-id", type=int)
    parser.add_argument("--username")
    parser.add_argument("--device-id", help="本次演示安装的持久 UUIDv7")
    args = parser.parse_args(argv)
    target = (args.instance_id, args.user_id, args.username)
    if args.upload is not None:
        if None in target or args.device_id is None:
            parser.error("incomplete upload target")
    elif any(v is not None for v in target):
        parser.error("missing --upload")
    try:
        payload = SAMPLE.read_bytes()
        device_id = PREVIEW_DEVICE if args.device_id is None else args.device_id
        metadata = make_metadata(payload, SAMPLE_ID, device_id, SAMPLE.name)
        if args.upload is None:
            print("离线预演，未上传：")
            print(json.dumps(metadata, ensure_ascii=False, indent=2))
        else:
            _upload(args, metadata, payload)
            print("已核对上传回执和原始数据详情。")
        return 0
    except PreviewError as exc:
        print(exc, file=sys.stderr)
    except (OSError, HTTPException, ValueError, EOFError, getpass.GetPassWarning, RecursionError):
        print("样例、参数、终端或 HTTPS 响应异常。", file=sys.stderr)
    if args.upload is not None:
        print("未确认上传；不要换账号、换 ID 或盲目重试。", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
