#!/usr/bin/env python
# SPDX-License-Identifier: ISC

# Copyright 2026 RouteViews
# Authored by Anton Berezin <tobez@tobez.org>
#

"""
test_bgp_bmp_peer_down_stall.py: BMP route monitoring of the other peers
while one peer with many routes is down.

                                         +-----------+
                                         |           |
                                    +----|  r2stall  |  (many prefixes)
    +-----------+    +-----------+  |    |           |
    |           |    |           |--+    +-----------+
    | bmp1stall |----|  r1stall  |
    |           |    |           |--+    +-----------+
    +-----------+    +-----------+  |    |           |
                                    +----|  r3stall  |  (one prefix)
                                         |           |
                                         +-----------+

r1stall monitors IPv4 unicast pre-policy only (no post-policy, no Loc-RIB,
no mirroring, no statistics) and announces nothing to its peers, so the
only route-monitoring traffic for r3stall is r3stall's own prefix.

When r2stall's session goes down, r1stall queues one BMP withdrawal per
r2stall prefix, and the writer skips each of them while the peer is not
established.  Checks:

* with r2stall's session down and staying down, a prefix newly announced
  by r3stall still reaches the BMP collector as a pre-policy update
  within a bounded time, instead of waiting behind r2stall's skipped
  withdrawals until r2stall comes back.
"""

import os
import sys
import pytest

# Save the Current Working Directory to find configuration files.
CWD = os.path.dirname(os.path.realpath(__file__))
sys.path.append(os.path.join("../"))
sys.path.append(os.path.join("../lib/"))

# pylint: disable=C0413
# Import topogen and topotest helpers
from lib import topotest
from lib.bgp import verify_bgp_convergence_from_running_config
from lib.bgp import bgp_configure_prefixes
from .bgpbmp import BMPSequenceContext, bmp_update_seq, get_bmp_messages
from lib.topogen import Topogen, TopoRouter, get_topogen
from lib.topolog import logger

pytestmark = [pytest.mark.bgpd]

# Number of prefixes r2stall announces, 10.x.y.0/24.
BIG_PEER_PREFIX_COUNT = 100
BIG_PEER = "192.168.0.2"
QUIET_PEER = "192.168.1.2"
QUIET_PREFIX = "198.51.100.0/24"

bmp_seq_context = BMPSequenceContext()


def build_topo(tgen):
    tgen.add_router("r1stall")
    tgen.add_router("r2stall")
    tgen.add_router("r3stall")
    tgen.add_bmp_server("bmp1stall", ip="192.0.2.10", defaultRoute="via 192.0.2.1")

    switch = tgen.add_switch("s1")
    switch.add_link(tgen.gears["r1stall"])
    switch.add_link(tgen.gears["bmp1stall"])

    tgen.add_link(
        tgen.gears["r1stall"], tgen.gears["r2stall"], "r1stall-eth1", "r2stall-eth0"
    )
    tgen.add_link(
        tgen.gears["r1stall"], tgen.gears["r3stall"], "r1stall-eth2", "r3stall-eth0"
    )


def setup_module(mod):
    tgen = Topogen(build_topo, mod.__name__)
    tgen.start_topology()

    for rname, router in tgen.routers().items():
        router.load_frr_config(
            os.path.join(CWD, "{}/frr.conf".format(rname)),
            [(TopoRouter.RD_ZEBRA, None), (TopoRouter.RD_BGP, "-M bmp")],
        )

    tgen.start_router()

    logger.info("starting BMP servers")
    for bmp_name, server in tgen.get_bmp_servers().items():
        server.start(log_file=os.path.join(tgen.logdir, bmp_name, "bmp.log"))


def teardown_module(_mod):
    tgen = get_topogen()
    tgen.stop_topology()


def _bmp_log_file():
    tgen = get_topogen()
    return os.path.join(tgen.logdir, "bmp1stall", "bmp.log")


