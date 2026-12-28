"""Bounded read-only evidence agent. No dependencies outside Python stdlib."""
from __future__ import annotations
import argparse
import hashlib
import json
import math
import re
import sys
import time
from datetime import datetime, timezone
from typing import Mapping, Protocol
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qsl, quote, urlencode, urlsplit
from urllib.request import Request, build_opener, HTTPRedirectHandler, ProxyHandler

POSTCODE_BASE = "https://api.postcodes.io/postcodes/"
FLOOD_BASE = (
    "https://environment.data.gov.uk/geoservices/datasets/"
    "04532375-a198-476e-985e-0579a0a11b47/ogc/features/v1/"
    "collections/Flood_Zones_2_3_Rivers_and_Sea/items"
)
GOALS = frozenset({"location", "flood", "record"})
TOOLS = frozenset({"postcode_lookup", "record_check", "flood_lookup", "finish"})
POSTCODE_RE = re.compile(r"^(?:GIR0AA|[A-Z]{1,2}[0-9][0-9A-Z]?[0-9][A-Z]{2})$")
ZONE_RE = re.compile(r"^(?:(?:flood zone|fz|zone)\s*)?([23])$", re.I)
MAX_RESPONSE = 8 * 1024 * 1024
SOURCE_INFO = {
    "postcode_lookup": {
        "name": "Postcodes.io / ONSPD",
        "licence": "OS OpenData for Great Britain",
        "licenceUrl": "https://postcodes.io/docs/licences/",
        "attribution": (
            "Contains Ordnance Survey data © Crown copyright and database right 2025; "
            "Contains Royal Mail data © Royal Mail copyright and database right 2025; "
            "Contains National Statistics data © Crown copyright and database right 2025; "
            "Contains NRS data © Crown copyright and database right 2025."
        ),
    },
    "flood_lookup": {
        "name": "Environment Agency Flood Map for Planning - Flood Zones",
        "licence": "Open Government Licence",
        "licenceUrl": "https://www.nationalarchives.gov.uk/doc/open-government-licence/version/3/",
        "catalogue": "https://www.data.gov.uk/dataset/104434b0-5263-4c90-9b1e-e43b1d57c750/flood-map-for-planning-flood-zones1",
        "attribution": "© Environment Agency copyright and/or database right 2025. All rights reserved.",
    },
}
LIMITATIONS = [
    "Postcode centroid only, not a building or parcel location.",
    "Planning flood zones concern current river/sea extents ignoring defences.",
    "Not a property-level flood assessment, safety certificate, valuation, or buying advice.",
    "No EPC, surface-water, groundwater, coastal erosion or future climate-risk assessment.",
]


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class ToolFailure(Exception):
    """Controlled failure with a non-sensitive category."""


class ChoiceFailure(Exception):
    """Rejected planner action. Never includes the raw model response."""


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise ToolFailure("redirect_blocked")


def _bounded_read(response, maximum: int, deadline: float) -> bytes:
    length = response.headers.get("Content-Length")
    if length is not None:
        try:
            size = int(length)
        except ValueError:
            raise ToolFailure("invalid_content_length")
        if size < 0 or size > maximum:
            raise ToolFailure("response_limit")
    chunks = []
    total = 0
    while True:
        if time.monotonic() >= deadline:
            raise ToolFailure("deadline")
        # Normal stdlib socket timeout also limits stalled reads.
        reader = getattr(response, "read1", response.read)
        part = reader(min(65536, maximum + 1 - total))
        if not part:
            break
        chunks.append(part)
        total += len(part)
        if total > maximum:
            raise ToolFailure("response_limit")
    if time.monotonic() >= deadline:
        raise ToolFailure("deadline")
    return b"".join(chunks)


class Transport(Protocol):
    def get(self, url: str, deadline: float) -> tuple[int, bytes]: ...


