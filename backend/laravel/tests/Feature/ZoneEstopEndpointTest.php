<?php

namespace Tests\Feature;

use App\Models\Command;
use App\Models\DeviceNode;
use App\Models\Greenhouse;
use App\Models\User;
use App\Models\Zone;
use App\Models\ZoneEvent;
use App\Services\PythonBridgeService;
use App\Services\ZoneEstopService;
use Illuminate\Support\Facades\DB;
use Illuminate\Support\Facades\Gate;
use Illuminate\Support\Facades\Http;
use Tests\RefreshDatabase;
use Tests\TestCase;

class ZoneEstopEndpointTest extends TestCase
{
    use RefreshDatabase;

    public function test_operator_can_engage_and_release_estop_and_each_call_is_audited(): void
    {
        $zone = Zone::factory()->create();
        $user = User::factory()->create(['role' => 'operator']);

        $node = DeviceNode::factory()->create([
            'zone_id' => $zone->id,
            'status' => 'online',
            'type' => 'ph',
        ]);
        $this->mockRelease();

        $engaged = $this->actingAs($user)->postJson("/api/zones/{$zone->id}/estop", [
            'action' => 'engage',
            'reason' => 'дым в шкафу',
        ]);

        $engaged->assertOk()
            ->assertJsonPath('data.action', 'engage')
            ->assertJsonPath('data.result', 'engaged')
            ->assertJsonPath('data.estop.active', true)
            ->assertJsonPath('data.estop.source', 'operator');

        $this->assertDatabaseHas('zone_events', [
            'zone_id' => $zone->id,
            'type' => 'EMERGENCY_STOP_ACTIVATED',
        ]);
        $this->assertAudit($zone->id, $user->id, 'engage', 'engaged');

        $this->actingAs($user)->postJson("/api/nodes/{$node->id}/commands", [
            'cmd' => 'dose',
            'channel' => 'pump_acid',
            'params' => ['ml' => 1],
        ])->assertStatus(409)->assertJsonPath('code', 'estop_active');

        $this->completeStop();
        $released = $this->actingAs($user)->postJson("/api/zones/{$zone->id}/estop", [
            'action' => 'release',
            'reason' => 'дым устранён', 'stop_event_id' => $engaged->json('data.estop.event_id'),
        ]);
        $released->assertOk()
            ->assertJsonPath('data.result', 'release_requested')
            ->assertJsonPath('data.estop.active', true)
            ->assertJsonPath('data.estop.release_status', 'pending');
        $this->assertAudit($zone->id, $user->id, 'release', 'release_requested');
        Command::where('cmd', 'exit_safe_mode')->update(['status' => 'DONE']);
        $this->getJson("/api/zones/{$zone->id}/estop")
            ->assertJsonPath('data.estop.active', true)->assertJsonPath('data.estop.release_status', 'confirmed');
        $this->postJson("/api/zones/{$zone->id}/estop", [
            'action' => 'release', 'reason' => 'все выходы проверены',
            'confirm_release_id' => $released->json('data.estop.event_id'),
        ])->assertOk()
            ->assertJsonPath('data.result', 'released')
            ->assertJsonPath('data.estop.active', false);
        $this->assertAudit($zone->id, $user->id, 'release', 'released');

        $this->getJson("/api/zones/{$zone->id}/estop")
            ->assertOk()
            ->assertJsonPath('data.estop.active', false);
    }

