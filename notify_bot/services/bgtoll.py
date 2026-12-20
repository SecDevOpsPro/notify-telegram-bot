"""
Async client for the Bulgarian e-Vignette check API (bgtoll.bg).

Endpoint: GET https://check.bgtoll.bg/check/vignette/plate/{country}/{plate}

⚠️  Cloudflare notice
The bgtoll.bg site is behind Cloudflare.  Requests from a server IP may receive
a 403 / Cloudflare challenge response.  The :class:`CloudflareBlockedError`
exception is raised in that case so callers can present a user-friendly message.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Any

import httpx

from notify_bot.dates import format_date, parse_datetime
from notify_bot.errors import ServiceError
from notify_bot.i18n import _
from notify_bot.metrics import track_service
from notify_bot.services.parsing import codes_of, parse_code, parse_emission_classes

logger = logging.getLogger(__name__)

_BASE_URL = "https://check.bgtoll.bg/check/vignette/plate"

_HEADERS = {
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en,es;q=0.9",
    "Cache-Control": "no-cache",
    "Connection": "keep-alive",
    "DNT": "1",
    "Pragma": "no-cache",
    "Referer": "https://check.bgtoll.bg/",
    "Sec-Fetch-Dest": "empty",
    "Sec-Fetch-Mode": "cors",
    "Sec-Fetch-Site": "same-origin",
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/147.0.0.0 Safari/537.36"
    ),
    "sec-ch-ua": '"Not:A-Brand";v="99", "Google Chrome";v="147", "Chromium";v="147"',
    "sec-ch-ua-mobile": "?0",
    "sec-ch-ua-platform": '"Linux"',
}


# ── Exceptions ────────────────────────────────────────────────────────────────


class BgtollError(ServiceError):
    """Base exception for bgtoll.bg API errors."""


class CloudflareBlockedError(BgtollError):
    """
    Raised when Cloudflare returns a 403 / 503 challenge.

    The bot cannot solve a Cloudflare JS challenge.  The /vignette command
    catches this and advises the user accordingly.
    """


def _coerce_bool(value: object) -> bool | None:
    """Best-effort conversion for API booleans that may arrive as strings."""
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        normalized = value.strip().lower()
        if not normalized:
            return None
        if normalized in {"1", "true", "yes", "y", "on", "active", "valid"}:
            return True
        if normalized in {"0", "false", "no", "n", "off", "inactive", "invalid"}:
            return False
    return bool(value)


# ── Codes ─────────────────────────────────────────────────────────────────────


class VignetteType(StrEnum):
    """The vignette API's ``vignetteType`` codes."""

    ANNUAL = "Annual"


_VIGNETTE_TYPES = codes_of(VignetteType)


# ── Data class ────────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class VignetteInfo:
    """
    Vignette data returned by the API.

    All fields are optional because the shape of the response may vary and
    some may be absent when no valid vignette exists.
    """

    plate: str
    country: str
    found: bool = False

    # Fields populated when a vignette exists
    vignette_series: str | None = None
    validity_date_from: str | None = None
    validity_date_to: str | None = None
    vignette_type: VignetteType | str | None = None  # a str is a value the bot doesn't know yet
    emission_classes: tuple[int | str, ...] | None = None  # Euro numbers; unknown ones raw
    vehicle_type: str | None = None
    status: str | None = None
    status_boolean: bool | None = None

    # Raw payload for forward-compatibility
    raw: dict[str, Any] = field(default_factory=dict, compare=False, repr=False)

    @property
    def is_valid(self) -> bool:
        """True if the vignette is active.  Prefers the unambiguous statusBoolean field."""
        if not self.found:
            return False
        if self.status_boolean is not None:
            return self.status_boolean
        s = (self.status or "").upper()
        return s in {"VALID", "ACTIVE", "OK"}


# ── Parser ────────────────────────────────────────────────────────────────────


def _format_validity_date(value: str) -> str:
    """Drop a redundant midnight time and mark an end-of-day time as inclusive.

    "07.06.2026 00:00:00" -> "07.06.2026"
    "06.06.2027 23:59:59" -> "06.06.2027 (Including)"
    ISO timestamps are normalized to ``dd.mm.yyyy`` the same way. Any other
    value (unparseable, or an unexpected time of day) passes through.
    """
    parsed = parse_datetime(value)
    if parsed is None:
        return value
    clock = (parsed.hour, parsed.minute, parsed.second)
    if clock == (0, 0, 0):
        return format_date(parsed)
    if clock == (23, 59, 59):
        return _("{date} (Including)").format(date=format_date(parsed))
    return value


