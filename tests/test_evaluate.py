"""
The evaluation interface and the pre-flight on a network with any equipment: every change, what is
wrong with a request, candidates that fail alone, the ranking, and the HTTP and MCP ways in.
The controller is tests/fake_tfs.py, the engine tests/fake_ns3.py.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

import requests

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT), str(ROOT / "src"), str(ROOT / "tests")]

import ceragon_ns3_twin_runner  # noqa: E402
import ceragon_preflight as pf  # noqa: E402
import tfs_digital_twin_api as twin_api  # noqa: E402
from fake_ns3 import FakeNs3  # noqa: E402
from fake_tfs import SITE_PLAN, FakeTfs, Network as TfsNetwork, operator_network, rule  # noqa: E402
from netmodel.changes import SHAPES, RequestError  # noqa: E402
from netmodel.evaluate import NotSynchronised, _objective, _ranking, equipment_answer, evaluate, network_now  # noqa: E402
from netmodel.kinds import KIND_OF_TYPE  # noqa: E402
from netmodel.model import KINDS  # noqa: E402
from netmodel.plan import SitePlan  # noqa: E402
from netmodel.records import ControllerSilent  # noqa: E402
from netmodel.report import link_results  # noqa: E402
from netmodel.scenario import Conditions, write  # noqa: E402
from tfs_api_client import TfsApiClient  # noqa: E402

NORTH = ["dc-west", "radio-1", "radio-2", "pe-west", "p-north", "pe-east", "mw-1", "mw-2", "campus-east"]
SOUTH = ["dc-west", "radio-1", "radio-2", "pe-west", "p-south", "tp-1", "tp-2", "pe-east", "mw-1", "mw-2", "campus-east"]
CUT = {"op": "fail-link", "link": "pe-west|p-north"}
MOVE = {"op": "move-service", "service": "cam-1", "path": SOUTH}


class TwinCase(unittest.TestCase):
    """A twin synchronised from the invented operator network."""
    source = "rfc8345"
    network = staticmethod(operator_network)

    def setUp(self):
        environment = mock.patch.dict(os.environ)
        environment.start()
        self.addCleanup(environment.stop)
        for name in ("TERAFLOW_URL", "TWIN_SITE_PLAN", "TWIN_EQUIPMENT_DIR", "TWIN_PACKET_BUDGET", "TWIN_MAX_CANDIDATES", "TWIN_URL"):
            os.environ.pop(name, None)
        os.environ["TWIN_PACKET_BUDGET"] = "1e9"            # the planned 8 s, unless a test is about that
        source = mock.patch.object(twin_api, "TOPOLOGY_SOURCE", self.source)
        source.start()
        self.addCleanup(source.stop)
        self.tfs = FakeTfs(self.network())
        self.tfs.__enter__()
        self.addCleanup(self.tfs.__exit__)
        self.twin = twin_api.NetworkDigitalTwinInstance(twin_api.DigitalTwinHttpHandler.default_ndti_id, "test", "unit",
                                                        TfsApiClient(rest_url=self.tfs.url, timeout=5))
        self.twin.sync_from_physical()
        self.ns3 = FakeNs3()

    def ask(self, *changes, **request):
        """The answer about one candidate with these changes."""
        answer = evaluate(self.twin, self.ns3, {"plan": SITE_PLAN, "candidates": [{"id": "c", "changes": list(changes)}], **request})
        return answer["candidates"][0]

    @staticmethod
    def service(candidate, name):
        return next(s for s in candidate["services"] if s["service"] == name)

    @staticmethod
    def link(candidate, sender, receiver):
        return next(lk for lk in candidate["links"] if (lk["from"], lk["to"]) == (sender, receiver))

    def wrong(self, request, field):
        with self.assertRaises(RequestError) as caught:
            evaluate(self.twin, self.ns3, request)
        self.assertEqual(caught.exception.field, field, caught.exception)
        return caught.exception.message


class ChangesTests(TwinCase):
    def test_the_network_as_it_is(self):
        now = self.ask()
        self.assertEqual([(s["service"], s["rate_mbps"], s["throughput_mbps"], s["state"]) for s in now["services"]],
                         [("cam-1", 150, 150, "up"), ("backup", 50, 50, "up"), ("home-1", 100, 100, "up"), ("upload-2", 40, 40, "up"), ("tv", 60, 60, "up")])
        cam = self.service(now, "cam-1")
        self.assertEqual((cam["path"], cam["path_from"], cam["loss_pct"]), (NORTH, "TeraFlowSDN", 0))
        self.assertGreater(cam["p99_delay_ms"], cam["mean_delay_ms"])
        core = self.link(now, "pe-west", "p-north")
        self.assertEqual((core["medium"], core["rate_mbps"], core["state"], core["overloaded"]), ("fibre", 10000, "up", False))
        self.assertAlmostEqual(core["carried_mbps"], (150 + 100 + 60) * 1430 / 1400, places=2)
        self.assertAlmostEqual(core["load_pct"], 3.17, places=2)
        self.assertEqual(self.link(now, "p-south", "pe-west")["carried_mbps"], 0)
        self.assertEqual(self.link(now, "beacon-1", "p-north")["load_pct"], 0)                          # idle, and not simulated
        self.assertNotIn("beacon-1", self.ns3.texts[0])

    def test_add_a_service(self):
        added = self.ask({"op": "add-service", "service": "cam 2", "src": "campus-east", "dst": "dc-west", "rate_mbps": 200},
                         {"op": "add-service", "service": "cam-3", "src": "dc-west", "dst": "campus-east", "bandwidth_mbps": 10, "dscp": 46, "path": SOUTH})
        self.assertEqual((self.service(added, "cam 2")["path"], self.service(added, "cam 2")["path_from"]), (NORTH[::-1], "assumed"))
        self.assertEqual((self.service(added, "cam-3")["path"], self.service(added, "cam-3")["path_from"]), (SOUTH, "request"))
        self.assertIn("flow cam-3 dc-west campus-east 10Mbps dscp=46", self.ns3.texts[0])
        self.assertIn("flow cam_2 campus-east dc-west 200Mbps dscp=34", self.ns3.texts[0])
        self.assertEqual([a["about"] for a in added["assumptions"]], [["cam 2"]])                       # what only this candidate assumes

    def test_remove_and_resize_services(self):
        changed = self.ask({"op": "remove-service", "service": "tv"}, {"op": "resize-service", "service": "cam-1", "rate_mbps": 900},
                           {"op": "resize-service", "service": "no-rate", "rate_mbps": 5})
        self.assertNotIn("tv", [s["service"] for s in changed["services"]])
        self.assertEqual((self.service(changed, "no-rate")["throughput_mbps"], self.service(changed, "cam-1")["throughput_mbps"]), (5, 900))
        cable = self.link(changed, "pe-east", "mw-1")       # 900 + 50 + 5 Mbps and their headers on a cable of 1000
        self.assertEqual((cable["load_pct"], cable["overloaded"]), (97.55, False))

    def test_an_overloaded_link_is_said(self):
        changed = self.ask({"op": "resize-service", "service": "cam-1", "rate_mbps": 1200})
        cable = self.link(changed, "pe-east", "mw-1")
        self.assertEqual((cable["overloaded"], cable["load_pct"]), (True, 100))
        self.assertAlmostEqual(cable["offered_mbps"], 1250 * 1430 / 1400, places=2)
        self.assertLess(self.service(changed, "cam-1")["throughput_mbps"], 1000)

    def test_a_cable_with_another_rate_back_and_what_its_buffer_still_holds(self):
        changes = [{"op": "set-link", "link": "pe-east|mw-1", "rate_mbps": 100, "rate_back_mbps": 10}]
        slow = self.ask(*changes)
        self.assertIn("wire pe-east mw-1 rate=100Mbps rateback=10Mbps delay=15us queue=625kB queueback=30kB medium=copper\n", self.ns3.texts[0])
        # 200 Mbps and headers on 100: each gets its part, also when NS-3 lets the buffer run empty after the traffic
        self.ns3.drained = 1.1
        late = self.ask(*changes)
        for answer in (slow, late):
            got = [self.service(answer, name)["throughput_mbps"] for name in ("cam-1", "backup")]
            self.assertAlmostEqual(sum(got), 100 * 1400 / 1430, delta=0.1)
            self.assertAlmostEqual(got[0] / got[1], 3, delta=0.01)
            self.assertAlmostEqual(self.service(answer, "cam-1")["loss_pct"], 100 * (1 - sum(got) / 200), delta=0.1)
            self.assertEqual(self.service(answer, "tv")["loss_pct"], 0)

    def test_move_a_service(self):
        now, moved = self.ask(), self.ask(MOVE)
        cam = self.service(moved, "cam-1")
        self.assertEqual((cam["path"], cam["path_from"]), (SOUTH, "request"))
        self.assertAlmostEqual(cam["mean_delay_ms"] - self.service(now, "cam-1")["mean_delay_ms"], (608 + 19.9 + 475.5 + 19.9 - 314 - 240.5) / 1000, places=3)

    def test_set_the_rate_of_a_link_by_direction(self):
        slow = self.ask({"op": "set-link", "link": "p-north|pe-west", "rate_mbps": 30, "rate_back_mbps": 500})
        self.assertEqual((self.link(slow, "p-north", "pe-west")["rate_mbps"], self.link(slow, "pe-west", "p-north")["rate_mbps"]), (30, 500))
        self.assertTrue(self.link(slow, "p-north", "pe-west")["overloaded"])
        self.assertLess(self.service(slow, "upload-2")["throughput_mbps"], 40)
        self.assertEqual(self.service(slow, "tv")["throughput_mbps"], 60)

    def test_a_direction_that_is_not_named_keeps_its_rate(self):
        both = lambda answer: (self.link(answer, "pe-east", "cable-1")["rate_mbps"], self.link(answer, "cable-1", "pe-east")["rate_mbps"])  # noqa: E731
        for link, change, rates in (("pe-east|cable-1", {"rate_mbps": 500}, (500, 100)), ("pe-east|cable-1", {"rate_back_mbps": 50}, (1000, 50)),
                                    ("cable-1|pe-east", {"rate_mbps": 50}, (1000, 50)), ("pe-east/cable==cable-1/wan", {"rate_back_mbps": 50}, (1000, 50)),
                                    ("cable-1/wan==pe-east/cable", {"rate_mbps": 50}, (1000, 50))):        # TeraFlowSDN's link for the way back
            self.assertEqual(both(self.ask({"op": "set-link", "link": link, **change})), rates, (link, change))
        alike = self.ask({"op": "set-link", "link": "pe-west|p-north", "rate_mbps": 500})                   # as fast both ways, and it stays so
        self.assertEqual((self.link(alike, "pe-west", "p-north")["rate_mbps"], self.link(alike, "p-north", "pe-west")["rate_mbps"]), (500, 500))
        self.assertEqual(self.service(self.ask({"op": "fail-link", "link": "p-north/w==pe-west/n"}), "cam-1")["state"], "down")

    def test_set_the_floor_and_the_capacity_of_a_radio_link(self):
        self.ask({"op": "set-link", "link": "mw-1|mw-2", "min_modulation": "16-qam", "rate_mbps": 300})
        self.assertIn("capacity=300", self.ns3.texts[0])
        faster = self.ask({"op": "set-link", "link": "mw-1|mw-2", "rate_mbps": 2000})                       # its channel is known, so it gets more carriers
        self.assertIn(" bw=56 carriers=5 ", self.ns3.texts[1])
        self.assertIn("a radio of 18.2 GHz, 5 x 56 MHz, up to 1024QAM, to carry the 2000 Mbps of the link (request)", [a["assumed"] for a in faster["assumptions"]])
        known = {**SITE_PLAN, "links": {**SITE_PLAN["links"], "mw-1|mw-2": {"radio": {"carriers": 1}}}}
        failed = self.ask({"op": "set-link", "link": "mw-1|mw-2", "rate_mbps": 2000}, plan=known)
        self.assertEqual((failed["status"], failed["error"]), ("failed", "its radio carries at most 438 Mbps with the values it has: 18.2 GHz, 56 MHz, up to 1024QAM"))
        self.assertIn("event 0.05 mw-1 mw-2 min-mod 16QAM\nevent 0.05 mw-2 mw-1 min-mod 16QAM\n", self.ns3.texts[0])
        for change, field, word in (({"min_modulation": "MCS4"}, "min_modulation", "goes up to 1024QAM"), ({"min_modulation": "4096QAM"}, "min_modulation", "1024QAM"),
                                    ({"rate_mbps": 10, "rate_back_mbps": 20}, "rate_mbps", "follows from its modulation")):
            failed = self.ask({"op": "set-link", "link": "mw-1|mw-2", **change})
            self.assertEqual((failed["status"], failed["field"]), ("failed", f"candidates[0].changes[0].{field}"))
            self.assertIn(word, failed["error"])
        self.assertIn("no radio link", self.ask({"op": "set-link", "link": "pe-west|p-north", "min_modulation": "QPSK"})["error"])
        self.assertIn("follows from its modulation", self.ask({"op": "set-link", "link": "radio-1|radio-2", "rate_mbps": 100})["error"])

    def test_fail_a_link(self):
        cut = self.ask(CUT)
        cam = self.service(cut, "cam-1")                # its path is TeraFlowSDN's: it waits until someone moves it
        self.assertEqual((cam["state"], cam["throughput_mbps"], cam["loss_pct"], cam["mean_delay_ms"], cam["why"]),
                         ("down", 0, 100, None, "its path uses pe-west/n==p-north/w, which is down"))
        tv = self.service(cut, "tv")                    # nobody gave its path: it is routed, and goes round
        self.assertEqual((tv["state"], tv["path"][4:8]), ("up", ["p-south", "tp-1", "tp-2", "pe-east"]))
        self.assertEqual(self.link(cut, "pe-west", "p-north")["state"], "down")

    def test_a_link_can_be_set_down_and_up(self):
        down = {"op": "set-link", "link": "pe-west/n==p-north/w", "state": "down"}
        self.assertEqual(self.service(self.ask(down), "cam-1")["state"], "down")
        self.assertEqual(self.service(self.ask(down, {"op": "set-link", "link": "pe-west/n==p-north/w", "state": "up"}), "cam-1")["state"], "up")

    def test_fail_a_node(self):
        failed = self.ask({"op": "fail-node", "node": "olt-1"})
        self.assertEqual({(lk["from"], lk["to"]) for lk in failed["links"] if lk["state"] == "down"},
                         {pair for other in ("pe-east", "ont-1", "ont-2") for pair in (("olt-1", other), (other, "olt-1"))})
        self.assertEqual([s["service"] for s in failed["services"] if s["state"] == "down"], ["home-1", "upload-2"])
        self.assertEqual(self.service(failed, "upload-2")["why"], "no way from ont-2 to dc-west")

    def test_a_cut_and_the_way_round_it(self):
        self.assertEqual(self.service(self.ask(CUT, MOVE), "cam-1")["state"], "up")
        self.assertEqual(self.ask(CUT, {**MOVE, "path": NORTH})["error"], "the link from pe-west to p-north is down")


class ParallelLinksTests(TwinCase):
    @staticmethod
    def network():
        net = TfsNetwork()
        for name in ("a", "b"):
            net.device(name, "packet-router", ports={p: "optical" for p in ("p1", "p2", "p3")})
        for i, gbps in enumerate((10, 1, 5), start=1):
            net.link(f"a:p{i}", f"b:p{i}", gbps=gbps)
        net.service("s", "a:p1", "b:p1", 100, ["a:p1", "b:p1"])
        net.service("t", "a:p1", "b:p1", 200, ["a:p2", "b:p2"])
        return net

    def test_a_path_names_the_link_and_the_load_is_on_that_one(self):
        moved = self.ask({"op": "move-service", "service": "s", "path": ["a", {"node": "b", "link": "a/p3==b/p3"}]})
        self.assertEqual((self.service(moved, "s")["links"], self.service(moved, "t")["links"]), (["a/p3==b/p3"], ["a/p2==b/p2"]))
        self.assertIn("route s a b:2\n", self.ns3.texts[0])                # the unused one is not written: p2 is the first, p3 the second
        carried = {lk["link"]: lk["carried_mbps"] for lk in moved["links"] if lk["from"] == "a"}
        self.assertEqual([round(carried[f"a/p{i}==b/p{i}"]) for i in (1, 2, 3)], [0, 204, 102])

    def test_without_a_name_the_first_that_is_up(self):
        moved = self.ask({"op": "fail-link", "link": "a/p1==b/p1"}, {"op": "move-service", "service": "s", "path": ["a", "b"]})
        self.assertEqual(self.service(moved, "s")["links"], ["a/p2==b/p2"])

    def test_two_ends_do_not_name_one_of_several_links(self):
        failed = self.ask({"op": "fail-link", "link": "a|b"})
        self.assertEqual(failed["field"], "candidates[0].changes[0].link")
        self.assertIn("3 links join a and b, name one of them: a/p1==b/p1", failed["error"])


class RequestTests(TwinCase):
    def test_what_is_wrong_with_a_request_is_named(self):
        one = [{"id": "x"}]
        change = lambda **c: {"candidates": [{"id": "ok"}, {"id": "x", "changes": [c]}]}  # noqa: E731
        for request, field, word in (
                ([], "", "JSON object"),
                ({}, "candidates", "missing"),
                ({"candidates": []}, "candidates", "at least one"),
                ({"candidates": one, "candidate": 1}, "candidate", "not known here"),
                ({"candidates": [{"changes": []}]}, "candidates[0].id", "missing"),
                ({"candidates": one + one}, "candidates[1].id", "there twice"),
                ({"candidates": [{"id": str(i)} for i in range(11)]}, "candidates", "at most 10"),
                (change(op="reroute"), "candidates[1].changes[0].op", "must be one of add-service"),
                ({"candidates": [{"id": "x", "changes": ["cut"]}]}, "candidates[0].changes[0]", "must be one of"),
                (change(op="add-service", service="s", src="a", dst="b"), "candidates[1].changes[0].rate_mbps", "missing"),
                (change(op="resize-service", service="s", rate_mbps="fast"), "candidates[1].changes[0].rate_mbps", "must be a number"),
                (change(op="resize-service", service="s", rate_mbps=True), "candidates[1].changes[0].rate_mbps", "must be a number"),
                (change(op="add-service", service="s", src="a", dst="b", rate_mbps=1, dscp=64), "candidates[1].changes[0].dscp", "from 0 to 63"),
                (change(op="move-service", service="s", path=["a"]), "candidates[1].changes[0].path", "list of devices"),
                (change(op="move-service", service="s", path=["a", 7]), "candidates[1].changes[0].path[1]", "must be an object"),
                (change(op="move-service", service="s", path=["a", {"link": "l"}]), "candidates[1].changes[0].path[1].node", "missing"),
                (change(op="set-link", link="l"), "candidates[1].changes[0]", "needs one of rate_mbps"),
                (change(op="set-link", link="l", state="off"), "candidates[1].changes[0].state", "must be one of up, down"),
                (change(op="set-link", link="l", min_modulation="5QAM"), "candidates[1].changes[0].min_modulation", "must be one of BPSK"),
                (change(op="fail-link", link="l", at=3), "candidates[1].changes[0].at", "not known here"),
                ({"candidates": one, "objectives": [{"service": "cam-1", "metric": "jitter", "value": 1}]}, "objectives[0].metric", "throughput_mbps"),
                ({"candidates": one, "objectives": [{"service": "cam-1", "metric": "loss_pct", "op": "eq", "value": 1}]}, "objectives[0].op", "ge"),
                ({"candidates": one, "objectives": [{"service": "nobody", "metric": "loss_pct", "value": 1}]}, "objectives[0].service", "no service 'nobody'"),
                ({"candidates": one, "conditions": {"rain_mmh": -1}}, "conditions.rain_mmh", "from 0 to 300"),
                ({"candidates": one, "conditions": {"rain_window_s": [4, 2]}}, "conditions.rain_window_s", "must end after it starts"),
                ({"candidates": one, "conditions": {"rain_mmh": 5, "rain_window_s": [2, 6], "sim_time_s": 5}}, "conditions.rain_window_s", "ends after the 5 s"),
                ({"candidates": one, "sync": "yes"}, "sync", "true or false")):
            self.assertIn(word, self.wrong(request, field), request)
        self.assertEqual(self.ns3.texts, [])                        # nothing ran

    def test_a_candidate_that_does_not_fit_fails_alone(self):
        answer = evaluate(self.twin, self.ns3, {"plan": SITE_PLAN, "candidates": [
            {"id": "as-is"},
            {"id": "gap", "changes": [{**MOVE, "path": ["dc-west", "pe-east", "campus-east"]}]},
            {"id": "elsewhere", "changes": [{**MOVE, "path": SOUTH[:-1]}]},
            {"id": "twice", "changes": [{**MOVE, "path": ["dc-west", "radio-1", "dc-west"]}]},
            {"id": "who", "changes": [CUT, {"op": "remove-service", "service": "nobody"}]},
            {"id": "where", "changes": [{"op": "add-service", "service": "n", "src": "dc-west", "dst": "moon", "rate_mbps": 1}]},
            {"id": "exists", "changes": [{"op": "add-service", "service": "tv", "src": "dc-west", "dst": "ont-1", "rate_mbps": 1}]},
            {"id": "which", "changes": [{"op": "fail-link", "link": "pe-west|pe-east"}]},
            {"id": "moved", "changes": [MOVE]}]})
        self.assertEqual({c["id"]: c["status"] for c in answer["candidates"] if c["status"] != "failed"}, {"as-is": "simulated", "moved": "simulated"})
        self.assertEqual({c["id"]: (c["field"], c["error"]) for c in answer["candidates"] if c["status"] == "failed"}, {
            "gap": ("candidates[1].changes[0].path[1]", "no link from dc-west to pe-east"),
            "elsewhere": ("candidates[2].changes[0].path[9]", "it ends at mw-2, the service at campus-east"),
            "twice": ("candidates[3].changes[0].path[2]", "it passes dc-west twice"),
            "who": ("candidates[4].changes[1].service", "no service 'nobody' in the network"),
            "where": ("candidates[5].changes[0].dst", "no device 'moon' in the network"),
            "exists": ("candidates[6].changes[0].service", "'tv' exists already: resize it or move it"),
            "which": ("candidates[7].changes[0].link", "no link 'pe-west|pe-east' in the network")})
        self.assertEqual([r["id"] for r in answer["ranking"]], ["as-is", "moved"])

    def test_a_run_that_fails_fails_its_candidate_and_no_engine_fails_the_request(self):
        self.ns3.refuse = "flow late"
        late = {"op": "add-service", "service": "late", "src": "dc-west", "dst": "campus-east", "rate_mbps": 1}
        answer = evaluate(self.twin, self.ns3, {"candidates": [{"id": "ok"}, {"id": "late", "changes": [late]}]})
        self.assertEqual([(c["status"], c.get("error")) for c in answer["candidates"]], [("simulated", None), ("failed", "the run took too long")])
        twice = evaluate(self.twin, self.ns3, {"candidates": [{"id": "ok"}, {"id": "late", "changes": [late]}, {"id": "again", "changes": [late]}]})
        self.assertEqual(([c["status"] for c in twice["candidates"]], twice["basis"]["runs"]), (["simulated", "failed", "failed"], 2))
        self.ns3.refuse = "flow"
        with self.assertRaisesRegex(RuntimeError, "took too long"):
            evaluate(self.twin, self.ns3, {"candidates": [{"id": "ok"}]})

    def test_traffic_nobody_can_simulate_is_refused_and_does_not_shorten_the_others(self):
        os.environ["TWIN_PACKET_BUDGET"] = "2000000"
        wrong_unit = {"op": "resize-service", "service": "cam-1", "rate_mbps": 900000}
        answer = evaluate(self.twin, self.ns3, {"candidates": [{"id": "as-is"}, {"id": "bit/s?", "changes": [wrong_unit]}]})
        self.assertEqual([c["status"] for c in answer["candidates"]], ["simulated", "failed"])
        self.assertIn("too many to simulate one by one", answer["candidates"][1]["error"])
        self.assertGreater(answer["simulation"]["sim_time_s"], 7)

    def test_a_run_that_answers_another_question_fails(self):
        """NS-3 left something out, or in replay mode only a run with other rates was recorded."""
        replay = {"exact": False, "flows": [{"name": "cam-1", "requested_mbps": 900.0, "recorded_mbps": 150.0}, {"name": "tv", "requested_mbps": 60.0, "recorded_mbps": 60.0}]}
        slice_ = {"candidate": {"slice_id": "n", "src": "dc-west", "dst": "ont-1", "bandwidth_mbps": 10}, "plan": SITE_PLAN}
        for more, word in (({"errors": ["line 3: route x: no link from a to b"]}, "line 3: route x"),
                           ({"execution": {"replay": replay}}, "the nearest one has cam-1 150 instead of 900 Mbps")):
            run = lambda text, more=more, **k: {**FakeNs3().run(text), **more}  # noqa: E731
            with mock.patch.object(self.ns3, "run", run):
                with self.assertRaisesRegex(RuntimeError, word):
                    evaluate(self.twin, self.ns3, {"candidates": [{"id": "x"}]})
                with self.assertRaisesRegex(RuntimeError, word):
                    pf.run_preflight(self.twin, self.ns3, slice_)
        exact = lambda text, **k: {**FakeNs3().run(text), "execution": {"replay": {"exact": True}}}  # noqa: E731
        with mock.patch.object(self.ns3, "run", exact):
            self.assertEqual(self.ask()["status"], "simulated")

    def test_a_controller_that_is_back_is_asked_again(self):
        """The offline descriptors stood in for it once. From its next answer on, everything comes from the controller."""
        stale = operator_network()
        stale.services = [s for s in stale.services if s["name"] == "backup"]
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8") as f:
            json.dump(stale.descriptors(), f)
        self.addCleanup(os.unlink, f.name)
        for source in ("rfc8345", "tfs-api"):
            self.twin.tfs_client = TfsApiClient(rest_url=self.tfs.url, timeout=5, descriptor_fallback_path=f.name)
            seen = []
            for self.tfs.silent in (True, False):
                with mock.patch.object(twin_api, "TOPOLOGY_SOURCE", source):
                    self.twin.sync_from_physical()
                seen.append((self.twin.topology_source, [s["service"] for s in self.ask()["services"]]))
            self.assertEqual(seen, [("descriptors", ["backup"]), (source, ["cam-1", "backup", "home-1", "upload-2", "tv"])])

    def test_an_objective_for_a_service_that_is_no_traffic_says_why(self):
        self.tfs.network.service("local", "pe-west:n", "pe-west:s", 10)
        message = self.wrong({"candidates": [{"id": "x"}], "objectives": [{"service": "local", "metric": "loss_pct", "value": 1}]}, "objectives[0].service")
        self.assertIn("both its ends are at pe-west", message)

    def test_services_are_read_now_and_a_silent_controller_is_no_empty_network(self):
        self.tfs.network.services[0]["service_constraints"][1]["sla_capacity"]["capacity_gbps"] = 0.02
        self.assertEqual(self.service(self.ask(), "cam-1")["rate_mbps"], 20)
        self.tfs.silent = True
        with self.assertRaisesRegex(RuntimeError, "TeraFlowSDN's API does not answer"):
            self.ask()
        self.twin.topology_shadow = {}
        with self.assertRaises(NotSynchronised):
            self.ask()


class AnswerTests(TwinCase):
    REQUEST = {"request_id": "r-1", "plan": SITE_PLAN, "conditions": {"rain_mmh": 40},
               "objectives": [{"service": "cam-1", "metric": "throughput_mbps", "op": "ge", "value": 150},
                              {"service": "cam-1", "metric": "mean_delay_ms", "op": "<=", "value": 1}],
               "candidates": [{"id": "cut", "changes": [CUT]}, {"id": "as-is"}, {"id": "also-as-is", "changes": []}, {"id": "moved", "changes": [CUT, MOVE]}]}

    def test_objectives_ranking_basis_and_equal_scenarios(self):
        answer = evaluate(self.twin, self.ns3, self.REQUEST)
        by_id = {c["id"]: c for c in answer["candidates"]}
        self.assertEqual([(o["value"], o["margin"], o["verdict"]) for o in by_id["cut"]["objectives"]], [(0, -150, "missed"), (None, None, "missed")])
        throughput, delay = by_id["as-is"]["objectives"]
        self.assertEqual((throughput["op"], throughput["target"], throughput["margin"], throughput["verdict"]), ("ge", 150, 0, "met"))
        self.assertEqual((delay["op"], delay["verdict"], delay["margin"]), ("le", "met", round(1 - delay["value"], 4)))
        self.assertEqual(by_id["moved"]["objectives"][1]["verdict"], "missed")                      # the way round is longer than 1 ms
        self.assertEqual([(r["rank"], r["id"], r["objectives_missed"], r["services_short"]) for r in answer["ranking"]],
                         [(1, "as-is", 0, []), (2, "also-as-is", 0, []), (3, "moved", 1, ["home-1"]), (4, "cut", 2, ["cam-1", "home-1"])])
        self.assertEqual((answer["insight"], answer["request_id"]), ("simulated", "r-1"))
        self.assertEqual({k: answer["basis"][k] for k in ("topology_source", "engine", "runs", "twin_synced_at")},
                         {"topology_source": "rfc8345", "engine": "fake ns-3", "runs": 3, "twin_synced_at": self.twin.last_sync_time})
        self.assertEqual(len(self.ns3.texts), 3)                                                    # four candidates, two of them equal
        self.assertEqual(answer["services_not_simulated"], [{"service": "no-rate", "reason": "no committed bandwidth"}])
        routers = next(a for a in answer["assumptions"] if a["assumed"].startswith("generic router values"))
        self.assertEqual(routers["about"], ["p-north", "p-south", "pe-east", "pe-west"])            # said once
        self.assertIn("an equipment file", routers["set"])
        self.assertEqual(self.tfs.methods(), ["GET"])

    def test_a_service_has_its_rate_at_99_percent_of_it(self):
        network = network_now(self.twin, SitePlan(SITE_PLAN))
        goal = {"service": "cam-1", "metric": "throughput_mbps", "op": "ge", "value": 150.0}
        for got, verdict in ((149.0, "met"), (148.0, "missed"), (140.0, "missed")):
            self.assertEqual(_objective(goal, network, [{"service": "cam-1", "throughput_mbps": got}])["verdict"], verdict)

    def test_a_radio_is_overloaded_at_its_worst_moment(self):
        scenario = write(network_now(self.twin, SitePlan(SITE_PLAN)), Conditions())
        report = self.ns3.run(scenario.text)
        for link in report["links"]:
            link["min_capacity_mbps"] = 100.0                       # 5000 on average, and 200 Mbps of services
        hop = next(lk for lk in link_results(scenario, report) if (lk["from"], lk["to"]) == ("mw-1", "mw-2"))
        self.assertEqual((hop["overloaded"], hop["lowest_rate_mbps"], hop["rate_mbps"]), (True, 100, 5000))

    def test_the_storm_window_moves_with_the_simulated_time(self):
        def window(conditions, plan=None):
            answer = evaluate(self.twin, self.ns3, {"candidates": [{"id": "x"}], "plan": plan or {}, "conditions": {"rain_mmh": 80, **conditions}})
            return answer["conditions"]["rain_window_s"], re.findall(r"^rain .*", self.ns3.texts[-1], re.M)
        self.assertEqual(window({}), ([2, 6], ["rain 2 4 80"]))
        self.assertEqual(window({"sim_time_s": 3}), ([0.75, 2.25], ["rain 0.75 1.5 80"]))
        self.assertEqual(window({"sim_time_s": 4}, {"rain_window_s": [1, 5], "sim_time_s": 10}), ([0.4, 2], ["rain 0.4 1.6 80"]))
        self.assertEqual(window({"sim_time_s": 3, "rain_window_s": [1, 2]}), ([1, 2], ["rain 1 1 80"]))
        self.assertEqual(window({}, {"sim_time_s": 4}), ([1, 3], ["rain 1 2 80"]))

    def test_the_site_plans_weather_has_the_same_limits(self):
        for plan, message in (({"sim_time_s": -5}, "site plan sim_time_s: must be a number from 1 to 60"), ({"design_rain_mmh": 5000}, "site plan design_rain_mmh: must be"),
                              ({"rain_window_s": 5}, "site plan rain_window_s: must be [from, to]"), ({"rain_window_s": [6, 2]}, "must end after it starts"),
                              ({"rain_window_s": [2, 9]}, "site plan rain_window_s ends after the 8 s")):
            with self.assertRaisesRegex(ValueError, re.escape(message)):
                evaluate(self.twin, self.ns3, {"candidates": [{"id": "x"}], "plan": plan})

    def test_the_class_of_a_service_is_told_and_can_be_set(self):
        told = lambda answer: next((a["about"] for a in answer["assumptions"] if a["assumed"].startswith("best effort, DSCP 0")), [])  # noqa: E731
        ask = {"plan": SITE_PLAN, "candidates": [{"id": "x", "changes": [{"op": "resize-service", "service": "cam-1", "rate_mbps": 150, "dscp": 46}]}]}
        self.assertEqual(told(evaluate(self.twin, self.ns3, ask)), ["cam-1", "backup", "home-1", "upload-2", "tv"])
        self.assertIn("flow cam-1 dc-west campus-east 150Mbps dscp=46", self.ns3.texts[-1])
        answer = evaluate(self.twin, self.ns3, {**ask, "plan": {**SITE_PLAN, "services": {name: {"dscp": 10} for name in ("cam-1", "tv")}}})
        self.assertEqual(told(answer), ["backup", "home-1", "upload-2"])
        self.assertIn("flow tv dc-west cable-1 60Mbps dscp=10", self.ns3.texts[-1])

    def test_chance_does_not_rank(self):
        def simulated(name, margin, load, changes):
            return {"id": name, "status": "simulated", "changes": [{}] * changes, "services": [], "links": [{"load_pct": load, "overloaded": False}],
                    "objectives": [{"verdict": "met", "margin": margin, "target": 150.0}]}
        order = lambda *candidates: [r["id"] for r in _ranking([simulated(*c) for c in candidates])]  # noqa: E731
        self.assertEqual(order(("moved", 0.0, 46.9, 1), ("as-is", -0.05, 47.1, 0)), ["as-is", "moved"])
        self.assertEqual(order(("as-is", 10.0, 47, 0), ("wider", 30.0, 47, 2), ("emptier", 10.0, 20, 2)), ["wider", "emptier", "as-is"])

    def test_the_weather_is_the_requests_or_the_site_plans(self):
        answer = evaluate(self.twin, self.ns3, self.REQUEST)
        self.assertEqual((answer["conditions"]["rain_mmh"], answer["conditions"]["rain_from"]), (40, "request"))
        answer = evaluate(self.twin, self.ns3, {"candidates": [{"id": "x"}]})
        self.assertEqual((answer["conditions"]["rain_mmh"], answer["conditions"]["rain_from"]), (60, "site plan"))
        self.assertIn("the weather", [a for entry in answer["assumptions"] for a in entry["about"]])
        self.assertIn("rain ", self.ns3.texts[-1])
        evaluate(self.twin, self.ns3, {"candidates": [{"id": "x"}], "conditions": {"rain_mmh": 0}})
        self.assertNotIn("rain ", self.ns3.texts[-1])

    def test_run_time_is_bounded_and_the_answer_says_what_that_cost(self):
        os.environ["TWIN_PACKET_BUDGET"] = "250000"
        answer = evaluate(self.twin, self.ns3, self.REQUEST)
        self.assertTrue(answer["simulation"]["shortened"])
        sim_time = answer["simulation"]["sim_time_s"]
        self.assertEqual(set(self.ns3.times), {(sim_time, round(sim_time / 80, 4))})                # all candidates alike
        self.assertIn("TWIN_PACKET_BUDGET", answer["simulation"]["why"])
        self.assertIn("buffers hold", answer["simulation"]["why"])
        self.assertIn("the buffers of the radios are shortened like the storm", answer["simulation"]["why"])
        dry = evaluate(self.twin, self.ns3, {**self.REQUEST, "conditions": {"rain_mmh": 0}})
        self.assertNotIn("the storm, to", dry["simulation"]["why"])
        self.assertLessEqual(max(c["run"]["packets_over_links"] for c in answer["candidates"]), 250000)
        os.environ["TWIN_MAX_CANDIDATES"] = "3"
        self.assertIn("at most 3", self.wrong(self.REQUEST, "candidates"))

    def test_the_scenario_comes_along_when_asked_for(self):
        self.assertNotIn("scenario", self.ask())
        self.assertEqual(self.ask(with_scenario=True)["scenario"], self.ns3.texts[-1])

    def test_how_every_part_is_simulated(self):
        answer = equipment_answer(self.twin)
        devices, links = {d["name"]: d for d in answer["devices"]}, {lk["name"]: lk for lk in answer["links"]}
        self.assertEqual((len(devices), len(links)), (17, 17))
        self.assertEqual((devices["p-north"]["kind"], devices["p-north"]["vendor"], devices["p-north"]["profile"], devices["p-north"]["forwarding_us"]),
                         ("router", "Halden Networks", "router", 20))
        self.assertIn("IP-50E", links["radio-1/rf-sector-1==radio-2/rf-sector-1"]["simulated_as"])
        self.assertEqual(links["mw-1/air==mw-2/air"]["radio"]["frequency_mhz"], 18200)
        self.assertEqual((links["olt-1/pon-1==ont-1/pon"]["shared"], links["olt-1/pon-1==ont-1/pon"]["rate_back_mbps"]), (True, 1244))
        self.assertEqual(links["pe-west/n==p-north/w"]["from"]["medium"], "TeraFlowSDN link type")
        self.assertIn("beacon-1", [a for entry in answer["assumptions"] for a in entry["about"]])
        self.assertNotIn("192.0.2.1", json.dumps(answer))                                           # no addresses, no rules of the devices


class PreflightOfAnyNetworkTests(TwinCase):
    def preflight(self, candidate, **body):
        return pf.run_preflight(self.twin, self.ns3, {"plan": SITE_PLAN, "candidate": {"src": "dc-west", "dst": "campus-east", **candidate}, **body})

    def test_a_slice_that_fits_and_one_that_does_not(self):
        fits = self.preflight({"slice_id": "new 1", "bandwidth_mbps": 300, "max_latency_ms": 5, "acm_floor": "16QAM"})
        self.assertEqual((fits["verdict"], fits["insight"], fits["network"]["path"]), ("pass", "simulated", NORTH))
        self.assertEqual([c["id"] for c in fits["checks"]], ["bandwidth", "latency", "loss", "acm_floor", "existing:cam-1", "existing:backup",
                                                             "existing:home-1", "existing:upload-2", "existing:tv"])
        before, after = fits["scenarios"]["before"]["twin_text"], fits["scenarios"]["after"]["twin_text"]
        self.assertNotIn("new_1", before)
        self.assertIn("route new_1 " + " ".join(NORTH), after)
        self.assertIn("route cam-1 " + " ".join(NORTH), before)                                     # the path TeraFlowSDN holds
        self.assertIn("event 0.05 mw-1 mw-2 min-mod 16QAM", after)
        self.assertNotIn("min-mod", before)
        self.assertTrue(fits["assumptions"])
        held = self.preflight({"slice_id": "big", "bandwidth_mbps": 900})
        self.assertEqual(held["verdict"], "fail")
        self.assertLessEqual({"bandwidth", "loss", "existing:cam-1", "existing:backup"}, {c["id"] for c in held["checks"] if not c["ok"]})

    def test_services_left_out_and_resized(self):
        answer = self.preflight({"bandwidth_mbps": 10}, exclude=["tv"], overrides={"cam-1": {"bandwidth_mbps": 20}})
        self.assertEqual({s["service"]: s["rate_mbps"] for s in answer["network"]["existing_services"]}, {"cam-1": 20, "backup": 50, "home-1": 100, "upload-2": 40})
        self.assertIn({"service": "tv", "reason": "left out by the request (what-if)"}, answer["network"]["ignored_services"])

    def test_every_service_is_in_one_of_the_two_lists(self):
        def lists(**body):
            network = self.preflight({"bandwidth_mbps": 10}, **body)["network"]
            return [s["service"] for s in network["existing_services"]], {x["service"]: x["reason"] for x in network["ignored_services"]}
        left_out, no_rate = "left out by the request (what-if)", "no committed bandwidth"
        self.assertEqual(lists(exclude=["tv"], overrides={"tv": {"bandwidth_mbps": 5}})[1], {"no-rate": no_rate, "tv": left_out})
        self.assertEqual(lists(overrides={"tv": {"bandwidth_mbps": 0}}), (["cam-1", "backup", "home-1", "upload-2"], {"no-rate": no_rate, "tv": no_rate}))
        self.assertEqual(lists(overrides={"no-rate": {"bandwidth_mbps": 5}}), (["cam-1", "backup", "home-1", "upload-2", "tv", "no-rate"], {}))

    def test_a_bandwidth_that_is_none_is_refused(self):
        for wrong in ({"bandwidth_mbps": 0}, {"bandwidth_mbps": -5}, {"bandwidth_mbps": "nan"}, {"bandwidth_mbps": 10, "dscp": 200}):
            with self.assertRaisesRegex(ValueError, "needs a bandwidth_mbps above 0"):
                self.preflight(wrong)
        os.environ["TWIN_PACKET_BUDGET"] = "2000000"
        with self.assertRaisesRegex(ValueError, "too many to simulate one by one"):
            self.preflight({"bandwidth_mbps": 900000})

    def test_without_the_services_that_are_there_there_is_no_verdict(self):
        self.tfs.lacks = "/services"
        with self.assertRaisesRegex(ControllerSilent, "404"):
            self.preflight({"bandwidth_mbps": 10})
        self.tfs.silent = True
        with self.assertRaisesRegex(ControllerSilent, "503"):
            self.preflight({"bandwidth_mbps": 10})

    def test_a_controller_that_hangs_is_asked_once(self):
        asked = []

        def hang(url, **kwargs):
            asked.append(url)
            raise requests.exceptions.ReadTimeout("timed out")
        with mock.patch.object(self.twin.tfs_client._session, "get", hang):
            with self.assertRaisesRegex(ControllerSilent, "timed out"):
                self.preflight({"bandwidth_mbps": 10})
            self.assertEqual(len(asked), 1)
            resources = twin_api.tmf639_resources(self.twin)       # the devices of the last sync
            self.assertEqual((len(asked), len(resources)), (2, 17))

    def test_wrong_ends_are_refused(self):
        with self.assertRaisesRegex(ValueError, "no device 'moon'"):
            self.preflight({"dst": "moon", "bandwidth_mbps": 1})

    def test_a_network_of_sites_and_our_radios_is_written_as_before(self):
        net = TfsNetwork()
        net.device("hq", "emu-datacenter", ports={"eth1": "copper", "eth2": "copper"})
        net.device("plant", "client", ports={"eth1": "copper", "eth2": "copper"})
        for name in ("r-1", "r-2", "r-3", "r-4"):
            net.device(name, "ceragon-wireless", "DEVICEDRIVER_CERAGON", {"rf-sector-1": "radio-v-band", "eth1": "ethernet-10g"},
                       rules=[pf_rule("MH-T265")])
        for a, b in (("hq:eth1", "r-1:eth1"), ("r-1:rf-sector-1", "r-2:rf-sector-1"), ("r-2:eth1", "plant:eth1")):
            net.link(a, b)
        net.service("old", "hq:eth1", "plant:eth1", 100, ["hq:eth1", "r-1:eth1", "r-1:rf-sector-1", "r-2:rf-sector-1", "r-2:eth1", "plant:eth1"])
        self.tfs.network = net
        self.twin.sync_from_physical()
        ask = {"plan": {"hop_distance_m": 180}, "candidate": {"slice_id": "new", "src": "hq", "dst": "plant", "bandwidth_mbps": 200}}
        answer = pf.run_preflight(self.twin, self.ns3_for_plain(), ask)
        self.assertEqual(answer["scenarios"]["after"]["twin_text"], (
            "# pre-flight AFTER: provisioned services + slice new\n"
            "# topology: the twin's last sync from TeraFlowSDN; radios: TFS-API inventory;\n"
            "# conditions: site plan (design rain 60 mm/h between t=2s and t=6s)\n"
            "node hq             host           0.0     0.0\n"
            "node r-1            MH-T265       10.0     0.0\n"
            "node r-2            MH-T265      190.0     0.0\n"
            "node plant          host         200.0     0.0\n"
            "node r-3            host           0.0   500.0\n"          # no radio link yet, so RFC 8345 does not show a radio
            "node r-4            host           0.0  1000.0\n"
            "wire hq r-1 rate=10Gbps\nwire r-2 plant rate=10Gbps\n"
            "link r-1 r-2 model=MH-T265 distance=180\n"
            "flow old hq plant 100Mbps dscp=0 start=0.5 stop=7.5\n"
            "flow new hq plant 200Mbps dscp=34 start=0.5 stop=7.5\n"
            "rain 2 6 60\n"))
        self.assertEqual(sorted(answer), ["candidate", "checks", "engine", "insight", "lowest_modulation", "network", "plan", "scenarios", "summary", "verdict"])
        # a second way round: now the path TeraFlowSDN holds has to be said
        for a, b in (("hq:eth2", "r-3:eth1"), ("r-3:rf-sector-1", "r-4:rf-sector-1"), ("r-4:eth1", "plant:eth2")):
            net.link(a, b)
        self.twin.sync_from_physical()
        answer = pf.run_preflight(self.twin, self.ns3_for_plain(), ask)
        self.assertIn("\nroute old hq r-1 r-2 plant\n", answer["scenarios"]["after"]["twin_text"])
        self.assertNotIn("route new", answer["scenarios"]["after"]["twin_text"])
        self.assertNotIn("services_unknown", answer["network"])
        self.tfs.lacks = "/services"                                # here it answers as it always did, and says what it lacks
        answer = pf.run_preflight(self.twin, self.ns3_for_plain(), ask)
        self.assertEqual(answer["network"]["existing_services"], [])
        self.assertIn("404", answer["network"]["services_unknown"])

    @staticmethod
    def ns3_for_plain():
        engine = mock.Mock()
        engine.run.side_effect = lambda text, sim_time: {"flows": [], "links": [], "timeline": []}       # called as it always was
        return engine


def pf_rule(model):
    return {"custom": {"resource_key": "/device/hardware_info", "resource_value": json.dumps({"model": model})}}


class WaysInTests(TwinCase):
    """HTTP and MCP."""

    def setUp(self):
        super().setUp()
        handler = twin_api.DigitalTwinHttpHandler
        for patch in (mock.patch.object(handler, "ndti_manager", {self.twin.instance_id: self.twin}), mock.patch.object(handler, "log_message", lambda *a: None),
                      mock.patch.object(ceragon_ns3_twin_runner, "CeragonNs3TwinRunner", lambda: self.ns3)):
            patch.start()
            self.addCleanup(patch.stop)
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=httpd.serve_forever, args=(0.02,), daemon=True).start()
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)
        self.url = f"http://127.0.0.1:{httpd.server_address[1]}"

    def call(self, path, body=None):
        data = body if isinstance(body, (bytes, type(None))) else json.dumps(body).encode()
        try:
            with urllib.request.urlopen(urllib.request.Request(self.url + path, data=data), timeout=20) as resp:
                return resp.status, json.load(resp)
        except urllib.error.HTTPError as error:
            with error:
                return error.code, json.load(error)

    def test_evaluate_over_http(self):
        status, answer = self.call("/api/v1/twin/evaluate", {"plan": SITE_PLAN, "candidates": [{"id": "as-is"}], "sync": True})
        self.assertEqual((status, answer["candidates"][0]["status"]), (200, "simulated"))
        self.assertEqual(self.call("/api/v1/twin/evaluate", {"candidates": [{"id": "x", "changes": [{"op": "?"}]}]})[1]["field"], "candidates[0].changes[0].op")
        self.assertEqual(self.call("/api/v1/twin/evaluate", b"{not json"), (400, {"error": "the request is not JSON", "field": ""}))
        self.assertEqual(self.call("/api/v1/twin/evaluate", {"instance_id": "another", "candidates": [{"id": "x"}]})[0], 404)
        self.tfs.silent = True
        self.assertEqual(self.call("/api/v1/twin/evaluate", {"candidates": [{"id": "x"}]})[0], 502)
        self.twin.topology_shadow = {}
        self.assertEqual(self.call("/api/v1/twin/evaluate", {"candidates": [{"id": "x"}]})[0], 409)

    def test_the_preflight_has_a_neutral_name_and_keeps_its_first_ones(self):
        ask = {"candidate": {"slice_id": "n", "src": "dc-west", "dst": "ont-1", "bandwidth_mbps": 10}}
        answers = [self.call(path, ask) for path in ("/api/v1/twin/preflight", "/api/v1/dti/ceragon/preflight", "/api/v1/digital-twin/ceragon/preflight")]
        self.assertEqual({(status, answer["verdict"]) for status, answer in answers}, {(200, "pass")})

    def test_equipment_module_and_inventory(self):
        self.assertEqual(len(self.call("/api/v1/twin/equipment")[1]["devices"]), 17)
        status, card = self.call("/api/v1/twin/module")
        self.assertEqual((status, card["reads_only"], card["covers"]["drivers"], card["engine"]["engine"]), (200, True, 23, "fake ns-3"))
        resources = {r["name"]: {c["name"]: c["value"] for c in r["resourceCharacteristic"]} for r in self.call("/api/v1/tmf/tmf639/resource")[1]}
        self.assertEqual((resources["pe-west"]["vendor"], resources["radio-1"]["model"], resources["mw-1"]["frequency_band_ghz"], resources["cable-1"]["vendor"]),
                         ("Halden Networks", "IP-50E", 18.2, "unknown"))
        self.assertNotIn("telemetry", {name for values in resources.values() for name in values})          # the controller holds none
        self.tfs.network.devices[2]["device_config"]["config_rules"].append(rule("/device/operating_parameters", {"rx_rssi_dbm": -51}))
        self.twin.sync_from_physical()
        radio = next(r for r in self.call("/api/v1/tmf/tmf639/resource")[1] if r["name"] == "radio-1")["resourceCharacteristic"]
        self.assertEqual(next(c["value"]["rx_rssi_dbm"] for c in radio if c["name"] == "telemetry"), -51)
        fade = self.call("/what-if", {"perturbations": [{"type": "rain_fade", "device_uuid": "mw-1"}]})[1]["predicted_impacts"][0]
        self.assertEqual(fade["predicted_snr_db"], 9.81)            # the older what-if keeps its fixed values
        self.twin.topology_shadow = {}
        self.assertEqual((self.call("/api/v1/twin/equipment")[0], self.call("/api/v1/tmf/tmf639/resource")[1]), (409, []))

    def test_the_mcp_tool_is_the_same_call(self):
        import twin_mcp
        ask = {"candidates": [{"id": "as-is"}], "conditions": {"rain_mmh": 0}, "request_id": "r-9"}
        with mock.patch.object(twin_mcp._Twin, "instance", self.twin):
            here = twin_mcp.evaluate_change(**ask)
            self.assertEqual(twin_mcp.evaluate_change([{"id": "x", "changes": [{"op": "?"}]}])["field"], "candidates[0].changes[0].op")
        os.environ["TWIN_URL"] = self.url
        there = twin_mcp.evaluate_change(**ask)
        self.assertEqual((here["request_id"], here["candidates"]), ("r-9", there["candidates"]))
        self.assertEqual(twin_mcp.evaluate_change([{"id": "x", "changes": [{"op": "?"}]}])["field"], "candidates[0].changes[0].op")
        self.assertIn((twin_mcp.evaluate_change, True), twin_mcp.TOOLS)                             # read only


class DocumentsTests(TwinCase):
    """The examples in docs/ and README.md are real files and requests."""

    @staticmethod
    def examples(name):
        return [json.loads(block) for block in re.findall(r"```json\n(.*?)```", (ROOT / name).read_text(encoding="utf-8"), re.S)]

    def test_the_equipment_file_and_the_site_plan(self):
        equipment_file, site_plan = self.examples("docs/EQUIPMENT.md")
        folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, folder)
        Path(folder, "example.json").write_text(json.dumps(equipment_file), encoding="utf-8")
        os.environ["TWIN_EQUIPMENT_DIR"] = folder
        answer = equipment_answer(self.twin)
        profiles = {d["name"]: d["profile"] for d in answer["devices"]} | {lk["name"]: lk["profile"] for lk in answer["links"]}
        self.assertEqual([profiles[n] for n in ("pe-west", "mw-1", "mw-1/air==mw-2/air", "olt-1/pon-1==ont-1/pon")],
                         ["halden-hr", "skylark-sr-18", "skylark-sr-18", "our-pon"])
        self.assertEqual(answer["notes"], [])
        answer = equipment_answer(self.twin, SitePlan(site_plan))
        self.assertEqual(len(answer["notes"]), 6)                           # well written, but for another network

    def test_the_table_of_device_types(self):
        table = (ROOT / "docs/EQUIPMENT.md").read_text(encoding="utf-8").split("### Kinds of devices")[1].split("###")[0]
        rows = [[re.findall(r"`([^`]+)`", cell) for cell in line.split("|")[1:3]] for line in table.splitlines() if line.startswith("| `")]
        told = {tfs_type: names for names, types in rows for tfs_type in types if tfs_type != "rf-sector-*"}
        kinds = {tfs_type.removeprefix("emu-"): kind for tfs_type, kind in KIND_OF_TYPE.items()}
        self.assertEqual(set(told), set(kinds))
        self.assertEqual([t for t, kind in kinds.items() if kind not in told[t]], [])
        self.assertEqual({name for names, _ in rows for name in names}, set(KINDS))

    def test_the_requests(self):
        requests = [e for e in self.examples("docs/EVALUATION_INTERFACE.md") + self.examples("README.md") if "candidates" in e and "basis" not in e]
        self.assertGreaterEqual(len(requests), 4)
        for request in requests:
            answer = evaluate(self.twin, self.ns3, {"plan": SITE_PLAN, **request})
            self.assertEqual({c["status"] for c in answer["candidates"]}, {"simulated"}, request)
        preflight = next(e for e in self.examples("docs/EVALUATION_INTERFACE.md") if "candidate" in e)
        self.assertEqual(pf.run_preflight(self.twin, self.ns3, preflight)["verdict"], "pass")

    def test_the_openapi_file_has_the_routes_and_changes_of_the_code(self):
        source = (ROOT / "src" / "tfs_digital_twin_api.py").read_text(encoding="utf-8")
        api = (ROOT / "docs" / "OPENAPI_SPECIFICATION.yaml").read_text(encoding="utf-8")
        handler = source[source.index("def do_GET"):source.index("def run_digital_twin_server")]
        routes = {r for r in re.findall(r'"(/[a-z][^"]*)"', re.sub(r'\{"resourceName.*', "", handler)) if "/digital-twin/" not in r}
        self.assertEqual(set(re.findall(r"^  (/\S+):$", api, re.M)), routes)
        for op, (required, optional) in SHAPES.items():
            block = re.split(r"\n\n|        - title: ", api[api.index(f"- title: {op}\n"):])[0]
            self.assertIn(f"required: [{', '.join(['op', *required])}]", block)
            self.assertEqual(set(re.findall(r"^            (\w+): \{", block, re.M)), {"op", *required, *optional}, op)

    def test_the_answer(self):
        shown = next(e for e in self.examples("docs/EVALUATION_INTERFACE.md") if "basis" in e)
        real = evaluate(self.twin, self.ns3, next(e for e in self.examples("docs/EVALUATION_INTERFACE.md") if e.get("request_id") == "r-1"))
        self.assertEqual(set(shown), set(real))
        for part in ("basis", "conditions"):
            self.assertEqual(set(shown[part]), set(real[part]))
        moved, cut = real["candidates"][1], shown["candidates"][0]
        for part in ("services", "links", "objectives"):
            self.assertLessEqual(set(cut[part][0]), set(moved[part][0]) | {"lowest_rate_mbps", "lowest_modulation", "availability_pct"})
        self.assertEqual([r["id"] for r in shown["ranking"]], [r["id"] for r in real["ranking"]])
        self.assertEqual(set(shown["ranking"][0]), set(real["ranking"][0]))


class RecordedRunsTests(unittest.TestCase):
    def test_a_flows_path_belongs_to_the_shape_of_a_scenario(self):
        text = ("node a host 0 0\nwire a b rate=1Gbps\nflow {x} a b {r}Mbps dscp=0 start=0.5\nflow {y} a b 5Mbps dscp=0 start=0.5\n"
                "route {x} a {via}\nroute {y} a b\n")
        shape = lambda **names: ceragon_ns3_twin_runner.scenario_shape(text.format(**names), 8)  # noqa: E731
        one, flows = shape(x="s", y="t", r=10, via="b:2")
        self.assertEqual(one, shape(x="other", y="names", r=99, via="b:2")[0])
        self.assertNotEqual(one, shape(x="s", y="t", r=10, via="c b")[0])
        self.assertEqual([(f["name"], f["path"]) for f in flows], [("t", "a b"), ("s", "a b:2")])


if __name__ == "__main__":
    unittest.main()
