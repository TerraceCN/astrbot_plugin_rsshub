"""Tests for RSS long-image rendering."""

from __future__ import annotations

import io
from pathlib import Path

import pytest
from astrbot_plugin_rsshub.src.infrastructure.config import RenderSettings
from astrbot_plugin_rsshub.src.infrastructure.rendering.long_image_renderer import (
    LongImagePayload,
    LongImageRenderer,
    _image_path_to_data_uri,
    build_long_image_html,
)
from PIL import Image


class FakeHtmlRenderer:
    def __init__(
        self,
        path: Path | None = None,
        error: Exception | None = None,
        *,
        fail_attempts: int = 0,
    ):
        self.path = path
        self.error = error
        self.fail_attempts = fail_attempts
        self.template = ""
        self.options = None
        self.calls = 0

    async def render_custom_template(
        self, tmpl_str, tmpl_data, return_url=False, options=None, endpoint=None
    ):
        self.calls += 1
        self.template = tmpl_str
        self.options = options
        if self.error is not None and (
            self.fail_attempts <= 0 or self.calls <= self.fail_attempts
        ):
            raise self.error
        return str(self.path or "")


def _payload(**overrides) -> LongImagePayload:
    values = {
        "title": "RSS 标题",
        "body": "正文内容",
        "tags": "#标签",
        "link": "https://example.com/post",
        "source": "示例来源",
        "images": ("https://example.com/a.png",),
    }
    values.update(overrides)
    return LongImagePayload(**values)


def test_should_render_when_always_enabled():
    renderer = LongImageRenderer(
        html_renderer=object(), settings=RenderSettings(always_render=True)
    )
    assert renderer.should_render(_payload(body="")) is True


def test_should_render_when_body_exceeds_threshold():
    renderer = LongImageRenderer(
        html_renderer=object(),
        settings=RenderSettings(always_render=False, text_threshold=10),
    )
    assert renderer.should_render(_payload(body="0123456789", images=())) is False
    assert renderer.should_render(_payload(body="01234567890", images=())) is True


def test_should_render_disabled_when_threshold_zero_and_not_always():
    renderer = LongImageRenderer(
        html_renderer=object(),
        settings=RenderSettings(always_render=False, text_threshold=0),
    )
    assert renderer.should_render(_payload(body="x" * 5000, images=())) is False


def test_should_render_when_entry_has_images():
    renderer = LongImageRenderer(
        html_renderer=object(),
        settings=RenderSettings(
            always_render=False,
            include_images=True,
            text_threshold=2000,
        ),
    )
    payload = _payload(body="短文本", images=("https://example.com/a.png",))
    assert renderer.should_render(payload) is True


def test_should_not_trigger_on_images_when_include_images_disabled():
    renderer = LongImageRenderer(
        html_renderer=object(),
        settings=RenderSettings(
            always_render=False,
            include_images=False,
            text_threshold=2000,
        ),
    )
    payload = _payload(body="短文本", images=("https://example.com/a.png",))
    assert renderer.should_render(payload) is False


def test_should_not_trigger_on_generated_images_only():
    renderer = LongImageRenderer(
        html_renderer=object(),
        settings=RenderSettings(
            always_render=False,
            include_images=True,
            text_threshold=2000,
        ),
    )
    payload = _payload(
        body="短文本",
        images=("rsshub-generated://table/" + "a" * 64,),
    )
    assert renderer.should_render(payload) is False


def test_should_render_requires_html_renderer():
    renderer = LongImageRenderer(
        html_renderer=None, settings=RenderSettings(always_render=True)
    )
    assert renderer.should_render(_payload()) is False


def test_html_orders_header_body_images_and_footer():
    html = build_long_image_html(
        _payload(),
        {"https://example.com/a.png": "data:image/jpeg;base64,AAAA"},
    )

    title_at = html.index("RSS 标题")
    source_at = html.index("示例来源")
    body_at = html.index("正文内容")
    image_at = html.index("data:image/jpeg;base64,AAAA")
    footer_at = html.index('class="footer"')
    qr_at = html.index("data:image/png;base64,")

    assert title_at < source_at < body_at < image_at < footer_at < qr_at
    assert "https://example.com/post" not in html.split("data:image/png;base64,")[0]
    assert "扫码查看原文" in html