class PublicTransport:
    """Only fixed HTTPS source paths. Redirects blocked, bounded reads."""
    def __init__(self, timeout: float = 12.0):
        if not 0 < timeout <= 15:
            raise ValueError("timeout outside allowed range")
        self.timeout = timeout
        self.opener = build_opener(NoRedirect())

    def get(self, url: str, deadline: float) -> tuple[int, bytes]:
        u = urlsplit(url)
        try:
            query = parse_qsl(u.query, keep_blank_values=True, strict_parsing=True)
        except ValueError:
            raise ToolFailure("url_not_allowed")
        q = dict(query)
        filter_ok = (
            len(query) == len(q) == 4
            and q.get("f") == "application/geo+json"
            and q.get("filter-lang") == "cql2-text"
            and q.get("limit") == "10"
            and re.fullmatch(r"S_INTERSECTS\(shape, POINT\((-?[0-9.eE+\-]+) (-?[0-9.eE+\-]+)\)\)", q.get("filter", "")) is not None
        )
        allowed = (
            u.netloc == "api.postcodes.io"
            and re.fullmatch(r"/postcodes/[A-Z0-9]{5,7}", u.path)
            and not u.query
        ) or (
            u.netloc == "environment.data.gov.uk"
            and u.path == urlsplit(FLOOD_BASE).path
            and filter_ok
        )
        if u.scheme != "https" or not allowed or u.fragment:
            raise ToolFailure("url_not_allowed")
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise ToolFailure("deadline")
        try:
            request = Request(url, headers={
                "Accept": "application/json, application/geo+json",
                "User-Agent": "KUBERA-property-record-agent/0.2",
                "Accept-Encoding": "identity",
            }, method="GET")
            with self.opener.open(request, timeout=min(self.timeout, remaining)) as response:
                return response.status, _bounded_read(response, MAX_RESPONSE, deadline)
        except HTTPError as e:
            if 300 <= e.code < 400:
                raise ToolFailure("redirect_blocked")
            with e:
                return e.code, _bounded_read(e, MAX_RESPONSE, deadline)
        except (URLError, TimeoutError, OSError):
            raise ToolFailure("network_unavailable")


def _json_object(raw: bytes) -> dict:
    try:
        value = json.loads(raw)
    except (ValueError, UnicodeError, RecursionError):
        raise ToolFailure("malformed_json")
    if not isinstance(value, dict):
        raise ToolFailure("unexpected_json")
    return value


def _source(tool: str, url: str, status: int, raw: bytes) -> dict:
    return {
        **SOURCE_INFO[tool], "requestUrl": url, "retrievedAt": utc_now(),
        "httpStatus": status, "sha256": hashlib.sha256(raw).hexdigest(),
    }


def _observation(tool: str, status: str, data: dict | None = None,
                 source: dict | None = None, reason: str | None = None) -> dict:
    out = {"tool": tool, "status": status}
    if data is not None:
        out["data"] = data
    if source is not None:
        out["source"] = source
    if reason:
        out["reason"] = reason
    return out


def postcode_lookup(postcode: str, transport: Transport, deadline: float) -> dict:
    tool = "postcode_lookup"
    url = POSTCODE_BASE + quote(postcode, safe="")
    source = None
    try:
        status, raw = transport.get(url, deadline)
        source = _source(tool, url, status, raw)
        if status == 404:
            return _observation(tool, "MISSING", source=source, reason="postcode_not_found")
        if status != 200:
            return _observation(tool, "MISSING", source=source, reason="postcode_source_error")
        payload = _json_object(raw)
        p = payload.get("result")
        if payload.get("status") != 200 or not isinstance(p, dict):
            raise ToolFailure("unexpected_postcode_response")
        code = p.get("postcode")
        country = p.get("country")
        if not isinstance(code, str) or re.sub(r"\s+", "", code).upper() != postcode:
            raise ToolFailure("postcode_mismatch")
        if country not in ("England", "Scotland", "Wales"):
            # Do not retain coordinates outside GB licence scope.
            if country == "Northern Ireland":
                return _observation(tool, "out_of_scope", source=source, reason="not_great_britain")
            raise ToolFailure("unknown_country")
        longitude, latitude = p.get("longitude"), p.get("latitude")
        if not all(type(x) in (float, int) and math.isfinite(x) for x in (longitude, latitude)):
            raise ToolFailure("missing_centroid")
        if not (-180 <= longitude <= 180 and -90 <= latitude <= 90):
            raise ToolFailure("invalid_centroid")
        district = p.get("admin_district")
        district = district if isinstance(district, str) and district.strip() and len(district) <= 120 else "MISSING"
        data = {
            "postcode": code, "country": country, "district": district,
            "centroid": {"longitude": longitude, "latitude": latitude,
                         "crs": "OGC:CRS84", "precision": "postcode centroid, not building"},
        }
        return _observation(tool, "checked", data, source)
    except ToolFailure as e:
        return _observation(tool, "MISSING", source=source, reason=str(e))
    except (TypeError, ValueError, OverflowError):
        return _observation(tool, "MISSING", source=source, reason="invalid_postcode_response")


