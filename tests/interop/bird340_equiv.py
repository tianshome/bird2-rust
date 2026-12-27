#!/usr/bin/env python3
"""Live equivalence tests pairing bird2-rust (--new) with BIRD 3.4.0+owd (--ref).

Tests the three feature areas ported from bird-340:
  1. Babel OWD asymmetric delay measurement and 9-column `show babel neighbors`
  2. Recursive iBGP + kernel `igp_metric` update suppression
  3. Table `strip from` + `merge hostentry paths keep attributes` failover

Placed outside tests/interop/scenarios/ so `tools/ci.sh original` (against
vanilla BIRD 2.20.1) is unaffected.
"""

import argparse
import os
import re
import subprocess
import sys
import time
import traceback

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [HERE]
import netlab  # noqa: E402


def parse_babel_neighbor(node, iface):
    for line in node.show("show babel neighbors").splitlines():
        fields = line.split()
        if len(fields) >= 9 and fields[1] == iface and fields[0].startswith("fe80::"):
            try:
                metric = int(fields[2])
                rtt = float(fields[7])
                owd = None if fields[8] == "-" else float(fields[8])
            except ValueError:
                continue
            return {
                "ip": fields[0],
                "iface": fields[1],
                "metric": metric,
                "rtt": rtt,
                "owd": owd,
                "fields": fields,
            }
    return None


def import_updates(node, proto):
    text = node.show(f"show protocols all {proto}")
    m = re.search(r"Import updates:\s+(\d+)", text)
    return int(m.group(1)) if m else None


def test_babel_owd_asymmetric(lab, a, b):
    n1, n2 = lab.node("n1"), lab.node("n2")
    ia, ib = lab.link(n1, n2)
    # n1 -> n2 delay is ~40 ms; n2 -> n1 delay is ~10 ms; RTT is ~50 ms.
    n1.run("tc", "qdisc", "add", "dev", ia, "root", "netem", "delay", "40ms")
    n2.run("tc", "qdisc", "add", "dev", ib, "root", "netem", "delay", "10ms")

    def cfg(idx, mode="owd"):
        return f"""
router id {idx}.{idx}.{idx}.{idx};
protocol device {{ scan time 1; }}
protocol static s4 {{ ipv4; route 10.{idx}.0.0/16 blackhole; }}
protocol babel bb {{
  ipv4 {{ import all; export where source ~ [RTS_STATIC, RTS_BABEL]; }};
  interface "to-*" {{
    type tunnel;
    hello interval 200 ms;
    update interval 1 s;
    rtt min 1 ms;
    rtt max 101 ms;
    rtt cost 1000;
    rtt decay 256;
    latency mode {mode};
  }};
}}
"""

    n1.start(a, cfg(1, "owd"))
    n2.start(b, cfg(2, "owd"))

    def converged():
        d1 = parse_babel_neighbor(n1, ia)
        d2 = parse_babel_neighbor(n2, ib)
        if not d1 or not d2 or d1["owd"] is None or d2["owd"] is None:
            return False
        if not (len(d1["fields"]) == 9 and len(d2["fields"]) == 9):
            return False
        if not (42.0 <= d1["rtt"] <= 75.0 and 42.0 <= d2["rtt"] <= 75.0):
            return False
        # With constant 40ms/10ms delay on a single CLOCK_MONOTONIC host, NTP 4-timestamp
        # skew absorbs half the asymmetry (15ms), so both bird-340 and bird2-rust measure
        # RTT ~50ms and OWD ~25ms symmetrically and agree on metric.
        if not (18.0 <= d1["owd"] <= 35.0 and 18.0 <= d2["owd"] <= 35.0):
            return False
        return abs(d1["owd"] - d2["owd"]) <= 5.0 and abs(d1["metric"] - d2["metric"]) <= 20

    lab.wait(
        converged,
        25,
        "Babel OWD convergence matching between peers",
    )
    d1_owd = parse_babel_neighbor(n1, ia)
    d2_owd = parse_babel_neighbor(n2, ib)
    netlab.check(d1_owd and d2_owd, "Babel OWD neighbor entries missing")

    # Switch n1 to RTT mode: metric should rise from ~25 ms OWD (~336) to ~50 ms RTT (~586).
    n1.reconfigure(cfg(1, "rtt"))

    def rtt_higher():
        d1 = parse_babel_neighbor(n1, ia)
        return d1 is not None and d1["metric"] >= d1_owd["metric"] + 150

    lab.wait(rtt_higher, 15, f"n1 metric rise after switching to latency mode rtt (owd={d1_owd})")
    d1_rtt = parse_babel_neighbor(n1, ia)
    return (
        f"n1 owd={d1_owd['owd']:.1f}ms rtt={d1_owd['rtt']:.1f}ms m_owd={d1_owd['metric']} "
        f"m_rtt={d1_rtt['metric']} | n2 owd={d2_owd['owd']:.1f}ms m={d2_owd['metric']}"
    )


