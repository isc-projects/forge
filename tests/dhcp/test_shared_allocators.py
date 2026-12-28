# Copyright (C) 2026 Internet Systems Consortium, Inc. ("ISC")
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at http://mozilla.org/MPL/2.0/.

"""Kea shared random and flq allocators"""


import ipaddress
import logging
import pytest

from src import misc
from src.softwaresupport.database import (
    configure_listening_addresses_on_the_database_server,
    clear_database,
    restart_database,
)
from src.protosupport.multi_protocol_functions import wait_for_message_in_log
from src import srv_control
from src import srv_msg

from src.forge_cfg import world

log = logging.getLogger("forge")


@pytest.fixture()
def _restart_all_databases(backend):
    """Restart database even if test fails.

    :param backend: database backend
    """
    clear_database(world.f_cfg.mgmt_address)
    restart_database(backend, host=world.f_cfg.mgmt_address)
    yield
    # if not world.f_cfg.teardown_after_last_test and world.current_test_index == world.test_count:
    #     return
    clear_database(world.f_cfg.mgmt_address)
    restart_database(backend, host=world.f_cfg.mgmt_address)


def _get_sflq_lease_4(
    mac: str, giaddr: str, all_leases: list = None, netmask: int = 16,
    server: str = "$(SRV4_ADDR)",
):
    """Get v4 lease from kea. Check if address is correct by checking previously assigned address.
    :param mac: mac address of a client
    :type mac:
    :param giaddr: relay address
    :type giaddr:
    :param all_leases: list of previously assigned leases from single subnet
    :type all_leases:
    :param netmask: subnet netmask
    :type netmask:
    :param server: unicast address of the Kea server that should answer
    :type server: str
    :return: dictionary with single lease
    :rtype: dict
    """
    misc.test_procedure()
    srv_msg.network_variable("source_port", 67)
    srv_msg.network_variable("source_address", "$(GIADDR4)")
    srv_msg.network_variable("destination_address", server)
    srv_msg.client_sets_value("Client", "giaddr", giaddr)
    srv_msg.client_sets_value("Client", "chaddr", mac)  # '00:00:00:00:00:22'
    srv_msg.client_sets_value("Client", "hops", 1)
    srv_msg.client_send_msg("DISCOVER")

    misc.pass_criteria()
    msg = srv_msg.send_wait_for_message("MUST", "OFFER")[0]
    srv_msg.response_check_include_option(1)
    srv_msg.response_check_include_option(54)
    srv_msg.response_check_option_content(54, "value", server)

    misc.test_procedure()
    # Keep the REQUEST on the same server. The Ethernet destination is broadcast by default,
    # so a broadcast IP would be answered by every server sharing the subnet.
    srv_msg.network_variable("source_port", 67)
    srv_msg.network_variable("source_address", "$(GIADDR4)")
    srv_msg.network_variable("destination_address", server)
    srv_msg.client_sets_value("Client", "giaddr", giaddr)
    srv_msg.client_sets_value("Client", "hops", 1)
    srv_msg.client_sets_value("Client", "chaddr", mac)
    srv_msg.client_copy_option("server_id")
    srv_msg.client_does_include_with_value("requested_addr", msg.yiaddr)
    srv_msg.client_send_msg("REQUEST")

    misc.pass_criteria()
    srv_msg.send_wait_for_message("MUST", "ACK")
    srv_msg.response_check_content("yiaddr", msg.yiaddr)

    lease = srv_msg.get_all_leases()
    srv_msg.check_if_address_belongs_to_subnet(
        subnet=f"{giaddr[:-1]}0/{netmask}", address=lease["address"]
    )
    # let's check if address is actually correct for allocator

    if len(all_leases) != 0:
        assert (
            ipaddress.ip_address(msg.yiaddr)
            != ipaddress.ip_address(all_leases[-1]["address"]) + 256
        ), (
            f"Received address {msg.yiaddr} is simple +1 on third octet after previously assigned."
            "This is incorrect for sflq"
        )
        log.debug("Current %s previous was %s", msg.yiaddr, all_leases[-1]["address"])
    return lease


