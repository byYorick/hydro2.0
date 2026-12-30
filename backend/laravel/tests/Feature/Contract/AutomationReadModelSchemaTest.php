<?php

declare(strict_types=1);

namespace Tests\Feature\Contract;

use App\Models\Zone;
use App\Support\AutomationSchemaSnapshot;
use Illuminate\Foundation\Testing\RefreshDatabase;
use Illuminate\Support\Facades\DB;
use Tests\TestCase;

/**
 * Снимает snapshot схемы БД для таблиц, на которые опирается AE3 (automation-engine).
 *
 * Laravel — владелец миграций; AE3 читает схему напрямую через asyncpg.
 * Этот тест защищает скрытый контракт: если миграция уронила/переименовала колонку,
 * от которой зависит AE3, snapshot разойдётся с committed и тест упадёт.
 *
 * Список таблиц-кандидатов дублирует {@see backend/services/automation-engine/ae3lite/infrastructure/read_models/laravel_schema_contract.py::ALL_TABLES}.
 * Python-валидатор (test_read_model_contract.py) потом сверяет, что все required-колонки AE3 ⊆ snapshot.
 *
 * Обновить snapshot: UPDATE_SCHEMA_SNAPSHOT=1 php artisan test --filter=AutomationReadModelSchemaTest
 */
class AutomationReadModelSchemaTest extends TestCase
{
    use RefreshDatabase;

    /**
     * Shared-путь к schemas/ монтируется в оба контейнера (laravel и automation-engine)
     * через docker-compose.dev.yml. Python-валидатор читает ТОТ ЖЕ файл.
     *
     * Host-путь: schemas/automation_read_model_schema.json (коммитится в git).
     */
    private const SNAPSHOT_CONTAINER_PATH = '/schemas/automation_read_model_schema.json';

    private const SNAPSHOT_CI_FALLBACK_RELATIVE = 'schemas/automation_read_model_schema.json';

    public function test_schema_snapshot_matches_committed(): void
    {
        $snapshot = AutomationSchemaSnapshot::capture();
        $path = $this->resolveSnapshotPath();

        if (env('UPDATE_SCHEMA_SNAPSHOT')) {
            @mkdir(dirname($path), 0775, true);
            file_put_contents($path, json_encode(
                $snapshot,
                JSON_PRETTY_PRINT | JSON_UNESCAPED_SLASHES | JSON_UNESCAPED_UNICODE
            )."\n");
            $this->markTestSkipped('Schema snapshot regenerated at '.$path);
        }

        $this->assertFileExists(
            $path,
            'Schema snapshot отсутствует. Сгенерируй: UPDATE_SCHEMA_SNAPSHOT=1 docker compose -f backend/docker-compose.dev.yml exec laravel php artisan test --filter=AutomationReadModelSchemaTest'
        );

        $committed = json_decode((string) file_get_contents($path), true, 512, JSON_THROW_ON_ERROR);
        unset($committed['generated_at'], $snapshot['generated_at']);

        $this->assertSame(
            $committed,
            $snapshot,
            'Схема БД разошлась с committed snapshot. Если это ожидаемо — регенерируй: '
            .'UPDATE_SCHEMA_SNAPSHOT=1 php artisan test --filter=AutomationReadModelSchemaTest. '
            .'Затем убедись, что laravel_schema_contract.py тоже обновлён под новые колонки/enum.'
        );
    }

    public function test_release_rejects_an_unknown_or_unapplied_migration(): void
    {
        $this->artisan('release:check')->assertSuccessful();
        $migration = DB::table('migrations')->orderByDesc('id')->first();
        DB::table('migrations')->where('id', $migration->id)->update(['migration' => 'unknown_release']);
        $this->artisan('release:check')->assertFailed();
        DB::table('migrations')->where('id', $migration->id)->delete();
        $this->artisan('release:check')->assertFailed();
    }

    public function test_release_rejects_schema_drift_even_with_matching_migrations(): void
    {
        DB::statement('ALTER TABLE zones ADD COLUMN t19_unexpected_column integer');
        $this->artisan('release:check')->assertFailed();
    }

    public function test_failed_upgrade_leaves_previous_release_compatible(): void
    {
        $migrator = app('migrator');
        $zone = Zone::factory()->create();
        $event = [
            'zone_id' => $zone->id,
            'type' => 'T19_BEFORE_UPDATE',
            'payload_json' => '{"sequence":1}',
        ];
        DB::table('zone_events')->insert($event);
        $before = DB::table('zone_events')->where('zone_id', $zone->id)->orderBy('id')->get();
        $history = $migrator->getRepository()->getRan();
        $dir = sys_get_temp_dir().'/t19-'.bin2hex(random_bytes(6));
        mkdir($dir, 0700);
        $file = $dir.'/2099_01_01_000000_t19_failure.php';
        file_put_contents($file, <<<'PHP'
        <?php

        return new class extends Illuminate\Database\Migrations\Migration
        {
            public function up(): void
            {
                throw new RuntimeException('T19 simulated migration failure');
            }
        };
        PHP);
        try {
            $migrator->path($dir);
            try {
                $migrator->run([$dir]);
                $this->fail('The failed migration must not succeed');
            } catch (\RuntimeException $error) {
                $this->assertSame('T19 simulated migration failure', $error->getMessage());
            }
            $this->artisan('release:check')->assertFailed();
            $this->assertSame($history, $migrator->getRepository()->getRan());
        } finally {
            unlink($file);
            rmdir($dir);
        }

        // Returning to the previous file set must not need a destructive down().
        $this->artisan('release:check')->assertSuccessful();
        $this->assertEquals($before, DB::table('zone_events')->where('zone_id', $zone->id)->orderBy('id')->get());
    }

    private function resolveSnapshotPath(): string
    {
        if (is_dir('/schemas')) {
            return self::SNAPSHOT_CONTAINER_PATH;
        }

        // CI / host-локальный запуск без docker-compose: путь относительно laravel/.
        return base_path('../../'.self::SNAPSHOT_CI_FALLBACK_RELATIVE);
    }
}
