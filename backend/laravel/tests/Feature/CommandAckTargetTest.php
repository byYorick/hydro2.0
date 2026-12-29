<?php

namespace Tests\Feature;

use App\Models\Command;
use App\Models\DeviceNode;
use App\Models\Zone;
use Tests\RefreshDatabase;
use Tests\TestCase;

class CommandAckTargetTest extends TestCase
{
    use RefreshDatabase;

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
}
