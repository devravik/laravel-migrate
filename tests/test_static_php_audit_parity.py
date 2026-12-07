"""Tests for static Laravel PHP source auditing across routes, validation, models, config, and SQL schemas."""

from __future__ import annotations

import importlib.util
import json
import tempfile
import unittest
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parent.parent


def _load(name: str, rel: str):
    spec = importlib.util.spec_from_file_location(name, REPO_ROOT / rel)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


audit_mod = _load("static_php_audit", "engine/source-analysis/audit_laravel.py")


class TestStaticPhpAuditParity(unittest.TestCase):
    def test_routes_validation_models_policies_resources_async_and_tests(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            app = Path(tmp) / "legacy-php"
            for rel in (
                "routes",
                "bootstrap",
                "app/Http/Controllers",
                "app/Http/Requests",
                "app/Http/Resources",
                "app/Http/Middleware",
                "app/Models/Concerns",
                "app/Policies",
                "app/Providers",
                "app/Notifications",
                "app/Exceptions",
                "config",
                "database/migrations",
                "database/seeders",
                "resources/views/mail",
                "tests/Feature",
            ):
                (app / rel).mkdir(parents=True, exist_ok=True)

            (app / "composer.json").write_text('{"require":{"laravel/framework":"^11.0"}}', encoding="utf-8")
            (app / "bootstrap" / "app.php").write_text(
                """<?php
use Illuminate\\Foundation\\Application;
return Application::configure(basePath: dirname(__DIR__))
    ->withRouting(
        web: __DIR__.'/../routes/web.php',
        api: __DIR__.'/../routes/api.php',
        apiPrefix: 'api',
    )
    ->withMiddleware(function ($middleware) {
        $middleware->alias(['tenant' => \\App\\Http\\Middleware\\Tenant::class]);
        $middleware->validateCsrfTokens(except: ['stripe/*']);
    })
    ->create();
""",
                encoding="utf-8",
            )
            (app / "routes" / "api.php").write_text(
                """<?php
use Illuminate\\Support\\Facades\\Route;
use App\\Http\\Controllers\\OrderController;

Route::middleware(['auth:sanctum'])
    ->prefix('v2')
    ->name('v2.')
    ->group(function () use ($cfg) {
        Route::post('/webhooks/stripe', function () {
            $ok = true;
            return response()->json(['ok' => $ok]);
        })->withoutMiddleware(['auth:sanctum'])->name('stripe.webhook');
        Route::apiSingleton('profile', OrderController::class)->creatable();
    });
""",
                encoding="utf-8",
            )
            (app / "routes" / "web.php").write_text("<?php\n", encoding="utf-8")
            (app / "app" / "Http" / "Controllers" / "OrderController.php").write_text(
                """<?php
namespace App\\Http\\Controllers;
use Illuminate\\Support\\Facades\\Validator;
class OrderController {
    public function __construct() {
        $this->middleware(\\App\\Http\\Middleware\\Audit::class)->only(['store']);
    }
    public function store($request) {
        return Validator::make($request->all(), ['total' => ['required', 'numeric']]);
    }
}
""",
                encoding="utf-8",
            )
            (app / "app" / "Http" / "Requests" / "StoreOrderRequest.php").write_text(
                """<?php
namespace App\\Http\\Requests;
use Illuminate\\Validation\\Rule;
class StoreOrderRequest {
    public function rules(): array {
        return [
            'code' => ['required', 'regex:/^(A|B)-[0-9]+$/'],
            'email' => ['required', Rule::unique(\\App\\Models\\User::class)->ignore(auth()->id())],
            'tax_id' => [Rule::requiredIf(fn () => true)],
        ];
    }
    public function messages(): array {
        return ['code.regex' => 'Invalid code format'];
    }
}
""",
                encoding="utf-8",
            )
            (app / "app" / "Http" / "Resources" / "OrderResource.php").write_text(
                """<?php
class OrderResource {
    public static $wrap = null;
    public function toArray($request): array {
        return [
            'id' => $this->id,
            'items' => $this->whenLoaded('items'),
            'items_count' => $this->whenCounted('items'),
        ];
    }
    public function with($request): array {
        return ['meta_extra' => true];
    }
}
""",
                encoding="utf-8",
            )
            (app / "app" / "Models" / "Concerns" / "HasAudit.php").write_text(
                "<?php\ntrait HasAudit {}\n",
                encoding="utf-8",
            )
            (app / "app" / "Models" / "Order.php").write_text(
                """<?php
namespace App\\Models;
use Illuminate\\Database\\Eloquent\\Model;
class Order extends Model {
    protected $guarded = [];
    protected $incrementing = false;
    protected $primaryKey = 'order_no';
    public $timestamps = false;
    protected $casts = [
        // comment with ] inside
        'payload' => 'encrypted:array',
    ];
    public function tags() { return $this->morphedByMany(Tag::class, 'taggable'); }
}
""",
                encoding="utf-8",
            )
            (app / "app" / "Policies" / "OrderPolicy.php").write_text(
                "<?php\nclass OrderPolicy { public function before() {} public function view() { return true; } }\n",
                encoding="utf-8",
            )
            (app / "app" / "Providers" / "EventServiceProvider.php").write_text(
                "<?php\nclass EventServiceProvider { protected $listen = [OrderCreated::class => [SendReceipt::class]]; }\n",
                encoding="utf-8",
            )
            (app / "app" / "Providers" / "AuthServiceProvider.php").write_text(
                "<?php\nclass AuthServiceProvider { protected $policies = [Order::class => OrderPolicy::class]; public function boot() { Gate::resource('orders', OrderPolicy::class); } }\n",
                encoding="utf-8",
            )
            (app / "app" / "Notifications" / "OrderPaid.php").write_text(
                "<?php\nclass OrderPaid { public function via($n) { if ($n->sms) { return [SmsChannel::class]; } return ['mail']; } }\n",
                encoding="utf-8",
            )
            (app / "routes" / "console.php").write_text(
                "<?php\nSchedule::command('orders:prune')->daily()->at('02:30');\n",
                encoding="utf-8",
            )
            (app / "tests" / "Feature" / "OrderTest.php").write_text(
                "<?php\nclass OrderTest {\n/** @test */\npublic function creates_order_ok() { $this->post('/api/v2/profile'); }\n}\n",
                encoding="utf-8",
            )

            res = audit_mod.audit_laravel_app(app, run_artisan=False)
            inv = res["inventory"]

            # Multiline fluent group + withoutMiddleware + singleton + closure semicolon
            webhooks = [r for r in inv["routes"] if r["uri"] == "/api/v2/webhooks/stripe"]
            self.assertEqual(len(webhooks), 1)
            self.assertEqual(webhooks[0]["name"], "v2.stripe.webhook")
            self.assertNotIn("auth:sanctum", webhooks[0]["middleware"])
            self.assertTrue(any(r["uri"] == "/api/v2/profile" and r["method"] == "post" for r in inv["routes"]))

            # Regex pipe preserved, Rule::unique(User::class), nested ignore(), messages() NOT leaked into rules!
            req_rules = inv["request_rules"]["app/Http/Requests/StoreOrderRequest.php"]
            self.assertEqual(req_rules["code"], "required|regex:/^(A|B)-[0-9]+$/")
            self.assertEqual(req_rules["email"], "required|unique:users,NULL,route_id")
            self.assertEqual(req_rules["tax_id"], "required_if:conditional")
            self.assertNotIn("code.regex", req_rules)

            # Validator::make second arg parsed (not data arg!)
            inline = inv["request_rules"]["app/Http/Controllers/OrderController.php"]
            self.assertEqual(inline["total"], "required|numeric")

            # Resource toArray doesn't bleed into with(); with_keys & wrap captured
            res_order = inv["resource_details"][0]
            self.assertNotIn("meta_extra", res_order["wire_keys"])
            self.assertEqual(res_order["with_keys"], ["meta_extra"])
            self.assertIn("items", res_order["when_loaded"])

            # Model excludes trait file, detects encrypted cast past comment ], guarded=[], int_non_incrementing, morphedByMany
            self.assertNotIn("app/Models/Concerns/HasAudit.php", inv["models"])
            ord_m = inv["model_details"]["app/Models/Order.php"]
            self.assertTrue(ord_m["guarded_explicitly_open"])
            self.assertEqual(ord_m["key_strategy"], "int_non_incrementing")
            self.assertEqual(ord_m["casts"]["payload"], "encrypted:array")
            self.assertIn("morphedByMany", ord_m["relationships"])

            # Policy excludes before hook, AuthServiceProvider $policies, CSRF except, Event $listen, Schedule at(), Notification SmsChannel, @test
            self.assertEqual(inv["policy_abilities"]["app/Policies/OrderPolicy.php"], ["view"])
            self.assertEqual(inv["config_policies"]["policy_mappings"]["Order"], "OrderPolicy")
            self.assertEqual(inv["roles_permissions"]["csrf_except"], ["stripe/*"])
            self.assertEqual(inv["config_policies"]["middleware_aliases"]["tenant"], "\\App\\Http\\Middleware\\Tenant::class")
            self.assertTrue(any("OrderCreated" in b["event"] for b in inv["event_listener_bindings"]))
            self.assertIn("at('02:30')", inv["schedules"][0]["frequencies"])
            self.assertIn("SmsChannel", inv["notification_details"][0]["channels"])
            self.assertEqual(inv["tests"]["cases"][0]["name"], "creates_order_ok")

    def test_database_env_collations_blueprint_and_hashing_comments(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            app = Path(tmp) / "shop-php"
            for rel in ("app/Models", "app/Providers", "config", "database/migrations", "database/seeders", "routes"):
                (app / rel).mkdir(parents=True, exist_ok=True)
            (app / "composer.json").write_text('{"require":{"laravel/framework":"^11.0"}}', encoding="utf-8")
            (app / ".env").write_text(
                "DB_CONNECTION=mysql # inline comment\nAPP_TIMEZONE=Asia/Kolkata\nCACHE_STORE=redis\nAPP_KEY=base64:secret\n",
                encoding="utf-8",
            )
            (app / "config" / "hashing.php").write_text(
                "<?php\n// Supported: 'bcrypt', 'argon', 'argon2id'\nreturn ['driver' => 'bcrypt'];\n",
                encoding="utf-8",
            )
            (app / "config" / "cache.php").write_text(
                "<?php\nreturn ['default' => env('CACHE_STORE', 'file'), 'stores' => ['redis' => ['driver' => 'redis']]];\n",
                encoding="utf-8",
            )
            (app / "config" / "database.php").write_text(
                "<?php\nreturn ['default' => env('DB_CONNECTION', 'sqlite'), /* 'read' => [] 'write' => [] */ 'connections' => ['mysql' => ['driver' => 'mysql']]];\n",
                encoding="utf-8",
            )
            (app / "app" / "Providers" / "AppServiceProvider.php").write_text(
                "<?php\nclass AppServiceProvider { public function boot() { Schema::defaultStringLength(191); } }\n",
                encoding="utf-8",
            )
            (app / "database" / "seeders" / "DatabaseSeeder.php").write_text(
                "<?php\nclass DatabaseSeeder { public function run() { User::factory()->count(10)->create(); } }\n",
                encoding="utf-8",
            )
            (app / "database" / "migrations" / "2024_01_01_000000_create_items.php").write_text(
                """<?php
use Illuminate\\Support\\Facades\\Schema;
return new class {
    public function up(): void {
        Schema::create('items', function ($table) {
            $table->collation = 'utf8mb4_unicode_ci';
            $table->id();
            $table->string('code', length: 32)->nullable(false);
            $table->string('name');
            $table->decimal('price', total: 10, places: 2);
            $table->foreignIdFor(\\App\\Models\\Category::class)->constrained()->cascadeOnDelete();
            $table->string('legacy_col')->nullable(true)->index();
        });
    }
    public function down(): void {
        Schema::dropIfExists('items');
    }
};
""",
                encoding="utf-8",
            )
            res = audit_mod.audit_laravel_app(app, run_artisan=False)
            inv = res["inventory"]
            db = res["database"]

            self.assertEqual(db["env_metadata"]["DB_CONNECTION"], "mysql")
            self.assertEqual(db["env_metadata"]["APP_TIMEZONE"], "Asia/Kolkata")
            self.assertNotIn("APP_KEY", db["env_metadata"])
            self.assertEqual(inv["config_policies"]["app_timezone"], "Asia/Kolkata")
            self.assertFalse(inv["tenancy_and_databases"]["database_connections"]["read_write_split_detected"])
            # Docblock comment in hashing.php must NOT emit false argon2id!
            self.assertNotIn("argon2id", inv["data_compatibility"]["auth_tokens"]["hash_algorithm_hints"])
            # Resolved cache_driver should see redis from .env
            self.assertEqual(inv["data_compatibility"]["serialization_surfaces"]["cache_driver"], "redis")
            # DatabaseSeeder with factory() is not falsely tagged reference
            self.assertEqual(inv["seeder_details"][0]["kind"], "general_or_factory")

            tbl = db["effective_schema"]["items"]
            self.assertEqual(tbl["collation"], "utf8mb4_unicode_ci")
            self.assertEqual(tbl["columns"]["code"]["type"], "VARCHAR(32)")
            self.assertTrue(tbl["columns"]["code"]["notnull"])
            self.assertEqual(tbl["columns"]["name"]["type"], "VARCHAR(191)")
            self.assertEqual(tbl["columns"]["price"]["type"], "NUMERIC(10,2)")
            self.assertFalse(tbl["columns"]["legacy_col"]["notnull"])
            self.assertEqual(tbl["foreign_keys"][0]["table"], "categories")
            self.assertEqual(tbl["foreign_keys"][0]["on_delete"], "CASCADE")

            # Native pgsql apps must NOT attach UNSIGNED to foreignId / bigIncrements (Postgres has no UNSIGNED type)
            (app / ".env").write_text("DB_CONNECTION=pgsql\n", encoding="utf-8")
            pg_res = audit_mod.audit_laravel_app(app, run_artisan=False)
            pg_cols = pg_res["database"]["effective_schema"]["items"]["columns"]
            self.assertEqual(pg_cols["category_id"]["type"], "BIGINT")


if __name__ == "__main__":
    unittest.main()
