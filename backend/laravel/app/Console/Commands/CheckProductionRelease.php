<?php

declare(strict_types=1);

namespace App\Console\Commands;

use App\Services\JsonSchemaValidator;
use App\Support\AutomationSchemaSnapshot;
use Illuminate\Console\Command;
use Illuminate\Database\Migrations\Migrator;

final class CheckProductionRelease extends Command
{
    protected $signature = 'release:check';

    protected $description = 'Check migration history, live AE3 schema and automation documents without modifying data';

    public function handle(Migrator $migrator, JsonSchemaValidator $schemas): int
    {
        $paths = [...$migrator->paths(), database_path('migrations')];
        $expected = array_keys($migrator->getMigrationFiles($paths));
        $installed = $migrator->getRepository()->getRan();
        sort($expected);
        sort($installed);
        if (! $expected || $expected !== $installed) {
            $this->error('Migration history does not match the release.');

            return self::FAILURE;
        }

        $path = $schemas->schemasRoot().'/automation_read_model_schema.json';
        $contract = json_decode(file_get_contents($path), true, 512, JSON_THROW_ON_ERROR);
        $live = AutomationSchemaSnapshot::capture();
        unset($contract['generated_at'], $live['generated_at']);
        if ($live !== $contract) {
            $this->error('PostgreSQL schema does not match the AE3 contract.');

            return self::FAILURE;
        }

        if ($this->callSilent('zones:validate-configs') !== self::SUCCESS) {
            $this->error('Automation configuration validation failed.');

            return self::FAILURE;
        }

        $this->info('Release schema and configuration checks passed.');

        return self::SUCCESS;
    }
}
