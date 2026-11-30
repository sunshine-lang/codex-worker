"""Resolve Markdown image bytes without giving source documents access to the Worker filesystem."""

import base64
import http.client
import ipaddress
import re
import socket
import ssl
import time
from io import BytesIO
from hashlib import sha256
from urllib.parse import quote, unquote, urljoin, urlsplit

from PIL import Image, UnidentifiedImageError
from .common import JobError

MAX_IMAGE = 16 * 1024 * 1024
MAX_PIXELS = 32_000_000


def image_key(ref):
    if ref.lower().startswith(("http://", "https://", "//")):
        return ref
    return unquote(ref).replace("\\", "/").removeprefix("./")


class MissingImage(ValueError):
    pass


def public_address(host, port):
    infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    ips = [ipaddress.ip_address(i[4][0]) for i in infos]
    if not ips or any(
        not ip.is_global
        or ip.is_multicast
        or ip.is_reserved
        or (
            ip.version == 6
            and (
                ip not in ipaddress.ip_network("2000::/3") or ip.sixtofour or ip.teredo
            )
        )
        for ip in ips
    ):
        raise MissingImage("图片地址不属于可访问的公网地址")
    return str(ips[0])


def fetch_picture(url):
    deadline = time.monotonic() + 18
    for _ in range(5):
        if any(ord(c) < 32 for c in url) or "\\" in url:
            raise MissingImage("图片网址无效")
        loc = urlsplit(url)
        if (
            loc.scheme not in ("http", "https")
            or not loc.hostname
            or loc.username is not None
            or loc.password is not None
        ):
            raise MissingImage("需要可直接读取的 HTTP(S) 图片网址")
        host = loc.hostname.encode("idna").decode()
        port = loc.port or (443 if loc.scheme == "https" else 80)
        addr = public_address(host, port)
        timeout = min(6, deadline - time.monotonic())
        if timeout <= 0:
            raise MissingImage("获取图片超时")
        # Connect to the validated numeric peer; TLS still verifies the original hostname.
        conn = http.client.HTTPConnection(host, port, timeout=timeout)
        try:
            conn.sock = socket.create_connection((addr, port), timeout=timeout)
            if loc.scheme == "https":
                conn.sock = ssl.create_default_context().wrap_socket(
                    conn.sock, server_hostname=host
                )
            target = quote(loc.path or "/", safe="/%:@!$&'()*+,;=-._~")
            if loc.query:
                target += "?" + quote(loc.query, safe="/?%:@!$&'()*+,;=-._~")
            conn.request(
                "GET", target, headers={"Accept": "image/*", "Connection": "close"}
            )
            res = conn.getresponse()
            if res.status in (301, 302, 303, 307, 308) and res.getheader("Location"):
                url = urljoin(url, res.getheader("Location"))
                continue
            if res.status != 200:
                raise MissingImage(f"图片服务返回 HTTP {res.status}")
            data = bytearray()
            while len(data) <= MAX_IMAGE:
                if time.monotonic() > deadline:
                    raise MissingImage("获取图片超时")
                chunk = res.read1(min(65536, MAX_IMAGE + 1 - len(data)))
                if not chunk:
                    return bytes(data)
                data.extend(chunk)
            raise MissingImage("图片超过单图大小限制")
        finally:
            conn.close()
    raise MissingImage("图片网址重定向过多")


def image_bytes(ref, assets):
    if ref.lower().startswith("data:"):
        header, sep, payload = ref.partition(",")
        payload = "".join(unquote(payload).split())
        if (
            not sep
            or not re.fullmatch(r"data:image/[\w.+-]+;base64", header, re.I)
            or len(payload) > 4 * ((MAX_IMAGE + 2) // 3)
        ):
            raise MissingImage("内嵌图片格式或大小不支持")
        try:
            return base64.b64decode(payload, validate=True)
        except ValueError as exc:
            raise MissingImage("内嵌图片编码无效") from exc
    supplied = assets.get(image_key(ref))
    if supplied is not None:
        path, expected = supplied
        data = path.read_bytes()
        if sha256(data).hexdigest() != expected:
            raise JobError("INPUT_CHANGED", "随单图片与提交时的指纹不同。")
        return data
    if ref.lower().startswith(("http://", "https://", "//")):
        try:
            return fetch_picture("https:" + ref if ref.startswith("//") else ref)
        except MissingImage:
            raise
        except (ValueError, OSError, http.client.HTTPException) as exc:
            raise MissingImage("图片网址无法访问") from exc
    raise MissingImage("未随单提供对应的图片文件")


def validate_picture(data):
    if not data or len(data) > MAX_IMAGE:
        raise MissingImage("图片为空或超过单图大小限制")
    try:
        with Image.open(BytesIO(data)) as image:
            if image.format not in {"PNG", "JPEG", "WEBP", "GIF", "BMP", "TIFF", "ICO"}:
                raise MissingImage("该图片格式不支持读图")
            if (
                image.width * image.height > MAX_PIXELS
                or getattr(image, "n_frames", 1) != 1
            ):
                raise MissingImage("图片像素过多或包含多个画面")
            image.verify()
        with Image.open(BytesIO(data)) as image:
            image.load()
    except (
        UnidentifiedImageError,
        OSError,
        SyntaxError,
        Image.DecompressionBombError,
    ) as exc:
        raise MissingImage("图片损坏或格式无法识别") from exc
