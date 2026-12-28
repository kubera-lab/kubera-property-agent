import hashlib
import json
import unittest
from contextlib import contextmanager
from urllib.parse import parse_qs, urlsplit
from unittest.mock import patch
from property_record_agent import (
    run_agent, LocalOllamaPlanner, NoRedirect, PublicTransport,
    ToolFailure, ChoiceFailure, _bounded_read,
)
from time import monotonic


def encoded(obj):
    return json.dumps(obj, separators=(",", ":")).encode()


def postcode(country="England", district="Merton", code="CR4 4NN"):
    return encoded({"status": 200, "result": {
        "postcode": code, "country": country, "admin_district": district,
        "longitude": -0.165912, "latitude": 51.402959,
    }})


def features(*zones, matched=None, links=None):
    return encoded({
        "type": "FeatureCollection",
        "features": [{"properties": {"flood_zone": zone}} for zone in zones],
        "numberMatched": len(zones) if matched is None else matched,
        "numberReturned": len(zones), "links": links or [],
    })


class MockTransport:
    def __init__(self, *items):
        self.items = iter(items)
        self.calls = []

    def get(self, url, deadline):
        self.calls.append(url)
        item = next(self.items)
        if isinstance(item, Exception):
            raise item
        return item


class ScriptedPlanner:
    label = "mock_model"
    def __init__(self, *choices):
        self.choices = iter(choices)
        self.snapshots = []

    def choose(self, state):
        self.snapshots.append(dict(state))
        return next(self.choices)


def step(tool):
    return json.dumps({"tool": tool})


