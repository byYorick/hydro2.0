<?php

namespace Tests\Feature;

use Illuminate\Database\Migrations\Migration;
use Illuminate\Database\QueryException;
use Illuminate\Support\Facades\DB;
use Tests\RefreshDatabase;
use Tests\TestCase;

class QueueContractMigrationRollbackTest extends TestCase
{
    use RefreshDatabase;

    public function test_inbox_rollback_protects_received_messages(): void
    {
        $migration = require database_path('migrations/2026_11_20_100000_create_mqtt_inbox.php');
        DB::table('mqtt_inbox')->insert([
            'message_key' => hash('sha256', 'receipt'),
            'topic' => 'hydro/test/zone/node/system/event',
            'payload' => '{}',
            'outcome' => 'rejected',
        ]);
        $this->expectException(\RuntimeException::class);
        $this->expectExceptionMessage('Cannot discard the MQTT inbox during rollback');
        $migration->down();
    }

    public function test_empty_inbox_rollback_restores_previous_status_checks(): void
    {
        $migration = require database_path('migrations/2026_11_20_100000_create_mqtt_inbox.php');
        $migration->down();
        foreach (['pending_status_updates', 'pending_status_updates_dlq'] as $table) {
            $this->assertInsertFailsWithCheckConstraint(function () use ($table): void {
                DB::table($table)->insert([
                    'cmd_id' => 'rollback-timeout',
                    'status' => 'TIMEOUT',
                    'details' => '{}',
                    'retry_count' => 1,
                    'max_attempts' => 10,
                    'last_error' => 'rollback test',
                ]);
            });
        }
    }

    public function test_queue_contract_migration_down_restores_guard_constraints(): void
    {
        $migration = require database_path('migrations/2026_02_11_041506_add_queue_contract_checks.php');
        $this->assertInstanceOf(Migration::class, $migration);

        $migration->down();

        DB::table('pending_status_updates')->insert([
            'cmd_id' => 'rollback-accepted',
            'status' => 'ACCEPTED',
            'details' => json_encode(['test' => true]),
            'retry_count' => 0,
            'max_attempts' => 10,
            'next_retry_at' => now(),
        ]);
        $this->assertDatabaseHas('pending_status_updates', [
            'cmd_id' => 'rollback-accepted',
            'status' => 'ACCEPTED',
        ]);

        $this->assertInsertFailsWithCheckConstraint(function (): void {
            DB::table('pending_status_updates')->insert([
                'cmd_id' => 'rollback-invalid',
                'status' => 'BROKEN',
                'details' => json_encode(['test' => true]),
                'retry_count' => 0,
                'max_attempts' => 10,
                'next_retry_at' => now(),
            ]);
        });

        $this->assertInsertFailsWithCheckConstraint(function (): void {
            DB::table('pending_status_updates_dlq')->insert([
                'cmd_id' => 'rollback-dlq-invalid',
                'status' => 'BROKEN',
                'details' => json_encode(['test' => true]),
                'retry_count' => 1,
                'max_attempts' => 10,
                'last_error' => 'rollback test',
            ]);
        });

        $this->assertInsertFailsWithCheckConstraint(function (): void {
            DB::table('pending_alerts')->insert([
                'zone_id' => null,
                'source' => 'BROKEN',
                'code' => 'ROLLBACK_TEST',
                'type' => 'infra_test',
                'status' => 'ACTIVE',
                'details' => json_encode(['test' => true]),
                'attempts' => 0,
                'max_attempts' => 10,
                'created_at' => now(),
                'updated_at' => now(),
            ]);
        });
    }

    private function assertInsertFailsWithCheckConstraint(callable $callback): void
    {
        try {
            DB::transaction(function () use ($callback): void {
                $callback();
            });
            $this->fail('Expected insert to fail due to check constraint.');
        } catch (QueryException $exception) {
            $this->assertStringContainsString('check', strtolower($exception->getMessage()));
        }
    }
}