    public function test_safe_mode_response_must_match_node_and_channel_even_on_retry(): void
    {
        config(['services.python_bridge.ingest_token' => 'test-token']);
        $zone = Zone::factory()->create();
        $node = DeviceNode::factory()->create(['zone_id' => $zone->id, 'type' => 'ph']);
        $this->withHeader('Authorization', 'Bearer test-token');
        foreach (['enter_safe_mode', 'exit_safe_mode'] as $name) {
            $command = Command::create([
                'zone_id' => $zone->id, 'node_id' => $node->id, 'channel' => 'system',
                'cmd_id' => 'test-'.$name, 'cmd' => $name, 'status' => 'SENT',
            ]);
            $body = ['cmd_id' => $command->cmd_id, 'status' => 'DONE'];
            foreach ([[], ['node_uid' => 'nd-other', 'channel' => 'system'],
                ['node_uid' => $node->uid, 'channel' => 'pump']] as $details) {
                $this->postJson('/api/python/commands/ack', $body + ['details' => $details])
                    ->assertOk()->assertJsonPath('message', 'Command response target mismatch');
                $this->assertSame('SENT', $command->refresh()->status);
            }
            $message = $body + ['details' => ['node_uid' => $node->uid, 'channel' => 'system']];
            $node->update(['zone_id' => null]);
            $this->postJson('/api/python/commands/ack', $message)
                ->assertOk()->assertJsonPath('message', 'Command response target mismatch');
            $this->assertSame('SENT', $command->refresh()->status);
            $node->update(['zone_id' => $zone->id]);
            $this->postJson('/api/python/commands/ack', $message)->assertOk();
            $this->assertSame('DONE', $command->refresh()->status);
        }
    }

    public function test_release_without_reason_is_422(): void
    {
        $zone = Zone::factory()->create();
        $user = User::factory()->create(['role' => 'operator']);

        $this->actingAs($user)->postJson("/api/zones/{$zone->id}/estop", [
            'action' => 'release',
            'reason' => 'ok',
        ])->assertStatus(422)->assertJsonValidationErrors(['reason']);
    }

    public function test_policy_allows_operator_and_denies_viewer_and_stranger(): void
    {
        $zone = Zone::factory()->create();
        $operator = User::factory()->create(['role' => 'operator']);
        $viewer = User::factory()->create(['role' => 'viewer']);
        $stranger = User::factory()->create(['role' => 'operator']);
        $this->revokeZone($stranger, $zone);

        $this->assertTrue(Gate::forUser($operator)->allows('engageEstop', $zone));
        $this->assertTrue(Gate::forUser($operator)->allows('releaseEstop', $zone));
        $this->assertFalse(Gate::forUser($viewer)->allows('engageEstop', $zone));
        $this->assertFalse(Gate::forUser($stranger)->allows('engageEstop', $zone));
        $this->assertFalse(Gate::forUser($stranger)->allows('releaseEstop', $zone));

        $this->actingAs($viewer)->postJson("/api/zones/{$zone->id}/estop", [
            'action' => 'engage',
        ])->assertStatus(403);

        $this->actingAs($stranger)->postJson("/api/zones/{$zone->id}/estop", [
            'action' => 'engage',
        ])->assertStatus(403);
    }

    public function test_stop_reaches_online_and_offline_nodes_and_requires_terminal_done(): void
    {
        $zone = Zone::factory()->create();
        $user = User::factory()->create(['role' => 'operator']);
        $nodes = collect(['online', 'offline'])->map(fn ($status) => DeviceNode::factory()->create([
            'zone_id' => $zone->id, 'status' => $status, 'type' => 'ph',
        ]));
        $this->mock(PythonBridgeService::class, fn ($mock) => $mock->shouldNotReceive('sendNodeCommand'));
        $this->actingAs($user)->postJson("/api/zones/{$zone->id}/estop", ['action' => 'engage'])
            ->assertOk()->assertJsonPath('data.estop.stop_status', 'pending');
        $entries = ZoneEvent::where('zone_id', $zone->id)->where('type', 'EMERGENCY_STOP_ACTIVATED')
            ->sole()->payload_json['dispatch']['commands'];
        $this->assertCount(2, $entries);
        $this->assertCount(2, array_unique(array_column($entries, 'cmd_id')));
        foreach ($entries as $i => $entry) {
            $this->assertSame($nodes[$i]->uid, $entry['node_uid']);
            $this->assertDatabaseHas('commands', [
                'zone_id' => $zone->id, 'node_id' => $nodes[$i]->id, 'cmd_id' => $entry['cmd_id'],
                'source' => 'operator_estop', 'status' => 'QUEUED', 'channel' => 'system', 'cmd' => 'enter_safe_mode',
            ]);
        }
        Command::query()->update(['status' => 'ACK']);
        $this->getJson("/api/zones/{$zone->id}/estop")->assertJsonPath('data.estop.stop_status', 'pending');
        Command::query()->update(['status' => 'DONE']);
        $this->getJson("/api/zones/{$zone->id}/estop")->assertJsonPath('data.estop.stop_status', 'confirmed');
        ZoneEvent::create(['zone_id' => $zone->id, 'type' => 'EMERGENCY_STOP_RELEASED',
            'payload_json' => ['source' => 'node_event'], 'created_at' => now()->addSecond()]);
        $this->getJson("/api/zones/{$zone->id}/estop")->assertJsonPath('data.estop.active', true);
        Command::query()->update(['status' => 'ERROR']);
        $this->getJson("/api/zones/{$zone->id}/estop")
            ->assertJsonPath('data.estop.active', true)->assertJsonPath('data.estop.stop_status', 'failed');
    }