def flood_lookup(location: Mapping, transport: Transport, deadline: float) -> dict:
    tool = "flood_lookup"
    source = None
    try:
        center = location["centroid"]
        lon, lat = center["longitude"], center["latitude"]
        if not all(type(x) in (float, int) and math.isfinite(x) for x in (lon, lat)):
            raise ToolFailure("invalid_centroid")
        if location.get("country") != "England" or not (-180 <= lon <= 180 and -90 <= lat <= 90):
            raise ToolFailure("scope_or_coordinate_invalid")
        query = urlencode({
            "f": "application/geo+json", "filter-lang": "cql2-text",
            "filter": f"S_INTERSECTS(shape, POINT({lon} {lat}))", "limit": "10",
        })
        url = FLOOD_BASE + "?" + query
        status, raw = transport.get(url, deadline)
        source = _source(tool, url, status, raw)
        if status != 200:
            return _observation(tool, "MISSING", source=source, reason="flood_source_error")
        f = _json_object(raw)
        features = f.get("features")
        matched, returned = f.get("numberMatched"), f.get("numberReturned")
        links = f.get("links", [])
        if (
            f.get("type") != "FeatureCollection" or not isinstance(features, list)
            or type(matched) is not int or type(returned) is not int
            or not 0 <= matched == returned == len(features) <= 10
            or not isinstance(links, list) or any(not isinstance(x, dict) or x.get("rel") == "next" for x in links)
        ):
            raise ToolFailure("incomplete_or_invalid_flood_response")
        zones = set()
        for f in features:
            props = f.get("properties") if isinstance(f, dict) else None
            value = props.get("flood_zone") if isinstance(props, dict) else None
            match = ZONE_RE.fullmatch(value.strip()) if isinstance(value, str) else None
            if match is None:
                raise ToolFailure("unknown_flood_zone_value")
            zones.add(int(match.group(1)))
        return _observation(tool, "checked", {
            "matches": matched, "mappedZonesIntersectingCentroid": sorted(zones),
            "extentClassification": (
                "Mapped zone 2 or 3 intersects postcode centroid" if zones
                else "No mapped zone 2 or 3 returned at postcode centroid"
            ),
            "scope": "Current river/sea planning extents, ignoring defences; not individual-property risk.",
        }, source)
    except ToolFailure as e:
        return _observation(tool, "MISSING", source=source, reason=str(e))
    except (KeyError, ValueError, TypeError, OverflowError):
        return _observation(tool, "MISSING", source=source, reason="invalid_flood_response")


def normalize_claim(value: str | None) -> str | None:
    """Synthetic district only, never a name, address, free text or URL."""
    if not isinstance(value, str) or not 1 <= len(value) <= 80:
        return None
    if any(not (ch.isalpha() or ch in " -'.") for ch in value):
        return None
    clean = " ".join(value.split())
    return clean if clean and any(ch.isalpha() for ch in clean) else None


def validate_request(postcode: str, goal: str, claimed_district: str | None = None):
    if not isinstance(goal, str) or goal not in GOALS:
        return None, None, "invalid_goal"
    if not isinstance(postcode, str) or len(postcode) > 12:
        return None, None, "invalid_postcode"
    code = re.sub(r"\s+", "", postcode.strip().upper())
    if not POSTCODE_RE.fullmatch(code):
        return None, None, "invalid_postcode"
    if goal == "record":
        claim = normalize_claim(claimed_district)
        if claim is None:
            return None, None, "invalid_claimed_district"
        return code, claim, None
    if claimed_district is not None:
        return None, None, "unexpected_claimed_district"
    return code, None, None


