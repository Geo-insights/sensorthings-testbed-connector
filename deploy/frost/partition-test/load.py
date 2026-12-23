"""Write and read load on the local FROST while a DDL test runs (plan test 4), with per-request timings.

    python load.py SECONDS OUT.jsonl

About 10 CreateObservations requests a second (20 rows each, 2x production) into the current
week, 1/s of late rows three weeks back, 1/s Datastream PATCH and 0.2/s deep inserts (paths
that lock DATASTREAMS first), and 2/s GET /Datastreams. Every request is logged.
"""

from __future__ import annotations

import json
import random
import sys
import threading
import time
import urllib.error
import urllib.request

BASE = "http://127.0.0.1:18091/FROST-Server/v1.1"
NOW_WEEK = (1799712000, 1800230400)   # 2027-01-12 .. 2027-01-18 00:00Z
LATE_WEEK = (1797897600, 1798416000)  # 2026-12-22 .. 2026-12-28
N_DS = 300
lock = threading.Lock()


def iso(ts: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))


def call(method: str, path: str, body: object | None) -> tuple[int, str]:
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(f"{BASE}/{path}", data=data, method=method,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return r.status, r.read().decode(errors="replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode(errors="replace")[:200]
    except Exception as e:
        return 0, type(e).__name__


def batch(window: tuple[int, int]) -> list[dict]:
    out = []
    for ds in random.sample(range(1, N_DS + 1), 5):
        rows = [[iso(random.uniform(*window)), random.random() * 50, None, {}] for _ in range(4)]
        out.append({"Datastream": {"@iot.id": ds}, "components": ["phenomenonTime", "result", "resultQuality", "parameters"],
                    "dataArray": rows})
    return out


def worker(kind: str, rate: float, stop: float, out) -> None:
    n = 0
    while time.time() < stop:
        t0 = time.time()
        if kind in ("write", "late"):
            status, text = call("POST", "CreateObservations", batch(NOW_WEEK if kind == "write" else LATE_WEEK))
            ok = status == 201 and "error" not in text
        elif kind == "patch":
            status, text = call("PATCH", f"Datastreams({random.randint(1, N_DS)})", {"description": f"d{n}"})
            ok = status == 200
        elif kind == "deep":
            status, text = call("POST", "Datastreams", {
                "name": f"deep {t0}", "description": "d", "observationType": "x",
                "unitOfMeasurement": {"name": "u", "symbol": "u", "definition": "u"},
                "Thing": {"@iot.id": 1}, "Sensor": {"@iot.id": 1}, "ObservedProperty": {"@iot.id": 1},
                "Observations": [{"phenomenonTime": iso(random.uniform(*NOW_WEEK)), "result": 1,
                                  "FeatureOfInterest": {"@iot.id": 1}}]})
            ok = status == 201
        else:
            status, text = call("GET", "Datastreams?$top=50&$select=id,name", None)
            ok = status == 200
        t1 = time.time()
        with lock:
            out.write(json.dumps({"kind": kind, "t0": t0, "ms": round((t1 - t0) * 1000), "status": status, "ok": ok,
                                  "err": None if ok else text[:200]}) + "\n")
        n += 1
        time.sleep(max(0.0, 1 / rate - (t1 - t0)))


def main() -> None:
    seconds, path = float(sys.argv[1]), sys.argv[2]
    stop = time.time() + seconds
    plan = [("write", 2.5)] * 4 + [("late", 1.0), ("patch", 1.0), ("deep", 0.2), ("read", 2.0)]
    with open(path, "w") as out:
        threads = [threading.Thread(target=worker, args=(k, r, stop, out)) for k, r in plan]
        for t in threads:
            t.start()
        for t in threads:
            t.join()


if __name__ == "__main__":
    main()
