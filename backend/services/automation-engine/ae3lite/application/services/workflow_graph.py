"""Граф workflow AE3: статические рёбра StageDef и динамические переходы handlers.

Модуль не исполняет стадии. Он собирает проверяемый граф для аудита:
достижимость от входных стадий, тупики и ссылки на несуществующие стадии.
"""

from __future__ import annotations

from collections import defaultdict, deque
from typing import Iterable, Mapping

from ae3lite.application.services.topology_pack import HYDRAULIC_ENTRY_BY_TASK_TYPE
from ae3lite.application.services.workflow_topology import default_topology_registry, StageDef

# Динамические рёбра, которые handlers возвращают помимо StageDef.next_stage.
# Ключ — topology pack. Значение — пары (from, to).
_TWO_TANK_DYNAMIC_EDGES: tuple[tuple[str, str], ...] = (
    ("startup", "complete_ready"),
    ("startup", "solution_fill_start"),
    ("startup", "clean_fill_start"),
    ("clean_fill_check", "clean_fill_stop_to_solution"),
    ("clean_fill_check", "clean_fill_retry_stop"),
    ("clean_fill_check", "clean_fill_timeout_stop"),
    ("clean_fill_check", "clean_fill_source_empty_stop"),
    ("clean_fill_check", "manual_hold"),
    ("solution_fill_check", "solution_fill_stop_to_ready"),
    ("solution_fill_check", "solution_fill_stop_to_prepare"),
    ("solution_fill_check", "solution_fill_stop_to_refill_confirm"),
    ("solution_fill_check", "solution_fill_source_empty_stop"),
    ("solution_fill_check", "solution_fill_leak_stop"),
    ("solution_fill_check", "solution_fill_timeout_stop"),
    ("solution_fill_check", "manual_hold"),
    ("prepare_recirculation_check", "prepare_recirculation_stop_to_ready"),
    ("prepare_recirculation_check", "prepare_recirculation_window_exhausted"),
    ("prepare_recirculation_check", "prepare_recirculation_solution_low_stop"),
    ("prepare_recirculation_check", "manual_hold"),
    ("prepare_recirculation_window_exhausted", "prepare_recirculation_check"),
    ("await_ready", "decision_gate"),
    ("decision_gate", "irrigation_start"),
    ("decision_gate", "completed_skip"),
    ("irrigation_check", "irrigation_stop_to_ready"),
    ("irrigation_check", "irrigation_stop_to_setup"),
    ("irrigation_check", "irrigation_pump_stop"),
    ("irrigation_check", "manual_hold"),
    ("solution_topup_guard", "solution_topup_complete"),
    ("solution_topup_guard", "solution_topup_start"),
    ("solution_topup_check", "solution_topup_stop"),
    ("solution_topup_check", "solution_topup_source_empty_stop"),
    ("solution_topup_check", "solution_topup_leak_stop"),
    ("solution_topup_check", "solution_topup_timeout_stop"),
    ("solution_topup_check", "manual_hold"),
    ("await_operator_drain_confirm", "solution_drain_start"),
    ("await_operator_drain_confirm", "solution_change_operator_timeout_stop"),
    ("await_operator_drain_confirm", "solution_change_abort_stop"),
    ("await_operator_refill_confirm", "prepare_recirculation_start"),
    ("await_operator_refill_confirm", "solution_change_operator_timeout_stop"),
    ("await_operator_refill_confirm", "solution_change_abort_stop"),
    ("solution_drain_check", "solution_drain_stop_to_clean_fill"),
    ("solution_drain_check", "solution_drain_timeout_stop"),
    ("solution_drain_check", "manual_hold"),
    ("manual_hold", "clean_fill_start"),
    ("manual_hold", "solution_fill_start"),
    ("manual_hold", "prepare_recirculation_start"),
    ("manual_hold", "solution_topup_start"),
    ("manual_hold", "solution_drain_start"),
    ("manual_hold", "irrigation_stop_to_ready"),
    ("manual_hold", "clean_fill_check"),
    ("manual_hold", "solution_fill_check"),
    ("manual_hold", "prepare_recirculation_check"),
    ("manual_hold", "solution_topup_check"),
    ("manual_hold", "solution_drain_check"),
    ("complete_ready", "irrigation_start"),
)

_TERMINAL_HANDLERS = frozenset({"ready"})
_TERMINAL_STAGES = frozenset(
    {
        "complete_ready",
        "completed_run",
        "completed_skip",
        "solution_topup_complete",
    }
)


