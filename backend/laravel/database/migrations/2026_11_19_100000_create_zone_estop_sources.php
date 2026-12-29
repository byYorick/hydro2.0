<?php

use App\Support\Database\RuntimeRoleGrants;
use Illuminate\Database\Migrations\Migration;
use Illuminate\Support\Facades\DB;

return new class extends Migration
{
    public function up(): void
    {
        DB::unprepared(<<<'SQL'
            LOCK TABLE zone_events, zone_events_archive IN SHARE ROW EXCLUSIVE MODE;
            CREATE TABLE zone_estop_sources (
                zone_id bigint NOT NULL REFERENCES zones(id) ON DELETE CASCADE,
                source_key text NOT NULL,
                event_id bigint NOT NULL,
                type text NOT NULL,
                occurred_at timestamp NOT NULL,
                payload_json jsonb NOT NULL,
                active boolean NOT NULL,
                invalidated boolean NOT NULL DEFAULT false,
                PRIMARY KEY (zone_id, source_key)
            );

            CREATE OR REPLACE FUNCTION hydro_estop_source(data jsonb) RETURNS text
            LANGUAGE sql IMMUTABLE AS $$
                SELECT CASE WHEN data->>'source' = 'operator' THEN 'operator'
                    ELSE 'node:' || coalesce(trim(data->>'node_uid'), '') END
            $$;

            -- Archived ids belong to a different sequence. Never accept one as
            -- the version of a live request. Legacy resets need a site check.
            WITH history AS (
                SELECT zone_id, id, type, created_at, coalesce(payload_json, details, '{}') AS data
                FROM zone_events WHERE type IN ('EMERGENCY_STOP_ACTIVATED','EMERGENCY_STOP_RELEASED')
                UNION ALL
                SELECT zone_id, -id, type, created_at, coalesce(details, '{}')
                FROM zone_events_archive WHERE type IN ('EMERGENCY_STOP_ACTIVATED','EMERGENCY_STOP_RELEASED')
            ), sources AS (
                SELECT *, hydro_estop_source(data) AS key FROM history
            )
            INSERT INTO zone_estop_sources
            SELECT DISTINCT ON (zone_id, key) zone_id, key, id, type, created_at, data, true
            FROM sources ORDER BY zone_id, key, created_at DESC, id DESC;

            -- HL may insert events but does not need write access to the state table.
            CREATE OR REPLACE FUNCTION hydro_capture_estop() RETURNS trigger
            LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
            DECLARE
                data jsonb := coalesce(NEW.payload_json, NEW.details, '{}');
                key text := public.hydro_estop_source(data);
                blocked boolean := true;
            BEGIN
                IF TG_OP = 'UPDATE' THEN
                    -- Only attach delivery errors to the still-current operation.
                    UPDATE public.zone_estop_sources SET payload_json = data
                    WHERE zone_id = NEW.zone_id AND source_key = key AND event_id = NEW.id
                      AND type = NEW.type AND occurred_at = NEW.created_at;
                    RETURN NEW;
                END IF;

                PERFORM 1 FROM public.zones WHERE id = NEW.zone_id FOR NO KEY UPDATE;
                -- An id can be allocated before waiting for the zone lock.
                -- A physical activation invalidates even an in-flight reset
                -- with a larger id, including after the contact is released.
                IF NEW.type = 'EMERGENCY_STOP_ACTIVATED' AND key <> 'operator' THEN
                    UPDATE public.zone_estop_sources SET invalidated = true
                    WHERE zone_id = NEW.zone_id AND source_key = 'operator'
                      AND type = 'EMERGENCY_STOP_RELEASE_REQUESTED';
                END IF;
                IF NEW.type = 'EMERGENCY_STOP_RELEASED' THEN
                    IF key = 'operator' THEN
                        IF EXISTS (SELECT 1 FROM public.zone_estop_sources
                            WHERE zone_id = NEW.zone_id AND source_key = key
                              AND type = 'EMERGENCY_STOP_RELEASE_REQUESTED'
                              AND NOT invalidated AND event_id::text = data->>'confirm_release_id') THEN
                            blocked := false;
                            UPDATE public.zone_estop_sources SET active = false
                            WHERE zone_id = NEW.zone_id AND source_key NOT IN ('operator', 'node:')
                              AND type = 'EMERGENCY_STOP_RELEASED';
                        END IF;
                    ELSE
                        -- A released contact does not clear a latched stop.
                        SELECT EXISTS (SELECT 1 FROM public.zone_estop_sources
                            WHERE zone_id = NEW.zone_id AND source_key = key AND active) INTO blocked;
                    END IF;
                END IF;

                INSERT INTO public.zone_estop_sources
                VALUES (NEW.zone_id, key, NEW.id, NEW.type, NEW.created_at, data, blocked)
                ON CONFLICT (zone_id, source_key) DO UPDATE SET
                    event_id = excluded.event_id, type = excluded.type, occurred_at = excluded.occurred_at,
                    payload_json = excluded.payload_json, active = excluded.active, invalidated = false;
                RETURN NEW;
            END $$;
            REVOKE ALL ON FUNCTION hydro_capture_estop() FROM PUBLIC;
            CREATE TRIGGER capture_zone_estop AFTER INSERT OR UPDATE OF payload_json ON zone_events
            FOR EACH ROW WHEN (NEW.type IN ('EMERGENCY_STOP_ACTIVATED',
                'EMERGENCY_STOP_RELEASE_REQUESTED','EMERGENCY_STOP_RELEASED'))
            EXECUTE FUNCTION hydro_capture_estop();
        SQL);
        RuntimeRoleGrants::apply();
    }

    public function down(): void
    {
        DB::unprepared(<<<'SQL'
            LOCK TABLE zone_events IN SHARE ROW EXCLUSIVE MODE;
            DO $$
            BEGIN
                IF EXISTS (SELECT 1 FROM zone_estop_sources WHERE active) THEN
                    RAISE EXCEPTION 'Cannot remove current E-STOP state with unresolved latches';
                END IF;
            END $$;
            DROP TRIGGER capture_zone_estop ON zone_events;
            DROP FUNCTION hydro_capture_estop();
            DROP FUNCTION hydro_estop_source(jsonb);
            DROP TABLE zone_estop_sources;
        SQL);
    }
};