def record_check(location: Mapping, claimed_district: str) -> dict:
    """Read-only local comparison of a synthetic claim against official observation."""
    tool = "record_check"
    district = location.get("district")
    if not isinstance(district, str) or not district.strip() or district == "MISSING":
        return _observation(tool, "MISSING", reason="official_district_missing")
    same = " ".join(district.split()).casefold() == claimed_district.casefold()
    return _observation(tool, "checked", {
        "claimedDistrict": claimed_district, "officialDistrict": district,
        "comparison": "consistent" if same else "suspicious",
        "scope": "Synthetic district-name comparison only; mismatch is not fraud, title or property proof.",
        "derivedFrom": "postcode_lookup",
    })


def _strict_choice(raw: str) -> str:
    if not isinstance(raw, str) or len(raw) > 512:
        raise ChoiceFailure("malformed_choice")
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ChoiceFailure("duplicate_choice_key")
            result[key] = value
        return result
    try:
        obj = json.loads(raw, object_pairs_hook=unique)
    except (ValueError, RecursionError):
        raise ChoiceFailure("malformed_choice")
    if not isinstance(obj, dict) or set(obj) != {"tool"} or not isinstance(obj["tool"], str):
        raise ChoiceFailure("invalid_choice_shape")
    if obj["tool"] not in TOOLS:
        raise ChoiceFailure("tool_not_allowed")
    return obj["tool"]


class Planner(Protocol):
    label: str
    def choose(self, state: Mapping) -> str: ...


class RulesPlanner:
    """Transparent adaptive baseline. No language model or paid calls."""
    label = "deterministic_rules"
    def choose(self, state: Mapping) -> str:
        choices = state["allowedNext"]
        # Exactly one policy-legal next action; observation status controls it.
        return json.dumps({"tool": choices[0]})


class LocalOllamaPlanner:
    """Optional, explicit host integration; no automatic invocation or CLI flag.
    The host must supply the existing shared inference-lock lease and separate
    owner consent. This adapter never creates/guesses a lock or starts Ollama.
    """
    label = "local_ollama"
    MODELS = frozenset({"qwen2.5:3b", "qwen2.5:7b"})
    def __init__(self, *, model: str, owner_consent: bool, shared_lock_lease, timeout_seconds: float = 12):
        if owner_consent is not True or model not in self.MODELS or not callable(shared_lock_lease):
            raise ValueError("explicit consent, approved model and host lock lease required")
        self.model = model
        if type(timeout_seconds) not in (int, float) or not 1 <= timeout_seconds <= 120:
            raise ValueError("model timeout outside allowed range")
        self.shared_lock_lease = shared_lock_lease
        self.timeout_seconds = timeout_seconds
        self.last_selection_source = "none"
        self.model_calls = 0

    def choose(self, state: Mapping) -> str:
        # No document contents, raw API responses, or user address to the model.
        messages = [
            {"role": "system", "content": 'Return only one JSON object with field tool. Select exactly one action from allowedNext (postcode_lookup, record_check, flood_lookup or finish). No extra fields, explanation or facts.'},
            {"role": "user", "content": json.dumps(dict(state), sort_keys=True)},
        ]
        payload = json.dumps({"model": self.model, "messages": messages,
                              "stream": False, "format": "json", "keep_alive": 0,
                              "options": {"temperature": 0, "num_predict": 64, "num_ctx": 1024}}).encode()
        deadline = time.monotonic() + self.timeout_seconds
        self.last_selection_source = "model_request"
        try:
            # Integrator must provide a non-blocking/timeout-bound lease of
            # the project's actual shared inference lock, never a new lock.
            with self.shared_lock_lease():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise ChoiceFailure("planner_deadline")
                opener = build_opener(ProxyHandler({}), NoRedirect())
                req = Request("http://127.0.0.1:11434/api/chat", data=payload,
                              headers={"Content-Type": "application/json"}, method="POST")
                self.model_calls += 1
                with opener.open(req, timeout=remaining) as response:
                    result = _json_object(_bounded_read(response, 64 * 1024, deadline))
                text = result.get("message", {}).get("content")
                _strict_choice(text)
                self.last_selection_source = "local_model"
                return text
        except (OSError, URLError, ToolFailure, ChoiceFailure, TypeError, AttributeError):
            raise ChoiceFailure("local_planner_failed")


