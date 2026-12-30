<?php

declare(strict_types=1);

namespace Tests\Feature;

use App\Models\Zone;
use Illuminate\Support\Facades\DB;
use Tests\RefreshDatabase;
use Tests\TestCase;

class DoseRetentionTest extends TestCase
{
    use RefreshDatabase;

    public function test_cleanup_preserves_doses_awaiting_reconciliation(): void
    {
        $zone = Zone::factory()->create();
        foreach (['unconfirmed', 'unknown', 'awaiting-pid', 'accounted'] as $case) {
            $taskId = DB::table('ae_tasks')->insertGetId([
                'zone_id' => $zone->id,
                'task_type' => 'cycle_start',
                'status' => 'failed',
                'idempotency_key' => 'cleanup-'.$case,
                'scheduled_for' => now()->subDays(120),
                'due_at' => now()->subDays(120),
                'created_at' => now()->subDays(120),
                'updated_at' => now()->subDays(120),
            ]);
            $payload = ['cmd' => 'dose'];
            if ($case === 'unknown') {
                $payload['_ae3_dose_receipt'] = ['basis' => 'unknown'];
            }
            if ($case === 'accounted') {
                $payload['_ae3_dose_accounted'] = true;
            }
            DB::table('ae_commands')->insert([
                'task_id' => $taskId,
                'step_no' => 1,
                'node_uid' => 'nd-pump',
                'channel' => 'pump_acid',
                'payload' => json_encode($payload, JSON_THROW_ON_ERROR),
                'publish_status' => $case === 'unconfirmed' ? 'published_unconfirmed' : 'accepted',
                'terminal_status' => match ($case) {
                    'unconfirmed' => null, 'unknown' => 'ERROR', default => 'DONE',
                },
            ]);
        }

        $this->artisan('ae3:cleanup-old-tasks', ['--days' => 90])
            ->assertSuccessful();

        $this->assertDatabaseMissing('ae_tasks', ['idempotency_key' => 'cleanup-accounted']);
        foreach (['unconfirmed', 'unknown', 'awaiting-pid'] as $case) {
            $this->assertDatabaseHas('ae_tasks', ['idempotency_key' => 'cleanup-'.$case]);
        }
    }
}
