"""MCP Apps extension (``io.modelcontextprotocol/ui``) for Geo-Insights.

Binds tools to interactive ``ui://`` HTML resources that supporting hosts render
in a sandboxed iframe. UI-bound tools still return their normal
``structuredContent``, so clients without MCP Apps support get the same
structured result and the model gets the text summary unchanged — the extension
is purely additive (SEP-2133 requires graceful degradation).

UI-bound tool handlers live here rather than in ``server.py`` because
``MCPServer.__init__`` snapshots an extension's tool bindings: a handler
registered after the server is constructed is silently dropped. Keeping each
handler next to the UI it renders also keeps the pairing obvious.

The UI bundles are dependency-free: hand-rolled inline SVG and DOM rather than a
CDN library. That keeps the CSP as tight as possible, removes a third-party script
that could fail inside the iframe, and avoids pinning an external version.

The one CSP exception: the readings map loads base-map tiles (images only) from
PDOK, the Dutch government's map service (``MAP_TILE_ORIGIN``). Nothing else is
fetched; the readings come from the tool result. The map is behind
``MCP_MAP_APP_ENABLED`` until it is decided to ship it.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Annotated

from mcp.server.apps import Apps, ResourceCsp
from mcp.server.mcpserver.context import Context
from mcp_types import ToolAnnotations
from pydantic import Field

from mcp_server import tools as tool_impls
from mcp_server.config import settings
from mcp_server.errors import classify_frost_error
from mcp_server.params import End, HistoryLimit, Lat, Lon, ParameterName, RadiusKm, Start
from mcp_server.schemas import HistoryResult
from mcp_server.tools import AGGREGATIONS, DEFAULT_HISTORY_STATIONS, MAX_HISTORY_STATIONS

logger = logging.getLogger(__name__)

# Like the parameters in params.py: the enum and limits are advertised in the schema and
# checked by the tool itself (tools.get_readings_history), which answers a bad value with
# the usual structured error rather than pydantic's text.
Aggregate = Annotated[str, Field(
    description="hourly: one mean per station per hour (the default, compact); raw: every observation",
    json_schema_extra={"enum": list(AGGREGATIONS)},
)]
MaxStations = Annotated[int, Field(
    description=f"How many of the nearest stations to return, 1 to {MAX_HISTORY_STATIONS}",
    examples=[3, 10], json_schema_extra={"minimum": 1, "maximum": MAX_HISTORY_STATIONS},
)]

_UI_DIR = Path(__file__).parent / "ui"

# ``ui://`` resource URIs. The scheme is mandated by the ext-apps spec; the host
# serves them as ``text/html;profile=mcp-app``.
HISTORY_CHART_URI = "ui://geo-insights/history-chart.html"
READINGS_MAP_URI = "ui://geo-insights/readings-map.html"

# PDOK BRT-Achtergrondkaart (Kadaster, CC BY 4.0): free, no key, covers the Netherlands.
MAP_TILE_ORIGIN = "https://service.pdok.nl"

# Shared annotations for every Geo-Insights tool: all are read-only queries
# against external data sources. Defined here (rather than in ``server.py``)
# because UI-bound tools are declared in this module and need it at decoration
# time; ``server.py`` imports it for the rest.
READ_ONLY_ANNOTATIONS = ToolAnnotations(
    read_only_hint=True,
    destructive_hint=False,
    idempotent_hint=True,
    open_world_hint=True,
)


def _load(filename: str) -> str:
    """Read a UI bundle from ``mcp_server/ui/``."""
    return (_UI_DIR / filename).read_text(encoding="utf-8")


apps = Apps()

apps.add_html_resource(
    HISTORY_CHART_URI,
    _load("history_chart.html"),
    name="history-chart",
    title="Readings History Chart",
    description=(
        "Interactive time-series chart of environmental readings per station, "
        "with a toggleable legend and hover readout."
    ),
    prefers_border=False,
)

if settings.map_app_enabled:
    apps.add_html_resource(
        READINGS_MAP_URI,
        _load("readings_map.html"),
        name="readings-map",
        title="Readings Map",
        description="Latest readings near a point on a map of the Netherlands, coloured by value.",
        # Base-map tiles are <img> loads: img-src only. No script, style or connect origin.
        csp=ResourceCsp(resource_domains=[MAP_TILE_ORIGIN]),
        prefers_border=False,
    )


@apps.tool(
    resource_uri=HISTORY_CHART_URI,
    title="Get Historical Readings",
    annotations=READ_ONLY_ANNOTATIONS,
)
async def get_readings_history(
    lat: Lat,
    lon: Lon,
    parameter: ParameterName,
    start: Start,
    end: End = None,
    radius_km: RadiusKm = 10.0,
    limit: HistoryLimit = 100,
    aggregate: Aggregate = "hourly",
    max_stations: MaxStations = DEFAULT_HISTORY_STATIONS,
    ctx: Context | None = None,
) -> HistoryResult:
    """Get the readings of one parameter near a point over a time range (at most 30 days).

    For trends and comparisons. Returns the nearest max_stations stations (default 5),
    each with distance_km and its readings in time order: by default hourly means
    (samples = observations averaged), or every observation with aggregate="raw".
    limit caps the readings per station. The answer stays under about 90 kB: when
    something is left out, truncated is true and truncation_note says what and how to
    narrow the request; the newest data is always kept. Values outside the physically
    possible range are left out and counted in withheld. A sensor that two sources publish
    is one station (the other copy in also_published_as); a station's notes say what to
    mention with its readings.

    Hosts that support MCP Apps show the result as an interactive chart; other clients
    get the same structured result.

    Premium tool: needs a premium account or an organization API key on API Pro.
    """
    # Imported at call time: ``server.py`` imports this module, so a top-level
    # import would be circular. Mirrors ``freshness.py``.
    from mcp_server.server import _get_client, _run

    return await _run(
        "get_readings_history", ctx,
        lambda: tool_impls.get_readings_history(_get_client(), lat, lon, parameter, start, end, radius_km, limit,
                                                aggregate, max_stations),
        classify_frost_error,
    )