class ChoiceOnlyOllamaPlanner(LocalOllamaPlanner):
    """Use local inference only for a genuinely nonforced action choice."""
    label = "local_ollama_choice_only"

    def choose(self, state: Mapping) -> str:
        allowed = state.get("allowedNext")
        if not isinstance(allowed, list) or not allowed or any(action not in TOOLS for action in allowed):
            raise ChoiceFailure("invalid_allowed_actions")
        if len(allowed) == 1:
            self.last_selection_source = "policy"
            return json.dumps({"tool": allowed[0]})
        if self.model_calls >= 1:
            raise ChoiceFailure("model_call_budget")
        return super().choose(state)


def _allowed_next(goal: str, observations: Mapping[str, dict]) -> list[str]:
    p = observations.get("postcode_lookup")
    f = observations.get("flood_lookup")
    if p is None:
        return ["postcode_lookup"]
    if p["status"] != "checked" or goal == "location":
        return ["finish"]
    if goal == "record":
        next_actions = []
        if "record_check" not in observations:
            next_actions.append("record_check")
        if p["data"]["country"] == "England" and f is None:
            next_actions.append("flood_lookup")
        return next_actions or ["finish"]
    if p["data"]["country"] != "England":
        return ["finish"]
    if f is None:
        return ["flood_lookup"]
    return ["finish"]


def _outcome(goal: str, obs: Mapping[str, dict]) -> tuple[str, str]:
    p = obs.get("postcode_lookup")
    if not p:
        return "MISSING", "postcode_not_checked"
    if p["status"] != "checked":
        status = "MISSING" if goal == "record" else p["status"]
        return status, p.get("reason", "postcode_unavailable")
    if goal == "location":
        return ("MISSING", "district_missing") if p["data"]["district"] == "MISSING" else ("checked", "location_source_checked")
    if goal == "record":
        comparison = obs.get("record_check")
        if not comparison or comparison["status"] != "checked":
            return "MISSING", (comparison or {}).get("reason", "record_not_checked")
        if p["data"]["country"] != "England":
            return "MISSING", "record_flood_dataset_england_only"
        flood = obs.get("flood_lookup")
        if not flood or flood["status"] != "checked":
            return "MISSING", (flood or {}).get("reason", "flood_not_checked")
        return comparison["data"]["comparison"], "both_record_and_flood_evidence_checked"
    if p["data"]["country"] != "England":
        return "out_of_scope", "flood_dataset_england_only"
    f = obs.get("flood_lookup")
    if not f:
        return "MISSING", "flood_not_checked"
    if f["status"] == "checked" and p["data"]["district"] == "MISSING":
        return "MISSING", "district_missing"
    return (f["status"], f.get("reason", "both_sources_checked"))