def format_validity_period(valid_from: str | None, valid_to: str | None) -> list[str]:
    """Render a vignette/sticker/policy validity period as labeled message lines.

    If ``valid_from`` is already in the past, the period is underway, so its
    exact start time no longer matters — it's shown as a bare date on a
    "Started" line, with "Ends" on its own line using the usual end-date
    formatting. Otherwise (not started yet, or the date couldn't be parsed)
    a single "Validity starting: from until to" line is returned instead.
    """
    if not valid_from:
        return []

    start_dt = parse_datetime(valid_from)
    if start_dt is not None and start_dt <= datetime.now():
        lines = [_("📅 Started: {date}").format(date=format_date(start_dt))]
        if valid_to:
            lines.append(_("📅 Ends: {date}").format(date=_format_validity_date(valid_to)))
        return lines

    start = _format_validity_date(valid_from)
    if valid_to:
        end = _format_validity_date(valid_to)
        return [_("📅 Validity starting: {start} until {end}").format(start=start, end=end)]
    return [_("📅 Validity starting: {start}").format(start=start)]


def _parse(plate: str, country: str, data: dict[str, Any]) -> VignetteInfo:
    """
    Parse the bgtoll.bg API response into a :class:`VignetteInfo`.

    The parser is intentionally lenient — it tries several known field names
    (the API has changed its shape in the past) and falls back to ``None``
    for missing keys.
    """
    # The payload may be nested under a "vignette" key or returned flat.
    # An explicit null/None value under "vignette" means "no vignette found".
    if "vignette" in data and data["vignette"] is None:
        return VignetteInfo(plate=plate, country=country, found=False, raw=data)

    payload: dict[str, Any] = data.get("vignette") or data.get("vignetteData") or data

    if not payload:
        return VignetteInfo(plate=plate, country=country, found=False, raw=data)

    def _get(*keys: str) -> str | None:
        for k in keys:
            v = payload.get(k)
            if v is not None:
                return str(v)
        return None

    # Prefer the pre-formatted date strings for display; fall back to ISO dates
    status_bool_raw = payload.get("statusBoolean")

    return VignetteInfo(
        plate=plate,
        country=country,
        found=True,
        vignette_series=_get("vignetteNumber", "vignetteSeries", "series", "id"),
        validity_date_from=_get(
            "validityDateFromFormated",
            "validityDateFrom",
            "validFrom",
            "from",
            "startDate",
            "dateFrom",
        ),
        validity_date_to=_get(
            "validityDateToFormated", "validityDateTo", "validTo", "to", "endDate", "dateTo"
        ),
        vignette_type=parse_code(_get("vignetteType", "type", "category"), _VIGNETTE_TYPES),
        emission_classes=parse_emission_classes(
            _get("emissionsClass", "emissionClass", "emission", "euroClass")
        ),
        vehicle_type=_get("vehicleType", "vehicleTypeCode", "vehicle", "vehicleCategory"),
        status=_get("status", "vignetteStatus", "state"),
        status_boolean=_coerce_bool(status_bool_raw),
        raw=data,
    )


# ── Public API ────────────────────────────────────────────────────────────────


@track_service("bgtoll")
async def check_vignette(
    plate: str,
    country: str = "BG",
) -> VignetteInfo:
    """
    Check whether a vehicle has a valid e-vignette.

    Args:
        plate:    Vehicle registration plate (e.g. ``AA1234BB``).
        country:  ISO-3166-1 alpha-2 country code for the plate (default ``BG``).

    Returns:
        :class:`VignetteInfo` describing the vignette state.

    Raises:
        :class:`CloudflareBlockedError`: when Cloudflare intercepts the request.
        :class:`BgtollError`:            on any other HTTP or connection error.
    """
    plate = plate.upper()
    country = country.upper()
    url = f"{_BASE_URL}/{country}/{plate}"
    logger.debug("Vignette check: GET %s", url)

    try:
        async with httpx.AsyncClient(
            timeout=20.0,
            follow_redirects=True,
            trust_env=True,  # respects HTTP_PROXY / HTTPS_PROXY env vars
        ) as client:
            resp = await client.get(url, headers=_HEADERS)
    except httpx.HTTPError as exc:
        raise BgtollError(f"Connection error: {exc}") from exc

    if resp.status_code in (403, 503):
        raise CloudflareBlockedError(
            "Cloudflare blocked the request (status %d). "
            "The bgtoll.bg site requires a browser session to pass the bot-detection challenge."
            % resp.status_code,
            response=resp,
        )

    if resp.status_code == 404:
        # 404 typically means "no vignette found for this plate"
        return VignetteInfo(plate=plate, country=country, found=False, raw={})

    try:
        resp.raise_for_status()
    except httpx.HTTPStatusError as exc:
        raise BgtollError(f"API returned HTTP {resp.status_code}") from exc

    try:
        data = resp.json()
    except Exception as exc:
        raise BgtollError("API returned non-JSON response", response=resp) from exc

    return _parse(plate, country, data)
