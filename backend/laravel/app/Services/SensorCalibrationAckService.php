<?php

namespace App\Services;

use App\Models\Command;
use App\Models\DeviceNode;
use App\Models\SensorCalibration;
use Illuminate\Support\Facades\Log;

final class SensorCalibrationAckService
{
    /** Apply calibration effects inside the command acknowledgement transaction. */
    public function apply(string $commandId, string $status, array $details): void
    {
        if (! in_array($status, Command::FINAL_STATUSES, true)) {
            return;
        }

        $calibrations = SensorCalibration::query()
            ->where(function ($query) use ($commandId): void {
                $query->where('point_1_command_id', $commandId)
                    ->orWhere('point_2_command_id', $commandId);
            })
            ->lockForUpdate()
            ->get();

        if ($calibrations->isEmpty()) {
            return;
        }

        $errorMessage = $details['error_message'] ?? $details['message'] ?? $details['error_code'] ?? null;
        foreach ($calibrations as $calibration) {
            if ($calibration->isTerminal()) {
                continue;
            }

            if ($calibration->point_1_command_id === $commandId) {
                $meta = is_array($calibration->meta) ? $calibration->meta : [];
                $calibration->point_1_result = $status;
                $calibration->point_1_error = $status === Command::STATUS_DONE ? null : (string) ($errorMessage ?? $status);
                if ($status === Command::STATUS_DONE) {
                    unset($meta['point_1_error_code']);
                    $calibration->status = SensorCalibration::STATUS_POINT_1_DONE;
                } else {
                    $code = isset($details['error_code']) ? (string) $details['error_code'] : '';
                    if ($code !== '') {
                        $meta['point_1_error_code'] = $code;
                    } else {
                        unset($meta['point_1_error_code']);
                    }
                    $calibration->status = SensorCalibration::STATUS_FAILED;
                    $calibration->completed_at = now();
                }
                $calibration->meta = $meta;
                $calibration->save();

                continue;
            }

            if ($calibration->point_2_command_id === $commandId) {
                $calibration->point_2_result = $status;
                $calibration->point_2_error = $status === Command::STATUS_DONE ? null : (string) ($errorMessage ?? $status);
                $meta = is_array($calibration->meta) ? $calibration->meta : [];
                if ($status === Command::STATUS_DONE) {
                    unset($meta['point_2_error_code']);
                    $meta['awaiting_config_report'] = true;
                    $meta['persisted_via_config_report'] = false;
                    $meta['point_2_acknowledged_at'] = now()->toIso8601String();
                    $calibration->status = SensorCalibration::STATUS_POINT_2_PENDING;
                    $calibration->completed_at = null;
                } else {
                    $meta['awaiting_config_report'] = false;
                    $code = isset($details['error_code']) ? (string) $details['error_code'] : '';
                    if ($code !== '') {
                        $meta['point_2_error_code'] = $code;
                    } else {
                        unset($meta['point_2_error_code']);
                    }
                    $calibration->status = SensorCalibration::STATUS_FAILED;
                    $calibration->completed_at = now();
                }
                $calibration->meta = $meta;
                $calibration->save();

                if ($status === Command::STATUS_DONE) {
                    $this->tryFinalizeSensorCalibrationFromPersistedNodeConfig($calibration);
                }
            }
        }
    }

    /**
     * Закрывает сессию, если в БД уже лежит NodeConfig с непустым calibration.{ph|ec}.
     *
     * Устраняет гонку: history-logger обрабатывает MQTT config_report и обновляет nodes.config
     * раньше, чем ingest command_response выставляет point_2_result=DONE — тогда HL не находит
     * строк для финализации и второго config_report нет.
     */
    private function tryFinalizeSensorCalibrationFromPersistedNodeConfig(SensorCalibration $calibration): void
    {
        if ($calibration->status !== SensorCalibration::STATUS_POINT_2_PENDING) {
            return;
        }
        if ($calibration->point_2_result !== Command::STATUS_DONE) {
            return;
        }
        $meta = is_array($calibration->meta) ? $calibration->meta : [];
        if (empty($meta['awaiting_config_report'])) {
            return;
        }
        if (! empty($meta['persisted_via_config_report'])) {
            return;
        }

        $calibration->loadMissing('nodeChannel.node');
        $nodeId = $calibration->nodeChannel?->node_id;
        if ($nodeId === null) {
            return;
        }

        $node = DeviceNode::query()->select(['id', 'config'])->whereKey($nodeId)->first();
        if ($node === null) {
            return;
        }

        $config = $node->config;
        if (! is_array($config)) {
            return;
        }

        $calBlock = $config['calibration'] ?? null;
        if (! is_array($calBlock)) {
            return;
        }

        $sensorKey = strtolower((string) $calibration->sensor_type);
        $payloadCal = $calBlock[$sensorKey] ?? $calBlock[strtoupper($sensorKey)] ?? null;
        if (! is_array($payloadCal) || count($payloadCal) === 0) {
            return;
        }

        $meta['awaiting_config_report'] = false;
        $meta['persisted_via_config_report'] = true;
        $meta['persisted_at'] = now()->toIso8601String();

        $calibration->forceFill([
            'status' => SensorCalibration::STATUS_COMPLETED,
            'completed_at' => now(),
            'meta' => $meta,
        ]);
        $calibration->save();

        Log::info('Sensor calibration completed from nodes.config (config_report likely processed before command ack)', [
            'sensor_calibration_id' => $calibration->id,
            'node_id' => $nodeId,
            'sensor_type' => $sensorKey,
        ]);
    }
}
