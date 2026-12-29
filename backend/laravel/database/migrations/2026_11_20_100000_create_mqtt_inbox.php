<?php

use App\Support\Database\RuntimeRoleGrants;
use Illuminate\Database\Migrations\Migration;
use Illuminate\Support\Facades\DB;

return new class extends Migration
{
    public function up(): void
    {
        DB::unprepared(<<<'SQL'
            CREATE TABLE mqtt_inbox (
                id bigserial PRIMARY KEY,
                message_key char(64) NOT NULL UNIQUE,
                topic text NOT NULL,
                payload bytea NOT NULL,
                cmd_id varchar(128),
                status varchar(16),
                outcome text NOT NULL CHECK (outcome IN ('applied','queued','ignored','rejected','uncertain')),
                received_at timestamptz NOT NULL DEFAULT clock_timestamp(),
                last_seen_at timestamptz NOT NULL DEFAULT clock_timestamp(),
                duplicates bigint NOT NULL DEFAULT 0,
                ambiguous boolean NOT NULL DEFAULT false
            );
            CREATE UNIQUE INDEX mqtt_inbox_response_transition ON mqtt_inbox
                (cmd_id, (status = 'ACK')) WHERE outcome = 'queued';
            CREATE INDEX mqtt_inbox_received_at ON mqtt_inbox (received_at);
        SQL);
        $this->statusChecks(true);
        RuntimeRoleGrants::apply();
    }

    public function down(): void
    {
        DB::statement('LOCK TABLE mqtt_inbox IN ACCESS EXCLUSIVE MODE');
        if (DB::table('mqtt_inbox')->exists()) {
            throw new RuntimeException('Cannot discard the MQTT inbox during rollback');
        }
        $this->statusChecks(false);
        DB::statement('DROP TABLE mqtt_inbox');
    }

    private function statusChecks(bool $extended): void
    {
        $extra = $extended ? ", 'TIMEOUT', 'SEND_FAILED'" : '';
        foreach (['pending_status_updates', 'pending_status_updates_dlq'] as $table) {
            DB::statement("ALTER TABLE {$table} DROP CONSTRAINT {$table}_status_check,
                ADD CONSTRAINT {$table}_status_check
                CHECK (status IN ('SENT','ACK','DONE','ERROR','INVALID','BUSY','NO_EFFECT'{$extra}))");
        }
    }
};