def _expect_no_sflq_offer(mac: str, giaddr: str, server: str = "$(SRV4_ADDR)"):
    """Send a relayed DISCOVER to one server and expect no offer.

    :param mac: mac address of a client
    :type mac: str
    :param giaddr: relay address selecting the subnet
    :type giaddr: str
    :param server: unicast address of the Kea server
    :type server: str
    """
    misc.test_procedure()
    srv_msg.network_variable("source_port", 67)
    srv_msg.network_variable("source_address", "$(GIADDR4)")
    srv_msg.network_variable("destination_address", server)
    srv_msg.client_sets_value("Client", "giaddr", giaddr)
    srv_msg.client_sets_value("Client", "chaddr", mac)
    srv_msg.client_sets_value("Client", "hops", 1)
    srv_msg.client_send_msg("DISCOVER")

    misc.pass_criteria()
    srv_msg.send_wait_for_message("MUST", None, expect_response=False)


def _sflq_free_lease_count(dest: str = world.f_cfg.mgmt_address) -> int:
    """Return free-leases reported for the single v4 SFLQ pool.

    :param dest: management address of the Kea server to query
    :type dest: str
    :return: number of addresses still in the shared free-lease table
    :rtype: int
    """
    response = srv_msg.send_ctrl_cmd_via_socket(
        {"command": "sflq-pool4-get-all"}, destination_address=dest
    )
    if isinstance(response, list):
        response = response[0]
    pools = response["arguments"]["pools"]
    assert len(pools) == 1, f"Expected one SFLQ pool, got {pools}"
    return pools[0]["free-leases"]


@pytest.mark.usefixtures('_restart_all_databases')
@pytest.mark.v4
@pytest.mark.ha  # Piggybacking on HA test so we do not have to run separate job for only one test using dual_server.
@pytest.mark.dual_server
@pytest.mark.allocators
@pytest.mark.parametrize("backend", ["postgresql", "mysql"])
@pytest.mark.parametrize("scope", ["subnets", "shared-networks"])
@pytest.mark.parametrize("servers", ["single", "dual"])
def test_v4_allocators_sflq_randomness(backend, scope, servers):
    """Get 10 addresses from each subnet, check if:
    - sflq should select random pool from subnet.
    - check if all leases are correctly saved in the lease file/database
    Picking 10 leases form 1500 pools has 0.6% chance of getting subsequent addresses.
    :param backend: database backend
    :type backend: str
    :param scope: If shared networks are used, test will be run on shared networks.
    :type scope: str
    :param servers: number of kea servers to run tests on.
    :type servers: str
    """
    misc.test_setup()
    srv_control.config_srv_subnet("192.0.0.0/8", "192.0.0.0/32", allocator="shared-flq")
    for i in range(0, 20):
        for j in range(1, 250):
            srv_control.new_pool(f"192.{i}.{j}.0/32", 0)

    if scope == "shared-networks":
        srv_control.shared_subnet("192.0.0.0/8", 0)
        srv_control.set_conf_parameter_shared_subnet("name", '"name-abc"', 0)
        srv_control.set_conf_parameter_shared_subnet(
            "interface", '"$(SERVER_IFACE)"', 0
        )

    srv_control.define_lease_db_backend(backend)
    if servers == "dual":
        configure_listening_addresses_on_the_database_server(
            backend, host=world.f_cfg.mgmt_address
        )
    srv_control.build_and_send_config_files()
    srv_control.start_srv("DHCP", "started")

    # SERVER 2
    if servers == "dual":
        misc.test_setup()
        srv_control.clear_some_data("all", dest=world.f_cfg.mgmt_address_2)
        srv_control.config_srv_subnet("192.0.0.0/8", "192.0.0.0/32", allocator="shared-flq")
        for i in range(0, 20):
            for j in range(1, 250):
                srv_control.new_pool(f"192.{i}.{j}.0/32", 0)

        if scope == "shared-networks":
            srv_control.shared_subnet("192.0.0.0/8", 0)
            srv_control.set_conf_parameter_shared_subnet("name", '"name-abc"', 0)

        srv_control.define_lease_db_backend(backend, db_host=world.f_cfg.mgmt_address)
        world.dhcp_cfg["interfaces-config"]["interfaces"] = []
        srv_control.build_and_send_config_files(dest=world.f_cfg.mgmt_address_2)
        srv_control.start_srv("DHCP", "started", dest=world.f_cfg.mgmt_address_2)

    # With almost 5000 pools, we need to wait for a while for the service to start.
    wait_for_message_in_log("DHCP4_STARTED", count=1, timeout=30)
    if servers == "dual":
        wait_for_message_in_log("DHCP4_STARTED", count=1, timeout=30, destination=world.f_cfg.mgmt_address_2)

    leases_subnet1 = []
    for i in range(10, 20):
        leases_subnet1.append(
            _get_sflq_lease_4(f"22:00:00:00:00:{i}", "192.0.0.1", leases_subnet1, netmask=8)
        )

    srv_msg.check_leases(leases_subnet1, backend=backend)


