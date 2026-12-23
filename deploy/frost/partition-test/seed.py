"""Seed the local FROST with entities through its REST API (so FROST's own triggers and ids apply).

    python seed.py [n_datastreams]     (default 300)
"""

from __future__ import annotations

import json
import sys
import urllib.request

BASE = "http://127.0.0.1:18091/FROST-Server/v1.1"


def post(path: str, body: dict) -> int:
    req = urllib.request.Request(f"{BASE}/{path}", data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=30) as resp:
        loc = resp.headers["Location"]
    return int(loc.rsplit("(", 1)[1].rstrip(")"))


def main() -> None:
    n = int(sys.argv[1]) if len(sys.argv) > 1 else 300
    sensor = post("Sensors", {"name": "s", "description": "s", "encodingType": "text/plain", "metadata": "m"})
    prop = post("ObservedProperties", {"name": "pm10", "definition": "d", "description": "d"})
    for t in range(n // 10):
        thing = post("Things", {"name": f"thing {t}", "description": "t", "properties": {"location_id": str(t)},
                                "Locations": [{"name": f"loc {t}", "description": "l", "encodingType": "application/geo+json",
                                               "location": {"type": "Point", "coordinates": [4.4 + t / 1000, 52.0]}}]})
        for d in range(10):
            post("Datastreams", {"name": f"GEO_SensorCommunity {t} SDS011 sensor - pm10 {d}", "description": "d",
                                 "observationType": "http://www.opengis.net/def/observationType/OGC-OM/2.0/OM_Measurement",
                                 "unitOfMeasurement": {"name": "u", "symbol": "u", "definition": "u"},
                                 "Thing": {"@iot.id": thing}, "Sensor": {"@iot.id": sensor},
                                 "ObservedProperty": {"@iot.id": prop}})
    # one Observation per Thing makes FROST create its FEATURE
    for t in range(n // 10):
        post("Observations", {"phenomenonTime": "2026-12-01T00:00:00Z", "result": 1,
                              "Datastream": {"@iot.id": t * 10 + 1}})
    print(f"seeded {n} datastreams")


if __name__ == "__main__":
    main()
