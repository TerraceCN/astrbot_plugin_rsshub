"""Render one RSS entry (text + images + footer) into a single long image."""

from __future__ import annotations

import asyncio
import base64
import html
import io
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import urlparse

from PIL import Image, ImageOps

from ...domain.entities.content_types import is_generated_media_url
from ..utils import get_logger

if TYPE_CHECKING:
    from ..config import RenderSettings

logger = get_logger()


@dataclass(frozen=True)
class LongImageSettings:
    """Fallback settings when the caller does not pass RenderSettings."""

    always_render: bool = False
    include_images: bool = True
    text_threshold: int = 2000
    retry_times: int = 2


MAX_IMAGE_WIDTH = 720
MAX_EMBEDDED_IMAGES = 20
IMAGE_FETCH_CONCURRENCY = 4
RENDER_TIMEOUT_SECONDS = 90
RENDER_RETRY_DELAY_SECONDS = 1.0


@dataclass(frozen=True)
class LongImagePayload:
    """Content needed to compose one long image."""

    title: str = ""
    body: str = ""
    tags: str = ""
    link: str = ""
    source: str = ""
    images: tuple[str, ...] = ()


@dataclass(frozen=True)
class LongImageRenderResult:
    """Rendered image plus the media URLs embedded into it."""

    path: Path
    embedded_urls: tuple[str, ...] = ()


class LongImageRenderer:
    """Compose entry HTML and ask AstrBot's t2i renderer for a long image."""

    def __init__(
        self,
        html_renderer=None,
        settings: RenderSettings | None = None,
        *,
        proxy: str = "",
        media_timeout: int = 60,
        image_relay_base_url: str = "",
        media_relay_base_url: str = "",
        max_images: int = MAX_EMBEDDED_IMAGES,
    ) -> None:
        self._html_renderer = html_renderer
        self._settings = settings or LongImageSettings()
        self._proxy = str(proxy or "").strip()
        self._media_timeout = max(1, int(media_timeout or 60))
        self._image_relay_base_url = str(image_relay_base_url or "").strip()
        self._media_relay_base_url = str(media_relay_base_url or "").strip()
        self._max_images = max(0, int(max_images or 0))

    @property
    def settings(self) -> RenderSettings:
        return self._settings

    def should_render(self, payload: LongImagePayload) -> bool:
        """Return whether this entry should be rendered as a long image."""
        if self._html_renderer is None:
            return False
        if self._settings.always_render:
            return True
        # include_images 同时是「有图片时渲染」的总开关：只要条目有可嵌入的
        # 远程图片就触发长图，而不是只把它当作「是否把图片画进长图」。
        if self._settings.include_images and self._image_candidates(payload.images):
            return True
        threshold = max(0, int(self._settings.text_threshold or 0))
        if threshold <= 0:
            return False
        return len(payload.body or "") > threshold

    async def render(self, payload: LongImagePayload) -> LongImageRenderResult | None:
        """Render the payload, retrying t2i failures before giving up."""
        if self._html_renderer is None:
            return None
        retry_times = min(
            10, max(0, int(getattr(self._settings, "retry_times", 0) or 0))
        )
        attempts = retry_times + 1
        for attempt in range(1, attempts + 1):
            try:
                html_doc, embedded_urls = await self.build_html(payload)
                image_path = await asyncio.wait_for(
                    self._html_renderer.render_custom_template(
                        html_doc,
                        {},
                        return_url=False,
                        options={
                            "type": "jpeg",
                            "quality": 82,
                            "full_page": True,
                        },
                    ),
                    timeout=RENDER_TIMEOUT_SECONDS,
                )
                cleaned_path = str(image_path or "").strip()
                if not cleaned_path:
                    raise RuntimeError("t2i returned an empty image path")
                path = Path(cleaned_path)
                if not path.exists():
                    raise RuntimeError(f"t2i image file is missing: {cleaned_path}")
                return LongImageRenderResult(
                    path=path,
                    embedded_urls=embedded_urls,
                )
            except Exception as exc:
                logger.warning(
                    "long_image_render_failed: link=%s, attempt=%s/%s, "
                    "err_type=%s, err=%s",
                    payload.link,
                    attempt,
                    attempts,
                    type(exc).__name__,
                    exc,
                )
                if attempt >= attempts:
                    return None
                await asyncio.sleep(RENDER_RETRY_DELAY_SECONDS)
        return None

    async def build_html(
        self,
        payload: LongImagePayload,
    ) -> tuple[str, tuple[str, ...]]:
        """Build the t2i HTML and return the image URLs embedded into it."""
        embedded: dict[str, str] = {}
        if self._settings.include_images:
            embedded = await self._fetch_images(payload.images)
        return build_long_image_html(payload, embedded), tuple(embedded)

    async def _fetch_images(self, urls: tuple[str, ...]) -> dict[str, str]:
        candidates = self._image_candidates(urls)
        if not candidates:
            return {}
        semaphore = asyncio.Semaphore(IMAGE_FETCH_CONCURRENCY)

        async def fetch_one(url: str) -> tuple[str, str | None]:
            async with semaphore:
                return url, await self._fetch_image_data_uri(url)

        results = await asyncio.gather(*(fetch_one(url) for url in candidates))
        return {url: uri for url, uri in results if uri}

    def _image_candidates(self, urls: tuple[str, ...]) -> list[str]:
        candidates: list[str] = []
        seen: set[str] = set()
        for raw in urls or ():
            url = str(raw or "").strip()
            if not url or url in seen or is_generated_media_url(url):
                continue
            parsed = urlparse(url)
            if parsed.scheme not in {"http", "https"}:
                continue
            seen.add(url)
            candidates.append(url)
            if self._max_images and len(candidates) >= self._max_images:
                break
        return candidates

    async def _fetch_image_data_uri(self, url: str) -> str | None:
        try:
            from ..media.media_downloader import MediaDownloader

            path = await MediaDownloader().get_or_download(
                url=url,
                timeout_seconds=self._media_timeout,
                proxy=self._proxy,
                media_type="image",
                image_relay_base_url=self._image_relay_base_url,
                media_relay_base_url=self._media_relay_base_url,
            )
            return _image_path_to_data_uri(path)
        except Exception as exc:
            logger.debug(
                "long_image_image_embed_failed: url=%s, err_type=%s, err=%s",
                url,
                type(exc).__name__,
                exc,
            )
            return None