def _big_peer_prefixes():
    return [
        "10.{}.{}.0/24".format(i // 256, i % 256) for i in range(BIG_PEER_PREFIX_COUNT)
    ]


def _new_messages(peer_ip, bmp_log_type):
    """
    Return the new BMP messages (seq beyond the recorded baseline) of the
    given type logged for the given peer.
    """
    tgen = get_topogen()
    baseline = bmp_seq_context.get_seq()
    messages = get_bmp_messages(tgen.gears["bmp1stall"], _bmp_log_file())
    return [
        m
        for m in messages
        if m.get("seq", 0) > baseline
        and m.get("peer_ip") == peer_ip
        and m.get("bmp_log_type") == bmp_log_type
    ]


def _r1stall_peer_summary(peer_ip):
    tgen = get_topogen()
    out = tgen.gears["r1stall"].vtysh_cmd(
        "show bgp ipv4 unicast summary json", isjson=True
    )
    return out.get("peers", {}).get(peer_ip, {})


def test_bgp_convergence():
    tgen = get_topogen()
    if tgen.routers_have_failure():
        pytest.skip(tgen.errors)

    result = verify_bgp_convergence_from_running_config(tgen, dut="r1stall")
    assert result is True, "BGP is not converging"


def test_bmp_server_logging():
    """
    Wait for the BMP collector to start logging (session established).
    """

    def check_for_log_file():
        tgen = get_topogen()
        output = tgen.gears["bmp1stall"].run(
            "ls {}".format(os.path.join(tgen.logdir, "bmp1stall"))
        )
        return "bmp.log" in output

    success, _ = topotest.run_and_expect(check_for_log_file, True, count=30, wait=1)
    assert success, "The BMP server is not logging"


def test_bmp_other_peer_while_peer_down():
    """
    r2stall announces many prefixes, all of which reach the collector.
    r2stall then shuts its session to r1stall down and keeps it down.
    A prefix announced by r3stall afterwards must still reach the
    collector as a pre-policy update within a bounded time.
    """
    tgen = get_topogen()
    if tgen.routers_have_failure():
        pytest.skip(tgen.errors)

    bmp_update_seq(tgen.gears["bmp1stall"], _bmp_log_file(), bmp_seq_context)

    commands = [
        "configure terminal",
        "router bgp 65502",
        " address-family ipv4 unicast",
    ]
    commands += ["  network {}".format(p) for p in _big_peer_prefixes()]
    tgen.gears["r2stall"].vtysh_multicmd("\n".join(commands), pretty_output=False)

    def _big_peer_routes_received():
        received = _r1stall_peer_summary(BIG_PEER).get("pfxRcd")
        if received == BIG_PEER_PREFIX_COUNT:
            return True
        return "r1stall holds {} of {} prefixes from {}".format(
            received, BIG_PEER_PREFIX_COUNT, BIG_PEER
        )

    success, res = topotest.run_and_expect(
        _big_peer_routes_received, True, count=60, wait=1
    )
    assert success, "r2stall's prefixes did not reach r1stall: {}".format(res)

    def _big_peer_feed_drained():
        logged = {
            m.get("ip_prefix")
            for m in _new_messages(BIG_PEER, "update")
            if m.get("policy") == "pre-policy"
        }
        if len(logged) >= BIG_PEER_PREFIX_COUNT:
            return True
        return "{} of {} pre-policy updates from {} logged".format(
            len(logged), BIG_PEER_PREFIX_COUNT, BIG_PEER
        )

    success, res = topotest.run_and_expect(
        _big_peer_feed_drained, True, count=60, wait=1
    )
    assert success, "r2stall's pre-policy feed did not reach the collector: {}".format(
        res
    )

    bmp_update_seq(tgen.gears["bmp1stall"], _bmp_log_file(), bmp_seq_context)

    tgen.gears["r2stall"].vtysh_cmd(
        "configure terminal\n" "router bgp 65502\n" " neighbor 192.168.0.1 shutdown\n"
    )

    def _big_peer_down():
        peer = _r1stall_peer_summary(BIG_PEER)
        state = peer.get("state")
        received = peer.get("pfxRcd", 0)
        if state != "Established" and received == 0:
            return True
        return "session state is {}, {} prefixes held".format(state, received)

    success, res = topotest.run_and_expect(_big_peer_down, True, count=60, wait=1)
    assert success, "r1stall--r2stall session did not go down: {}".format(res)

    # The Peer Down message bypasses the update queue: once it is logged,
    # the BMP session itself is known to be alive.
    def _peer_down_logged():
        if _new_messages(BIG_PEER, "peer down"):
            return True
        return "no peer down for {} logged yet".format(BIG_PEER)

    success, res = topotest.run_and_expect(_peer_down_logged, True, count=30, wait=1)
    assert success, "no Peer Down for {} on the collector: {}".format(BIG_PEER, res)

    bmp_update_seq(tgen.gears["bmp1stall"], _bmp_log_file(), bmp_seq_context)

    bgp_configure_prefixes(
        tgen.gears["r3stall"], 65503, "unicast", [QUIET_PREFIX], update=True
    )

    def _quiet_route_received():
        out = tgen.gears["r1stall"].vtysh_cmd(
            "show bgp ipv4 unicast {} json".format(QUIET_PREFIX), isjson=True
        )
        if any(
            path.get("peer", {}).get("peerId") == QUIET_PEER
            for path in out.get("paths", [])
        ):
            return True
        return "{} from {} not in r1stall's table yet".format(QUIET_PREFIX, QUIET_PEER)

    success, res = topotest.run_and_expect(
        _quiet_route_received, True, count=30, wait=1
    )
    assert success, "r3stall's prefix did not reach r1stall: {}".format(res)

    def _quiet_update_logged():
        if [
            m
            for m in _new_messages(QUIET_PEER, "update")
            if m.get("policy") == "pre-policy" and m.get("ip_prefix") == QUIET_PREFIX
        ]:
            return True
        return "no pre-policy update for {} from {} logged".format(
            QUIET_PREFIX, QUIET_PEER
        )

    success, res = topotest.run_and_expect(_quiet_update_logged, True, count=30, wait=1)
    assert success, (
        "the pre-policy update for {} from {} did not reach the collector "
        "while {} (with {} prefixes) is down: {}".format(
            QUIET_PREFIX, QUIET_PEER, BIG_PEER, BIG_PEER_PREFIX_COUNT, res
        )
    )


if __name__ == "__main__":
    args = ["-s"] + sys.argv[1:]
    sys.exit(pytest.main(args))