@pytest.mark.usefixtures("_restart_all_databases")
@pytest.mark.v4
@pytest.mark.ha  # Piggybacking on HA test so we do not have to run separate job for only one test using dual_server.
@pytest.mark.dual_server
@pytest.mark.allocators
@pytest.mark.parametrize("backend", ["postgresql", "mysql"])
@pytest.mark.parametrize("servers", ["single", "dual"])
def test_v4_allocator_exhausted_pool(backend, servers):
    """This test will check if kea will not assign address from exhausted pool.
    :param backend: database backend to use
    :type backend: str
    :param servers: number of kea servers to run tests on
    :type servers: str
    """
    misc.test_setup()
    srv_control.config_srv_subnet('192.167.0.0/16', '192.167.0.1-192.167.0.4', allocator="shared-flq")
    srv_control.new_pool('192.167.0.6-192.167.0.8', 0)
    srv_control.new_pool('192.167.0.10-192.167.0.14', 0)

    srv_control.define_lease_db_backend(backend)
    if servers == "dual":
        configure_listening_addresses_on_the_database_server(
            backend, host=world.f_cfg.mgmt_address
        )
    srv_control.add_hooks('libdhcp_lease_cmds.so')
    srv_control.add_unix_socket()
    srv_control.build_and_send_config_files()
    srv_control.start_srv('DHCP', 'started')

    # SERVER 2
    if servers == "dual":
        misc.test_setup()
        srv_control.clear_some_data("all", dest=world.f_cfg.mgmt_address_2)
        srv_control.config_srv_subnet('192.167.0.0/16', '192.167.0.1-192.167.0.4', allocator="shared-flq")
        srv_control.new_pool('192.167.0.6-192.167.0.8', 0)
        srv_control.new_pool('192.167.0.10-192.167.0.14', 0)

        srv_control.define_lease_db_backend(backend, db_host=world.f_cfg.mgmt_address)
        world.dhcp_cfg["interfaces-config"]["interfaces"] = []
        srv_control.add_hooks('libdhcp_lease_cmds.so')
        srv_control.add_unix_socket()
        srv_control.build_and_send_config_files(dest=world.f_cfg.mgmt_address_2)
        srv_control.start_srv("DHCP", "started", dest=world.f_cfg.mgmt_address_2)

    leases_subnet1 = []
    for i in range(10, 22):
        leases_subnet1.append(
            _get_sflq_lease_4(f"22:00:00:00:00:{i}", "192.167.0.1", leases_subnet1, netmask=24)
        )

    srv_msg.check_leases(leases_subnet1, backend=backend)

    # Verify that server has no free addresses and is not responding to DISCOVER.
    misc.test_procedure()
    srv_msg.client_sets_value('Client', 'chaddr', '20:20:20:20:20:22')
    srv_msg.client_send_msg('DISCOVER')

    misc.pass_criteria()
    srv_msg.send_wait_for_message('MUST', None, expect_response=False)

    # Delete leases from the server and server is responding.
    for lease in leases_subnet1:
        cmd = {"command": "lease4-del",
               "arguments": {"ip-address": lease["address"]}}
        srv_msg.send_ctrl_cmd_via_socket(cmd)

    misc.test_procedure()
    srv_msg.client_sets_value('Client', 'chaddr', '20:20:20:20:20:22')
    srv_msg.client_send_msg('DISCOVER')

    misc.pass_criteria()
    srv_msg.send_wait_for_message('MUST', "OFFER")
    srv_msg.response_check_include_option(1)


