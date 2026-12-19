"""Tests for the QuickChart client (notify_bot/services/quickchart.py)."""

from __future__ import annotations

import json
from unittest.mock import patch

import httpx
import pytest

from notify_bot.services import quickchart
from notify_bot.services.quickchart import QuickChartError, render_chart

_REAL_CLIENT = httpx.AsyncClient


def _client_returning(handler):
    def factory(**kwargs):
        return _REAL_CLIENT(transport=httpx.MockTransport(handler), **kwargs)

    return patch.object(quickchart.httpx, "AsyncClient", side_effect=factory)


async def test_render_chart_posts_config_and_returns_png():
    seen: list[httpx.Request] = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200, content=b"\x89PNG", headers={"content-type": "image/png"})

    with patch.object(quickchart.config, "QUICKCHART_URL", "http://quickchart:3400"):
        with _client_returning(handler):
            png = await render_chart({"type": "line"}, width=600, height=300)

    assert png == b"\x89PNG"
    assert str(seen[0].url) == "http://quickchart:3400/chart"
    body = json.loads(seen[0].content)
    assert body["chart"] == {"type": "line"}
    assert (body["width"], body["height"], body["format"]) == (600, 300, "png")


async def test_render_chart_rejects_non_image():
    response = httpx.Response(200, json={"error": "bad"})
    with _client_returning(lambda request: response):
        with pytest.raises(QuickChartError):
            await render_chart({})


async def test_render_chart_http_error_keeps_response():
    with _client_returning(lambda request: httpx.Response(500, text="boom")):
        with pytest.raises(QuickChartError) as info:
            await render_chart({})
    assert info.value.response is not None