def run_agent(postcode: str, goal: str, *, claimed_district: str | None = None,
              planner: Planner | None = None, transport: Transport | None = None,
              max_steps: int | None = None, deadline_seconds: float = 32.0) -> dict:
    planner = planner or RulesPlanner()
    report = {
        "goal": goal if isinstance(goal, str) and goal in GOALS else "unsupported", "planner": planner.label,
        "verdict": "MISSING", "complete": False, "observations": [],
        "journal": [], "limitations": LIMITATIONS, "reason": "",
    }
    cap = 4 if goal == "record" else 3
    if max_steps is None:
        max_steps = cap
    if not isinstance(goal, str) or goal not in GOALS or type(max_steps) is not int or not 1 <= max_steps <= cap:
        report["reason"] = "invalid_goal_or_budget"
        if goal == "record":
            report["verdict"] = "invalid_input"
        return report
    code, claim, error = validate_request(postcode, goal, claimed_district)
    if error:
        report["reason"] = error
        if goal == "record":
            report["verdict"] = "invalid_input"
        return report
    time_cap = 160 if isinstance(planner, ChoiceOnlyOllamaPlanner) and goal == "record" else 40
    if type(deadline_seconds) not in (int, float) or not 0 < deadline_seconds <= time_cap:
        report["reason"] = "invalid_deadline"
        return report
    deadline = time.monotonic() + deadline_seconds
    transport = transport or PublicTransport()
    obs: dict[str, dict] = {}
    for step in range(1, max_steps + 1):
        if time.monotonic() >= deadline:
            report["reason"] = "deadline"
            break
        allowed = _allowed_next(goal, obs)
        # Planner receives statuses, not source payloads or addresses.
        snapshot = {"goal": goal, "allowedNext": allowed,
                    "observed": {k: v["status"] for k, v in obs.items()},
                    "remainingSteps": max_steps - step + 1}
        try:
            tool = _strict_choice(planner.choose(snapshot))
            if time.monotonic() >= deadline:
                raise ChoiceFailure("deadline")
            if tool in obs:
                raise ChoiceFailure("duplicate_tool")
            if tool not in allowed:
                raise ChoiceFailure("premature_finish" if tool == "finish" else "precondition_failed")
        except ChoiceFailure as e:
            report["reason"] = str(e)
            report["journal"].append({"step": step, "action": "rejected_choice", "outcome": str(e)})
            break
        except Exception:
            report["reason"] = "planner_failed"
            report["journal"].append({"step": step, "action": "rejected_choice", "outcome": "planner_failed"})
            break
        if tool == "finish":
            status, reason = _outcome(goal, obs)
            report.update(verdict=status, reason=reason, complete=status in ("checked", "consistent", "suspicious"))
            entry = {"step": step, "action": tool, "outcome": status}
            if goal == "record":
                entry["allowedBefore"] = allowed
                entry["selectedBy"] = getattr(planner, "last_selection_source", planner.label)
            report["journal"].append(entry)
            break
        try:
            if tool == "postcode_lookup":
                result = postcode_lookup(code, transport, deadline)
            elif tool == "record_check":
                result = record_check(obs["postcode_lookup"]["data"], claim)
            else:
                result = flood_lookup(obs["postcode_lookup"]["data"], transport, deadline)
        except Exception:
            result = _observation(tool, "MISSING", reason="tool_failed")
        obs[tool] = result
        report["observations"].append(result)
        entry = {"step": step, "action": tool, "outcome": result["status"]}
        if result.get("source"):
            entry["source_sha256"] = result["source"]["sha256"]
        if goal == "record":
            entry["allowedBefore"] = allowed
            entry["selectedBy"] = getattr(planner, "last_selection_source", planner.label)
            if tool == "record_check" and result["status"] == "checked":
                entry["derivedFrom"] = "postcode_lookup"
                entry["source_sha256"] = obs["postcode_lookup"]["source"]["sha256"]
        report["journal"].append(entry)
    else:
        report["reason"] = "step_budget_exhausted"
    if isinstance(planner, LocalOllamaPlanner):
        report["modelCalls"] = planner.model_calls
    return report


def report_exit(report: Mapping) -> int:
    if report["verdict"] in ("checked", "consistent", "suspicious"):
        return 0
    if report["verdict"] in ("out_of_scope", "invalid_input") or report["reason"] in ("invalid_postcode", "unexpected_claimed_district"):
        return 2
    return 3


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Read-only property/postcode evidence agent (rules baseline only)")
    parser.add_argument("--postcode", required=True)
    parser.add_argument("--goal", choices=sorted(GOALS), required=True)
    parser.add_argument("--claimed-district", help="Synthetic district only; required for goal record")
    parser.add_argument("--max-steps", type=int, choices=(1, 2, 3, 4))
    args = parser.parse_args(argv)
    report = run_agent(args.postcode, args.goal, claimed_district=args.claimed_district, max_steps=args.max_steps)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return report_exit(report)


if __name__ == "__main__":
    sys.exit(main())