@pytest.mark.usefixtures("_restart_all_databases")
@pytest.mark.v4
@pytest.mark.ha  # Piggybacking on HA test so we do not have to run separate job for only one test using dual_server.
@pytest.mark.dual_server
@pytest.mark.allocators
@pytest.mark.parametrize("backend", ["postgresql", "mysql"])
def test_v4_allocator_shared_between_servers(backend):
    """Two servers must allocate from one shared free-lease queue.

    Clients are relayed to server 1 and server 2 in turn. The four addresses
    in the pool are each handed out once. With the pool empty, neither server
    offers an address. Deleting a lease through server 1 returns that address
    to the queue, and server 2 is the server that gives it out again.

    :param backend: database backend
    :type backend: str
    """

    misc.test_setup()
    srv_control.config_srv_subnet(
        "192.167.0.0/16", "192.167.0.10-192.167.0.13", allocator="shared-flq"
    )
    srv_control.add_hooks('libdhcp_lease_cmds.so')
    srv_control.add_unix_socket()
    srv_control.define_lease_db_backend(backend)

    configure_listening_addresses_on_the_database_server(
        backend, host=world.f_cfg.mgmt_address
    )
    srv_control.build_and_send_config_files()
    srv_control.start_srv("DHCP", "started")

    # SERVER 2
    misc.test_setup()
    srv_control.clear_some_data("all", dest=world.f_cfg.mgmt_address_2)
    srv_control.config_srv_subnet(
        "192.167.0.0/16", "192.167.0.10-192.167.0.13", allocator="shared-flq"
    )
    srv_control.add_hooks('libdhcp_lease_cmds.so')
    srv_control.add_unix_socket()
    srv_control.define_lease_db_backend(backend, db_host=world.f_cfg.mgmt_address)
    srv_control.build_and_send_config_files(dest=world.f_cfg.mgmt_address_2)
    srv_control.start_srv("DHCP", "started", dest=world.f_cfg.mgmt_address_2)

    # The second server must not create a second copy of the pool.
    assert _sflq_free_lease_count() == 4
    assert _sflq_free_lease_count(world.f_cfg.mgmt_address_2) == 4

    servers = ["$(SRV4_ADDR)", world.f_cfg.srv4_addr_2]
    leases = []
    for i, server in enumerate(servers * 2):
        leases.append(
            _get_sflq_lease_4(
                f"22:00:00:00:00:{10 + i:02x}", "192.167.0.1", leases, server=server
            )
        )

    addresses = [lease["address"] for lease in leases]
    pool = {str(ipaddress.IPv4Address("192.167.0.10") + offset) for offset in range(4)}
    assert set(addresses) == pool, (
        f"Shared queue handed out {addresses}, expected each address of {sorted(pool)} once"
    )
    srv_msg.check_leases(leases, backend=backend)
    assert _sflq_free_lease_count() == 0
    assert _sflq_free_lease_count(world.f_cfg.mgmt_address_2) == 0

    _expect_no_sflq_offer("22:00:00:00:00:20", "192.167.0.1", "$(SRV4_ADDR)")
    _expect_no_sflq_offer("22:00:00:00:00:21", "192.167.0.1", world.f_cfg.srv4_addr_2)

    # Return one address through server 1. Server 2 must be able to lease it.
    released = leases[0]["address"]
    srv_msg.send_ctrl_cmd_via_socket(
        {"command": "lease4-del", "arguments": {"ip-address": released}}
    )
    assert _sflq_free_lease_count() == 1
    assert _sflq_free_lease_count(world.f_cfg.mgmt_address_2) == 1

    reused = _get_sflq_lease_4(
        "22:00:00:00:00:22", "192.167.0.1", [], server=world.f_cfg.srv4_addr_2
    )
    assert reused["address"] == released, (
        f"Server 2 offered {reused['address']} after server 1 deleted {released}"
    )
    assert _sflq_free_lease_count() == 0
    assert _sflq_free_lease_count(world.f_cfg.mgmt_address_2) == 0

    srv_msg.check_leases(leases[0], backend=backend, should_succeed=False)
    srv_msg.check_leases(leases[1:] + [reused], backend=backend)