def static_edges(stages: Mapping[str, StageDef]) -> tuple[tuple[str, str], ...]:
    edges: list[tuple[str, str]] = []
    for name, stage in stages.items():
        if stage.next_stage:
            edges.append((name, stage.next_stage))
        if stage.on_corr_success:
            edges.append((name, stage.on_corr_success))
        if stage.on_corr_fail and stage.on_corr_fail != stage.on_corr_success:
            edges.append((name, stage.on_corr_fail))
    return tuple(edges)


def dynamic_edges_for(topology: str, stages: Mapping[str, StageDef]) -> tuple[tuple[str, str], ...]:
    if topology in {"two_tank", "two_tank_drip_substrate_trays", "single_tank"}:
        source = _TWO_TANK_DYNAMIC_EDGES
    else:
        source = ()
    known = set(stages)
    return tuple((src, dst) for src, dst in source if src in known and dst in known)


def workflow_edges(topology: str, stages: Mapping[str, StageDef]) -> tuple[tuple[str, str], ...]:
    merged = list(static_edges(stages))
    merged.extend(dynamic_edges_for(topology, stages))
    # Preserve order, drop duplicates.
    seen: set[tuple[str, str]] = set()
    ordered: list[tuple[str, str]] = []
    for edge in merged:
        if edge not in seen:
            seen.add(edge)
            ordered.append(edge)
    return tuple(ordered)


def entry_stages(topology: str) -> tuple[str, ...]:
    registry = default_topology_registry()
    pack = registry.try_pack(topology)
    if pack is None:
        return ()
    if pack.entry_by_task_type:
        return tuple(dict.fromkeys(pack.entry_by_task_type.values()))
    if topology in {"generic_cycle_start", "lighting_tick"}:
        return tuple(pack.stages)
    return tuple(HYDRAULIC_ENTRY_BY_TASK_TYPE.values())


def analyze_topology(topology: str) -> dict[str, object]:
    registry = default_topology_registry()
    pack = registry.pack(topology)
    stages = pack.stages
    edges = workflow_edges(topology, stages)
    outgoing: dict[str, set[str]] = defaultdict(set)
    for src, dst in edges:
        outgoing[src].add(dst)

    entries = [name for name in entry_stages(topology) if name in stages]
    reachable: set[str] = set()
    queue: deque[str] = deque(entries)
    while queue:
        current = queue.popleft()
        if current in reachable:
            continue
        reachable.add(current)
        queue.extend(sorted(outgoing.get(current, ())))

    missing_refs = sorted(
        {
            dst
            for _src, dst in edges
            if dst not in stages
        }
        | {
            src
            for src, _dst in edges
            if src not in stages
        }
    )
    unreachable = sorted(set(stages) - reachable)
    command_batch = pack.execution_mode == "command_batch"
    dead_ends = sorted(
        name
        for name, stage in stages.items()
        if name in reachable
        and not outgoing.get(name)
        and not command_batch
        and stage.handler not in _TERMINAL_HANDLERS
        and name not in _TERMINAL_STAGES
        and stage.terminal_error is None
    )
    return {
        "topology": topology,
        "stage_count": len(stages),
        "edge_count": len(edges),
        "entries": entries,
        "unreachable": unreachable,
        "dead_ends": dead_ends,
        "missing_refs": missing_refs,
        "edges": edges,
    }


def assert_topology_graph(topology: str) -> None:
    report = analyze_topology(topology)
    problems: list[str] = []
    if report["missing_refs"]:
        problems.append(f"missing refs: {report['missing_refs']}")
    if report["unreachable"]:
        problems.append(f"unreachable: {report['unreachable']}")
    if report["dead_ends"]:
        problems.append(f"dead ends: {report['dead_ends']}")
    if problems:
        raise AssertionError(f"{topology}: " + "; ".join(problems))


def hydraulic_topologies() -> Iterable[str]:
    return ("two_tank", "two_tank_drip_substrate_trays", "single_tank")


_CANONICAL_TOPOLOGIES = frozenset(
    {
        "two_tank",
        "two_tank_drip_substrate_trays",
        "single_tank",
        "generic_cycle_start",
        "lighting_tick",
    }
)


def is_allowed_transition(topology: str, from_stage: str, to_stage: str) -> bool:
    """Разрешён ли переход для канонической topology.

    Повтор той же стадии разрешён: handlers используют его как retry.
    Неизвестная topology не проверяется этим каталогом.
    """
    normalized = str(topology or "").strip().lower()
    if normalized not in _CANONICAL_TOPOLOGIES:
        return True
    source = str(from_stage or "").strip()
    target = str(to_stage or "").strip()
    if not source or not target:
        return False
    if source == target:
        return True
    registry = default_topology_registry()
    if not registry.has_topology(normalized):
        return True
    edges = set(workflow_edges(normalized, registry.stages(normalized)))
    return (source, target) in edges