    public function test_stop_delivery_failure_keeps_latch_and_is_visible(): void
    {
        $zone = Zone::factory()->create();
        DeviceNode::factory()->create(['zone_id' => $zone->id, 'type' => 'climate']);
        $url = "/api/zones/{$zone->id}/estop";
        $this->actingAs(User::factory()->create(['role' => 'operator']))
            ->postJson($url, ['action' => 'engage'])->assertOk()->assertJsonPath('data.estop.stop_status', 'pending');
        Command::where('source', 'operator_estop')->update(['status' => 'SEND_FAILED']);
        $this->getJson($url)
            ->assertOk()->assertJsonPath('data.estop.active', true)->assertJsonPath('data.estop.stop_status', 'failed');
    }

    public function test_rollback_removes_both_stop_and_jobs_if_enqueue_fails(): void
    {
        $zone = Zone::factory()->create();
        DeviceNode::factory()->create(['zone_id' => $zone->id, 'type' => 'ph']);
        DB::listen(function ($query): void {
            if (str_starts_with($query->sql, 'insert into "commands"')) {
                throw new \RuntimeException('interrupted after enqueue');
            }
        });
        try {
            app(ZoneEstopService::class)->apply($zone, 'engage', null, null);
            $this->fail('Expected rollback');
        } catch (\RuntimeException $error) {
            $this->assertSame('interrupted after enqueue', $error->getMessage());
        }
        foreach (['commands', 'zone_events', 'zone_estop_sources'] as $table) {
            $this->assertDatabaseMissing($table, ['zone_id' => $zone->id]);
        }
    }

    public function test_release_is_blocked_while_ae_task_is_running(): void
    {
        $zone = Zone::factory()->create();
        DB::table('ae_zone_leases')->insert(['zone_id' => $zone->id, 'owner' => 'test-worker',
            'leased_until' => now()->addMinute(), 'updated_at' => now()]);
        $this->mock(PythonBridgeService::class, fn ($mock) => $mock->shouldNotReceive('sendNodeCommand'));
        $this->actingAs(User::factory()->create(['role' => 'operator']))
            ->postJson("/api/zones/{$zone->id}/estop", ['action' => 'release', 'reason' => 'опасность устранена'])
            ->assertStatus(409)->assertJsonPath('code', 'ae3_zone_lease_held');
    }

    public function test_release_cannot_resume_in_flight_greenhouse_climate_commands(): void
    {
        $zone = Zone::factory()->create(['greenhouse_id' => Greenhouse::factory()->create()->id]);
        DB::table('greenhouse_automation_leases')->insert(['greenhouse_id' => $zone->greenhouse_id,
            'owner' => 'climate-worker', 'leased_until' => now()->addMinute(), 'updated_at' => now()]);
        $this->actingAs(User::factory()->create(['role' => 'operator']))
            ->postJson("/api/zones/{$zone->id}/estop", ['action' => 'release', 'reason' => 'опасность устранена'])
            ->assertStatus(409)->assertJsonPath('code', 'ae3_zone_lease_held');
    }

