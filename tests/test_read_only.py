"""
The twin only reads TeraFlowSDN. Every way into it is tried against a controller that writes down
the methods it is asked, with configuring radios off (the default) and on (TWIN_ALLOW_CONTROL=1).
"""
from __future__ import annotations

import json
import os
import re
import sys
import threading
import unittest
import urllib.error
import urllib.request
from http.server import HTTPServer, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT), str(ROOT / "src"), str(ROOT / "tests")]

import ceragon_ns3_twin_runner  # noqa: E402
import ns3_tfs_runtime_bridge as bridge  # noqa: E402
import tfs_digital_twin_api as twin_api  # noqa: E402
import twin_mcp  # noqa: E402
from fake_ns3 import FakeNs3  # noqa: E402
from fake_tfs import FakeTfs  # noqa: E402
from radio_control import ControlIsOff, RadioControl  # noqa: E402
from tfs_api_client import TfsApiClient  # noqa: E402

MITIGATION = {"device_uuid": "radio-1", "actions": [
    {"type": "ACM_FLOOR_HARDENING", "min_mcs": 3}, {"type": "CARRIER_FREQUENCY_RETUNE", "target_ghz": 60.48}, {"type": "DYNAMIC_QOS_SLICING", "rate_mbps": 200}]}
SLICE = {"candidate": {"slice_id": "n", "src": "dc-west", "dst": "campus-east", "bandwidth_mbps": 10}}


def call(url, body=None):
    request = urllib.request.Request(url, data=None if body is None else json.dumps(body).encode())
    try:
        with urllib.request.urlopen(request, timeout=20) as resp:
            return resp.status, json.load(resp)
    except urllib.error.HTTPError as error:
        with error:
            return error.code, json.load(error)


