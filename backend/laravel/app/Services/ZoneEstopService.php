<?php

namespace App\Services;

use App\Models\User;
use App\Models\Zone;
use App\Models\ZoneEvent;
use Illuminate\Http\Exceptions\HttpResponseException;
use Illuminate\Support\Carbon;
use Illuminate\Support\Facades\DB;

class ZoneEstopService
{
    public function __construct(
        private readonly SafetyAuditLogger $audit,
        private readonly ZoneEstopDispatchService $dispatch,
    ) {}

    public function status(Zone $zone): array
    {
        $sources = DB::table('zone_estop_sources')->where('zone_id', $zone->id)
            ->where('active', true)->orderByDesc('event_id')->get();
        $operator = $sources->firstWhere('source_key', 'operator');
        $physical = $sources->first(fn ($row) => $row->source_key !== 'operator'
            && ($row->type !== 'EMERGENCY_STOP_RELEASED' || $row->source_key === 'node:'));
        $event = $operator ?? $sources->first();
        $status = [
            'active' => $event !== null,
            'physical_active' => $physical !== null,
            'source' => $operator ? 'operator' : ($event ? 'node_event' : null),
            'since' => $event ? Carbon::parse($event->occurred_at)->toIso8601String() : null,
            'node_uid' => $physical ? substr($physical->source_key, 5) : null,
            'event_id' => $event?->event_id,
            'stop_status' => 'not_requested', 'release_status' => 'not_requested',
            'unconfirmed_nodes' => [], 'target_state' => 'unknown',
        ];
        if (! $operator) {
            return $status;
        }
        $payload = json_decode($operator->payload_json, true, flags: JSON_THROW_ON_ERROR);
        $release = $operator->type === 'EMERGENCY_STOP_RELEASE_REQUESTED';
        $outcome = $this->dispatch->outcome($zone, is_array($payload['dispatch'] ?? null) ? $payload['dispatch'] : null, $release ? 'release' : 'engage');
        if ($release && ($operator->invalidated || $physical || $sources->first()->event_id !== $operator->event_id)) {
            $outcome['status'] = 'failed';
        }
        $status[$release ? 'release_status' : 'stop_status'] = $outcome['status'];
        $status['unconfirmed_nodes'] = $outcome['unconfirmed_nodes'];
        $status['target_state'] = $outcome['target_state'];

        return $status;
    }

    public function canRelease(Zone $zone): bool
    {
        return ! DB::table('ae_zone_leases')->where('zone_id', $zone->id)->where('leased_until', '>', now())->exists()
            && ! DB::table('ae_tasks')->where('zone_id', $zone->id)
                ->whereIn('status', ['pending', 'claimed', 'running', 'waiting_command'])->exists()
            && (! $zone->greenhouse_id || (! DB::table('greenhouse_automation_leases')
                ->where('greenhouse_id', $zone->greenhouse_id)->where('leased_until', '>', now())->exists()
                && ! DB::table('greenhouse_automation_tasks')->where('greenhouse_id', $zone->greenhouse_id)
                    ->whereIn('status', ['pending', 'claimed', 'running', 'waiting_command'])->exists()));
    }

    public function apply(Zone $zone, string $action, ?User $user, ?string $reason, ?int $confirmId = null, ?int $stopId = null): array
    {
        // Serialize the decision, never hold the zone lock across network calls.
        [$event, $result, $nodes] = DB::transaction(function () use ($zone, $action, $user, $reason, $confirmId, $stopId): array {
            $zone = Zone::query()->whereKey($zone->id)->lockForUpdate()->firstOrFail();
            // Stop must not depend on parsing a previous or legacy dispatch.
            $current = $action === 'engage'
                ? ['active' => DB::table('zone_estop_sources')->where('zone_id', $zone->id)->where('active', true)->exists()]
                : $this->status($zone);
            $payload = [
                'source' => 'operator', 'channel' => 'storage_state', 'action' => $action,
                'reason' => $reason, 'user_id' => $user?->id, 'user_name' => $user?->name,
            ];
            $nodes = $this->dispatch->targets($zone);
            if ($action === 'engage') {
                $type = 'EMERGENCY_STOP_ACTIVATED';
                $result = $current['active'] ? 'already_active' : 'engaged';
            } else {
                if (! $this->canRelease($zone)) {
                    $this->reject('ae3_zone_lease_held', 'Дождитесь завершения задач автоматики.');
                }
                if ($current['physical_active']) {
                    $this->reject('estop_physical_active', 'Проверьте местные аварийные входы.');
                }
                if ($confirmId !== null) {
                    if ($current['event_id'] !== $confirmId || $current['release_status'] !== 'confirmed') {
                        $this->reject('estop_release_stale', 'Снятие не подтверждено или операция изменилась.');
                    }
                    $type = 'EMERGENCY_STOP_RELEASED';
                    $payload['confirm_release_id'] = $confirmId;
                    $result = 'released';
                } elseif (! $current['active']) {
                    return [null, 'already_released', $nodes];
                } else {
                    if ($current['event_id'] !== $stopId || $current['stop_status'] !== 'confirmed') {
                        $this->reject('estop_stop_unconfirmed', 'Сверьте ответы узлов и при необходимости повторите остановку.');
                    }
                    $type = 'EMERGENCY_STOP_RELEASE_REQUESTED';
                    $result = 'release_requested';
                }
            }

            if ($type !== 'EMERGENCY_STOP_RELEASED') {
                $payload['dispatch'] = $this->dispatch->prepare($zone, $nodes, $action);
                if ($action === 'release' && $payload['dispatch']['unknown_nodes']) {
                    $this->reject('estop_targets_unknown', 'В зоне есть неопознанные узлы.');
                }
            }
            $event = ZoneEvent::query()->create([
                'zone_id' => $zone->id, 'type' => $type, 'payload_json' => $payload,
            ]);
            if ($action === 'engage') {
                $this->dispatch->enqueueStop($zone, $payload['dispatch']);
                DB::select('SELECT pg_notify(?, ?)', ['ae_zone_event', json_encode([
                    'zone_id' => (int) $zone->id, 'event_type' => $event->type,
                    'source' => 'operator', 'channel' => 'storage_state',
                ], JSON_THROW_ON_ERROR)]);
            }

            return [$event, $result, $nodes];
        });

        if ($action === 'release' && isset($event?->payload_json['dispatch'])) {
            $payload = $event->payload_json;
            $sent = $this->dispatch->sendRelease($nodes, $payload['dispatch']);
            if ($sent !== $payload['dispatch']) {
                $payload['dispatch'] = $sent;
                $event->forceFill(['payload_json' => $payload])->save();
            }
        }
        $status = $this->status($zone);
        $this->audit->write('zone_estop', (int) $zone->id, $result, [
            'action' => $action, 'reason' => $reason, 'estop_active' => $status['active'],
            'source' => $status['source'], 'stop_status' => $status['stop_status'],
            'release_status' => $status['release_status'], 'event_id' => $event?->id,
        ], $user);

        return ['zone_id' => (int) $zone->id, 'action' => $action, 'result' => $result, 'estop' => $status];
    }

    private function reject(string $code, string $message): never
    {
        throw new HttpResponseException(response()->json([
            'status' => 'error', 'code' => $code, 'message' => $message,
        ], 409));
    }
}