def test_ibgp_kernel_igp_metric_suppression(lab, a, b):
    n1, n2, n3 = lab.node("n1"), lab.node("n2"), lab.node("n3")
    lab.link(n1, n2, ("10.0.12.1/24", "10.0.12.2/24"), names=("e12", "e21"))
    lab.link(n1, n3, ("10.0.13.1/24", "10.0.13.3/24"), names=("e13", "e31"))

    def cfg_n1(metric):
        return f"""
router id 1.1.1.1;
protocol device {{ scan time 1; }}
protocol kernel {{
  ipv4 {{ export where net = 10.88.0.0/24; }};
}}
protocol static nh {{
  ipv4;
  route 10.9.0.1/32 via 10.0.12.2 {{ igp_metric = {metric}; }};
}}
protocol bgp p2 {{
  local 10.0.12.1 as 65001;
  neighbor 10.0.12.2 as 65001;
  multihop 4;
  ipv4 {{ import all; export none; gateway recursive; }};
}}
protocol bgp p3 {{
  local 10.0.13.1 as 65001;
  neighbor 10.0.13.3 as 65001;
  multihop 4;
  rr client;
  ipv4 {{
    import none;
    export where net = 10.88.0.0/24;
    export suppress igp metric on;
    gateway recursive;
  }};
}}
"""

    def cfg_n2(med=None):
        set_med = f"bgp_med = {med}; " if med is not None else ""
        return f"""
router id 2.2.2.2;
protocol device {{ scan time 1; }}
protocol static s {{ ipv4; route 10.88.0.0/24 blackhole; }}
protocol bgp p1 {{
  local 10.0.12.2 as 65001;
  neighbor 10.0.12.1 as 65001;
  multihop 4;
  ipv4 {{
    import none;
    export filter {{ if net = 10.88.0.0/24 then {{ bgp_next_hop = 10.9.0.1; {set_med}accept; }} reject; }};
  }};
}}
"""

    cfg_n3 = """
router id 3.3.3.3;
protocol device { scan time 1; }
protocol bgp p1 {
  local 10.0.13.3 as 65001;
  neighbor 10.0.13.1 as 65001;
  multihop 4;
  ipv4 { import all; export none; };
}
"""
    n1.start(a, cfg_n1(10))
    n2.start(b, cfg_n2())
    n3.start(b, cfg_n3)
    lab.wait_up(n1, "p2", "Established")
    lab.wait_up(n1, "p3", "Established")
    lab.wait_up(n3, "p1", "Established")
    lab.wait(lambda: "(100/10)" in n1.show("show route all 10.88.0.0/24"), 15, "n1 route metric 10")
    lab.wait(lambda: "10.88.0.0/24" in n1.kernel_routes(), 15, "n1 kernel route")
    lab.wait(lambda: "10.88.0.0/24" in n3.routes(), 15, "n3 route")
    base_updates = import_updates(n3, "p1")
    netlab.check(base_updates == 1, f"expected 1 initial update on n3, got {base_updates}")

    mon_log = n1.path("ip-monitor.log")
    with open(mon_log, "w") as mf:
        mon = n1.popen("ip", "monitor", "route", stdout=mf, stderr=mf)
        time.sleep(0.3)
        for m in (20, 50, 100):
            n1.reconfigure(cfg_n1(m))
            lab.wait(
                lambda m=m: f"(100/{m})" in n1.show("show route all 10.88.0.0/24"),
                15,
                f"n1 igp_metric update to {m}",
            )
            time.sleep(0.3)
        mon.terminate()
        mon.wait(5)

    churn_lines = [line for line in open(mon_log).read().splitlines() if "10.88.0.0/24" in line]
    after_updates = import_updates(n3, "p1")
    netlab.check(not churn_lines, f"unexpected kernel route updates on metric churn: {churn_lines}")
    netlab.check(
        after_updates == base_updates,
        f"unexpected BGP updates on metric churn: before={base_updates} after={after_updates}",
    )

    # A real BGP attribute change (MED) must propagate immediately.
    n2.reconfigure(cfg_n2(med=7))
    lab.wait(
        lambda: (lambda s: "BGP.med: 7" in s or "bgp_med: 7" in s)(n3.show("show route all 10.88.0.0/24")),
        15,
        "n3 MED=7 update",
    )
    final_updates = import_updates(n3, "p1")
    netlab.check(final_updates == base_updates + 1, f"expected {base_updates + 1} updates, got {final_updates}")
    return f"churn_kernel=0 churn_bgp=0 med_updates={final_updates}"


