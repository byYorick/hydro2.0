<?php

declare(strict_types=1);

namespace App\Support;

use Illuminate\Support\Facades\DB;

/** PostgreSQL columns consumed by AE3. Used at release time and in CI. */
final class AutomationSchemaSnapshot
{
    /**
     * Таблицы, от которых зависит AE3. При добавлении новой зависимости — добавь и сюда,
     * и в laravel_schema_contract.py::ALL_TABLES.
     */
    private const TRACKED_TABLES = [
        'ae_tasks',
        'ae_commands',
        'ae_stage_transitions',
        'ae_zone_leases',
        'pid_state',
        'zone_workflow_state',
        'zone_automation_intents',
        'zones',
        'greenhouses',
        'grow_cycles',
        'grow_cycle_phases',
        'automation_effective_bundles',
        'automation_config_documents',
        'sensors',
        'telemetry_last',
        'telemetry_samples',
        'zone_events',
        'nodes',
        'node_channels',
        'channel_bindings',
        'pump_calibrations',
        'alerts',
        'commands',
        'unassigned_node_errors',
        'greenhouse_automation_intents',
        'greenhouse_automation_tasks',
        'greenhouse_automation_leases',
        'greenhouse_automation_state',
        'greenhouse_manual_overrides',
    ];

    /**
     * @return array<string, mixed>
     */
    public static function capture(): array
    {
        $tables = [];

        $columnRows = DB::select(
            'SELECT table_name, column_name, data_type, udt_name, is_nullable '
            .'FROM information_schema.columns '
            .'WHERE table_schema = current_schema() AND table_name = ANY(?::text[]) '
            .'ORDER BY table_name, ordinal_position',
            ['{'.implode(',', self::TRACKED_TABLES).'}']
        );

        foreach ($columnRows as $row) {
            $tables[$row->table_name]['columns'][$row->column_name] = [
                'data_type' => $row->data_type,
                'udt_name' => $row->udt_name,
                'is_nullable' => $row->is_nullable,
            ];
        }

        foreach (self::TRACKED_TABLES as $name) {
            if (! isset($tables[$name])) {
                $tables[$name] = ['columns' => []]; // missing — явно зафиксируем
            }
        }

        ksort($tables);
        foreach ($tables as &$tbl) {
            ksort($tbl['columns']);
        }
        unset($tbl);

        return [
            'version' => 1,
            'generated_at' => date(DATE_ATOM),
            'tracked_tables_count' => count(self::TRACKED_TABLES),
            'tables' => $tables,
        ];
    }
}
