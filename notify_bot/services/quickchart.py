"""
Async client for QuickChart (https://quickchart.io), which renders Chart.js configs to PNG.

Only chart data is sent (public exchange rates and labels), never user data.
``config.QUICKCHART_URL`` can point at a self-hosted instance instead.
"""

from __future__ import annotations

from typing import Any

import httpx

from notify_bot import config
from notify_bot.errors import ServiceError
from notify_bot.metrics import track_service


class QuickChartError(ServiceError):
    """QuickChart failed or returned something other than an image."""


@track_service("quickchart")
async def render_chart(chart: dict[str, Any], *, width: int = 800, height: int = 400) -> bytes:
    """
    Render a Chart.js (v2) *chart* config to PNG bytes.

    Raises:
        QuickChartError: on connection errors, non-2xx responses or a non-image body.
    """
    payload = {
        "chart": chart,
        "width": width,
        "height": height,
        "backgroundColor": "white",
        "format": "png",
    }
    try:
        async with httpx.AsyncClient(timeout=20.0) as client:
            resp = await client.post(f"{config.QUICKCHART_URL}/chart", json=payload)
    except httpx.HTTPError as exc:
        raise QuickChartError(f"QuickChart connection error: {exc}") from exc
    if resp.status_code != 200:
        raise QuickChartError(f"QuickChart returned HTTP {resp.status_code}", response=resp)
    if not resp.headers.get("content-type", "").startswith("image/"):
        raise QuickChartError("QuickChart did not return an image", response=resp)
    return resp.content