class TestAgent(unittest.TestCase):
    def test_location_only_skips_flood(self):
        raw = postcode()
        t = MockTransport((200, raw))
        r = run_agent(" cr4 4nn ", "location", transport=t)
        self.assertEqual(r["verdict"], "checked")
        self.assertTrue(r["complete"])
        self.assertEqual([x["action"] for x in r["journal"]], ["postcode_lookup", "finish"])
        self.assertEqual(len(t.calls), 1)
        self.assertEqual(r["observations"][0]["source"]["sha256"], hashlib.sha256(raw).hexdigest())

    def test_flood_adaptive_real_url_and_empty_is_not_safety(self):
        t = MockTransport((200, postcode()), (200, features()))
        r = run_agent("CR4 4NN", "flood", transport=t)
        self.assertEqual(r["verdict"], "checked")
        self.assertEqual([x["action"] for x in r["journal"]], ["postcode_lookup", "flood_lookup", "finish"])
        q = parse_qs(urlsplit(t.calls[1]).query)
        self.assertEqual(q["filter"], ["S_INTERSECTS(shape, POINT(-0.165912 51.402959))"])
        self.assertEqual(q["filter-lang"], ["cql2-text"])
        self.assertEqual(r["observations"][1]["data"]["mappedZonesIntersectingCentroid"], [])
        self.assertIn("not individual-property risk", r["observations"][1]["data"]["scope"])
        self.assertEqual(len(t.calls), 2)

    def test_fz2_fz3_parser_and_dedup(self):
        t = MockTransport((200, postcode()), (200, features("FZ3", "Flood Zone 2", "3")))
        r = run_agent("CR4 4NN", "flood", transport=t)
        self.assertEqual(r["verdict"], "checked")
        self.assertEqual(r["observations"][1]["data"]["mappedZonesIntersectingCentroid"], [2, 3])

    def test_out_of_scope_scotland_skips_flood(self):
        t = MockTransport((200, postcode(country="Scotland")))
        r = run_agent("CR4 4NN", "flood", transport=t)
        self.assertEqual(r["verdict"], "out_of_scope")
        self.assertEqual(r["reason"], "flood_dataset_england_only")
        self.assertEqual(len(t.calls), 1)

    def test_northern_ireland_no_coordinates(self):
        t = MockTransport((200, postcode(country="Northern Ireland")))
        r = run_agent("CR4 4NN", "location", transport=t)
        self.assertEqual(r["verdict"], "out_of_scope")
        self.assertNotIn("data", r["observations"][0])
        self.assertEqual(len(t.calls), 1)

    def test_invalid_postcode_no_request(self):
        t = MockTransport()
        r = run_agent("https://x", "flood", transport=t)
        self.assertEqual(r["reason"], "invalid_postcode")
        self.assertEqual(t.calls, [])

    def test_postcode_404_missing_no_retry(self):
        t = MockTransport((404, encoded({"status": 404})))
        r = run_agent("CR4 4NN", "flood", transport=t)
        self.assertEqual(r["verdict"], "MISSING")
        self.assertEqual(r["reason"], "postcode_not_found")
        self.assertEqual(len(t.calls), 1)

    def test_upstream_failure_stops(self):
        t = MockTransport(ToolFailure("network_unavailable"))
        r = run_agent("CR4 4NN", "flood", transport=t)
        self.assertEqual(r["verdict"], "MISSING")
        self.assertEqual(r["reason"], "network_unavailable")
        self.assertEqual(len(t.calls), 1)

    def test_postcode_mismatch_fails_closed(self):
        t = MockTransport((200, postcode(code="SW1A 0AA")))
        r = run_agent("CR4 4NN", "flood", transport=t)
        self.assertEqual(r["reason"], "postcode_mismatch")
        self.assertEqual(len(t.calls), 1)

    def test_missing_district_not_complete(self):
        t = MockTransport((200, postcode(district=None)))
        r = run_agent("CR4 4NN", "location", transport=t)
        self.assertEqual(r["reason"], "district_missing")
        self.assertFalse(r["complete"])
        self.assertEqual(r["observations"][0]["data"]["district"], "MISSING")

    def test_partial_or_paginated_response_never_empty_risk(self):
        for partial in (features(matched=1), features(links=[{"rel":"next"}])):
            with self.subTest(partial=partial):
                t = MockTransport((200, postcode()), (200, partial))
                r = run_agent("CR4 4NN", "flood", transport=t)
                self.assertEqual(r["verdict"], "MISSING")
                self.assertEqual(r["reason"], "incomplete_or_invalid_flood_response")
                self.assertNotIn("data", r["observations"][1])

    def test_flood_api_error_no_risk_conclusion(self):
        t = MockTransport((200, postcode()), (503, b"unavailable"))
        r = run_agent("CR4 4NN", "flood", transport=t)
        self.assertEqual(r["reason"], "flood_source_error")
        self.assertEqual(r["verdict"], "MISSING")
        self.assertNotIn("data", r["observations"][1])

    def test_unknown_zone_fails_closed(self):
        t = MockTransport((200, postcode()), (200, features("unknown")))
        r = run_agent("CR4 4NN", "flood", transport=t)
        self.assertEqual(r["reason"], "unknown_flood_zone_value")

    def test_malformed_json_fails_closed(self):
        t = MockTransport((200, b"not JSON"))
        r = run_agent("CR4 4NN", "flood", transport=t)
        self.assertEqual(r["reason"], "malformed_json")

    def test_unsupported_tool_no_call(self):
        t = MockTransport()
        r = run_agent("CR4 4NN", "flood", planner=ScriptedPlanner(step("shell")), transport=t)
        self.assertEqual(r["reason"], "tool_not_allowed")
        self.assertEqual(t.calls, [])

    def test_duplicate_tool_does_not_repeat(self):
        t = MockTransport((200, postcode()))
        plan = ScriptedPlanner(step("postcode_lookup"), step("postcode_lookup"))
        r = run_agent("CR4 4NN", "flood", planner=plan, transport=t)
        self.assertEqual(r["reason"], "duplicate_tool")
        self.assertEqual(len(t.calls), 1)

    def test_premature_finish(self):
        t = MockTransport((200, postcode()))
        plan = ScriptedPlanner(step("postcode_lookup"), step("finish"))
        r = run_agent("CR4 4NN", "flood", planner=plan, transport=t)
        self.assertEqual(r["reason"], "premature_finish")
        self.assertFalse(r["complete"])

    def test_flood_before_location(self):
        t = MockTransport()
        r = run_agent("CR4 4NN", "flood", planner=ScriptedPlanner(step("flood_lookup")), transport=t)
        self.assertEqual(r["reason"], "precondition_failed")
        self.assertEqual(t.calls, [])

    def test_budget_stops_no_extra_request(self):
        t = MockTransport((200, postcode()))
        r = run_agent("CR4 4NN", "flood", max_steps=1, transport=t)
        self.assertEqual(r["reason"], "step_budget_exhausted")
        self.assertEqual(len(t.calls), 1)
        self.assertFalse(r["complete"])

    def test_malformed_output_and_extra_args_rejected(self):
        for choice, reason in [
            ("not-json", "malformed_choice"),
            ('{"tool":"finish","url":"https://unknown.invalid"}', "invalid_choice_shape"),
            ('{"tool":"finish","tool":"postcode_lookup"}', "duplicate_choice_key"),
            ("[1,2]", "invalid_choice_shape"),
        ]:
            with self.subTest(choice=choice):
                t = MockTransport()
                r = run_agent("CR4 4NN", "flood", planner=ScriptedPlanner(choice), transport=t)
                self.assertEqual(r["reason"], reason)
                self.assertEqual(t.calls, [])
                self.assertNotIn(choice, json.dumps(r))

    def test_model_choices_observe_state_without_addresses(self):
        p = ScriptedPlanner(step("postcode_lookup"), step("flood_lookup"), step("finish"))
        r = run_agent("CR4 4NN","flood",planner=p,transport=MockTransport((200,postcode()),(200,features())))
        self.assertEqual(r["verdict"], "checked")
        self.assertEqual(p.snapshots[1]["observed"], {"postcode_lookup":"checked"})
        self.assertEqual(p.snapshots[2]["allowedNext"], ["finish"])
        self.assertNotIn("CR4", json.dumps(p.snapshots))
        self.assertNotIn("reasoning", json.dumps(r))

    def test_unexpected_tool_exception_redacted(self):
        t = MockTransport(RuntimeError("sensitive exception detail"))
        r = run_agent("CR4 4NN","flood", transport=t)
        self.assertEqual(r["reason"], "tool_failed")
        self.assertNotIn("sensitive exception detail", json.dumps(r))

    def test_invalid_goal_no_network(self):
        t = MockTransport()
        r = run_agent("CR4 4NN","buy",transport=t)
        self.assertEqual(r["reason"],"invalid_goal_or_budget")
        self.assertEqual(t.calls, [])

    def test_actual_transport_blocks_nonallowlist_pre_request(self):
        for u in ["http://api.postcodes.io/postcodes/CR44NN", "https://attacker.invalid/x",
                  "https://api.postcodes.io/postcodes/CR44NN?redirect=x",
                  "https://environment.data.gov.uk/geoservices/datasets/04532375-a198-476e-985e-0579a0a11b47/ogc/features/v1/collections/Flood_Zones_2_3_Rivers_and_Sea/items?extra=x"]:
            with self.subTest(url=u):
                with self.assertRaisesRegex(ToolFailure, "url_not_allowed"):
                    PublicTransport().get(u, monotonic()+10)

    def test_redirect_blocked(self):
        with self.assertRaisesRegex(ToolFailure, "redirect_blocked"):
            NoRedirect().redirect_request(None,None,302,"",{},"https://unknown.invalid")

    def test_bounded_response(self):
        class Body:
            headers = {"Content-Length":"100"}
        with self.assertRaisesRegex(ToolFailure,"response_limit"):
            _bounded_read(Body(), 10, monotonic()+1)

    def test_optional_ollama_requires_consent_and_lock(self):
        with self.assertRaises(ValueError):
            LocalOllamaPlanner(model="qwen2.5:3b",owner_consent=False,shared_lock_lease=lambda:None)
        with self.assertRaises(ValueError):
            LocalOllamaPlanner(model="qwen2.5:3b",owner_consent=True,shared_lock_lease=None)

    def test_optional_ollama_adapter_mock_no_real_model(self):
        events=[]
        @contextmanager
        def lease():
            events.append("locked")
            try: yield
            finally: events.append("released")
        class Response:
            headers={}
            def __enter__(self): return self
            def __exit__(self,*args): pass
            def read(self,n):
                if getattr(self,"done",False): return b""
                self.done=True
                return encoded({"message":{"content":step("finish")}})
        class Opener:
            def open(self,req,timeout):
                self_request=req.full_url
                if self_request!="http://127.0.0.1:11434/api/chat": raise AssertionError("not loopback")
                payload=json.loads(req.data)
                if payload["keep_alive"]!=0: raise AssertionError("model not unloaded")
                events.append("mock_request")
                return Response()
        with patch("property_record_agent.build_opener",return_value=Opener()):
            planner=LocalOllamaPlanner(model="qwen2.5:3b",owner_consent=True,shared_lock_lease=lease)
            result=planner.choose({"goal":"location","allowedNext":["finish"],"observed":{"postcode_lookup":"checked"}})
        self.assertEqual(json.loads(result),{"tool":"finish"})
        self.assertEqual(events,["locked","mock_request","released"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
