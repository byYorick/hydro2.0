"""A5: runtime использует один канонический TopologyRegistry."""

from ae3lite.application.services.workflow_topology import (
    TopologyRegistry,
    default_topology_registry,
)


def test_default_topology_registry_is_process_singleton() -> None:
    first = default_topology_registry()
    second = default_topology_registry()
    assert first is second
    assert first.pack("two_tank").id == "two_tank"
    assert first.validate("two_tank") == []


def test_explicit_registry_stays_independent() -> None:
    custom = TopologyRegistry()
    assert custom is not default_topology_registry()
    assert custom.validate("single_tank") == []
