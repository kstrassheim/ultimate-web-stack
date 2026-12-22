"""Tests for the loopback-only access checks (issue #162)."""

import pytest

from common.local_client import client_host, is_loopback_host


class TestIsLoopbackHost:
    @pytest.mark.parametrize("host", [
        "127.0.0.1",
        "127.0.0.53",
        "127.1.2.3",
        "::1",
        "::ffff:127.0.0.1",
        "localhost",
        "LOCALHOST",
        "[::1]",
    ])
    def test_local_hosts_are_local(self, host):
        assert is_loopback_host(host) is True

    @pytest.mark.parametrize("host", [
        "203.0.113.7",       # public address
        "10.0.0.5",          # private LAN address
        "172.16.0.1",        # private LAN address
        "192.168.1.10",      # private LAN address
        "169.254.169.254",   # link-local metadata address
        "8.8.8.8",
        "::ffff:203.0.113.7",
        "2001:db8::1",
        "example.com",
        "",
        None,
    ])
    def test_remote_hosts_are_not_local(self, host):
        assert is_loopback_host(host) is False

    def test_non_string_host_is_handled(self):
        assert is_loopback_host(12345) is False


class TestClientHost:
    def test_extracts_the_host_from_a_client_tuple(self):
        assert client_host(("127.0.0.1", 54321)) == "127.0.0.1"

    def test_returns_none_without_client_metadata(self):
        assert client_host(None) is None

    def test_survives_a_non_subscriptable_client(self):
        assert client_host(12345) is None
