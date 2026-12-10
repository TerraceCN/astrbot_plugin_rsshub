"""测试当前 HTML 解析服务."""

from __future__ import annotations

import pytest
from astrbot_plugin_rsshub.src.application.services.html_parser import HTMLParser
from astrbot_plugin_rsshub.src.domain.entities.content_types import (
    ImageContent,
    LinkContent,
    TextContent,
)


class TestHTMLParser:
    """测试 HTMLParser 类."""

    @pytest.mark.asyncio
    async def test_parse_removes_script_and_style_text(self):
        html = (
            '<p>Hello</p><script>alert("xss")</script><style>.x{}</style><p>World</p>'
        )
        parser = HTMLParser(html)

        await parser.parse()
        text = parser.get_plain_text()

        assert "alert" not in text
        assert ".x" not in text
        assert "Hello" in text
        assert "World" in text

    @pytest.mark.asyncio
    async def test_parse_text_and_basic_formatting(self):
        html = "<p>Paragraph</p><b>Bold</b><i>Italic</i>"

        result = await HTMLParser(html).parse()

        texts = [
            node.text
            for node in result.html_tree.children
            if isinstance(node, TextContent)
        ]
        assert any("Paragraph" in text for text in texts)
        assert "**Bold**" in texts
        assert "*Italic*" in texts

    @pytest.mark.asyncio
    async def test_parse_extracts_links(self):
        html = '<a href="https://example.com">Click here</a>'

        result = await HTMLParser(html).parse()

        assert result.links == ["https://example.com"]
        assert any(
            isinstance(node, LinkContent) and node.text == "Click here"
            for node in result.html_tree.children
        )

    @pytest.mark.asyncio
    async def test_parse_resolves_relative_image_urls(self):
        html = '<img src="/image.png" alt="Image">'

        result = await HTMLParser(html, feed_link="https://example.com/feed").parse()

        assert len(result.media) == 1
        assert isinstance(result.media[0], ImageContent)
        assert result.media[0].url == "https://example.com/image.png"

    @pytest.mark.asyncio
    async def test_parse_extracts_images_wrapped_in_anchor(self):
        html = (
            '<p>商品展示</p>'
            '<a href="https://shop.example/item">'
            '<img src="/a.jpg" alt="a" width="400"></a>'
            '<a href="https://shop.example/item">'
            '<img src="/b.jpg" alt="a" width="400"></a>'
        )

        result = await HTMLParser(html, feed_link="https://example.com/feed").parse()

        assert [item.url for item in result.media] == [
            "https://example.com/a.jpg",
            "https://example.com/b.jpg",
        ]
        plain = result.html_tree.get_plain()
        assert "shop.example/item" not in plain
        assert plain.strip() == "商品展示"

    @pytest.mark.asyncio
    async def test_parse_keeps_image_with_short_ascii_alt(self):
        result = await HTMLParser(
            '<img src="/a.jpg" alt="a">',
            feed_link="https://example.com/feed",
        ).parse()

        assert len(result.media) == 1
        assert result.media[0].url == "https://example.com/a.jpg"
        assert "a" not in result.html_tree.get_plain()

    @pytest.mark.asyncio
    async def test_parse_short_symbol_alt_stays_text(self):
        result = await HTMLParser(
            '<img src="/emoji.png" alt="😀">',
            feed_link="https://example.com/feed",
        ).parse()

        assert result.media == []
        assert "😀" in result.html_tree.get_plain()
