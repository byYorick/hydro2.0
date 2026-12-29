<?php

namespace App\Services;

use App\Models\Command;
use App\Models\DeviceNode;
use App\Models\Zone;
use Illuminate\Support\Collection;
use Illuminate\Support\Str;

class ZoneEstopDispatchService
{
    public function __construct(private readonly PythonBridgeService $bridge) {}

    public function targets(Zone $zone): Collection
    {
        return DeviceNode::query()->where('zone_id', $zone->id)
            ->where(function ($query): void {
                $query->whereIn('type', ['ph', 'ec', 'irrig', 'pump', 'relay', 'climate', 'light', 'recirculation', 'storage_irrigation'])
                    ->orWhereHas('channels', fn ($channels) => $channels->whereRaw("LOWER(type) = 'actuator'"));
            })->orderBy('id')->get()->keyBy('id');
    }

    private function unclassified(Zone $zone, Collection $targets): array
    {
        return $zone->nodes()->whereNotIn('id', $targets->keys()->all())
            ->where('type', '<>', 'water_sensor')->pluck('uid')->all();
    }

    public function prepare(Zone $zone, Collection $nodes, string $action): array
    {
        return [
            'action' => $action,
            'unknown_nodes' => $this->unclassified($zone, $nodes),
            'commands' => $nodes->map(fn ($node) => [
                'node_id' => $node->id, 'node_uid' => $node->uid, 'cmd_id' => (string) Str::uuid(),
            ])->values()->all(),
        ];
    }

    /** The activation and the complete delivery set commit together. */
    public function enqueueStop(Zone $zone, array $dispatch): void
    {
        $now = now();
        Command::query()->insert(array_map(fn ($entry) => [
            'zone_id' => $zone->id, 'node_id' => $entry['node_id'], 'cmd_id' => $entry['cmd_id'],
            'source' => 'operator_estop', 'status' => Command::STATUS_QUEUED,
            'cmd' => 'enter_safe_mode', 'channel' => 'system', 'params' => '{}',
            'created_at' => $now, 'updated_at' => $now,
        ], $dispatch['commands']));
    }

    public function sendRelease(Collection $nodes, array $dispatch): array
    {
        foreach ($dispatch['commands'] as $index => $entry) {
            try {
                $sent = $this->bridge->sendNodeCommand($nodes->get($entry['node_id']), [
                    'cmd' => 'exit_safe_mode',
                    'channel' => 'system', 'params' => [],
                ], $entry['cmd_id']);
                if ($sent !== $entry['cmd_id']) {
                    $dispatch['commands'][$index]['error'] = 'id_mismatch';
                }
            } catch (\Throwable $exception) {
                report($exception);
                $dispatch['commands'][$index]['error'] = 'send_failed';
            }
        }

        return $dispatch;
    }

    /** Never count DONE for another operation, node, channel or command. */
    public function outcome(Zone $zone, ?array $dispatch, string $action): array
    {
        $targets = $this->targets($zone);
        $expected = $targets->pluck('uid', 'id')->all();
        $unclassified = array_merge(
            $this->unclassified($zone, $targets),
            array_filter((array) ($dispatch['unknown_nodes'] ?? []), 'is_string'),
        );
        $entries = $dispatch['commands'] ?? [];
        $state = 'configured';
        if (! is_array($entries) || ! $entries || ($dispatch['action'] ?? null) !== $action) {
            $state = ! $expected && $zone->nodes()->exists() ? 'empty' : 'unknown';
            $entries = [];
        }
        $ids = array_filter(array_column($entries, 'cmd_id'), fn ($id) => is_string($id) && $id !== '');
        $commands = Command::query()->where('zone_id', $zone->id)
            ->whereIn('cmd_id', $ids)->get()->groupBy('cmd_id');
        $unconfirmed = $expected;
        $failed = count(array_unique($ids)) !== count($entries);
        $seen = [];
        foreach ($entries as $entry) {
            $nodeId = $entry['node_id'] ?? null;
            $uid = $entry['node_uid'] ?? null;
            if (! is_int($nodeId) || ! is_string($uid) || ($expected[$nodeId] ?? null) !== $uid || isset($seen[$nodeId])) {
                $state = 'changed';
                if (is_string($uid)) {
                    $unconfirmed[] = $uid;
                }

                continue;
            }
            $seen[$nodeId] = true;
            $rows = is_string($entry['cmd_id'] ?? null) ? $commands->get($entry['cmd_id']) : null;
            if (isset($entry['error']) || ($rows && $rows->count() !== 1)) {
                $failed = true;

                continue;
            }
            $command = $rows?->first();
            if (! $command) {
                continue;
            }
            if ((int) $command->node_id !== $nodeId || $command->channel !== 'system'
                || $command->cmd !== ($action === 'engage' ? 'enter_safe_mode' : 'exit_safe_mode')) {
                $failed = true;
            } elseif ($command->status === 'DONE') {
                unset($unconfirmed[$nodeId]);
            } elseif (! in_array($command->status, ['PENDING', 'QUEUED', 'SENT', 'ACK', 'RUNNING'], true)) {
                $failed = true;
            }
        }
        if ($entries && count($seen) !== count($expected)) {
            $state = 'changed';
        }

        if ($unclassified) {
            $state = 'unknown';
            $unconfirmed = array_merge($unconfirmed, $unclassified);
        }

        return [
            'target_state' => $state,
            'unconfirmed_nodes' => array_values(array_unique($unconfirmed)),
            'status' => $failed || $state !== 'configured' ? 'failed' : ($unconfirmed ? 'pending' : 'confirmed'),
        ];
    }
}
