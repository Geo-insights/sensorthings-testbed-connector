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

The UI bundles are dependency-free: hand-rolled inline SVG rather than a CDN
charting library. That keeps the default deny-all CSP intact (no
``csp.resource_domains`` needed), removes a third-party load that could fail
inside the iframe, and avoids pinning an external version.
"""

from __future__ import annotations

import logging
from pathlib import Path

from mcp.server.apps import Apps
from mcp.server.mcpserver.context import Context
from mcp_types import ToolAnnotations

from mcp_server import tools as tool_impls
from mcp_server.errors import classify_frost_error
from mcp_server.params import End, HistoryLimit, Lat, Lon, ParameterName, RadiusKm, Start
from mcp_server.schemas import HistoryResult

logger = logging.getLogger(__name__)

_UI_DIR = Path(__file__).parent / "ui"

# ``ui://`` resource URIs. The scheme is mandated by the ext-apps spec; the host
# serves them as ``text/html;profile=mcp-app``.
HISTORY_CHART_URI = "ui://geo-insights/history-chart.html"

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
    ctx: Context | None = None,
) -> HistoryResult:
    """Get the readings of one parameter near a point over a time range (at most 30 days).

    For trends and comparisons: unlike get_latest_readings, it returns every observation
    in the window. Returns up to 100 stations, nearest first, each with distance_km and
    its readings in time order, plus the parameter's unit and the time range covered.

    Hosts that support MCP Apps show the result as an interactive chart; other clients
    get the same structured result.

    Premium tool: needs a premium account or an organization API key on API Pro.
    """
    # Imported at call time: ``server.py`` imports this module, so a top-level
    # import would be circular. Mirrors ``freshness.py``.
    from mcp_server.server import _get_client, _run

    return await _run(
        "get_readings_history", ctx,
        lambda: tool_impls.get_readings_history(_get_client(), lat, lon, parameter, start, end, radius_km, limit),
        classify_frost_error,
    )
