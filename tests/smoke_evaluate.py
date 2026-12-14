"""
Real evaluations against a running twin, and whether the numbers make physical sense
====================================================================================
    python tests/fake_tfs.py --port 8088 &
    TERAFLOW_URL=http://127.0.0.1:8088 NS3_TWIN_MODE=local CERAGON_TWIN_BINARY=... python src/tfs_digital_twin_api.py &
    python tests/smoke_evaluate.py --url http://127.0.0.1:9100

The network is the invented operator network of tests/fake_tfs.py. It is tried as it is, with a
fibre cut, with a service moved to the other fibre path, with a radio hop and a PON overloaded, and
in a storm, which has to cost the same however short the run is. CI runs this against the image.
"""
from __future__ import annotations

import argparse
import json
import sys
import urllib.request
from pathlib import Path
from typing import Any, Dict, List

sys.path.insert(0, str(Path(__file__).resolve().parent))
from fake_tfs import SITE_PLAN  # noqa: E402

SOUTH = ["dc-west", "radio-1", "radio-2", "pe-west", "p-south", "tp-1", "tp-2", "pe-east", "mw-1", "mw-2", "campus-east"]
CUT = {"op": "fail-link", "link": "pe-west|p-north"}
MOVE = {"op": "move-service", "service": "cam-1", "path": SOUTH}
BIG = {"op": "add-service", "service": "big", "src": "dc-west", "dst": "campus-east", "rate_mbps": 600}
UPLOADS = [{"op": "add-service", "service": f"up-{i}", "src": f"ont-{i}", "dst": "dc-west", "rate_mbps": rate} for i, rate in ((1, 900), (2, 600))]
SECOND = {"op": "add-service", "service": "cam-2", "src": "dc-west", "dst": "campus-east", "rate_mbps": 190, "dscp": 0}
BULK = [{"op": "add-service", "service": f"bulk-{i}", "src": "pe-west", "dst": "pe-east", "rate_mbps": 4000} for i in (1, 2)]
NORTH_KM, SOUTH_KM = 60 + 45, 120 + 1 + 95 + 1          # of fibre between pe-west and pe-east
US_PER_KM = 4.9
ON_THE_WIRE = 1430 / 1400                               # payload and headers of a packet


def ask(url: str, body: Dict[str, Any]) -> Dict[str, Any]:
    request = urllib.request.Request(f"{url}/api/v1/twin/evaluate", data=json.dumps({"plan": SITE_PLAN, **body}).encode())
    with urllib.request.urlopen(request, timeout=900) as resp:
        return json.load(resp)


def show(answer: Dict[str, Any]) -> None:
    print(f"\nrain {answer['conditions']['rain_mmh']:g} mm/h, {answer['simulation']['sim_time_s']:g} s simulated, {answer['basis']['engine']}")
    for c in answer["candidates"]:
        print(f"  {c['id']} ({c['status']}, {c.get('run', {}).get('run_time_s')} s) {c.get('error', '')}")
        for s in c.get("services", []):
            print(f"    {s['service']:9} {s['rate_mbps']:6g} -> {s['throughput_mbps']:8g} Mbps   mean {s['mean_delay_ms']} ms   p99 {s['p99_delay_ms']} ms   "
                  f"loss {s['loss_pct']} %   {s.get('why', '')}")
    print("  ranking:", ", ".join(f"{r['rank']}. {r['id']}" for r in answer["ranking"]))