    public function test_operator_release_does_not_mask_a_physical_estop(): void
    {
        $zone = Zone::factory()->create();
        ZoneEvent::create(['zone_id' => $zone->id, 'type' => 'EMERGENCY_STOP_ACTIVATED',
            'payload_json' => ['source' => 'node_event', 'node_uid' => 'nd-peer']]);
        $this->actingAs(User::factory()->create(['role' => 'operator']))
            ->postJson("/api/zones/{$zone->id}/estop", ['action' => 'engage'])->assertOk();
        $this->postJson("/api/zones/{$zone->id}/estop", ['action' => 'release', 'reason' => 'операторский стоп снят'])
            ->assertStatus(409)->assertJsonPath('code', 'estop_physical_active');
        $this->getJson("/api/zones/{$zone->id}/estop")->assertJsonPath('data.estop.active', true)
            ->assertJsonPath('data.estop.node_uid', 'nd-peer');
        ZoneEvent::create(['zone_id' => $zone->id, 'type' => 'EMERGENCY_STOP_RELEASED',
            'payload_json' => ['source' => 'node_event', 'node_uid' => 'nd-other']]);
        $this->getJson("/api/zones/{$zone->id}/estop")->assertJsonPath('data.estop.active', true);
        ZoneEvent::create(['zone_id' => $zone->id, 'type' => 'EMERGENCY_STOP_RELEASED',
            'payload_json' => ['source' => 'node_event', 'node_uid' => 'nd-peer']]);
        $this->getJson("/api/zones/{$zone->id}/estop")->assertJsonPath('data.estop.active', true)
            ->assertJsonPath('data.estop.physical_active', false);
    }

    public function test_operator_stop_notifies_existing_ae_zone_event_channel(): void
    {
        $notifications = [];
        DB::listen(function ($query) use (&$notifications): void {
            if (str_contains($query->sql, 'pg_notify')) {
                $notifications[] = $query->bindings;
            }
        });
        $zone = Zone::factory()->create();
        $this->actingAs(User::factory()->create(['role' => 'operator']))
            ->postJson("/api/zones/{$zone->id}/estop", ['action' => 'engage'])->assertOk();
        $this->assertCount(1, $notifications);
        $this->assertSame('ae_zone_event', $notifications[0][0]);
        $payload = json_decode($notifications[0][1], true);
        $this->assertSame('operator', $payload['source']);
        $this->assertSame('storage_state', $payload['channel']);
        $this->assertSame('EMERGENCY_STOP_ACTIVATED', $payload['event_type']);
    }

    public function test_empty_dispatch_cannot_confirm_stop(): void
    {
        $zone = Zone::factory()->create();
        $this->actingAs(User::factory()->create(['role' => 'operator']))
            ->postJson("/api/zones/{$zone->id}/estop", ['action' => 'engage'])
            ->assertOk()->assertJsonPath('data.estop.active', true)
            ->assertJsonPath('data.estop.stop_status', 'failed')
            ->assertJsonPath('data.estop.target_state', 'unknown');
    }

    public function test_archiving_an_old_latch_does_not_change_admission(): void
    {
        $zone = Zone::factory()->create();
        DB::table('zone_events')->insert([
            'zone_id' => $zone->id, 'type' => 'EMERGENCY_STOP_ACTIVATED',
            'payload_json' => json_encode(['source' => 'operator']),
            'created_at' => now()->subDays(181),
        ]);
        $estop = app(ZoneEstopService::class);
        $before = $estop->status($zone);
        $this->assertTrue($before['active']);
        $this->artisan('zone-events:archive')->assertSuccessful();
        $this->assertDatabaseMissing('zone_events', ['id' => $before['event_id']]);
        $this->assertSame($before, $estop->status($zone));
    }

    public function test_failed_release_keeps_manual_commands_blocked(): void
    {
        $zone = Zone::factory()->create();
        $node = DeviceNode::factory()->create(['zone_id' => $zone->id, 'type' => 'ph', 'status' => 'online']);
        $this->mock(PythonBridgeService::class, function ($mock): void {
            $mock->shouldReceive('sendNodeCommand')->once()->andThrow(new \RuntimeException('HL unavailable'));
        });
        $url = "/api/zones/{$zone->id}/estop";
        $this->actingAs(User::factory()->create(['role' => 'operator']))
            ->postJson($url, ['action' => 'engage'])->assertOk()->assertJsonPath('data.estop.stop_status', 'pending');
        $this->completeStop();
        $this->postJson($url, ['action' => 'release', 'reason' => 'место осмотрено',
            'stop_event_id' => $this->getJson($url)->json('data.estop.event_id')])
            ->assertOk()->assertJsonPath('data.estop.release_status', 'failed')
            ->assertJsonPath('data.estop.active', true);
        $this->postJson("/api/nodes/{$node->id}/commands", [
            'cmd' => 'dose', 'channel' => 'pump_acid', 'params' => ['ml' => 1],
        ])->assertStatus(409)->assertJsonPath('code', 'estop_active');
    }