def test_html_escapes_untrusted_text():
    html = build_long_image_html(
        _payload(
            title="<b>标题</b>",
            body="<script>alert(1)</script>",
            source="<b>来源</b> & y",
        )
    )
    assert "<script>alert(1)</script>" not in html
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html
    assert "<b>标题</b>" not in html
    assert "&lt;b&gt;标题&lt;/b&gt;" in html
    assert "&lt;b&gt;来源&lt;/b&gt; &amp; y" in html


def test_html_omits_qr_without_link():
    html = build_long_image_html(_payload(link="", source="来源"))
    assert "data:image/png;base64," not in html
    assert "扫码查看原文" not in html
    assert "来源" in html
    assert "footer-text" not in html


def test_image_candidates_skip_generated_and_non_http():
    renderer = LongImageRenderer(html_renderer=object())
    candidates = renderer._image_candidates(
        (
            "https://example.com/a.png",
            "rsshub-generated://table/" + "a" * 64,
            "file:///tmp/a.png",
            "https://example.com/a.png",
            "//example.com/b.png",
        )
    )
    assert candidates == ["https://example.com/a.png"]


@pytest.mark.asyncio
async def test_render_returns_none_when_t2i_raises(tmp_path):
    fake = FakeHtmlRenderer(error=RuntimeError("boom"))
    renderer = LongImageRenderer(
        html_renderer=fake,
        settings=RenderSettings(
            always_render=True, include_images=False, retry_times=0
        ),
    )
    assert await renderer.render(_payload()) is None
    assert fake.calls == 1


@pytest.mark.asyncio
async def test_render_retries_until_success(tmp_path, monkeypatch):
    import astrbot_plugin_rsshub.src.infrastructure.rendering.long_image_renderer as mod

    monkeypatch.setattr(mod, "RENDER_RETRY_DELAY_SECONDS", 0)
    image_path = tmp_path / "long.jpg"
    image_path.write_bytes(b"fake-jpeg")
    fake = FakeHtmlRenderer(
        path=image_path,
        error=RuntimeError("transient"),
        fail_attempts=1,
    )
    renderer = LongImageRenderer(
        html_renderer=fake,
        settings=RenderSettings(
            always_render=True, include_images=False, retry_times=1
        ),
    )

    result = await renderer.render(_payload())

    assert result is not None
    assert result.path == image_path
    assert fake.calls == 2


@pytest.mark.asyncio
async def test_render_retries_are_exhausted(tmp_path, monkeypatch):
    import astrbot_plugin_rsshub.src.infrastructure.rendering.long_image_renderer as mod

    monkeypatch.setattr(mod, "RENDER_RETRY_DELAY_SECONDS", 0)
    fake = FakeHtmlRenderer(error=RuntimeError("boom"))
    renderer = LongImageRenderer(
        html_renderer=fake,
        settings=RenderSettings(
            always_render=True, include_images=False, retry_times=2
        ),
    )

    assert await renderer.render(_payload()) is None
    assert fake.calls == 3


@pytest.mark.asyncio
async def test_render_returns_path_and_uses_quality_options(tmp_path):
    image_path = tmp_path / "long.jpg"
    image_path.write_bytes(b"fake-jpeg")
    fake = FakeHtmlRenderer(path=image_path)
    renderer = LongImageRenderer(
        html_renderer=fake,
        settings=RenderSettings(always_render=True, include_images=False),
    )

    result = await renderer.render(_payload())

    assert result is not None
    assert result.path == image_path
    assert result.embedded_urls == ()
    assert fake.options == {"type": "jpeg", "quality": 82, "full_page": True}
    assert "RSS 标题" in fake.template


def test_image_path_to_data_uri_downscales_wide_images(tmp_path):
    source = tmp_path / "wide.png"
    Image.new("RGB", (1440, 720), (255, 0, 0)).save(source)

    data_uri = _image_path_to_data_uri(source)

    assert data_uri.startswith("data:image/jpeg;base64,")
    import base64

    raw = base64.b64decode(data_uri.split(",", 1)[1])
    with Image.open(io.BytesIO(raw)) as image:
        assert image.size == (720, 360)