def test_merge_hostentry_paths_failover(lab, a, b):
    n1, n2, n3 = lab.node("n1"), lab.node("n2"), lab.node("n3")
    lab.link(n1, n2, ("10.0.12.1/24", "10.0.12.2/24"), names=("e12", "e21"))
    lab.link(n1, n3, ("10.0.13.1/24", "10.0.13.3/24"), names=("e13", "e31"))

    cfg_n1 = """
router id 1.1.1.1;
ipv4 table igp4;
ipv4 table t_keep {
  strip from on;
  merge hostentry paths on keep attributes;
};
protocol device { scan time 1; }
protocol static nh {
  ipv4 { table igp4; };
  route 10.9.0.1/32 via 10.0.12.2 { igp_metric = 10; };
}
protocol bgp p2 {
  local 10.0.12.1 as 65001;
  neighbor 10.0.12.2 as 65001;
  multihop 4;
  ipv4 { table t_keep; import all; export none; gateway recursive; igp table igp4; };
}
protocol bgp p3 {
  local 10.0.13.1 as 65001;
  neighbor 10.0.13.3 as 65001;
  multihop 4;
  ipv4 { table t_keep; import all; export none; gateway recursive; igp table igp4; };
}
"""

    def cfg_peer(idx, peer_ip, local_ip, lp, med, advertise=True):
        route = "route 10.99.0.0/24 blackhole;" if advertise else ""
        return f"""
router id {idx}.{idx}.{idx}.{idx};
protocol device {{ scan time 1; }}
protocol static s {{ ipv4; {route} }}
protocol bgp p1 {{
  local {local_ip} as 65001;
  neighbor {peer_ip} as 65001;
  multihop 4;
  ipv4 {{
    import none;
    export filter {{
      if net = 10.99.0.0/24 then {{
        bgp_next_hop = 10.9.0.1;
        bgp_local_pref = {lp};
        bgp_med = {med};
        accept;
      }}
      reject;
    }};
  }};
}}
"""

    n1.start(a, cfg_n1)
    n2.start(b, cfg_peer(2, "10.0.12.1", "10.0.12.2", 200, 5, True))
    n3.start(b, cfg_peer(3, "10.0.13.1", "10.0.13.3", 100, 42, True))
    lab.wait_up(n1, "p2", "Established")
    lab.wait_up(n1, "p3", "Established")

    lab.wait(
        lambda: "(1 merged paths)" in n1.show("show route count table t_keep"),
        15,
        "1 merged path in t_keep",
    )
    show_before = n1.show("show route all table t_keep 10.99.0.0/24")
    netlab.check(
        "[p2 " in show_before and ("BGP.med: 5" in show_before or "bgp_med: 5" in show_before),
        f"unexpected primary route before failover:\n{show_before}",
    )

    n2.reconfigure(cfg_peer(2, "10.0.12.1", "10.0.12.2", 200, 5, False))

    def promoted():
        s = n1.show("show route all table t_keep 10.99.0.0/24")
        c = n1.show("show route count table t_keep")
        return "from 10.0.13.3" in s and ("BGP.med: 42" in s or "bgp_med: 42" in s) and "merged paths" not in c

    lab.wait(promoted, 15, "promotion of aliased route from n3 with MED 42")
    return "merged=1 -> promoted from 10.0.13.3 (BGP.med: 42)"


TESTS = {
    "babel_owd_asymmetric": test_babel_owd_asymmetric,
    "ibgp_kernel_igp_metric_suppression": test_ibgp_kernel_igp_metric_suppression,
    "merge_hostentry_paths_failover": test_merge_hostentry_paths_failover,
}


def run_one(name, pair, args):
    netlab.enter_namespace()
    lab = netlab.Lab({"new": args.new, "ref": args.ref})
    ok, msg = True, ""
    try:
        r = TESTS[name](lab, *pair)
        msg = r if isinstance(r, str) else ""
        for n in lab.nodes.values():
            if n.proc and n.proc.poll() is not None:
                raise netlab.Failure(f"{n.name} ({n.impl}) died with {n.proc.returncode}")
    except netlab.Failure as e:
        ok, msg = False, str(e)
    except Exception:
        ok, msg = False, traceback.format_exc(limit=-4)
    lab.close()
    print(("ok   " if ok else "FAIL ") + f"{name} [{pair[0]}-{pair[1]}]" + (f": {msg}" if msg else ""), flush=True)
    return 0 if ok else 1


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--new", default=os.path.join(HERE, "../../target/release/bird"))
    ap.add_argument("--ref", default="/home/ubuntu/bird-340/bird")
    ap.add_argument("--pair", help="single pair such as new-ref")
    ap.add_argument("--single", help=argparse.SUPPRESS)
    ap.add_argument("names", nargs="*", help="subset of test names")
    args = ap.parse_args()
    args.new = os.path.abspath(args.new)
    args.ref = os.path.abspath(args.ref)
    pairs = [tuple(args.pair.split("-"))] if args.pair else [("new", "ref"), ("ref", "new"), ("new", "new")]
    if args.single:
        return run_one(args.single, pairs[0], args)
    names = args.names or list(TESTS.keys())
    failed = 0
    total = 0
    for name in names:
        for pair in pairs:
            total += 1
            cmd = [sys.executable, __file__, "--new", args.new, "--ref", args.ref, "--pair", "-".join(pair), "--single", name]
            failed += subprocess.run(cmd).returncode != 0
    print(f"{total - failed} of {total} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