    public function test_two_of_three_done_and_wrong_command_never_confirm_stop(): void
    {
        $zone = Zone::factory()->create();
        $nodes = DeviceNode::factory()->count(3)->create(['zone_id' => $zone->id, 'type' => 'ph']);
        $url = "/api/zones/{$zone->id}/estop";
        $this->actingAs(User::factory()->create(['role' => 'operator']))
            ->postJson($url, ['action' => 'engage'])->assertOk();
        $this->completeStop();
        $last = Command::query()->where('node_id', $nodes->last()->id);
        $last->update(['status' => 'ACK']);
        $this->getJson($url)->assertJsonPath('data.estop.stop_status', 'pending')
            ->assertJsonPath('data.estop.unconfirmed_nodes', [$nodes->last()->uid]);
        $this->postJson($url, ['action' => 'release', 'reason' => 'контроль'])->assertStatus(409);
        $last->update(['status' => 'DONE', 'cmd' => 'exit_safe_mode']);
        $this->getJson($url)->assertJsonPath('data.estop.stop_status', 'failed');
        $last->update(['cmd' => 'enter_safe_mode']);
        $this->getJson($url)->assertJsonPath('data.estop.stop_status', 'confirmed');
        $nodes->last()->update(['zone_id' => null]);
        $this->getJson($url)->assertJsonPath('data.estop.target_state', 'changed')
            ->assertJsonPath('data.estop.stop_status', 'failed')
            ->assertJsonPath('data.estop.unconfirmed_nodes', [$nodes->last()->uid]);
    }

    public function test_new_stop_invalidates_release_even_after_late_done(): void
    {
        $zone = Zone::factory()->create();
        DeviceNode::factory()->create(['zone_id' => $zone->id, 'type' => 'ph']);
        $this->mockRelease();
        $url = "/api/zones/{$zone->id}/estop";
        $this->actingAs(User::factory()->create(['role' => 'operator']))
            ->postJson($url, ['action' => 'engage'])->assertOk();
        $this->completeStop();
        $release = ['action' => 'release', 'reason' => 'контроль на месте'];
        $stop = $this->getJson($url)->json('data.estop.event_id');
        $this->postJson($url, $release + ['stop_event_id' => $stop + 1])->assertStatus(409);
        $id = $this->postJson($url, $release + ['stop_event_id' => $stop])->assertOk()
            ->assertJsonPath('data.estop.active', true)
            ->assertJsonPath('data.estop.release_status', 'pending')->json('data.estop.event_id');
        $confirm = $release + ['confirm_release_id' => $id];
        $this->postJson($url, $confirm)->assertStatus(409);
        $this->postJson($url, ['action' => 'engage'])->assertOk();
        Command::where('cmd', 'exit_safe_mode')->update(['status' => 'DONE']);
        $this->postJson($url, $confirm)->assertStatus(409)->assertJsonPath('code', 'estop_release_stale');
        $this->getJson($url)->assertJsonPath('data.estop.active', true)
            ->assertJsonPath('data.estop.release_status', 'not_requested');
    }

    public function test_local_press_and_release_during_reset_invalidates_attempt(): void
    {
        $zone = Zone::factory()->create();
        DeviceNode::factory()->create(['zone_id' => $zone->id, 'type' => 'ph']);
        $this->mockRelease();
        $url = "/api/zones/{$zone->id}/estop";
        $this->actingAs(User::factory()->create(['role' => 'operator']))
            ->postJson($url, ['action' => 'engage'])->assertOk();
        $this->completeStop();
        $release = ['action' => 'release', 'reason' => 'контроль на месте'];
        $stop = $this->getJson($url)->json('data.estop.event_id');
        $this->postJson($url, $release + ['stop_event_id' => $stop + 1])->assertStatus(409);
        $id = $this->postJson($url, $release + ['stop_event_id' => $stop])->assertOk()->json('data.estop.event_id');
        foreach (['EMERGENCY_STOP_ACTIVATED', 'EMERGENCY_STOP_RELEASED'] as $type) {
            ZoneEvent::create(['zone_id' => $zone->id, 'type' => $type,
                'payload_json' => ['source' => 'node_event', 'node_uid' => 'nd-contact']]);
        }
        Command::where('cmd', 'exit_safe_mode')->update(['status' => 'DONE']);
        $this->postJson($url, $release + ['confirm_release_id' => $id])->assertStatus(409);
        $this->getJson($url)->assertJsonPath('data.estop.active', true)
            ->assertJsonPath('data.estop.release_status', 'failed');
    }