class Checks:
    def __init__(self) -> None:
        self.failed: List[str] = []

    def near(self, what: str, value: float, expected: float, slack: float) -> None:
        self.true(f"{what}: {value:.4g}, expected {expected:.4g} +- {slack:.2g}", abs(value - expected) <= slack)

    def true(self, what: str, ok: bool) -> None:
        print("  ok  " if ok else "  NOT ", what)
        if not ok:
            self.failed.append(what)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--url", default="http://127.0.0.1:9100")
    url = parser.parse_args().url.rstrip("/")
    goal = [{"service": "cam-1", "metric": "throughput_mbps", "op": "ge", "value": 150}]
    dry = ask(url, {"request_id": "dry", "objectives": goal, "conditions": {"rain_mmh": 0}, "candidates": [
        {"id": "as-is"}, {"id": "fibre-cut", "changes": [CUT]}, {"id": "moved", "changes": [MOVE]},
        {"id": "cut-and-moved", "changes": [CUT, MOVE]}, {"id": "too-much", "changes": [BIG]}]})
    wet = ask(url, {"request_id": "wet", "objectives": goal, "conditions": {"rain_mmh": 100}, "candidates": [{"id": "as-is"}]})
    full = ask(url, {"request_id": "full", "conditions": {"rain_mmh": 0}, "candidates": [{"id": "uploads", "changes": UPLOADS}]})
    storm = {"conditions": {"rain_mmh": 60}, "objectives": [{"service": "cam-1", "metric": "loss_pct", "value": 1}]}
    alone = ask(url, {**storm, "candidates": [{"id": "cam-2", "changes": [SECOND]}]})
    beside = ask(url, {**storm, "candidates": [{"id": "cam-2", "changes": [SECOND]}, {"id": "and-more-elsewhere", "changes": [SECOND, *BULK]}]})
    for answer in (dry, wet, full, alone, beside):
        show(answer)

    by_id = {c["id"]: c for c in dry["candidates"]}
    service = {i: {s["service"]: s for s in c.get("services", [])} for i, c in by_id.items()}
    link = {i: {(lk["from"], lk["to"]): lk for lk in c.get("links", [])} for i, c in by_id.items()}
    check = Checks()
    print("\nchecks")
    check.true("a real NS-3 run for every candidate", dry["basis"]["engine"].startswith("ns-3") and dry["basis"]["runs"] == 5)
    now = service["as-is"]
    check.true("every service gets its rate", all(abs(s["throughput_mbps"] - s["rate_mbps"]) < 0.01 * s["rate_mbps"] for s in now.values()))
    check.true("no service is faster than light in its fibre", now["cam-1"]["mean_delay_ms"] > NORTH_KM * US_PER_KM / 1000)
    check.near("delay of cam-1, 105 km of fibre, five cables, two radio hops, three routers (ms)", now["cam-1"]["mean_delay_ms"], 0.74, 0.03)
    extra = service["moved"]["cam-1"]["mean_delay_ms"] - now["cam-1"]["mean_delay_ms"]
    check.near("what the longer fibre path adds (ms): 112 km and two transponders", extra, (SOUTH_KM - NORTH_KM) * US_PER_KM / 1000 + 0.02, 0.02)
    check.near("what the PON adds on the way back (ms): the wait for a grant", now["upload-2"]["mean_delay_ms"] - now["home-1"]["mean_delay_ms"], 0.5, 0.02)
    for (a, b), names in {("pe-west", "p-north"): ("cam-1", "home-1", "tv"), ("pe-east", "mw-1"): ("cam-1", "backup"), ("ont-2", "olt-1"): ("upload-2",)}.items():
        carried, rate = sum(now[n]["rate_mbps"] for n in names) * ON_THE_WIRE, link["as-is"][a, b]["rate_mbps"]
        check.near(f"load of {a} -> {b} (%): {' + '.join(names)} on {rate:g} Mbps", link["as-is"][a, b]["load_pct"], 100 * carried / rate, 3 * carried / rate)
    cut = service["fibre-cut"]
    check.true("the cut stops what TeraFlowSDN pinned to that fibre", [n for n, s in cut.items() if s["state"] == "down"] == ["cam-1", "home-1"])
    check.true("and the routed services go round", cut["tv"]["throughput_mbps"] > 59 and "p-south" in cut["tv"]["path"])
    check.true("moving cam-1 brings it back", service["cut-and-moved"]["cam-1"]["throughput_mbps"] > 148)
    check.true("as it is ranks first, the cut without a move last but one or last", [dry["ranking"][0]["id"], "fibre-cut" in [r["id"] for r in dry["ranking"][-2:]]] == ["as-is", True])
    hop = link["too-much"]["mw-1", "mw-2"]
    check.true(f"600 Mbps more do not fit the microwave hop: offered {hop['offered_mbps']:g}, carried {hop['carried_mbps']:g} of {hop['rate_mbps']:g} Mbps",
               hop["overloaded"] and hop["carried_mbps"] <= 1.01 * hop["rate_mbps"])
    lost = service["too-much"]
    sent = sum(lost[n]["rate_mbps"] for n in ("cam-1", "backup", "big"))
    check.near("what arrives behind it (Mbps) is what the hop carries", sum(lost[n]["throughput_mbps"] for n in ("cam-1", "backup", "big")),
               hop["rate_mbps"] / ON_THE_WIRE, 0.02 * hop["rate_mbps"])
    check.true(f"and the rest of {sent:g} Mbps is lost there, not elsewhere", lost["home-1"]["loss_pct"] < 0.1 and lost["big"]["loss_pct"] > 10)
    uploads = [s for s in full["candidates"][0]["services"] if s["service"] in ("up-1", "up-2", "upload-2")]
    check.near("what a full PON lets through (Mbps)", sum(s["throughput_mbps"] for s in uploads), 1244 / ON_THE_WIRE, 25)
    check.true("and it takes the same share from everyone: " + ", ".join(f"{s['loss_pct']:.1f} %" for s in uploads),
               max(s["loss_pct"] for s in uploads) - min(s["loss_pct"] for s in uploads) < 5)
    for a, b in (("radio-1", "radio-2"), ("mw-1", "mw-2")):
        clear = link["as-is"][a, b]
        storm = next(lk for lk in wet["candidates"][0]["links"] if (lk["from"], lk["to"]) == (a, b))
        check.true(f"rain on {a} -> {b}: from {clear['lowest_modulation']} and {clear['lowest_rate_mbps']:.0f} Mbps down to "
                   f"{storm['lowest_modulation']} and {storm['lowest_rate_mbps']:.0f} Mbps", storm["lowest_rate_mbps"] < clear["lowest_rate_mbps"])
    one, other = ((a["simulation"]["sim_time_s"], a["candidates"][0]["objectives"][0]) for a in (alone, beside))
    check.true(f"a candidate gets the same verdict in {one[0]:g} s and, beside a heavier one, in {other[0]:g} s: {one[1]['verdict']}, {other[1]['verdict']}",
               other[0] < one[0] and one[1]["verdict"] == other[1]["verdict"] == "missed")
    check.near("what the shorter storm costs cam-1 (%)", other[1]["value"], one[1]["value"], 0.25 * one[1]["value"])
    fibre = next(lk for lk in wet["candidates"][0]["links"] if (lk["from"], lk["to"]) == ("pe-west", "p-north"))
    check.true("rain does nothing to fibre", fibre["rate_mbps"] == link["as-is"]["pe-west", "p-north"]["rate_mbps"] and fibre["drops"] == 0)
    print(f"\n{'all checks hold' if not check.failed else str(len(check.failed)) + ' checks failed'}")
    return 1 if check.failed else 0


if __name__ == "__main__":
    sys.exit(main())
