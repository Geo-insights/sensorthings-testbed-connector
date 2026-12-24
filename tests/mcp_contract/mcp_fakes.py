"""Fake FROST and Supabase upstreams for the in-process MCP contract tests.

They answer at the HTTP level (httpx.MockTransport), so the server's real clients,
query building, breakers and error classification all run; only the network is fake.
The data is small and fixed: three measures, two municipalities, three sensor sources.

``FakeUpstream.fail`` makes every request to that upstream fail in a chosen way, for
the outage tests.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import hashlib
import json
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qs, unquote_plus, urlparse

import httpx
import jwt
from cryptography.hazmat.primitives.asymmetric import rsa

FROST_BASE = "http://frost.test/FROST-Server/v1.1"
SUPABASE_URL = "http://supabase.test"

ROTTERDAM = (51.9225, 4.47917)

# -- Login ---------------------------------------------------------------------
# Supabase Auth as the server sees it: an issuer, a JWKS with one RSA key, and
# organization API keys resolved through bgi_catalog.resolve_mcp_access.

ISSUER = f"{SUPABASE_URL}/auth/v1"
JWKS_URL = f"{ISSUER}/.well-known/jwks.json"
KID = "contract-test-key"
_PRIVATE_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
_PUBLIC_JWK = {**json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(_PRIVATE_KEY.public_key())),
               "kid": KID, "use": "sig", "alg": "RS256"}

PRO_KEY = "gi_0000aaaa_" + "p" * 32
FREE_KEY = "gi_0000bbbb_" + "f" * 32
_KEY_ROWS = {
    hashlib.sha256(PRO_KEY.encode()).hexdigest(): {"org_id": "org-pro", "scopes": ["read"], "api_tier": "pro"},
    hashlib.sha256(FREE_KEY.encode()).hexdigest(): {"org_id": "org-free", "scopes": ["read"], "api_tier": "free"},
}


OAUTH_AUDIENCE = "https://mcp.geo-insights.nl"  # what Supabase's hook 069 set (no login here since #54)

# Supabase users as the Admin API knows them: the premium lookup of our OAuth tokens.
FREE_USER = "00000000-0000-4000-8000-00000000f4ee"
PREMIUM_USER = "00000000-0000-4000-8000-0000000094e1"
GONE_USER = "00000000-0000-4000-8000-000000000909"
_USERS = {FREE_USER: ["mcp:tools:free"], PREMIUM_USER: ["mcp:tools:free", "mcp:tools:premium"]}


def oauth_token(sub: str = FREE_USER, *, scopes: list[str] | None = None, client_id: str = "test-client") -> str:
    """An access token of the server's own OAuth server, as /token would give one after the
    user allowed ``client_id``. ``scopes`` is what the client asked for: a label, never premium."""
    import secrets

    from mcp_server import server

    provider = server._get_oauth_provider()
    grant_id = secrets.token_urlsafe(8)
    provider.store.add_grant(grant_id, client_id, sub)
    token = provider._issue(client_id, grant_id, sub, scopes or ["mcp:tools:free"], server.settings.premium_url)
    return token.access_token


def issue_token(sub: str = "user-free", *, premium: bool = False, exp_delta: int = 3600,
                audience: str = "authenticated", issuer: str = ISSUER, kid: str = KID,
                oauth: bool = False, role: str | None = None, client_id: str | None = None,
                **extra: Any) -> str:
    """An access token as Supabase Auth would sign it.

    ``oauth=True``: the shape the custom access token hook gives a token from the OAuth
    server (aud = this server, role anon, a client_id). ``extra`` adds or overrides claims.
    """
    now = int(time.time())
    claims: dict[str, Any] = {
        "sub": sub, "aud": OAUTH_AUDIENCE if oauth else audience, "iss": issuer, "iat": now,
        "exp": now + exp_delta, "role": role or ("anon" if oauth else "authenticated"),
        "email": f"{sub}@example.test",
        "app_metadata": {"mcp_scopes": ["mcp:tools:free", "mcp:tools:premium"] if premium else ["mcp:tools:free"]},
    }
    if oauth or client_id:
        claims["client_id"] = client_id or "test-client"
    claims.update(extra)
    return jwt.encode({k: v for k, v in claims.items() if v is not None}, _PRIVATE_KEY,
                      algorithm="RS256", headers={"kid": kid})


def _now_iso(minutes_ago: int = 5) -> str:
    t = dt.datetime.now(dt.UTC) - dt.timedelta(minutes=minutes_ago)
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


def _thing(thing_id: int, name: str, source: str, lat: float, lon: float, n_ds: int) -> dict[str, Any]:
    return {
        "@iot.id": thing_id,
        "name": name,
        "properties": {"source": source},
        "Locations": [{"location": {"type": "Point", "coordinates": [lon, lat]}}],
        "Datastreams@iot.count": n_ds,
    }


THINGS = [
    _thing(1, "Rotterdam-Statenweg", "luchtmeetnet", 51.9330, 4.4560, 2),
    _thing(2, "Rotterdam The Hague Airport", "knmi_weather", 51.9569, 4.4375, 1),
    _thing(3, "SC 12345", "sensor_community", 51.9200, 4.4800, 1),
]

# Sources that sent an observation in the last 24 hours. sensor_community has a station
# whose last observation is 3 days old (offline, with that date); the other known sources
# have no stations here (no_data).
RECENT_SOURCES = {"luchtmeetnet", "knmi_weather"}

# (datastream id, thing id, observed property display name, unit symbol)
DATASTREAMS = [
    (11, 1, "PM2.5 concentration", "ug/m3"),
    (12, 1, "NO2 concentration", "ug/m3"),
    (21, 2, "Air temperature", "Cel"),
    (31, 3, "PM2.5 concentration", "ug/m3"),
]


def _datastream_row(ds_id: int, thing_id: int, prop: str, unit: str, *, n_obs: int) -> dict[str, Any]:
    thing = next(t for t in THINGS if t["@iot.id"] == thing_id)
    return {
        "@iot.id": ds_id,
        "name": f"{thing['name']} - {prop}",
        "unitOfMeasurement": {"symbol": unit},
        "ObservedProperty": {"name": prop},
        "Thing": {k: thing[k] for k in ("name", "properties", "Locations")},
        "Observations": [
            {"phenomenonTime": _now_iso(5 + 10 * i), "result": 10.0 + ds_id + i} for i in range(n_obs)
        ],
    }


MEASURES = [
    {
        "id": "11111111-1111-4111-8111-111111111111",
        "name": "Extensive green roof",
        "name_nl": "Extensief groen dak",
        "slug": "extensive-green-roof",
        "category": "water_retention",
        "scale": "building",
        "maintenance_level": "low",
        "data_completeness": 88.8,  # a percentage, as production returns it
        "updated_at": "2026-12-01T00:00:00+00:00",
        "description": "Sedum roof",
        "status": "active",
        "bgi_measure_scores": [
            {"goal": "flood", "score": 60, "confidence": "medium"},
            {"goal": "heat", "score": 50, "confidence": "medium"},
        ],
        "urban_form_suitability": "flat_roof",
        "geometry_template": None,
        "measure_costs": [
            {"cost_type": "capex", "value_typical": 60.0, "unit_basis": "per_m2", "currency": "EUR",
             "price_year": 2025, "region": "NL"},
            {"cost_type": "opex_annual", "value_typical": 5.0, "unit_basis": "per_m2", "currency": "EUR",
             "price_year": 2025, "region": "NL"},
        ],
    },
    {
        "id": "22222222-2222-4222-8222-222222222222",
        "name": "Bioswale (street)",
        "name_nl": "Wadi",
        "slug": "bioswale-street",
        "category": "water_retention",
        "scale": "street",
        "maintenance_level": "medium",
        "data_completeness": 72.5,
        "updated_at": "2026-11-30T00:00:00+00:00",
        "description": "Vegetated swale",
        "status": "active",
        "bgi_measure_scores": [
            {"goal": "flood", "score": 80, "confidence": "high"},
            {"goal": "heat", "score": 30, "confidence": "low"},
        ],
        "urban_form_suitability": "open_street",
        "geometry_template": None,
        "measure_costs": [
            {"cost_type": "capex", "value_typical": 120.0, "unit_basis": "per_m2", "currency": "EUR",
             "price_year": 2025, "region": "NL"},
            {"cost_type": "opex_annual", "value_typical": 15.0, "unit_basis": "per_m2", "currency": "EUR",
             "price_year": 2025, "region": "NL"},
        ],
    },
    {
        # Priced per tree, with the owner's prices per setting (geometry_template.unit_prices).
        "id": "33333333-3333-4333-8333-333333333333",
        "name": "Street Trees (Large Canopy)",
        "name_nl": "Straatbomen (Grote Kroon)",
        "slug": "street-trees-large-canopy",
        "category": "heat_mitigation",
        "scale": "street",
        "maintenance_level": "medium",
        "data_completeness": 80.0,
        "updated_at": "2026-12-06T00:00:00+00:00",
        "description": "Large-canopy street trees",
        "status": "active",
        "bgi_measure_scores": [
            {"goal": "flood", "score": 57, "confidence": "computed"},
            {"goal": "heat", "score": 36, "confidence": "computed"},
        ],
        "urban_form_suitability": "street_verge",
        "geometry_template": {"per_unit": True, "spacing_m": 20,
                              "unit_prices": {"green": {"capex": 900, "opex": 50},
                                              "paved": {"capex": 5655, "opex": 50}}},
        "measure_costs": [
            {"cost_type": "capex", "value_typical": 500.0, "unit_basis": "per_unit", "currency": "EUR",
             "price_year": 2025, "region": "NL"},
        ],
    },
]

MUNICIPALITIES = [
    {"cbs_code": "GM0599", "name": "Rotterdam", "province": "Zuid-Holland", "population": 664311, "area_km2": 324.1},
    {"cbs_code": "GM0344", "name": "Utrecht", "province": "Utrecht", "population": 374238, "area_km2": 99.2},
]

# The six profiles the server accepts, with production's policy_weights (2026-12-10).
POLICY_PROFILES = {
    "Balanced": {"biodiversity": 1, "cost": 1, "drought": 1, "flood": 1, "heat": 1},
    "Biodiversity-first": {"biodiversity": 3, "cost": 1, "drought": 2, "flood": 1, "heat": 1},
    "Cost-efficient": {"biodiversity": 1, "cost": 3, "drought": 1, "flood": 1, "heat": 1},
    "Drought-focused": {"biodiversity": 2, "cost": 1, "drought": 3, "flood": 1, "heat": 1},
    "Flood-focused": {"biodiversity": 1, "cost": 1, "drought": 1, "flood": 3, "heat": 1},
    "Heat-focused": {"biodiversity": 1, "cost": 1, "drought": 1, "flood": 1, "heat": 3},
}

POLICY_ROWS = [
    {
        "requirement_type": "subsidy",
        "requirement_text": "Subsidie groene daken: EUR 30 per m2",
        "gemeente_code": "GM0599",
        "gemeente_name": "Rotterdam",
        "document_title": "Subsidieregeling Duurzaam Dak",
        "document_date": "2025-01-15",
        "source_url": "https://zoek.officielebekendmakingen.nl/gmb-2025-1",
        "subsidy_amount": 30.0,
        "subsidy_unit": "EUR/m2",
        "quantitative_value": None,
        "quantitative_unit": None,
        "bgi_measures": {"name": "Extensive green roof", "slug": "extensive-green-roof"},
    },
]


@dataclass
class FakeUpstream:
    """One fake upstream: a handler plus a switch to make it fail."""

    handler: Callable[[httpx.Request], httpx.Response]
    fail: str | None = None  # None, "timeout", "connect", "http_500", "http_400"
    requests: list[httpx.Request] = field(default_factory=list)
    # (substring of the decoded URL, seconds): requests matching it answer that much later.
    delays: list[tuple[str, float]] = field(default_factory=list)

    def transport(self) -> httpx.MockTransport:
        async def route(request: httpx.Request) -> httpx.Response:
            self.requests.append(request)
            url = unquote_plus(str(request.url))
            for needle, seconds in self.delays:
                if needle in url:
                    await asyncio.sleep(seconds)
            if self.fail == "timeout":
                raise httpx.ReadTimeout("fake timeout", request=request)
            if self.fail == "connect":
                raise httpx.ConnectError("fake connect error", request=request)
            if self.fail and self.fail.startswith("http_"):
                return httpx.Response(int(self.fail[5:]), json={"message": "fake"})
            return self.handler(request)

        return httpx.MockTransport(route)


# -- FROST ---------------------------------------------------------------------


def _frost_handler(request: httpx.Request) -> httpx.Response:
    path = urlparse(str(request.url)).path.rsplit("/", 1)[-1]
    params = {k: v[0] for k, v in parse_qs(urlparse(str(request.url)).query).items()}
    flt = params.get("$filter", "")
    m_source = re.search(r"properties/source eq '([^']*)'", flt)
    source = m_source.group(1) if m_source else None

    if path == "Things":
        things = [t for t in THINGS if source is None or t["properties"]["source"] == source]
        body: dict[str, Any] = {"value": [] if params.get("$top") == "0" else things}
        if params.get("$count") == "true":
            body["@iot.count"] = len(things)
        return httpx.Response(200, json=body)

    if path == "Datastreams":
        rows = DATASTREAMS
        m_ids = re.search(r"id in \(([\d,]+)\)", flt)
        if m_ids:
            wanted = {int(x) for x in m_ids.group(1).split(",")}
            rows = [r for r in rows if r[0] in wanted]
        m_prop = re.search(r"ObservedProperty/name eq '([^']*)'", flt)
        if m_prop:
            rows = [r for r in rows if r[2] == m_prop.group(1)]
        if source is not None:
            src_things = {t["@iot.id"] for t in THINGS if t["properties"]["source"] == source}
            rows = [r for r in rows if r[1] in src_things]
        if params.get("$select") == "phenomenonTime":
            # The freshness fallback: each datastream's observation span. Every fake datastream
            # last reported 3 days ago (the recent sources answer from Observations first).
            skip = int(params.get("$skip", "0"))
            span = f"{_now_iso(30 * 24 * 60)}/{_now_iso(3 * 24 * 60)}"
            return httpx.Response(200, json={"value": [{"phenomenonTime": span} for _ in rows][skip:]})
        expand = params.get("$expand", "")
        n_obs = 0 if "Observations" not in expand else (1 if "$top=1;" in expand else 3)
        out = [_datastream_row(*r, n_obs=n_obs) for r in rows]
        if "Observations" not in expand:
            for row in out:
                row.pop("Observations")
        body = {"value": [] if params.get("$top") == "0" else out}
        if params.get("$count") == "true":
            body["@iot.count"] = len(out)
        return httpx.Response(200, json=body)

    if path == "Observations":
        if source is not None and source not in RECENT_SOURCES:
            return httpx.Response(200, json={"value": []})
        return httpx.Response(200, json={"value": [{"phenomenonTime": _now_iso(5), "result": 12.0}]})

    return httpx.Response(404, json={"message": f"no fake for {path}"})


# -- Supabase (PostgREST) ------------------------------------------------------


# A synthetic buurt where a whitelisted layer applies (no production buurt the fakes use has
# one), so the "permit or assessment needed" answer is tested through the real client and
# the output schema. The point SITE_POINT lies in it, in the groundwater protection area.
SITE_BUURT = "BU05990999"
SITE_POINT = (51.95, 4.40)
_STADSDRIEHOEK = {
    "buurt_code": "BU05990110", "buurt_name": "Stadsdriehoek", "gemeente_code": "GM0599",
    "gemeente_name": "Rotterdam", "address_density": 7013.0, "address_density_pct": 98.7,
    "constraint_code": None, "constraint_label": None, "at_point": None, "buurt_share": None,
    "layer_coverage": None, "source": None,
}
_SYNTHETIC = {**_STADSDRIEHOEK, "buurt_code": SITE_BUURT, "buurt_name": "Testbuurt (synthetic)",
              "address_density": 2100.0, "address_density_pct": 80.0}
# bgi_catalog.mcp_site_context_layers() as migration 071 whitelists them.
SITE_LAYERS = [
    {"constraint_code": "groundwater_protection", "constraint_label": "Groundwater protection area",
     "layer_coverage": "national", "source": "INSPIRE / Provincies (GWBG)",
     "share_computed_at": "2026-12-10T12:00:00+00:00"},
    {"constraint_code": "natura2000", "constraint_label": "Natura 2000 area", "layer_coverage": "national",
     "source": "PDOK (natura2000)", "share_computed_at": "2026-12-10T12:00:00+00:00"},
]
# bgi_catalog.measure_constraints for the whitelisted layers (bioswale-street's rule as on production).
CONSTRAINT_ROWS = [
    {"measure_id": "22222222-2222-4222-8222-222222222222", "constraint_type_code": "groundwater_protection",
     "compatibility": "incompatible", "penalty_factor": 1.0, "explanation": "No infiltration in protection zone"},
]


# Whether the groundwater layer covers SITE_BUURT; off gives the same buurt without it.
LAYER_APPLIES = True

# bgi_catalog.mcp_place_need (platform migration 074): value, percentile and unit of an inner-city
# buurt, made up; real figures are in tests/mcp_eval/place_need_snapshot.json.
_PLACE_VALUES: dict[str, tuple[float, float, str]] = {
    "pet_mean_c": (38.9, 80.0, "°C"), "uhi_mean_c": (2.0, 97.0, "°C"), "sealed_pct": (85.0, 97.0, "% of land area"),
    "open_ground_pct": (15.0, 3.0, "% of land area"), "paved_pct": (50.0, 92.0, "% of land area"),
    "canopy_pct": (9.0, 35.0, "% of land area"), "green_pct": (16.0, 4.0, "% of land area"),
    "rain_flooded_buildings_pct": (12.0, 75.0, "% of buildings"),
}


def _place_rows(args: dict[str, Any]) -> list[dict[str, Any]]:
    gemeente = args.get("p_gemeente_code")
    area = {"level": "gemeente" if gemeente else "buurt", "area_code": gemeente or args.get("p_buurt_code"),
            "area_name": "Rotterdam" if gemeente else "Stadsdriehoek", "gemeente_code": "GM0599",
            "gemeente_name": "Rotterdam", "buurt_count": 90 if gemeente else 1, "residents": 18000}
    return [{**area, "indicator": None}] + [
        {**area, "residents_covered": 1.0 if gemeente else None, "indicator": code, "label": code, "value": value,
         "unit": unit, "pct": pct, "pct_p10": max(0.0, pct - 30) if gemeente else None,
         "pct_p90": min(100.0, pct + 3) if gemeente else None, "source": "Klimaateffectatlas Buurtdashboard (CAS)",
         "source_year": "2025", "licence": "CC BY 4.0", "dataset_version": "fake"}
        for code, (value, pct, unit) in _PLACE_VALUES.items()]


def _site_rows(args: dict[str, Any]) -> httpx.Response:
    """mcp_site_context as migration 071 answers, including the errors it raises on purpose."""
    buurt = args.get("p_buurt_code")
    if buurt is not None:
        if not re.fullmatch(r"BU[0-9]{4}[0-9A-Z]{4}", str(buurt)):
            return httpx.Response(400, json={"code": "22023", "details": None,
                                             "hint": "A CBS buurt code is BU followed by 8 digits, e.g. BU03440000.",
                                             "message": f"mcp_site_context: buurt_code {buurt} is not a CBS buurt code"})
        if buurt not in (SITE_BUURT, "BU05990110"):
            return httpx.Response(500, json={"code": "P0002", "details": None,
                                             "hint": "Use a current CBS buurt code (2024 boundaries).",
                                             "message": f"mcp_site_context: buurt_code {buurt} does not exist"})
        in_synthetic = buurt == SITE_BUURT
        at_point = None
    else:
        in_synthetic = (round(float(args["p_lat"]), 4), round(float(args["p_lon"]), 4)) == SITE_POINT
        at_point = True
    if not in_synthetic:
        # Stadsdriehoek, Rotterdam, as production answered on 2026-12-10: no whitelisted
        # constraint layer applies, so only the row carrying the buurt fields.
        return httpx.Response(200, json=[_STADSDRIEHOEK])
    if not LAYER_APPLIES:
        return httpx.Response(200, json=[_SYNTHETIC])
    return httpx.Response(200, json=[_SYNTHETIC, {
        **_SYNTHETIC, "constraint_code": "groundwater_protection", "constraint_label": "Groundwater protection area",
        "at_point": at_point, "buurt_share": 0.25, "layer_coverage": "national",
        "source": "INSPIRE / Provincies (GWBG)"}])


def _eq(params: dict[str, str], key: str) -> str | None:
    v = params.get(key)
    return v[3:] if v and v.startswith("eq.") else None


def _or_ilike_keyword(params: dict[str, str]) -> str | None:
    """The keyword of ``or=(name.ilike."*kw*",...)`` as search_bgi_measures sends it, casefolded.

    PostgREST applies that filter; a fake that ignores it returns every measure, which
    looks like a filter bug in the server (it was mistaken for one in local testing).
    """
    tree = params.get("or")
    if tree is None:
        return None
    start = tree.find('ilike."')
    if start < 0:
        return None
    escape = chr(92)  # PostgREST escapes a quote or backslash inside a quoted value with one
    out: list[str] = []
    i = start + len('ilike."')
    while i < len(tree) and tree[i] != '"':
        if tree[i] == escape and i + 1 < len(tree):
            i += 1
        out.append(tree[i])
        i += 1
    return "".join(out).strip("*").casefold()


def _supabase_handler(request: httpx.Request) -> httpx.Response:
    url = urlparse(str(request.url))
    if url.path == urlparse(JWKS_URL).path:
        return httpx.Response(200, json={"keys": [_PUBLIC_JWK]})
    if url.path.startswith("/auth/v1/admin/users/"):
        user_id = url.path.rsplit("/", 1)[-1]
        if user_id not in _USERS:
            return httpx.Response(404, json={"code": 404, "msg": "User not found"})
        return httpx.Response(200, json={"id": user_id, "app_metadata": {"mcp_scopes": _USERS[user_id]}})
    path = url.path.split("/rest/v1/", 1)[-1]
    params = {k: v[0] for k, v in parse_qs(url.query).items()}

    if path.startswith("rpc/"):
        fn = path[4:]
        args = json.loads(request.content or b"{}")
        if fn == "mcp_find_municipalities":
            rows = MUNICIPALITIES
            if args.get("p_code"):
                rows = [m for m in rows if m["cbs_code"] == str(args["p_code"]).upper()]
            if args.get("p_name"):
                rows = [m for m in rows if str(args["p_name"]).lower() in m["name"].lower()]
            if args.get("p_province"):
                rows = [m for m in rows if str(args["p_province"]).lower() in (m["province"] or "").lower()]
            return httpx.Response(200, json=rows[: int(args.get("p_limit") or 20)])
        if fn == "mcp_context_at":
            return httpx.Response(200, json=[{
                "buurt_code": "BU05990110", "buurt_name": "Stadsdriehoek", "wijk_code": "WK059901",
                "gemeente_code": "GM0599", "gemeente_name": "Rotterdam", "population_density": 9000.0,
                "match": "contains",
            }])
        if fn == "mcp_site_context":
            return _site_rows(args)
        if fn == "mcp_place_need":
            return httpx.Response(200, json=_place_rows(args))
        if fn == "mcp_site_context_layers":
            return httpx.Response(200, json=SITE_LAYERS)
        if fn == "resolve_mcp_access":
            row = _KEY_ROWS.get(str(args.get("p_key_hash")))
            return httpx.Response(200, json=[row] if row else [])
        return httpx.Response(404, json={"code": "PGRST202", "message": f"no fake for rpc {fn}"})

    if path == "bgi_measures":
        rows = [m for m in MEASURES if m["status"] == "active"]
        if (slug := _eq(params, "slug")) is not None:
            rows = [m for m in rows if m["slug"] == slug]
        if (mid := _eq(params, "id")) is not None:
            rows = [m for m in rows if m["id"] == mid]
        if (cat := _eq(params, "category")) is not None:
            rows = [m for m in rows if m["category"] == cat]
        if (keyword := _or_ilike_keyword(params)) is not None:
            rows = [m for m in rows
                    if any(keyword in (m.get(col) or "").casefold() for col in ("name", "name_nl", "description"))]
        return httpx.Response(200, json=rows[: int(params.get("limit", "100"))])
    if path == "measure_policy_context":
        rows = POLICY_ROWS
        if (code := _eq(params, "gemeente_code")) is not None:
            rows = [r for r in rows if r["gemeente_code"] == code]
        # get_policy_requirements(measure_slug=...) embeds bgi_measures!inner and filters on
        # its slug; PostgREST then returns only the linked rules.
        if (slug := _eq(params, "bgi_measures.slug")) is not None:
            rows = [r for r in rows if (r.get("bgi_measures") or {}).get("slug") == slug]
        return httpx.Response(200, json=rows)
    if path == "policy_profiles":
        name = _eq(params, "name")
        if name not in POLICY_PROFILES:
            return httpx.Response(200, json=[])
        return httpx.Response(200, json=[{
            "id": 1, "name": name,
            "policy_weights": [{"goal": g, "weight": float(w)} for g, w in sorted(POLICY_PROFILES[name].items())],
        }])
    if path == "measure_constraints":
        rows = CONSTRAINT_ROWS
        if (mid := _eq(params, "measure_id")) is not None:
            rows = [r for r in rows if r["measure_id"] == mid]
        codes = params.get("constraint_type_code", "")
        if codes.startswith("in.("):
            rows = [r for r in rows if r["constraint_type_code"] in codes[4:-1].split(",")]
        return httpx.Response(200, json=rows)
    if path in ("measure_performance", "measure_costs", "measure_co_benefits",
                "measure_site_requirements", "measure_evidence"):
        return httpx.Response(200, json=[])
    return httpx.Response(404, json={"code": "PGRST205", "message": f"no fake for {path}"})


def clear(*upstreams: FakeUpstream | None) -> None:
    for upstream in upstreams:
        if upstream is not None:
            upstream.fail = None
            upstream.requests.clear()
            upstream.delays.clear()


def make_frost() -> FakeUpstream:
    return FakeUpstream(_frost_handler)


def make_supabase() -> FakeUpstream:
    return FakeUpstream(_supabase_handler)