    public function test_migration_recovers_archived_latch_and_blocks_unverified_legacy_reset(): void
    {
        $zone = Zone::factory()->create();
        $migration = require database_path('migrations/2026_11_19_100000_create_zone_estop_sources.php');
        $migration->down();
        DB::table('zone_events_archive')->insert([
            'zone_id' => $zone->id, 'type' => 'EMERGENCY_STOP_ACTIVATED',
            'details' => json_encode(['source' => 'node_event', 'node_uid' => 'nd-contact']),
            'created_at' => now()->subDays(181),
        ]);
        ZoneEvent::create(['zone_id' => $zone->id, 'type' => 'EMERGENCY_STOP_RELEASED',
            'payload_json' => ['source' => 'operator']]);
        $migration->up();
        $state = app(ZoneEstopService::class)->status($zone);
        $this->assertTrue($state['active']);
        $this->assertTrue($state['physical_active']);
        $this->assertSame('nd-contact', $state['node_uid']);
        $this->assertSame('failed', $state['stop_status']);
        $this->assertDatabaseHas('zone_estop_sources', [
            'zone_id' => $zone->id, 'source_key' => 'operator', 'active' => true,
        ]);
    }

    public function test_latched_contact_requires_operator_reset_after_release(): void
    {
        $zone = Zone::factory()->create();
        DeviceNode::factory()->create(['zone_id' => $zone->id, 'type' => 'ph']);
        $url = "/api/zones/{$zone->id}/estop";
        $this->actingAs(User::factory()->create(['role' => 'operator']));
        foreach (['EMERGENCY_STOP_ACTIVATED', 'EMERGENCY_STOP_RELEASED'] as $type) {
            ZoneEvent::create(['zone_id' => $zone->id, 'type' => $type,
                'payload_json' => ['source' => 'node_event', 'node_uid' => 'nd-contact']]);
            $this->getJson($url)->assertJsonPath('data.estop.active', true);
        }
        $this->mockRelease();
        $stopId = $this->postJson($url, ['action' => 'engage'])->assertOk()->json('data.estop.event_id');
        $this->completeStop();
        $release = ['action' => 'release', 'reason' => 'Вход проверен'];
        $this->postJson($url, $release)->assertStatus(409);
        $id = $this->postJson($url, $release + ['stop_event_id' => $stopId])
            ->assertOk()->json('data.estop.event_id');
        Command::where('cmd', 'exit_safe_mode')->update(['status' => 'DONE']);
        $confirm = $release + ['confirm_release_id' => $id];
        DB::table('ae_zone_leases')->insert(['zone_id' => $zone->id, 'owner' => 'test-worker',
            'leased_until' => now()->addMinute(), 'updated_at' => now()]);
        $this->postJson($url, $confirm)->assertStatus(409)->assertJsonPath('code', 'ae3_zone_lease_held');
        DB::table('ae_zone_leases')->where('zone_id', $zone->id)->delete();
        $this->postJson($url, $confirm)->assertOk()->assertJsonPath('data.estop.active', false);
        $this->postJson($url, $confirm)->assertStatus(409);
    }

