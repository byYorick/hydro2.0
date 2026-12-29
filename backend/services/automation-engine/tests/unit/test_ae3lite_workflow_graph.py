"""Граф AE3: достижимость, тупики и ссылки после разложения topology."""

from ae3lite.application.services.workflow_graph import (
    analyze_topology,
    assert_topology_graph,
    hydraulic_topologies,
)


def test_hydraulic_graphs_are_reachable_and_have_no_dead_ends() -> None:
    for topology in hydraulic_topologies():
        assert_topology_graph(topology)
        report = analyze_topology(topology)
        assert report["stage_count"] > 0
        assert report["edge_count"] > report["stage_count"]


def test_command_batch_topologies_are_single_stage() -> None:
    for topology in ("generic_cycle_start", "lighting_tick"):
        assert_topology_graph(topology)
        report = analyze_topology(topology)
        assert report["stage_count"] == 1
        assert report["dead_ends"] == []


def test_single_tank_graph_has_no_clean_fill_edges() -> None:
    report = analyze_topology("single_tank")
    edges = report["edges"]
    assert all(not src.startswith("clean_fill_") and not dst.startswith("clean_fill_") for src, dst in edges)
