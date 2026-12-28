import contextlib
import io
import json
import os
import unittest
from unittest.mock import patch

from property_record_agent import (
    run_agent, ChoiceOnlyOllamaPlanner, validate_request,
)
from launch_local_model import main as launch_main, ExistingWindowsLease, LockUnavailable
from test_agent import MockTransport, ScriptedPlanner, postcode, features, step, encoded


class TestRecordGoal(unittest.TestCase):
    def run_order(self, order, claim="Merton", flood_bytes=None):
        t = MockTransport((200, postcode()), (200, features() if flood_bytes is None else flood_bytes))
        planner = ScriptedPlanner(*(step(x) for x in ("postcode_lookup", *order, "finish")))
        result = run_agent("CR4 4NN", "record", claimed_district=claim, planner=planner, transport=t)
        return result, t, planner

    def test_nonforced_record_first(self):
        r, t, p = self.run_order(("record_check", "flood_lookup"))
        self.assertEqual(r["verdict"], "consistent")
        self.assertTrue(r["complete"])
        self.assertEqual(p.snapshots[1]["allowedNext"], ["record_check", "flood_lookup"])
        self.assertEqual(r["journal"][1]["allowedBefore"], ["record_check", "flood_lookup"])
        self.assertEqual([x["action"] for x in r["journal"]], ["postcode_lookup", "record_check", "flood_lookup", "finish"])
        self.assertEqual(len(t.calls), 2)
        self.assertEqual(r["journal"][1]["source_sha256"], r["observations"][0]["source"]["sha256"])

    def test_nonforced_flood_first(self):
        r, t, p = self.run_order(("flood_lookup", "record_check"))
        self.assertEqual(r["verdict"], "consistent")
        self.assertEqual(p.snapshots[1]["allowedNext"], ["record_check", "flood_lookup"])
        self.assertEqual(p.snapshots[2]["allowedNext"], ["record_check"])
        self.assertEqual([x["action"] for x in r["journal"]], ["postcode_lookup", "flood_lookup", "record_check", "finish"])
        self.assertEqual(len(t.calls), 2)

    def test_consistent_or_suspicious_not_fraud(self):
        r, _, _ = self.run_order(("flood_lookup", "record_check"), claim="Croydon")
        self.assertEqual(r["verdict"], "suspicious")
        self.assertTrue(r["complete"])
        comparison = next(x["data"] for x in r["observations"] if x["tool"] == "record_check")
        self.assertEqual(comparison["officialDistrict"], "Merton")
        self.assertEqual(comparison["claimedDistrict"], "Croydon")
        self.assertIn("not fraud", comparison["scope"])
        self.assertEqual(self.run_order(("record_check", "flood_lookup"), claim="  merton  ")[0]["verdict"], "consistent")

    def test_invalid_claim_or_postcode_zero_requests(self):
        for pc, claim in [("INVALID", "Merton"), ("CR4 4NN", None), ("CR4 4NN", "https://abc"), ("CR4 4NN", "x@y.test"), ("CR4 4NN", "\nMerton")]:
            with self.subTest(pc=pc, claim=claim):
                t = MockTransport()
                r = run_agent(pc, "record", claimed_district=claim, transport=t)
                self.assertEqual(r["verdict"], "invalid_input")
                self.assertEqual(t.calls, [])

    def test_finish_premature_after_one_check_refused(self):
        t = MockTransport((200, postcode()))
        p = ScriptedPlanner(step("postcode_lookup"), step("record_check"), step("finish"))
        r = run_agent("CR4 4NN", "record", claimed_district="Merton", planner=p, transport=t)
        self.assertEqual(r["reason"], "premature_finish")
        self.assertFalse(r["complete"])
        self.assertEqual(len(t.calls), 1)

    def test_duplicate_record_check_rejected(self):
        t = MockTransport((200, postcode()))
        p = ScriptedPlanner(step("postcode_lookup"), step("record_check"), step("record_check"))
        r = run_agent("CR4 4NN", "record", claimed_district="Merton", planner=p, transport=t)
        self.assertEqual(r["reason"], "duplicate_tool")
        self.assertEqual(len(t.calls), 1)

    def test_invalid_action_prelocation_refused(self):
        t = MockTransport()
        r = run_agent("CR4 4NN", "record", claimed_district="Merton", planner=ScriptedPlanner(step("record_check")), transport=t)
        self.assertEqual(r["reason"], "precondition_failed")
        self.assertEqual(t.calls, [])

    def test_budget_four_required_for_complete_record(self):
        t = MockTransport((200, postcode()), (200, features()))
        r = run_agent("CR4 4NN", "record", claimed_district="Merton", max_steps=3, transport=t)
        self.assertEqual(r["reason"], "step_budget_exhausted")
        self.assertEqual(r["verdict"], "MISSING")
        self.assertFalse(r["complete"])

    def test_partial_flood_does_not_skip_record_check(self):
        r, _, p = self.run_order(("flood_lookup", "record_check"), flood_bytes=features(matched=2))
        self.assertEqual(p.snapshots[2]["allowedNext"], ["record_check"])
        self.assertEqual(r["verdict"], "MISSING")
        self.assertEqual(r["reason"], "incomplete_or_invalid_flood_response")
        self.assertEqual(r["observations"][-1]["data"]["comparison"], "consistent")

    def test_missing_district_flood_still_legal_but_final_missing(self):
        t = MockTransport((200, postcode(district=None)), (200, features()))
        r = run_agent("CR4 4NN", "record", claimed_district="Merton", transport=t)
        self.assertEqual(r["verdict"], "MISSING")
        self.assertEqual(r["reason"], "official_district_missing")
        self.assertEqual(len(t.calls), 2)

    def test_scotland_record_check_only_and_missing_flood_scope(self):
        t = MockTransport((200, postcode(country="Scotland")))
        r = run_agent("CR4 4NN", "record", claimed_district="Merton", transport=t)
        self.assertEqual(r["verdict"], "MISSING")
        self.assertEqual(r["reason"], "record_flood_dataset_england_only")
        self.assertEqual([x["action"] for x in r["journal"]], ["postcode_lookup", "record_check", "finish"])
        self.assertEqual(len(t.calls), 1)

    def test_record_choice_not_legal_for_legacy_goal(self):
        t = MockTransport((200, postcode()))
        p = ScriptedPlanner(step("postcode_lookup"), step("record_check"))
        r = run_agent("CR4 4NN", "location", planner=p, transport=t)
        self.assertEqual(r["reason"], "precondition_failed")
        self.assertEqual(len(t.calls), 1)

    def test_choice_only_ollama_mock_has_one_model_call_for_each_order(self):
        for choice in ("record_check", "flood_lookup"):
            with self.subTest(choice=choice):
                events = []
                @contextlib.contextmanager
                def lease():
                    events.append("lock_checked")
                    yield
                class Response:
                    headers = {}
                    def __enter__(self): return self
                    def __exit__(self, *args): pass
                    def read(self, n):
                        if getattr(self, "done", False): return b""
                        self.done = True
                        return encoded({"message": {"content": step(choice)}})
                class Opener:
                    def open(self, req, timeout):
                        self_url = req.full_url
                        if self_url != "http://127.0.0.1:11434/api/chat": raise AssertionError(self_url)
                        payload = json.loads(req.data)
                        state = json.loads(payload["messages"][1]["content"])
                        if state["allowedNext"] != ["record_check","flood_lookup"]: raise AssertionError(state)
                        if "CR4" in str(payload) or "Merton" in str(payload): raise AssertionError("claim leaked")
                        events.append("model_mock_call")
                        return Response()
                with patch("property_record_agent.build_opener", return_value=Opener()):
                    planner = ChoiceOnlyOllamaPlanner(model="qwen2.5:3b",owner_consent=True,shared_lock_lease=lease)
                    r = run_agent("CR4 4NN","record",claimed_district="Merton",planner=planner,
                                  transport=MockTransport((200,postcode()),(200,features())))
                self.assertEqual(r["verdict"], "consistent")
                self.assertEqual(r["modelCalls"], 1)
                self.assertEqual(events, ["lock_checked","model_mock_call"])
                self.assertEqual(r["journal"][1]["action"], choice)
                self.assertEqual(r["journal"][1]["selectedBy"], "local_model")
                self.assertEqual(r["journal"][2]["selectedBy"], "policy")

    def test_model_invalid_input_does_not_even_attempt_lock_or_model(self):
        with patch("launch_local_model.ExistingWindowsLease", side_effect=AssertionError("must not lock")):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                rc = launch_main(["--postcode","INVALID","--claimed-district","Merton","--model","qwen2.5:3b",
                                  "--existing-lock","example","--owner-consent"])
        result = json.loads(out.getvalue())
        self.assertEqual(rc,2)
        self.assertEqual(result["verdict"],"invalid_input")
        self.assertEqual(result["modelCalls"],0)

    def test_launcher_consent_required(self):
        with patch("launch_local_model.ExistingWindowsLease", side_effect=AssertionError("must not lock")):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                rc = launch_main(["--postcode","CR4 4NN","--claimed-district","Merton","--model","qwen2.5:3b",
                                  "--existing-lock","example"])
        self.assertEqual(rc,3)
        self.assertEqual(json.loads(out.getvalue())["reason"],"explicit_owner_consent_required")

    @unittest.skipIf(os.name == "nt", "non-Windows fail closed only")
    def test_launcher_non_windows_fails_closed(self):
        with self.assertRaisesRegex(LockUnavailable,"windows_lock_unavailable"):
            with ExistingWindowsLease("not-real").hold():
                raise AssertionError("must not lock")

    def test_model_malformed_output_no_extra_action(self):
        @contextlib.contextmanager
        def lease(): yield
        class Response:
            headers={}
            def __enter__(self): return self
            def __exit__(self,*args): pass
            def read(self,n):
                if getattr(self,"done",False):return b""
                self.done=True
                return encoded({"message":{"content":"bad response"}})
        class Opener:
            def open(self,*args,**kwargs): return Response()
        t = MockTransport((200,postcode()))
        with patch("property_record_agent.build_opener",return_value=Opener()):
            planner = ChoiceOnlyOllamaPlanner(model="qwen2.5:3b",owner_consent=True,shared_lock_lease=lease)
            r = run_agent("CR4 4NN","record",claimed_district="Merton",planner=planner,transport=t)
        self.assertEqual(r["verdict"],"MISSING")
        self.assertEqual(r["reason"],"local_planner_failed")
        self.assertEqual(r["modelCalls"],1)
        self.assertEqual(len(t.calls),1)
        self.assertNotIn("bad response", json.dumps(r))


if __name__=="__main__":
    unittest.main(verbosity=2)
