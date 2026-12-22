"""网页后台静态资源：读取 ``server/static``，按内容哈希命名并预压缩后常驻内存。

- ``index.html`` 每次向服务器校验（``no-cache`` + ETag），所以更新部署后刷新即是新版；
- 脚本、样式、图标走带哈希的地址并强缓存一年，平时打开页面不再重复下载；
- 文件之间用 ``{{static:相对路径}}`` 互相引用，载入时替换成带哈希的真实地址。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from functools import lru_cache
import gzip
import hashlib
from pathlib import Path
import re

STATIC_ROOT = Path(__file__).with_name("static")
URL_PREFIX = "/static/"
INDEX_NAME = "index.html"

_REF = re.compile(r"\{\{static:([A-Za-z0-9_\-./]+)\}\}")
_TEXT_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".svg": "image/svg+xml; charset=utf-8",
    ".webmanifest": "application/manifest+json; charset=utf-8",
}
_BINARY_TYPES = {".png": "image/png", ".woff2": "font/woff2"}


@dataclass(frozen=True)
class Asset:
    body: bytes
    gzipped: bytes
    content_type: str
    digest: str


@dataclass(frozen=True)
class StaticBundle:
    index: Asset
    files: dict[str, Asset] = field(default_factory=dict)


def load_bundle(root: Path = STATIC_ROOT) -> StaticBundle:
    """读取整个静态目录；引用了不存在的文件或循环引用时抛出 ``ValueError``。"""
    built: dict[str, Asset] = {}
    building: set[str] = set()

    def url_of(name: str) -> str:
        stem, _, ext = name.rpartition(".")
        return f"{URL_PREFIX}{stem}.{build(name).digest}.{ext}"

    def build(name: str) -> Asset:
        if name in built:
            return built[name]
        if name in building:
            raise ValueError(f"静态资源循环引用：{name}")
        path = (root / name).resolve()
        suffix = path.suffix.lower()
        if root.resolve() not in path.parents or not path.is_file():
            raise ValueError(f"静态资源不存在：{name}")
        building.add(name)
        body = path.read_bytes()
        if suffix in _TEXT_TYPES:
            content_type = _TEXT_TYPES[suffix]
            body = _REF.sub(lambda m: url_of(m.group(1)), body.decode("utf-8")).encode("utf-8")
            packed = gzip.compress(body, compresslevel=9, mtime=0)
        elif suffix in _BINARY_TYPES:
            content_type = _BINARY_TYPES[suffix]
            packed = b""
        else:
            raise ValueError(f"不支持的静态资源类型：{name}")
        building.discard(name)
        asset = Asset(
            body=body,
            gzipped=packed if packed and len(packed) < len(body) else b"",
            content_type=content_type,
            digest=hashlib.sha256(body).hexdigest()[:12],
        )
        built[name] = asset
        return asset

    index = build(INDEX_NAME)
    return StaticBundle(
        index=index,
        files={url_of(name): asset for name, asset in list(built.items()) if name != INDEX_NAME},
    )


@lru_cache(maxsize=1)
def get_bundle() -> StaticBundle:
    """进程内只读一次；部署更新会重启服务，因此不需要热加载。"""
    return load_bundle()