class ReadOnlyTests(unittest.TestCase):
    def setUp(self):
        self.tfs = FakeTfs()
        self.tfs.__enter__()
        self.addCleanup(self.tfs.__exit__)
        environment = mock.patch.dict(os.environ)
        environment.start()
        self.addCleanup(environment.stop)
        for name in ("TWIN_ALLOW_CONTROL", "TWIN_URL", "TWIN_SITE_PLAN"):
            os.environ.pop(name, None)
        os.environ["TERAFLOW_URL"] = self.tfs.url
        self.client = TfsApiClient(timeout=5)

    def serve(self, handler, server=ThreadingHTTPServer):
        httpd = server(("127.0.0.1", 0), handler)
        threading.Thread(target=httpd.serve_forever, args=(0.02,), daemon=True).start()
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)
        return f"http://127.0.0.1:{httpd.server_address[1]}"

    def twin(self):
        """The twin's API on this controller, with the fake engine."""
        handler = twin_api.DigitalTwinHttpHandler
        for patch in (mock.patch.object(handler, "ndti_manager", {}), mock.patch.object(handler, "tfs_client", self.client),
                      mock.patch.object(handler, "log_message", lambda *a: None),
                      mock.patch.object(ceragon_ns3_twin_runner, "CeragonNs3TwinRunner", FakeNs3)):
            patch.start()
            self.addCleanup(patch.stop)
        url = self.serve(handler)
        self.assertEqual(call(url + "/api/v1/dti/instances", {"instance_id": handler.default_ndti_id})[0], 201)
        return url

    def test_no_route_of_the_twin_writes(self):
        url = self.twin()
        source = (ROOT / "src" / "tfs_digital_twin_api.py").read_text(encoding="utf-8")
        routes = sorted(set(re.findall(r'"(/(?:api/v1/|what-if|healthz|health)[^"]*)"', source)))
        self.assertGreater(len(routes), 20)
        bodies = [MITIGATION, SLICE, {"candidates": [{"id": "x", "changes": [{"op": "fail-node", "node": "p-north"}]}], "sync": True},
                  {"perturbations": [{"type": t} for t in ("traffic_surge", "link_failure", "energy_saving_sleep", "slice_admission", "rain_fade")]}]
        for route in routes:
            call(url + route)
            for body in bodies:
                call(url + route, body)
        twin_mcp._Twin.instance = None
        self.addCleanup(setattr, twin_mcp._Twin, "instance", None)
        for tool, args in ((twin_mcp.sync_twin, ()), (twin_mcp.get_twin_state, ()), (twin_mcp.run_what_if, ([{"type": "rain_fade"}],)),
                           (twin_mcp.evaluate_change, ([{"id": "x"}],))):
            tool(*args)
        self.assertGreater(len(self.tfs.requests), 100)
        self.assertEqual(self.tfs.methods(), ["GET"])

    def test_validate_and_commit_says_what_it_checked_and_who_applies(self):
        status, answer = call(self.twin() + "/api/v1/dti/validate-and-commit", MITIGATION)
        self.assertEqual((status, answer["status"], answer["safety_check"], answer["applied_to_physical"], answer["tfs_2pc_transaction_committed"]),
                         (200, "VALIDATED", True, False, False))
        self.assertIn("the domain's orchestrator", answer["applied_by"])
        self.assertEqual(answer["validation_notes"][:2], ["ACM_FLOOR_HARDENING: MCS 3, allowed are 0 to 12", "CARRIER_FREQUENCY_RETUNE: 60.48 GHz, V-band is 57 to 71 GHz"])
        self.assertEqual(self.tfs.methods(), ["GET"])

    def test_control_has_to_be_allowed(self):
        with self.assertRaises(ControlIsOff):
            RadioControl(self.client).set_acm_floor("radio-1")
        for wrong in ("0", "true", "yes", ""):
            os.environ["TWIN_ALLOW_CONTROL"] = wrong
            with self.assertRaises(ControlIsOff):
                RadioControl(self.client).set_slice_qos("radio-1", "s")
        self.assertEqual(self.tfs.requests, [])

    def test_when_allowed_the_rules_go_out_and_the_answer_is_the_controllers(self):
        os.environ["TWIN_ALLOW_CONTROL"] = "1"
        url = self.twin()
        sent = []
        with mock.patch.object(self.client._session, "put", side_effect=lambda u, json, timeout: sent.append(json) or mock.Mock(status_code=200)):
            answer = call(url + "/api/v1/dti/validate-and-commit", MITIGATION)[1]
        self.assertEqual((answer["status"], answer["tfs_2pc_transaction_committed"], len(answer["dispatch_results"])), ("APPLIED_AND_VERIFIED", True, 3))
        rules = [body["device_config"]["config_rules"][0]["custom"] for body in sent]
        self.assertEqual([r["resource_key"] for r in rules], ["/modulation/acm_floor", "/radio/tuning", "/slice/slice-uran-6g"])
        self.assertEqual(json.loads(rules[1]["resource_value"])["frequency_mhz"], 60480)
        answer = call(url + "/api/v1/dti/validate-and-commit", {"device_uuid": "radio-1", "actions": [{"type": "CSPF_REROUTE_OPTIMIZATION"}]})[1]
        self.assertEqual((answer["status"], answer["dispatch_results"][0]["tfs_2pc_result"]["status"]), ("NOT_APPLIED", "NOT_SENT"))
        call(url + "/api/v1/dti/validate-and-commit", MITIGATION)
        self.assertIn(("PUT", "/tfs-api/device/radio-1"), self.tfs.requests)

    def test_the_runtime_bridge_refuses_too(self):
        with mock.patch.object(bridge, "GLOBAL_CLIENT", self.client):
            url = self.serve(bridge.Ns3ControlRequestHandler, HTTPServer)
            for action in ("tune_radio", "harden_acm", "create_slice"):
                status, answer = call(url, {"action": action, "device_uuid": "radio-1"})
                self.assertEqual((status, "TWIN_ALLOW_CONTROL" in answer["error"]), (403, True))
            self.assertEqual(self.tfs.requests, [])
            os.environ["TWIN_ALLOW_CONTROL"] = "1"
            self.assertEqual(call(url, {"action": "create_slice", "device_uuid": "radio-1"})[0], 200)
            self.assertEqual(self.tfs.requests, [("PUT", "/tfs-api/device/radio-1")])

    def test_the_dashboard_sends_nothing_either(self):
        import web_dashboard
        config = mock.Mock(tfs_url=self.tfs.url, device_uuid="radio-1")
        rules = [{"type": "DYNAMIC_QOS_SLICING", "rate_mbps": 2500}]
        with mock.patch.object(web_dashboard, "GLOBAL_CONFIG", config):
            self.assertFalse(web_dashboard.apply_through_tfs(rules))
            self.assertEqual(self.tfs.requests, [])
            os.environ["TWIN_ALLOW_CONTROL"] = "1"
            web_dashboard.apply_through_tfs(rules)
            self.assertEqual(self.tfs.requests, [("PUT", "/tfs-api/device/radio-1")])

    def test_one_file_writes_to_the_controller(self):
        """Nothing else in the code of the twin has a call that could."""
        writing = re.compile(r"\.(put|patch|delete)\(|_session\.(post|request)\(|requests\.post\([^)]*tfs", re.I)
        files = [p for p in (*ROOT.glob("*.py"), *(ROOT / "src").rglob("*.py"), *(ROOT / "examples").glob("*.py"))]
        self.assertEqual([p.name for p in files if writing.search(p.read_text(encoding="utf-8"))], ["radio_control.py"])


if __name__ == "__main__":
    unittest.main()
