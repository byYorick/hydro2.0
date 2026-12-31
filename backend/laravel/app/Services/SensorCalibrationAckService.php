<?php

namespace App\Services;

use App\Models\Command;
use App\Models\SensorCalibration;
use App\Support\SensorCalibrationFirmwareChannel;

final class SensorCalibrationAckService
{
    /** Apply calibration effects inside the command acknowledgement transaction. */
    public function apply(Command $command, string $status, array $details): void
    {
        $commandId = (string) $command->cmd_id;
        if ($command->cmd !== 'calibrate' || ! in_array($status, Command::FINAL_STATUSES, true)) {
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

            $channel = $calibration->nodeChannel;
            if ($status === Command::STATUS_DONE && (! $channel
                || (int) $command->zone_id !== (int) $calibration->zone_id
                || (int) $command->node_id !== (int) $channel->node_id
                || $command->channel !== $channel->channel
                || ! SensorCalibrationFirmwareChannel::matchesBinding(
                    $channel, $calibration->zone_id, $calibration->sensor_type, $calibration->meta['_sensor_node_id'] ?? null,
                ))) {
                continue;
            }

            if ($calibration->status === SensorCalibration::STATUS_POINT_1_PENDING && $calibration->point_1_command_id === $commandId) {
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

            if ($calibration->status === SensorCalibration::STATUS_POINT_2_PENDING && $calibration->point_2_command_id === $commandId) {
                $calibration->point_2_result = $status;
                $calibration->point_2_error = $status === Command::STATUS_DONE ? null : (string) ($errorMessage ?? $status);
                $meta = is_array($calibration->meta) ? $calibration->meta : [];
                if ($status === Command::STATUS_DONE) {
                    unset($meta['point_2_error_code']);
                    // Only a report observed while this command was pending can arrive before DONE.
                    $reported = ($meta['_report_for'] ?? null) === $commandId;
                    $meta['awaiting_config_report'] = ! $reported;
                    $meta['persisted_via_config_report'] = $reported;
                    $meta['point_2_acknowledged_at'] = now()->toIso8601String();
                    if ($reported) {
                        $meta['persisted_at'] = now()->toIso8601String();
                        $calibration->status = SensorCalibration::STATUS_COMPLETED;
                        $calibration->completed_at = now();
                    }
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
            }
        }
    }
}