def build_long_image_html(
    payload: LongImagePayload,
    embedded_images: dict[str, str] | None = None,
) -> str:
    """Build the HTML document used by the t2i endpoint."""
    embedded_images = embedded_images or {}
    title = html.escape(str(payload.title or "").strip())
    body = html.escape(str(payload.body or "").strip())
    tags = html.escape(str(payload.tags or "").strip())
    link = str(payload.link or "").strip()
    source = html.escape(str(payload.source or "").strip())

    header_parts: list[str] = []
    if title:
        header_parts.append(f'<div class="title">{title}</div>')
    if source:
        header_parts.append(f'<div class="via">{source}</div>')

    body_parts: list[str] = []
    if body:
        body_parts.append(f'<div class="content">{body}</div>')
    if tags:
        body_parts.append(f'<div class="tags">{tags}</div>')

    image_parts: list[str] = []
    for raw_url, data_uri in embedded_images.items():
        image_parts.append(
            '<div class="image-wrap">'
            f'<img src="{html.escape(data_uri, quote=True)}" alt="RSS image">'
            "</div>"
        )

    qr_uri = _build_qr_data_uri(link)
    footer_parts: list[str] = []
    if qr_uri:
        footer_parts.append(
            '<div class="qr">'
            f'<img src="{qr_uri}" alt="QR code">'
            '<div class="qr-label">扫码查看原文</div>'
            "</div>"
        )
    footer_html = (
        f'<div class="footer">{"".join(footer_parts)}</div>' if footer_parts else ""
    )

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=800, initial-scale=1">
<style>
  * {{ box-sizing: border-box; }}
  html, body {{ margin: 0; padding: 0; background: #ffffff; }}
  body {{
    width: 800px;
    padding: 32px 34px 26px;
    color: #1f2328;
    font-family: "PingFang SC", "Microsoft YaHei", "WenQuanYi Zen Hei",
      "Noto Sans CJK SC", "Segoe UI", sans-serif;
    font-size: 19px;
    line-height: 1.75;
  }}
  .title {{
    font-size: 30px;
    line-height: 1.38;
    font-weight: 700;
    margin: 0 0 10px;
    word-break: break-word;
  }}
  .via {{
    font-size: 14px;
    line-height: 1.5;
    color: #8a8f98;
    margin: 0 0 22px;
    word-break: break-all;
  }}
  .content {{
    white-space: pre-wrap;
    word-break: break-word;
    overflow-wrap: anywhere;
  }}
  .tags {{
    margin-top: 14px;
    color: #0969da;
    font-size: 16px;
    word-break: break-word;
  }}
  .image-wrap {{
    margin-top: 20px;
    page-break-inside: avoid;
    break-inside: avoid;
  }}
  .image-wrap img {{
    display: block;
    max-width: 100%;
    height: auto;
    margin: 0 auto;
    border-radius: 10px;
  }}
  .footer {{
    margin-top: 30px;
    padding-top: 16px;
    border-top: 1px solid #e5e7eb;
    display: flex;
    align-items: flex-end;
    justify-content: flex-end;
    gap: 18px;
    page-break-inside: avoid;
    break-inside: avoid;
  }}
  .qr {{
    flex: 0 0 112px;
    width: 112px;
    text-align: center;
  }}
  .qr img {{
    display: block;
    width: 112px;
    height: 112px;
    margin: 0 auto;
  }}
  .qr-label {{
    margin-top: 4px;
    font-size: 11px;
    line-height: 1.3;
    color: #a0a4ab;
  }}
</style>
</head>
<body>
{"".join(header_parts)}
{"".join(body_parts)}
{"".join(image_parts)}
{footer_html}
</body>
</html>
"""


def _image_path_to_data_uri(path: Path) -> str:
    """Downscale one local image and encode it as a JPEG data URI."""
    with Image.open(path) as opened:
        opened.seek(0)
        image = ImageOps.exif_transpose(opened)
        if image.mode == "P" and "transparency" in image.info:
            image = image.convert("RGBA")
        if image.mode in {"RGBA", "LA"}:
            rgba = image.convert("RGBA")
            background = Image.new("RGB", rgba.size, (255, 255, 255))
            background.paste(rgba, mask=rgba.split()[-1])
            image = background
        elif image.mode not in {"RGB", "L"}:
            image = image.convert("RGB")
        width, height = image.size
        if width > MAX_IMAGE_WIDTH:
            new_height = max(1, int(height * MAX_IMAGE_WIDTH / width))
            image = image.resize((MAX_IMAGE_WIDTH, new_height), Image.LANCZOS)
        buffer = io.BytesIO()
        image.save(buffer, format="JPEG", quality=82, optimize=True)
    payload = base64.b64encode(buffer.getvalue()).decode("ascii")
    return f"data:image/jpeg;base64,{payload}"


def _build_qr_data_uri(text: str) -> str:
    """Build a QR-code data URI for the entry URL (empty when unavailable)."""
    value = str(text or "").strip()
    if not value:
        return ""
    try:
        import qrcode
    except Exception:  # pragma: no cover - dependency is vendored by AstrBot
        logger.debug("long_image_qr_skipped: qrcode module unavailable")
        return ""
    try:
        qr = qrcode.QRCode(
            error_correction=qrcode.constants.ERROR_CORRECT_M,
            box_size=8,
            border=2,
        )
        qr.add_data(value)
        qr.make(fit=True)
        image = qr.make_image(fill_color="#111111", back_color="#ffffff").convert("RGB")
        buffer = io.BytesIO()
        image.save(buffer, format="PNG")
    except Exception as exc:
        logger.debug(
            "long_image_qr_failed: err_type=%s, err=%s",
            type(exc).__name__,
            exc,
        )
        return ""
    payload = base64.b64encode(buffer.getvalue()).decode("ascii")
    return f"data:image/png;base64,{payload}"
