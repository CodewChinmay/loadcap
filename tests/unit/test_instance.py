"""tests/instance.py: the port of a test coordinator can be taken in the moment before it starts."""
import os
import socket
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "tests"))
from instance import Instance, PortTaken  # noqa: E402


@pytest.fixture
def other():
    """Another program that listens on a port."""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        s.listen(5)
        yield s


def test_a_port_that_was_taken_meanwhile_is_replaced(other, monkeypatch):
    monkeypatch.delenv("LOADCAP_TEST_PORT", raising=False)
    inst = Instance()
    taken = inst.port = other.getsockname()[1]
    with inst:
        assert inst.port != taken and inst.url.endswith(":%d" % inst.port)
        assert inst.env()["LOADCAP_PORT"] == str(inst.port)
        assert not inst._own_port                       # (from now on somebody may know the address)


def test_a_port_somebody_asked_for_stays(other):
    inst = Instance(port=other.getsockname()[1])
    try:
        with pytest.raises(PortTaken):
            inst.start()
    finally:
        inst.cleanup()


def test_the_coordinator_itself_finds_it_taken(other, monkeypatch):
    """The race as it happened: free when it was looked at, taken when the coordinator wanted it."""
    monkeypatch.delenv("LOADCAP_TEST_PORT", raising=False)
    inst = Instance()
    taken = inst.port = other.getsockname()[1]
    real, looks = socket.socket.bind, []

    def bind(s, address):
        if address == ("127.0.0.1", taken):
            looks.append(address)
            return None
        return real(s, address)
    monkeypatch.setattr(socket.socket, "bind", bind)
    with inst:
        assert looks and inst.port != taken
        with open(os.path.join(inst.home, "coordinator.log")) as f:
            said = f.read()
        assert "in use" in said or "10048" in said      # (Linux and macOS, Windows)
