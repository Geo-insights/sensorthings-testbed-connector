"""The MCP sensor tools' FROST queries against a real FROST-Server + PostGIS.

Until 2026-12-04 get_latest_readings and get_readings_history built
``geo.distance(Thing/Locations/location/geography'POINT(..)' lt <metres>)``, which
FROST refuses (HTTP 400) for every call, and filtered on ``substringof('pm2_5', name)``,
which no datastream name contains. The unit tests mock FROST, so only a real server
shows whether the filter is valid FROST syntax and whether the radius is right.
"""

from __future__ import annotations

import datetime

import pytest

from mcp_server import tools as tool_impls
from mcp_server.frost_client import FrostReadClient

pytestmark = pytest.mark.integration

ROTTERDAM = (51.92, 4.48)
NEAR = (51.95, 4.50)        # ~3.6 km from ROTTERDAM
FAR_NORTH = (52.02, 4.48)   # ~11 km north: inside FROST's degree circle, outside 10 km
AMSTERDAM = (52.37, 4.90)   # ~57 km


def _now() -> datetime.datetime:
    return datetime.datetime.now(datetime.UTC).replace(microsecond=0)


def _iso(dt: datetime.datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _thing(session, name: str, latlon: tuple[float, float], streams: list[tuple[str, list[float]]]) -> None:
    """A Thing with one Location and one Datastream per (observed property, values)."""
    now = _now()
    datastreams = []
    for op_name, values in streams:
        datastreams.append({
            "name": f"{name} - {op_name}",
            "description": op_name,
            "observationType": "http://www.opengis.net/def/observationType/OGC-OM/2.0/OM_Measurement",
            "unitOfMeasurement": {"name": "u", "symbol": "u", "definition": "u"},
            "ObservedProperty": {"name": op_name, "definition": f"urn:test:{op_name}", "description": op_name},
            "Sensor": {"name": f"{name} sensor", "description": "s", "encodingType": "text/plain", "metadata": "-"},
            "Observations": [
                {"phenomenonTime": _iso(now - datetime.timedelta(hours=len(values) - i)), "result": v}
                for i, v in enumerate(values)
            ],
        })
    body = {
        "name": name,
        "description": name,
        "properties": {"source": "it_test"},
        "Locations": [{
            "name": f"{name} location",
            "description": "l",
            "encodingType": "application/geo+json",
            "location": {"type": "Point", "coordinates": [latlon[1], latlon[0]]},
        }],
        "Datastreams": datastreams,
    }
    resp = session.post(f"{session.base_url}/v1.1/Things", json=body, timeout=30)
    assert resp.status_code == 201, resp.text


@pytest.fixture(scope="module")
def seeded(frost_url):
    import requests

    session = requests.Session()
    session.base_url = frost_url  # type: ignore[attr-defined]
    _thing(session, "IT near", NEAR, [("PM2.5 concentration", [10.0, 11.0, 12.0]),
                                      ("Air temperature", [5.0, 6.0])])
    _thing(session, "IT north", FAR_NORTH, [("PM2.5 concentration", [20.0])])
    _thing(session, "IT amsterdam", AMSTERDAM, [("PM2.5 concentration", [30.0])])
    return frost_url


@pytest.fixture()
def client(seeded):
    # Closed with the event loop at test end; FrostReadClient holds no other resources.
    return FrostReadClient(base_url=f"{seeded}/v1.1", username="", password="", cb_threshold=3)


@pytest.mark.asyncio
async def test_latest_readings_query_is_valid_and_cut_at_the_radius(client):
    result = await tool_impls.get_latest_readings(
        client, lat=ROTTERDAM[0], lon=ROTTERDAM[1], radius_km=10, parameter="pm25",
    )
    assert [r.station_name for r in result.readings] == ["IT near"]
    reading = result.readings[0]
    assert reading.value == 12.0  # the newest observation
    assert reading.parameter == "PM2.5 concentration"
    assert 3 < reading.distance_km < 4.5
    assert result.truncated is False


@pytest.mark.asyncio
async def test_latest_readings_without_parameter_are_nearest_first(client):
    result = await tool_impls.get_latest_readings(
        client, lat=ROTTERDAM[0], lon=ROTTERDAM[1], radius_km=50,
    )
    names = [r.station_name for r in result.readings]
    assert names[:2] == ["IT near", "IT near"]  # PM2.5 and temperature, ~3.6 km
    assert names[2] == "IT north"
    assert "IT amsterdam" not in names  # ~57 km
    distances = [r.distance_km for r in result.readings]
    assert distances == sorted(distances)


@pytest.mark.asyncio
async def test_readings_history_query_is_valid(client):
    now = _now()
    result = await tool_impls.get_readings_history(
        client, lat=ROTTERDAM[0], lon=ROTTERDAM[1], parameter="pm2_5",
        start=_iso(now - datetime.timedelta(days=1)), end=_iso(now + datetime.timedelta(minutes=1)),
        radius_km=15,
    )
    assert [s.station_name for s in result.stations] == ["IT near", "IT north"]
    assert [r.value for r in result.stations[0].readings] == [10.0, 11.0, 12.0]
    assert result.total_readings == 4