    public function test_sensor_only_and_unidentified_nodes_are_not_confirmed_stops(): void
    {
        $zone = Zone::factory()->create();
        DeviceNode::factory()->create(['zone_id' => $zone->id, 'type' => 'water_sensor']);
        $url = "/api/zones/{$zone->id}/estop";
        $this->actingAs(User::factory()->create(['role' => 'operator']))
            ->postJson($url, ['action' => 'engage'])->assertOk()
            ->assertJsonPath('data.estop.target_state', 'empty')
            ->assertJsonPath('data.estop.stop_status', 'failed');
        $unknown = DeviceNode::factory()->create(['zone_id' => $zone->id, 'type' => 'unknown']);
        $light = DeviceNode::factory()->create(['zone_id' => $zone->id, 'type' => 'light']);
        $this->postJson($url, ['action' => 'engage'])->assertOk()
            ->assertJsonPath('data.estop.target_state', 'unknown')
            ->assertJsonPath('data.estop.unconfirmed_nodes', [$light->uid, $unknown->uid])
            ->assertJsonPath('data.estop.stop_status', 'failed');
        $this->completeStop();
        $unknown->update(['zone_id' => null]);
        $this->getJson($url)->assertJsonPath('data.estop.target_state', 'unknown')
            ->assertJsonPath('data.estop.unconfirmed_nodes', [$unknown->uid])
            ->assertJsonPath('data.estop.stop_status', 'failed');
    }

    public function test_reservation_reaches_history_logger_with_the_same_id(): void
    {
        $zone = Zone::factory()->create();
        $node = DeviceNode::factory()->create(['zone_id' => $zone->id, 'type' => 'recirculation']);
        config(['services.history_logger.url' => 'http://example.invalid']);
        Http::fake(['*' => Http::response(['status' => 'ok'], 200)]);
        $url = "/api/zones/{$zone->id}/estop";
        $stopId = $this->actingAs(User::factory()->create(['role' => 'operator']))
            ->postJson($url, ['action' => 'engage'])->assertOk()->json('data.estop.event_id');
        Command::where('cmd', 'enter_safe_mode')->update(['status' => 'DONE']);
        $this->postJson($url, ['action' => 'release', 'reason' => 'вход проверен', 'stop_event_id' => $stopId])
            ->assertOk()->assertJsonPath('data.estop.release_status', 'pending');
        $state = DB::table('zone_estop_sources')->where('zone_id', $zone->id)->first();
        $entry = json_decode($state->payload_json, true)['dispatch']['commands'][0];
        Http::assertSent(fn ($request) => $request['cmd_id'] === $entry['cmd_id']
            && $request['node_uid'] === $node->uid && $request['cmd'] === 'exit_safe_mode'
            && $request['channel'] === 'system');
        $this->assertDatabaseHas('commands', ['node_id' => $node->id, 'cmd_id' => $entry['cmd_id']]);
    }

    private function completeStop(): void
    {
        $this->assertGreaterThan(0, Command::where('source', 'operator_estop')->where('status', 'QUEUED')
            ->update(['status' => 'DONE']));
    }

    private function mockRelease(): void
    {
        $this->mock(PythonBridgeService::class, function ($mock): void {
            $mock->shouldReceive('sendNodeCommand')->once()
                ->andReturnUsing(function ($node, $payload, $id): string {
                    $this->assertSame('exit_safe_mode', $payload['cmd']);
                    Command::create(['zone_id' => $node->zone_id, 'node_id' => $node->id,
                        'cmd_id' => $id, 'cmd' => $payload['cmd'], 'channel' => $payload['channel'],
                        'status' => 'SENT']);

                    return $id;
                });
        });
    }

    private function assertAudit(int $zoneId, int $userId, string $action, string $result): void
    {
        $log = DB::table('system_logs')
            ->where('message', 'zone_estop')
            ->orderByDesc('id')
            ->first();
        $this->assertNotNull($log);
        $context = json_decode((string) $log->context, true);
        $this->assertSame($zoneId, (int) ($context['zone_id'] ?? 0));
        $this->assertSame($userId, (int) ($context['user_id'] ?? 0));
        $this->assertSame($action, $context['details']['action'] ?? null);
        $this->assertSame($result, $context['result'] ?? null);
        $this->assertNotEmpty($context['at'] ?? null);
    }

    private function revokeZone(User $user, Zone $zone): void
    {
        DB::table('user_zones')->where('user_id', $user->id)->where('zone_id', $zone->id)->delete();
        if ($zone->greenhouse_id) {
            DB::table('user_greenhouses')->where('user_id', $user->id)->where('greenhouse_id', $zone->greenhouse_id)->delete();
        }
    }
}
