"""Tests for workspace discovery and read-only Laravel PHP source auditing."""

from __future__ import annotations

import importlib.util
import json
import tempfile
import unittest
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parent.parent


def _load_module(name: str, rel_path: str):
    spec = importlib.util.spec_from_file_location(name, REPO_ROOT / rel_path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


discover_mod = _load_module("project_discovery", "engine/project-discovery/discover.py")
audit_mod = _load_module("source_audit", "engine/source-analysis/audit_laravel.py")


def _create_sample_laravel_php(app_dir: Path) -> None:
    (app_dir / "app" / "Http" / "Controllers").mkdir(parents=True)
    (app_dir / "app" / "Models").mkdir(parents=True)
    (app_dir / "app" / "Policies").mkdir(parents=True)
    (app_dir / "app" / "Jobs").mkdir(parents=True)
    (app_dir / "bootstrap").mkdir(parents=True)
    (app_dir / "config").mkdir(parents=True)
    (app_dir / "database" / "migrations").mkdir(parents=True)
    (app_dir / "routes").mkdir(parents=True)
    (app_dir / "tests" / "Feature").mkdir(parents=True)

    (app_dir / "artisan").write_text("#!/usr/bin/env php\n", encoding="utf-8")
    (app_dir / "composer.json").write_text(
        json.dumps(
            {
                "require": {
                    "php": "^8.4",
                    "laravel/framework": "^12.0",
                }
            }
        ),
        encoding="utf-8",
    )
    (app_dir / "package.json").write_text(
        json.dumps({"dependencies": {"@inertiajs/react": "^2.0", "react": "^19.0"}}),
        encoding="utf-8",
    )
    (app_dir / ".env").write_text(
        "APP_KEY=base64:SUPER_SECRET_SHOULD_NOT_LEAK\n"
        "DB_CONNECTION=pgsql\n"
        "DB_DATABASE=orders_prod\n"
        "DB_PASSWORD=top_secret_password\n",
        encoding="utf-8",
    )
    (app_dir / "routes" / "web.php").write_text(
        "<?php\nRoute::get('/orders', [OrderController::class, 'index']);\n"
        "Route::post('/orders', [OrderController::class, 'store']);\n",
        encoding="utf-8",
    )
    (app_dir / "app" / "Http" / "Controllers" / "OrderController.php").write_text(
        "<?php\nclass OrderController {}\n", encoding="utf-8"
    )
    (app_dir / "app" / "Models" / "Order.php").write_text(
        "<?php\nclass Order { protected $table = 'orders'; }\n", encoding="utf-8"
    )
    (app_dir / "database" / "migrations" / "2026_01_01_000000_create_orders_table.php").write_text(
        "<?php\nSchema::create('orders', function ($table) {});\n", encoding="utf-8"
    )
    (app_dir / "tests" / "Feature" / "OrderTest.php").write_text(
        "<?php\nclass OrderTest {}\n", encoding="utf-8"
    )


class TestDiscoveryAndAudit(unittest.TestCase):
    def test_discovers_php_source_and_ignores_arbitrary_go_repo(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            php_app = ws / "shop-app"
            _create_sample_laravel_php(php_app)

            # Arbitrary Go folder must NOT be misidentified as Laravel Go
            plain_go = ws / "random-go-tool"
            plain_go.mkdir()
            (plain_go / "go.mod").write_text("module example.com/tool\n\ngo 1.24\n", encoding="utf-8")

            res = discover_mod.discover_workspace(ws)
            self.assertEqual(len(res["php_sources"]), 1)
            self.assertEqual(res["php_sources"][0]["name"], "shop-app")
            self.assertIn("@inertiajs/react", res["php_sources"][0]["frontend_stack"])
            self.assertEqual(res["go_targets"], [])
            self.assertEqual(res["rust_targets"], [])
            self.assertFalse(res["requires_disambiguation"])
            self.assertTrue(res["suggested_targets"]["go"].endswith("shop-app-go"))

    def test_verifies_official_go_and_rust_targets_and_ambiguity(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            _create_sample_laravel_php(ws / "app-one")
            _create_sample_laravel_php(ws / "app-two")

            go_app = ws / "app-one-go"
            (go_app / "bootstrap").mkdir(parents=True)
            (go_app / ".agents" / "skills" / "writing-laravel-go-apps").mkdir(parents=True)
            (go_app / "go.mod").write_text(
                "module app-one-go\n\ngo 1.26\n\nrequire github.com/laravel/go v0.1.0\n",
                encoding="utf-8",
            )
            (go_app / "bootstrap" / "app.go").write_text("package bootstrap\n", encoding="utf-8")
            (go_app / "AGENTS.md").write_text("# Laravel Go\n", encoding="utf-8")

            rust_app = ws / "app-one-rust"
            (rust_app / "src").mkdir(parents=True)
            (rust_app / ".agents" / "skills" / "writing-laravel-rust-apps").mkdir(parents=True)
            (rust_app / "Cargo.toml").write_text(
                '[package]\nname = "app-one-rust"\nedition = "2024"\n\n[dependencies]\nlaravel = "0.1.0"\n',
                encoding="utf-8",
            )
            (rust_app / "src" / "app.rs").write_text("pub fn configure() {}\n", encoding="utf-8")

            res = discover_mod.discover_workspace(ws)
            self.assertTrue(res["requires_disambiguation"])
            self.assertEqual(len(res["go_targets"]), 1)
            self.assertTrue(res["go_targets"][0]["verified"])
            self.assertEqual(len(res["rust_targets"]), 1)
            self.assertTrue(res["rust_targets"][0]["verified"])

    def test_audit_redacts_secrets_and_outputs_reports(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            php_app = ws / "billing"
            _create_sample_laravel_php(php_app)
            out_dir = ws / ".laravel-migrate" / "audit"

            result = audit_mod.audit_laravel_app(php_app, out_dir)
            self.assertEqual(result["summary"]["routes_discovered"], 2)
            self.assertEqual(result["summary"]["models"], 1)
            self.assertEqual(result["summary"]["tables"], 1)

            db_json = (out_dir / "database.json").read_text(encoding="utf-8")
            report_md = (out_dir / "audit-report.md").read_text(encoding="utf-8")
            self.assertNotIn("SUPER_SECRET_SHOULD_NOT_LEAK", db_json)
            self.assertNotIn("top_secret_password", db_json)
            self.assertNotIn("top_secret_password", report_md)
            self.assertIn("orders", result["database"]["created_tables"])

    def test_grouped_resource_routes_requests_policies_and_artisan_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            php_app = ws / "grouped-app"
            _create_sample_laravel_php(php_app)
            (php_app / "app" / "Http" / "Requests").mkdir(parents=True)
            (php_app / "routes" / "api.php").write_text(
                "<?php\n"
                "Route::prefix('v1')->middleware(['auth:sanctum'])->group(function () {\n"
                "    Route::apiResource('orders', OrderController::class);\n"
                "});\n",
                encoding="utf-8",
            )
            (php_app / "app" / "Http" / "Requests" / "StoreOrderRequest.php").write_text(
                "<?php\nclass StoreOrderRequest { public function rules() { return ['sku' => 'required', 'qty' => 'integer']; } }\n",
                encoding="utf-8",
            )
            (php_app / "app" / "Policies" / "OrderPolicy.php").write_text(
                "<?php\nclass OrderPolicy { public function viewAny($u) {} public function create($u) {} }\n",
                encoding="utf-8",
            )
            (php_app / "app" / "Models" / "Order.php").write_text(
                "<?php\nclass Order { use SoftDeletes; protected $table = 'orders'; protected $fillable = ['sku', 'qty']; protected $casts = ['qty' => 'integer']; }\n",
                encoding="utf-8",
            )

            # run_artisan=True without vendor/ should cleanly fall back to static parser
            result = audit_mod.audit_laravel_app(php_app, run_artisan=True)
            inv = result["inventory"]
            self.assertEqual(inv["route_discovery_mode"], "static")
            api_uris = [r["uri"] for r in inv["routes"] if r["file"] == "routes/api.php"]
            self.assertIn("/api/v1/orders", api_uris)
            self.assertIn("/api/v1/orders/{id}", api_uris)
            self.assertEqual(len(api_uris), 5)
            api_mw = [r["middleware"] for r in inv["routes"] if r["file"] == "routes/api.php"][0]
            self.assertIn("auth:sanctum", api_mw)
            self.assertIn("sku", inv["request_rules"]["app/Http/Requests/StoreOrderRequest.php"])
            self.assertEqual(
                inv["policy_abilities"]["app/Policies/OrderPolicy.php"],
                ["viewAny", "create"],
            )
            self.assertTrue(inv["model_details"]["app/Models/Order.php"]["soft_deletes"])
            self.assertEqual(inv["model_details"]["app/Models/Order.php"]["fillable"], ["sku", "qty"])

    def test_deep_subsystem_audit_commands_schedules_mail_webhooks_roles_and_infra(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            php_app = ws / "full-app"
            _create_sample_laravel_php(php_app)
            for rel in (
                "app/Console/Commands",
                "app/Mail",
                "app/Notifications",
                "app/Observers",
                "app/Listeners",
                "app/Providers",
                "app/Http/Middleware",
                "resources/views/mail",
            ):
                (php_app / rel).mkdir(parents=True, exist_ok=True)

            (php_app / "routes" / "web.php").write_text(
                "<?php\nRoute::get('/admin', [AdminController::class, 'index'])->middleware('can:manage-billing');\n"
                "Route::post('/webhooks/stripe', [WebhookController::class, 'handle']);\n",
                encoding="utf-8",
            )
            (php_app / "routes" / "console.php").write_text(
                "<?php\nSchedule::command('orders:reconcile')->hourly()->withoutOverlapping()->onOneServer();\n"
                "Schedule::job(PruneExpiredCarts::class)->daily();\n",
                encoding="utf-8",
            )
            (php_app / "routes" / "channels.php").write_text(
                "<?php\nBroadcast::channel('orders.{orderId}', function ($u, $id) { return true; });\n",
                encoding="utf-8",
            )
            (php_app / "config" / "filesystems.php").write_text(
                "<?php return ['disks' => [\n  'local' => [],\n  's3' => [],\n]];\n",
                encoding="utf-8",
            )
            (php_app / "app" / "Console" / "Commands" / "ReconcileOrders.php").write_text(
                "<?php class ReconcileOrders { protected $signature = 'orders:reconcile {--dry-run}'; protected $description = 'Reconcile orders'; }\n",
                encoding="utf-8",
            )
            (php_app / "app" / "Mail" / "OrderReceipt.php").write_text(
                "<?php class OrderReceipt implements ShouldQueue { public function envelope() { return new Envelope(subject: 'Your Receipt'); } public function content() { return new Content(markdown: 'mail.receipt'); } }\n",
                encoding="utf-8",
            )
            (php_app / "app" / "Notifications" / "OrderShipped.php").write_text(
                "<?php class OrderShipped implements ShouldQueue { public function via($n) { return ['mail', 'database']; } }\n",
                encoding="utf-8",
            )
            (php_app / "resources" / "views" / "mail" / "receipt.blade.php").write_text("Thanks!\n", encoding="utf-8")
            (php_app / "app" / "Models" / "User.php").write_text(
                "<?php class User { use HasRoles; }\n", encoding="utf-8"
            )
            (php_app / "app" / "Providers" / "AppServiceProvider.php").write_text(
                "<?php Gate::before(fn($u) => null); Gate::define('manage-billing', fn($u) => true);\n",
                encoding="utf-8",
            )
            (php_app / "app" / "Http" / "Middleware" / "VerifyStripeSignature.php").write_text(
                "<?php hash_hmac('sha256', $payload, $secret);\n", encoding="utf-8"
            )
            (php_app / "app" / "Observers" / "OrderObserver.php").write_text("<?php class OrderObserver {}\n", encoding="utf-8")
            (php_app / "app" / "Listeners" / "SendReceipt.php").write_text(
                "<?php class SendReceipt { public function handle(OrderPlaced $event) {} }\n", encoding="utf-8"
            )
            (php_app / "app" / "Jobs" / "SyncInventory.php").write_text(
                "<?php class SyncInventory implements ShouldQueue { public $tries = 5; public $queue = 'inventory'; }\n",
                encoding="utf-8",
            )

            inv = audit_mod.audit_laravel_app(php_app)["inventory"]
            self.assertEqual(inv["command_details"][0]["name"], "orders:reconcile")
            self.assertEqual(len(inv["schedules"]), 2)
            self.assertTrue(inv["schedules"][0]["without_overlapping"])
            self.assertTrue(inv["schedules"][0]["on_one_server"])
            self.assertEqual(inv["mail_details"][0]["subject"], "Your Receipt")
            self.assertEqual(inv["mail_details"][0]["template"], "mail.receipt")
            self.assertEqual(inv["notification_details"][0]["channels"], ["database", "mail"])
            self.assertEqual(inv["blade_views"], ["resources/views/mail/receipt.blade.php"])
            self.assertTrue(inv["model_details"]["app/Models/User.php"]["has_roles"])
            self.assertEqual(inv["roles_permissions"]["gates"][0]["ability"], "manage-billing")
            self.assertTrue(inv["roles_permissions"]["has_gate_before"])
            self.assertIn("can:manage-billing", inv["roles_permissions"]["route_authorization_middleware"])
            self.assertEqual(inv["webhooks"]["inbound_routes"][0]["uri"], "/webhooks/stripe")
            self.assertIn("app/Http/Middleware/VerifyStripeSignature.php", inv["webhooks"]["signature_verification_files"])
            self.assertEqual(inv["event_listener_bindings"][0]["event"], "OrderPlaced")
            self.assertEqual(inv["job_details"][0]["queue"], "inventory")
            self.assertEqual(inv["broadcast_channels"], ["orders.{orderId}"])
            self.assertEqual(inv["storage_disks"], ["local", "s3"])

    def test_chronological_migration_timeline_and_effective_schema(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            php_app = Path(tmp) / "timeline-app"
            _create_sample_laravel_php(php_app)
            mig_dir = php_app / "database" / "migrations"
            # Replace default sample migration with multi-step chronological history
            for existing in mig_dir.glob("*.php"):
                existing.unlink()

            (mig_dir / "2021_01_01_000000_create_orders_table.php").write_text(
                "<?php\nreturn new class extends Migration {\n"
                "  public function up(): void {\n"
                "    Schema::create('orders', function (Blueprint $table) {\n"
                "      $table->id();\n"
                "      $table->foreignId('user_id')->constrained();\n"
                "      $table->decimal('total', 10, 2);\n"
                "      $table->string('legacy_code')->nullable();\n"
                "      $table->timestamps();\n"
                "    });\n"
                "  }\n"
                "  public function down(): void { Schema::dropIfExists('orders'); }\n"
                "};\n",
                encoding="utf-8",
            )
            (mig_dir / "2022_05_10_000000_add_notes_and_soft_deletes_to_orders.php").write_text(
                "<?php\nreturn new class extends Migration {\n"
                "  public function up(): void {\n"
                "    Schema::table('orders', function (Blueprint $table) {\n"
                "      $table->text('notes')->nullable();\n"
                "      $table->softDeletes();\n"
                "    });\n"
                "  }\n"
                "};\n",
                encoding="utf-8",
            )
            (mig_dir / "2023_08_01_000000_drop_legacy_code_from_orders.php").write_text(
                "<?php\nreturn new class extends Migration {\n"
                "  public function up(): void {\n"
                "    Schema::table('orders', function (Blueprint $table) {\n"
                "      $table->renameColumn('notes', 'order_notes');\n"
                "      $table->dropColumn('legacy_code');\n"
                "    });\n"
                "  }\n"
                "};\n",
                encoding="utf-8",
            )

            db = audit_mod.audit_laravel_app(php_app)["database"]
            self.assertEqual(len(db["migration_history"]), 3)
            self.assertEqual(
                [m["migration_id"] for m in db["migration_history"]],
                [
                    "2021_01_01_000000_create_orders_table",
                    "2022_05_10_000000_add_notes_and_soft_deletes_to_orders",
                    "2023_08_01_000000_drop_legacy_code_from_orders",
                ],
            )
            orders_cols = db["effective_schema"]["orders"]["columns"]
            self.assertIn("id", orders_cols)
            self.assertEqual(orders_cols["total"]["type"], "NUMERIC(10,2)")
            self.assertIn("order_notes", orders_cols)
            self.assertNotIn("notes", orders_cols)
            self.assertNotIn("legacy_code", orders_cols)
            self.assertIn("deleted_at", orders_cols)
            self.assertEqual(db["effective_schema"]["orders"]["foreign_keys"][0]["table"], "users")

    def test_data_format_and_cryptographic_compatibility_audit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            php_app = Path(tmp) / "crypto-morph-app"
            _create_sample_laravel_php(php_app)
            (php_app / "composer.json").write_text(
                json.dumps(
                    {
                        "name": "acme/crypto",
                        "require": {
                            "php": "^8.3",
                            "laravel/framework": "^12.0",
                            "laravel/sanctum": "^4.0",
                        },
                    }
                ),
                encoding="utf-8",
            )
            (php_app / ".env.example").write_text(
                "DB_CONNECTION=pgsql\nQUEUE_CONNECTION=redis\nSESSION_DRIVER=database\n",
                encoding="utf-8",
            )
            (php_app / "app" / "Models" / "Document.php").write_text(
                "<?php\nclass Document {\n"
                "  use SoftDeletes, HasApiTokens;\n"
                "  protected $casts = ['secret_notes' => 'encrypted', 'meta' => 'array'];\n"
                "  public function owner() { return $this->morphTo(); }\n"
                "}\n",
                encoding="utf-8",
            )
            (php_app / "database" / "migrations" / "2024_01_01_000000_create_documents_table.php").write_text(
                "<?php\nreturn new class extends Migration {\n"
                "  public function up(): void {\n"
                "    Schema::create('documents', function (Blueprint $table) {\n"
                "      $table->id();\n"
                "      $table->morphs('owner');\n"
                "      $table->text('secret_notes');\n"
                "      $table->softDeletes();\n"
                "    });\n"
                "  }\n"
                "};\n",
                encoding="utf-8",
            )
            (php_app / "routes" / "web.php").write_text(
                "<?php\nRoute::get('/download/{id}', fn() => URL::temporarySignedRoute('dl', now()->addMinutes(5)));\n",
                encoding="utf-8",
            )
            (php_app / "app" / "Services").mkdir(parents=True, exist_ok=True)
            (php_app / "app" / "Services" / "PayloadCodec.php").write_text(
                "<?php\nclass PayloadCodec { public function pack($x) { return Crypt::encryptString(serialize($x)); } }\n",
                encoding="utf-8",
            )

            out_dir = Path(tmp) / "audit-out"
            report = audit_mod.audit_laravel_app(php_app, output_dir=out_dir)
            dc = report["inventory"]["data_compatibility"]

            self.assertTrue(dc["polymorphic"]["uses_php_fqcn_risk"])
            self.assertEqual(dc["polymorphic"]["relations"][0]["relation"], "morphTo")
            self.assertEqual(dc["polymorphic"]["morph_columns"], [{"table": "documents", "columns": ["owner_type"]}])
            self.assertEqual(dc["encryption"]["encrypted_model_fields"][0]["field"], "secret_notes")
            self.assertEqual(dc["encryption"]["cipher_format"], "laravel-app-key-json-mac")
            self.assertIn("app/Services/PayloadCodec.php", dc["encryption"]["crypt_call_files"])
            self.assertTrue(dc["auth_tokens"]["sanctum_detected"])
            self.assertIn("routes/web.php", dc["auth_tokens"]["signed_url_files"])
            self.assertIn("app/Models/Document.php", dc["soft_deletes"]["models"])
            self.assertIn("documents", dc["soft_deletes"]["tables"])
            self.assertTrue(dc["serialization_surfaces"]["cutover_drain_required"])
            self.assertIn("app/Services/PayloadCodec.php", dc["serialization_surfaces"]["php_serialize_files"])
            self.assertGreaterEqual(len(dc["warnings"]), 5)

            audit_md = (out_dir / "audit-report.md").read_text(encoding="utf-8")
            self.assertIn("Data-Format & Cryptographic Compatibility", audit_md)

    def test_deeper_config_frontend_stack_seeders_and_raw_sql_audit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            php_app = Path(tmp) / "deep-cfg-app"
            _create_sample_laravel_php(php_app)
            for d in ("app/Providers", "app/Livewire", "database/seeders", "lang/es", "public/build"):
                (php_app / d).mkdir(parents=True, exist_ok=True)
            (php_app / "composer.json").write_text(
                json.dumps(
                    {
                        "name": "acme/deep",
                        "require": {
                            "php": "^8.3",
                            "laravel/framework": "^12.0",
                            "livewire/livewire": "^3.5",
                        },
                    }
                ),
                encoding="utf-8",
            )
            (php_app / "config" / "auth.php").write_text(
                "<?php return ['guards' => ['web' => ['driver' => 'session'], 'api' => ['driver' => 'sanctum']]];\n",
                encoding="utf-8",
            )
            (php_app / "config" / "cors.php").write_text(
                "<?php return ['supports_credentials' => true, 'paths' => ['api/*']];\n",
                encoding="utf-8",
            )
            (php_app / "config" / "services.php").write_text(
                "<?php return [\n  'stripe' => ['key' => 'x'],\n  'postmark' => ['token' => 'y'],\n];\n",
                encoding="utf-8",
            )
            (php_app / "bootstrap" / "app.php").write_text(
                "<?php Application::configure()->withExceptions(function ($e) {})->create();\n",
                encoding="utf-8",
            )
            (php_app / "app" / "Providers" / "AppServiceProvider.php").write_text(
                "<?php RateLimiter::for('api', fn($r) => Limit::perMinute(60));\n",
                encoding="utf-8",
            )
            (php_app / "app" / "Livewire" / "BillingWidget.php").write_text(
                "<?php class BillingWidget { public function mount() { DB::raw('COUNT(*)'); } }\n",
                encoding="utf-8",
            )
            (php_app / "routes" / "console.php").write_text(
                "<?php\nSchedule::call(function () { return true; })->hourly();\n",
                encoding="utf-8",
            )
            (php_app / "database" / "seeders" / "RoleSeeder.php").write_text(
                "<?php\nRole::firstOrCreate(['name' => 'admin']);\n",
                encoding="utf-8",
            )
            (php_app / "lang" / "en.json").write_text("{}", encoding="utf-8")
            (php_app / "vite.config.ts").write_text("export default {};\n", encoding="utf-8")
            (php_app / "public" / "build" / "manifest.json").write_text("{}", encoding="utf-8")

            out_dir = Path(tmp) / "deep-out"
            report = audit_mod.audit_laravel_app(php_app, output_dir=out_dir)
            inv = report["inventory"]

            self.assertEqual(inv["config_policies"]["auth_guards"], ["api", "web"])
            self.assertTrue(inv["config_policies"]["cors_supports_credentials"])
            self.assertEqual(inv["config_policies"]["external_services"], ["postmark", "stripe"])
            self.assertTrue(inv["has_custom_exception_handler"])
            self.assertEqual(inv["rate_limiters"][0]["name"], "api")
            self.assertEqual(inv["frontend_stack"]["primary_stack"], "livewire")
            self.assertTrue(inv["frontend_stack"]["uses_vite"])
            self.assertTrue(inv["frontend_stack"]["has_vite_manifest"])
            self.assertEqual(inv["schedules"][0]["kind"], "call")
            self.assertEqual(inv["schedules"][0]["target"], "closure")
            self.assertEqual(inv["seeder_details"][0]["kind"], "reference")
            self.assertEqual(inv["localization"]["locales"], ["en", "es"])
            self.assertEqual(inv["raw_sql_and_db_objects"][0]["file"], "app/Livewire/BillingWidget.php")
            pkg_recs = {p["package"]: p for p in report["package_recommendations"]["packages"]}
            self.assertTrue(pkg_recs["livewire/livewire"]["requires_developer_decision"])
            audit_md = (out_dir / "audit-report.md").read_text(encoding="utf-8")
            self.assertIn("Config, Frontend Stack & Query Hazards", audit_md)

    def test_api_resources_model_modifiers_and_uuid_ulid_audit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            php_app = Path(tmp) / "resources-app"
            _create_sample_laravel_php(php_app)
            (php_app / "app" / "Http" / "Resources").mkdir(parents=True, exist_ok=True)
            (php_app / "app" / "Models" / "User.php").write_text(
                "<?php\nclass User {\n"
                "  use HasUuids;\n"
                "  protected $hidden = ['password', 'remember_token'];\n"
                "  protected $appends = ['full_name'];\n"
                "  protected $with = ['profile'];\n"
                "}\n",
                encoding="utf-8",
            )
            (php_app / "app" / "Models" / "Ledger.php").write_text(
                "<?php\nclass Ledger { use HasUlids; }\n",
                encoding="utf-8",
            )
            (php_app / "app" / "Http" / "Resources" / "OrderResource.php").write_text(
                "<?php\nclass OrderResource extends JsonResource {\n"
                "  public function toArray($request): array {\n"
                "    return [\n"
                "      'id' => $this->id,\n"
                "      'amount' => $this->amount,\n"
                "      'customer' => UserResource::make($this->whenLoaded('user')),\n"
                "      'secret' => $this->when($request->user()?->isAdmin(), 'ok'),\n"
                "    ];\n"
                "  }\n"
                "}\n",
                encoding="utf-8",
            )

            out_dir = Path(tmp) / "audit-out"
            report = audit_mod.audit_laravel_app(php_app, output_dir=out_dir)
            inv = report["inventory"]
            user_meta = inv["model_details"]["app/Models/User.php"]
            self.assertEqual(user_meta["hidden"], ["password", "remember_token"])
            self.assertEqual(user_meta["appends"], ["full_name"])
            self.assertEqual(user_meta["with"], ["profile"])
            self.assertEqual(user_meta["key_strategy"], "uuid")
            self.assertEqual(inv["model_details"]["app/Models/Ledger.php"]["key_strategy"], "ulid")

            res = inv["resource_details"][0]
            self.assertEqual(res["kind"], "JsonResource")
            self.assertEqual(res["wire_keys"], ["amount", "customer", "id", "secret"])
            self.assertEqual(res["when_loaded"], ["user"])
            self.assertTrue(res["has_conditional_when"])

    def test_multi_tenancy_multi_db_and_read_write_audit_plus_security_hint(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            php_app = ws / "tenant-saas"
            _create_sample_laravel_php(php_app)
            (php_app / "app" / "Services").mkdir(parents=True, exist_ok=True)
            (php_app / "composer.json").write_text(
                json.dumps(
                    {
                        "name": "acme/saas",
                        "require": {
                            "php": "^8.3",
                            "laravel/framework": "^12.0",
                            "spatie/laravel-multitenancy": "^3.0",
                        },
                    }
                ),
                encoding="utf-8",
            )
            (php_app / "config" / "database.php").write_text(
                "<?php return [\n"
                "  'connections' => [\n"
                "    'pgsql' => ['read' => ['host' => ['10.0.0.2']], 'write' => ['host' => ['10.0.0.1']]],\n"
                "    'analytics' => ['driver' => 'pgsql'],\n"
                "  ],\n"
                "];\n",
                encoding="utf-8",
            )
            (php_app / "database" / "migrations" / "2025_01_01_000000_create_invoices_table.php").write_text(
                "<?php\nreturn new class extends Migration {\n"
                "  public function up(): void {\n"
                "    Schema::create('invoices', function (Blueprint $table) {\n"
                "      $table->id();\n"
                "      $table->foreignId('tenant_id')->constrained();\n"
                "    });\n"
                "  }\n"
                "};\n",
                encoding="utf-8",
            )
            (php_app / "app" / "Models" / "Invoice.php").write_text(
                "<?php\nclass Invoice { use BelongsToTenant; protected $connection = 'pgsql'; }\n",
                encoding="utf-8",
            )
            (php_app / "app" / "Services" / "ReportQuery.php").write_text(
                "<?php\nclass ReportQuery { public function run() { return DB::connection('analytics')->select('1'); } }\n",
                encoding="utf-8",
            )

            out_dir = ws / "audit"
            report = audit_mod.audit_laravel_app(php_app, output_dir=out_dir)
            td = report["inventory"]["tenancy_and_databases"]
            self.assertEqual(td["database_connections"]["configured_connections"], ["analytics", "pgsql"])
            self.assertTrue(td["database_connections"]["read_write_split_detected"])
            self.assertEqual(td["database_connections"]["db_connection_calls"][0]["connection"], "analytics")
            self.assertEqual(td["database_connections"]["model_connection_overrides"][0]["connection"], "pgsql")
            self.assertTrue(td["multi_tenancy"]["detected"])
            self.assertEqual(td["multi_tenancy"]["packages"], ["spatie/laravel-multitenancy"])
            self.assertEqual(td["multi_tenancy"]["tenant_scoped_tables"], ["invoices"])

            # Verify security_scan.py flags Go handler accessing tenant table `invoices` without tenant filter
            import importlib.util
            repo_root = Path(__file__).resolve().parent.parent
            sec_spec = importlib.util.spec_from_file_location(
                "security_scan", repo_root / "engine" / "target-adapters" / "security_scan.py"
            )
            sec_mod = importlib.util.module_from_spec(sec_spec)
            assert sec_spec.loader is not None
            sec_spec.loader.exec_module(sec_mod)

            go_app = ws / "go-target"
            (go_app / "handlers").mkdir(parents=True)
            (go_app / "handlers" / "invoices.go").write_text(
                'package handlers\nfunc List() { db.Query("SELECT id FROM invoices") }\n',
                encoding="utf-8",
            )
            scan_res = sec_mod.scan_target(go_app, "go", audit_inventory_json=out_dir / "inventory.json")
            rules = [w["rule"] for w in scan_res["advisory_warnings"]]
            self.assertIn("tenant_scope_missing", rules)

    def test_phpunit_pest_test_case_inventory_and_coverage_mapping(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            php_app = ws / "tested-php"
            _create_sample_laravel_php(php_app)
            (php_app / "tests" / "Feature").mkdir(parents=True, exist_ok=True)
            (php_app / "tests" / "Unit").mkdir(parents=True, exist_ok=True)
            (php_app / "tests" / "Feature" / "OrderTest.php").write_text(
                "<?php\nclass OrderTest {\n"
                "  public function test_user_can_create_order() { $this->actingAs($u)->post('/orders')->assertCreated(); }\n"
                "  #[Test]\n"
                "  public function rejects_empty_cart() { $this->assertStatus(422); }\n"
                "}\n",
                encoding="utf-8",
            )
            (php_app / "tests" / "Unit" / "InvoiceTest.php").write_text(
                "<?php\nit('refunds invoice', function () { Mail::fake(); });\n",
                encoding="utf-8",
            )

            mig = ws / ".laravel-migrate"
            audit_dir = mig / "audit"
            report = audit_mod.audit_laravel_app(php_app, output_dir=audit_dir)
            cases = report["inventory"]["tests"]["cases"]
            names = [c["name"] for c in cases]
            self.assertEqual(names, ["test_user_can_create_order", "rejects_empty_cart", "refunds invoice"])
            self.assertIn("actingAs", cases[0]["signals"])
            self.assertIn("Mail::fake", cases[2]["signals"])

            # Verify parity_report matches translated Go test and lists remaining unmatched tests
            go_app = ws / "tested-go"
            (go_app / "tests" / "feature").mkdir(parents=True)
            (go_app / "go.mod").write_text("module tested\n", encoding="utf-8")
            (go_app / "tests" / "feature" / "order_test.go").write_text(
                "package feature\nimport \"testing\"\nfunc TestUserCanCreateOrder(t *testing.T) {}\n",
                encoding="utf-8",
            )
            import importlib.util
            repo_root = Path(__file__).resolve().parent.parent
            state_spec = importlib.util.spec_from_file_location(
                "state_manager", repo_root / "engine" / "checkpoint-manager" / "state_manager.py"
            )
            rep_spec = importlib.util.spec_from_file_location(
                "parity_report", repo_root / "engine" / "reporting" / "parity_report.py"
            )
            state_mod = importlib.util.module_from_spec(state_spec)
            rep_mod = importlib.util.module_from_spec(rep_spec)
            assert state_spec.loader is not None and rep_spec.loader is not None
            state_spec.loader.exec_module(state_mod)
            rep_spec.loader.exec_module(rep_mod)

            state_mod.init_workspace(ws, source_path=php_app, go_target=go_app, active_target="go")
            rep = rep_mod.build_parity_report(ws)
            tc = rep["test_translation_coverage"]
            self.assertEqual(tc["source_cases_count"], 3)
            self.assertEqual(tc["matched_count"], 1)
            self.assertEqual(tc["unmatched_source_cases"], ["rejects_empty_cart", "refunds invoice"])

    def test_recursive_route_directory_and_bootstrap_route_discovery(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            php_app = Path(tmp) / "nested-routes"
            _create_sample_laravel_php(php_app)
            (php_app / "routes" / "api" / "v1").mkdir(parents=True)
            (php_app / "routes" / "api" / "v1" / "orders.php").write_text(
                "<?php\nuse Illuminate\\Support\\Facades\\Route;\nRoute::get('/orders', [OrderCtrl::class, 'index']);\n",
                encoding="utf-8",
            )
            (php_app / "bootstrap").mkdir(parents=True, exist_ok=True)
            (php_app / "routes" / "custom").mkdir(parents=True)
            (php_app / "routes" / "custom" / "billing.php").write_text(
                "<?php\nRoute::post('/webhooks/stripe', [HookCtrl::class, 'handle']);\n",
                encoding="utf-8",
            )
            (php_app / "bootstrap" / "app.php").write_text(
                "<?php\nreturn Application::configure()->withRouting(using: function () { Route::group([], base_path('routes/custom/billing.php')); });\n",
                encoding="utf-8",
            )
            report = audit_mod.audit_laravel_app(php_app)
            uris = {(r["method"], r["uri"]) for r in report["inventory"]["routes"]}
            self.assertIn(("get", "/api/orders"), uris)
            self.assertIn(("post", "/webhooks/stripe"), uris)

    def test_runtime_reconciliation_and_external_integrations(self) -> None:
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as tmp:
            php_app = Path(tmp) / "runtime-app"
            _create_sample_laravel_php(php_app)
            (php_app / "vendor").mkdir()
            (php_app / "composer.json").write_text(
                json.dumps(
                    {
                        "name": "acme/runtime-shop",
                        "require": {
                            "php": "^8.3",
                            "laravel/framework": "^12.0",
                            "laravel/cashier": "^15.0",
                            "laravel/socialite": "^5.0",
                        },
                    }
                ),
                encoding="utf-8",
            )
            (php_app / "composer.lock").write_text(json.dumps({"packages": []}), encoding="utf-8")
            (php_app / "app" / "Services").mkdir(parents=True)
            (php_app / "app" / "Services" / "BillingService.php").write_text(
                "<?php\n// Stripe sandbox sk_test_123 timeout retry Idempotency-Key\n$x = new PaymentIntent();\n",
                encoding="utf-8",
            )

            def fake_artisan(cmd, **_kw):
                class R:
                    def __init__(self, rc, out, err=""):
                        self.returncode, self.stdout, self.stderr = rc, out, err
                joined = " ".join(cmd)
                if "route:list" in joined:
                    return R(0, json.dumps([
                        {"method": "GET|HEAD", "uri": "health", "name": "health", "action": "Closure", "middleware": []},
                        {"method": "GET|HEAD", "uri": "dynamic/macro", "name": "macro", "action": "Macro", "middleware": ["web"]},
                    ]))
                if "about" in joined:
                    return R(0, json.dumps({"environment": {"laravel_version": "12.0"}}))
                if "schedule:list" in joined:
                    return R(0, json.dumps([{"command": "inspire", "expression": "* * * * *"}]))
                if "event:list" in joined:
                    return R(0, json.dumps({"App\\Events\\Paid": ["App\\Listeners\\SendReceipt"]}))
                if "show" in joined:
                    return R(0, json.dumps({"locked": [{"name": "laravel/framework", "version": "12.1.0"}]}))
                return R(1, "")

            with patch("shutil.which", side_effect=lambda x: f"/usr/bin/{x}"):
                with patch("subprocess.run", side_effect=fake_artisan):
                    rep = audit_mod.audit_laravel_app(php_app, run_artisan=True)

            inv = rep["inventory"]
            self.assertTrue(inv["runtime_info"]["executed"])
            self.assertEqual(inv["runtime_info"]["about"]["environment"]["laravel_version"], "12.0")
            rec = inv["runtime_reconciliation"]
            self.assertIn("GET /dynamic/macro", rec["registered_at_runtime"])
            self.assertIn("GET /dynamic/macro", rec["not_resolved"])

            exts = {e["category"]: e for e in inv["external_integrations"]}
            self.assertIn("payment", exts)
            self.assertTrue(exts["payment"]["timeout_retry_configured"])
            self.assertTrue(exts["payment"]["idempotency_hint"])
            self.assertTrue(exts["payment"]["sandbox_mode_hint"])
            self.assertIn("oauth", exts)

    def test_php_config_expression_parser_and_provenance(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            php_app = ws / "cfg-php"
            _create_sample_laravel_php(php_app)
            (php_app / "config").mkdir(parents=True, exist_ok=True)
            # Remove .env so static nested env('DB_CONNECTION', env('DB_DRIVER', 'mysql')) fallback is exercised cleanly
            if (php_app / ".env").exists():
                (php_app / ".env").unlink()
            (php_app / "config" / "database.php").write_text(
                "<?php\nreturn [\n"
                "    'default' => env( 'DB_CONNECTION', env('DB_DRIVER', 'mysql') ),\n"
                "    'connections' => [\n"
                "        'inner' => ['default' => 'should_not_shadow'],\n"
                "    ],\n"
                "];\n",
                encoding="utf-8",
            )
            rep_unset = audit_mod.audit_laravel_app(php_app)
            boundaries = {b["boundary_id"]: b for b in rep_unset["inventory"]["state_compatibility"]}
            self.assertEqual(boundaries["state.database_records"]["config_provenance"], "static_config_detected")
            self.assertIn("mysql", boundaries["state.database_records"]["source_format"])

            # Now set inner fallback env key DB_DRIVER in .env and verify nested env() evaluates DB_DRIVER -> pgsql
            (php_app / ".env").write_text("DB_DRIVER=pgsql\n", encoding="utf-8")
            val, src_hint, prov = audit_mod._resolve_laravel_runtime_driver(
                php_app, {"DB_DRIVER": "pgsql"}, ("DB_CONNECTION",), "config/database.php", ("default",), "unknown"
            )
            self.assertEqual(val, "pgsql")
            self.assertEqual(src_hint, "config/database.php")
            self.assertEqual(prov, "static_config_detected")

            # Verify Elvis (?:), getenv(), config(), and explicit rejection of unsupported PHP expressions (`match`, bare constants)
            elvis_v, elvis_st = audit_mod._evaluate_php_config_driver(
                "<?php return ['default' => env('DB_CONNECTION') ?: 'mysql'];", ("default",), {}
            )
            self.assertEqual((elvis_v, elvis_st), ("mysql", "resolved"))
            getenv_v, getenv_st = audit_mod._evaluate_php_config_driver(
                "<?php return ['default' => getenv('DB_CONNECTION') ?: 'pgsql'];", ("default",), {}
            )
            self.assertEqual((getenv_v, getenv_st), ("pgsql", "resolved"))
            cfg_v, cfg_st = audit_mod._evaluate_php_config_driver(
                "<?php return ['default' => config('database.default', 'mysql')];", ("default",), {}
            )
            self.assertEqual((cfg_v, cfg_st), ("mysql", "resolved"))
            const_v, const_st = audit_mod._evaluate_php_config_driver(
                "<?php return ['default' => env('DB_CONNECTION', DB_CONNECTION)];", ("default",), {}
            )
            self.assertEqual((const_v, const_st), ("", "unsupported_expression"))
            match_v, match_st = audit_mod._evaluate_php_config_driver(
                "<?php return ['default' => match (env('APP_ENV')) { 'production' => 'mysql', default => 'sqlite' }];",
                ("default",),
                {},
            )
            self.assertEqual((match_v, match_st), ("", "unsupported_expression"))

    def test_route_wrappers_artisan_merge_sql_dump_objects_and_rename_cascade(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            php_app = Path(tmp) / "app"
            for d in ("app/Providers", "app/Http/Controllers", "app/Services", "routes", "database/migrations", "database/schema"):
                (php_app / d).mkdir(parents=True, exist_ok=True)
            (php_app / "composer.json").write_text('{"require":{"laravel/framework":"^11.0"}}', encoding="utf-8")
            (php_app / "app" / "Providers" / "RouteServiceProvider.php").write_text(
                "<?php\nRoute::middleware(['api'])->prefix('v1')->group(base_path('routes/api.php'));\n",
                encoding="utf-8",
            )
            (php_app / "routes" / "web.php").write_text(
                "<?php\nRoute::controller(ReportController::class)->prefix('reports')->group(function () { Route::get('/daily', 'daily'); });\n",
                encoding="utf-8",
            )
            (php_app / "routes" / "api.php").write_text(
                "<?php\nRoute::apiResource('widgets', WidgetController::class);\n",
                encoding="utf-8",
            )
            (php_app / "app" / "Services" / "CryptoService.php").write_text(
                "<?php\nclass CryptoService { public function box($v) { return encrypt($v); } }\n",
                encoding="utf-8",
            )
            (php_app / "database" / "schema" / "pgsql-schema.sql").write_text(
                "CREATE TABLE audit_logs (id BIGINT PRIMARY KEY, event_type VARCHAR(32) NOT NULL, CONSTRAINT chk_evt CHECK (event_type <> ''));\nCREATE VIEW active_audit_logs AS SELECT id, event_type FROM audit_logs;\n",
                encoding="utf-8",
            )
            (php_app / "database" / "migrations" / "2026_02_01_000001_rename_idx.php").write_text(
                """<?php
Schema::table('audit_logs', function (Blueprint $table) {
    $table->index('event_type', 'idx_audit_evt');
    $table->renameColumn('event_type', 'kind');
});
""",
                encoding="utf-8",
            )

            # Create fake artisan to verify multi-verb PUT|PATCH + static metadata merge
            (php_app / "artisan").write_text(
                """#!/usr/bin/env php
<?php
echo json_encode([
    ['method' => 'GET|HEAD', 'uri' => 'v1/widgets', 'name' => 'widgets.index', 'action' => 'App\\\\Http\\\\Controllers\\\\WidgetController@index', 'middleware' => ['api']],
    ['method' => 'PUT|PATCH', 'uri' => 'v1/widgets/{widget}', 'name' => 'widgets.update', 'action' => 'App\\\\Http\\\\Controllers\\\\WidgetController@update', 'middleware' => ['api']]
]);
""",
                encoding="utf-8",
            )
            (php_app / "artisan").chmod(0o755)
            # Test static route wrappers + SQL dump preservation + rename cascade directly
            rep = audit_mod.audit_laravel_app(php_app, run_artisan=False)
            inv = rep["inventory"]
            db = rep["database"]

            # Static prefix propagation from RouteServiceProvider & Route::controller()
            uris = {r["uri"] for r in inv["routes"]}
            self.assertIn("/api/v1/widgets", uris)
            self.assertIn("/reports/daily", uris)
            upd = next(r for r in inv["routes"] if r.get("controller") == "WidgetController@update")
            self.assertEqual(upd["methods"], ["put", "patch"])

            # Artisan merge test with mocked _inspect_routes_artisan behavior
            old_run = audit_mod._inspect_routes_artisan
            try:
                audit_mod._inspect_routes_artisan = lambda _sd: [
                    {
                        "method": "put|patch",
                        "methods": ["put", "patch"],
                        "uri": "/api/v1/widgets/{id}",
                        "name": "widgets.update",
                        "action": "App\\Http\\Controllers\\WidgetController@update",
                        "middleware": ["api", "verified"],
                        "source": "artisan_route_list",
                    }
                ]
                merged_routes, merged_src = audit_mod.inspect_routes(php_app, run_artisan=True)
                self.assertEqual(merged_src, "artisan")
                merged_upd = next(r for r in merged_routes if r.get("name") == "widgets.update")
                self.assertEqual(merged_upd["methods"], ["put", "patch"])
                self.assertEqual(merged_upd["source_file"], "routes/api.php")
                self.assertEqual(merged_upd["controller"], "WidgetController@update")
            finally:
                audit_mod._inspect_routes_artisan = old_run

            # Unpaired event_type / kind must NOT trigger polymorphic hazard, while encrypt() IS detected
            self.assertEqual(inv["data_compatibility"]["polymorphic"]["morph_columns"], [])
            self.assertIn("app/Services/CryptoService.php", inv["data_compatibility"]["encryption"]["crypt_call_files"])

            # SQL dump __objects__ and check_constraints + renameColumn index cascade preserved
            self.assertIn("active_audit_logs", db["effective_schema"]["__objects__"]["views"])
            audit_tbl = db["effective_schema"]["audit_logs"]
            self.assertIn("kind", audit_tbl["indexes"][0]["columns"])
            self.assertTrue(any("event_type <> ''" in str(c.get("condition", "")) for c in audit_tbl["checks"]))
            self.assertIn("event_type <> ''", audit_tbl["check_constraints"])


if __name__ == "__main__":
    unittest.main()
