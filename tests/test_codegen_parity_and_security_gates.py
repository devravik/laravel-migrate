"""Tests for Go and Rust codegen parity, security scanning, target registry, and adapter gates."""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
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


audit_mod = _load("cg_audit", "engine/source-analysis/audit_laravel.py")
scaffold_mod = _load("cg_scaffold", "engine/target-adapters/scaffold_target.py")
sec_mod = _load("cg_sec", "engine/target-adapters/security_scan.py")
reg_mod = _load("cg_reg", "engine/target-adapters/target_registry.py")
adapter_mod = _load("cg_adapter", "engine/target-adapters/adapter.py")


class TestCodegenParityAndSecurityGates(unittest.TestCase):
    def test_go_and_rust_codegen_parity_hardening(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            php = ws / "legacy-php"
            for rel in (
                "app/Models",
                "app/Http/Controllers",
                "app/Http/Requests",
                "app/Http/Resources",
                "database/migrations",
                "routes",
                "config",
            ):
                (php / rel).mkdir(parents=True, exist_ok=True)
            (php / "composer.json").write_text(
                json.dumps({"require": {"laravel/framework": "^12.0", "laravel/sanctum": "^4.0", "spatie/laravel-permission": "^6.0"}}),
                encoding="utf-8",
            )
            (php / "routes" / "api.php").write_text(
                """<?php
use Illuminate\\Support\\Facades\\Route;
use App\\Http\\Controllers\\AccountController;
Route::middleware(['auth:sanctum', 'throttle:api', 'role:admin'])->group(function () {
    Route::apiResource('/accounts', AccountController::class);
    Route::get('/accounts', [AccountController::class, 'index']); // duplicate registration must deduplicate
    Route::post('/accounts/{id}/restore', [AccountController::class, 'restore']);
});
""",
                encoding="utf-8",
            )
            (php / "routes" / "web.php").write_text("<?php\nRoute::get('/sanctum/csrf-cookie', fn() => response()->noContent());\n", encoding="utf-8")
            (php / "database" / "migrations" / "2024_01_01_000001_create_accounts_table.php").write_text(
                """<?php
use Illuminate\\Database\\Migrations\\Migration;
use Illuminate\\Database\\Schema\\Blueprint;
use Illuminate\\Support\\Facades\\Schema;
return new class extends Migration {
    public function up(): void {
        Schema::create('roles', function (Blueprint $t) { $t->id(); $t->string('name'); });
        Schema::create('permissions', function (Blueprint $t) { $t->id(); $t->string('name'); });
        Schema::create('model_has_roles', function (Blueprint $t) { $t->unsignedBigInteger('role_id'); $t->string('model_type'); $t->unsignedBigInteger('model_id'); });
        Schema::create('role_has_permissions', function (Blueprint $t) { $t->unsignedBigInteger('permission_id'); $t->unsignedBigInteger('role_id'); });
        Schema::create('accounts', function (Blueprint $t) {
            $t->id();
            $t->string('slug')->unique();
            $t->string('email');
            $t->decimal('balance', 10, 2)->default('0.00');
            $t->boolean('is_admin')->default(false);
            $t->double('score')->default(0);
            $t->jsonb('meta')->nullable();
            $t->softDeletes();
            $t->timestamps();
        });
    }
};
""",
                encoding="utf-8",
            )
            (php / "app" / "Models" / "Account.php").write_text(
                """<?php
namespace App\\Models;
use Illuminate\\Database\\Eloquent\\Model;
use Illuminate\\Database\\Eloquent\\SoftDeletes;
class Account extends Model {
    use SoftDeletes;
    protected $fillable = ['slug', 'email', 'meta'];
    public function getRouteKeyName() { return 'slug'; }
}
""",
                encoding="utf-8",
            )
            (php / "app" / "Http" / "Resources" / "AccountResource.php").write_text(
                "<?php class AccountResource { public function toArray($r) { return ['id' => $this->id, 'slug' => $this->slug, 'email' => $this->email]; } }\n",
                encoding="utf-8",
            )
            (php / "app" / "Http" / "Controllers" / "AccountController.php").write_text(
                """<?php
class AccountController {
    public function index() { return AccountResource::collection(Account::withTrashed()->paginate(15)); }
    public function download($p) { return response()->download($p); }
    public function restore($id) { return Account::onlyTrashed()->findOrFail($id)->restore(); }
}
""",
                encoding="utf-8",
            )
            (php / "app" / "Http" / "Requests" / "StoreAccountRequest.php").write_text(
                """<?php
use Illuminate\\Validation\\Rule;
class StoreAccountRequest {
    public function rules() {
        return ['slug' => ['required', 'string', Rule::unique('accounts', 'slug')->where('is_admin', '0')]];
    }
}
""",
                encoding="utf-8",
            )

            audit_dir = ws / ".laravel-migrate" / "audit"
            audit_mod.audit_laravel_app(php, output_dir=audit_dir, run_artisan=False)

            go_dir = ws / "app-go"
            (go_dir / "database" / "migrations").mkdir(parents=True)
            (go_dir / "go.mod").write_text("module app\n\ngo 1.25.0\n", encoding="utf-8")
            (go_dir / "database" / "migrations" / "migrations.go").write_text("package migrations\n", encoding="utf-8")
            scaffold_mod.generate_from_audit(audit_dir, go_dir, "go", allow_overwrite=True)

            go_acc = (go_dir / "handlers" / "accounts" / "accounts.go").read_text(encoding="utf-8")
            # Mass assignment protection: is_admin and balance are excluded from StoreAccount/UpdateAccount
            self.assertIn("type StoreAccount struct", go_acc)
            self.assertIn("type UpdateAccount struct", go_acc)
            store_block = go_acc.split("type StoreAccount struct")[1].split("}")[0]
            self.assertNotIn("IsAdmin", store_block)
            self.assertNotIn("Balance", store_block)
            # Partial PATCH pointers + Update refreshed return + paginated Map projection + route deduplication
            self.assertRegex(go_acc.split("type UpdateAccount struct")[1], r"Slug\s+\*string")
            self.assertIn('qRef.Where("id", "=", item.ID)', go_acc)
            self.assertIn("page.Map(func(it models.Account)", go_acc)
            self.assertIn('trashedMode == "only"', go_acc)
            self.assertIn("q.WhereIn(fc, vals)", go_acc)
            go_routes = (go_dir / "routes" / "laravel_migrate_generated.go").read_text(encoding="utf-8")
            self.assertEqual(go_routes.count('"/accounts"'), 2)  # GET index + POST store once each!

            # Storage symlink EvalSymlinks, throttle TRUSTED_PROXIES + r.IP(), RBAC model_type, LOWER(email), Sanctum context
            go_storage = (go_dir / "handlers" / "storage_compat" / "storage_compat.go").read_text(encoding="utf-8")
            self.assertIn("filepath.EvalSymlinks", go_storage)
            go_throttle = (go_dir / "middleware" / "throttle.go").read_text(encoding="utf-8")
            self.assertIn("TRUSTED_PROXIES", go_throttle)
            self.assertIn("r.IP()", go_throttle)
            go_rbac = (go_dir / "middleware" / "rbac.go").read_text(encoding="utf-8")
            self.assertIn("mhr.model_type = ?", go_rbac)
            go_auth = (go_dir / "handlers" / "auth" / "auth.go").read_text(encoding="utf-8")
            self.assertIn("LOWER(email) = ?", go_auth)
            go_sanctum = (go_dir / "middleware" / "sanctum.go").read_text(encoding="utf-8")
            self.assertIn("SanctumUserID", go_sanctum)

            # Rust parity checks
            rs_dir = ws / "app-rust"
            (rs_dir / "src" / "models").mkdir(parents=True)
            (rs_dir / "src" / "http" / "handlers").mkdir(parents=True)
            (rs_dir / "src" / "routes").mkdir(parents=True)
            (rs_dir / "database" / "migrations").mkdir(parents=True)
            (rs_dir / "Cargo.toml").write_text('[package]\nname = "app_rust"\nversion = "0.1.0"\n', encoding="utf-8")
            scaffold_mod.generate_from_audit(audit_dir, rs_dir, "rust", allow_overwrite=True)

            rs_acc = (rs_dir / "src" / "http" / "handlers" / "accounts.rs").read_text(encoding="utf-8")
            self.assertIn("Sometimes<String>", rs_acc)
            self.assertIn('unique("accounts", "slug", ignore = route::<Account>("id")', rs_acc)
            self.assertIn('filter = col("is_admin").eq(false)', rs_acc)
            self.assertIn("request.validate::<UpdateAccount>().await?", rs_acc)
            self.assertLess(rs_acc.index("or_abort(404)?"), rs_acc.index("request.validate::<UpdateAccount>().await?"))
            self.assertIn("decode_query_component", rs_acc)
            self.assertIn('pv.get_mut("data")', rs_acc)
            self.assertIn('Some("only") => q = q.filter(col("deleted_at").is_not_null())', rs_acc)
            rs_store = rs_acc.split("pub struct StoreAccount")[1].split("}")[0]
            self.assertNotIn("is_admin", rs_store)
            self.assertNotIn("balance", rs_store)
            # trashed filter must appear AFTER query loop, not before it!
            self.assertLess(rs_acc.index("decode_query_component(raw_k)"), rs_acc.index('Some("only")'))

            rs_mig = next((rs_dir / "database" / "migrations").glob("*_create_accounts_table.rs")).read_text(encoding="utf-8")
            self.assertIn('table.double("score")', rs_mig)
            self.assertIn('table.json("meta")', rs_mig)

            rs_storage = (rs_dir / "src" / "http" / "handlers" / "storage_compat.rs").read_text(encoding="utf-8")
            self.assertIn("std::fs::canonicalize", rs_storage)
            rs_throttle = (rs_dir / "src" / "http" / "middleware" / "throttle.rs").read_text(encoding="utf-8")
            self.assertIn("TRUSTED_PROXIES", rs_throttle)
            self.assertNotIn('"global"', rs_throttle)
            rs_rbac = (rs_dir / "src" / "http" / "middleware" / "rbac.rs").read_text(encoding="utf-8")
            self.assertIn("mhr.model_type = {mtype}", rs_rbac)

    def test_security_scan_registry_and_adapter_hardening(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            go_dir = ws / "go-target"
            (go_dir / "handlers").mkdir(parents=True)
            (go_dir / "handlers" / "storage_compat").mkdir(parents=True)
            (ws / ".laravel-migrate" / "targets").mkdir(parents=True)
            (ws / ".laravel-migrate" / "targets" / "go.json").write_text(
                json.dumps({"kind": "go", "security_rules": [{"id": "custom_unsafe", "pattern": r"unsafe\.Pointer"}]}),
                encoding="utf-8",
            )
            # Merged workspace profile preserves builtin layout_globs while adding custom rule
            prof = reg_mod.get_target_profile("go", workspace=ws)
            assert prof is not None
            self.assertIn("middleware", prof["layout_globs"])
            self.assertTrue(any(r["id"] == "custom_unsafe" for r in prof["security_rules"]))

            (go_dir / "handlers" / "orders.go").write_text(
                """package handlers
import "fmt"
// fmt.Sprintf("SELECT * FROM users")  <-- comment must NOT trigger false positive
func List(x string) {
    // tenant helper note in file must NOT suppress missing filter inside Update!
    _ = db.WhereRaw(
        "id = " + x,
    )
}
func Update(id string) {
    _ = db.Table("orders").Where("id", id)
}
""",
                encoding="utf-8",
            )
            (go_dir / "handlers" / "storage_compat" / "storage_compat.go").write_text(
                "package storage_compat\nfunc ServePublic() {}\n",
                encoding="utf-8",
            )
            (go_dir / ".env").write_text("# php artisan ok\nEXEC_CMD='php artisan queue:work'\n", encoding="utf-8")

            inv_path = ws / "inv.json"
            inv_path.write_text(
                json.dumps({"tenancy_and_databases": {"multi_tenancy": {"detected": True, "tenant_scoped_tables": ["orders"]}}}),
                encoding="utf-8",
            )
            # CLI --workspace must forward properly
            proc = subprocess.run(
                [
                    sys.executable,
                    str(REPO_ROOT / "engine/target-adapters/security_scan.py"),
                    "--target",
                    str(go_dir),
                    "--kind",
                    "go",
                    "--workspace",
                    str(ws),
                    "--audit-inventory",
                    str(inv_path),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 1)
            res = json.loads(proc.stdout)
            rules = {f["rule"] for f in res["blocking_findings"]}
            adv_rules = {f["rule"] for f in res["advisory_warnings"]}
            self.assertIn("raw_sql_where_raw", rules)
            self.assertIn("symlink_path_traversal_risk", rules)
            self.assertNotIn("raw_sql_sprintf", rules)  # commented call ignored!
            self.assertIn("tenant_scope_missing", adv_rules)

            php_ind = adapter_mod.check_php_independence(go_dir)
            self.assertFalse(php_ind["independent"])
            self.assertTrue(any(f["file"] == ".env" for f in php_ind["findings"]))

            # Preserving existing routes/web.go root route when RegisterGeneratedWeb is mounted
            stock_web = (
                "package routes\n\nimport (\n\t\"go.laravel.com/config\"\n\t\"go.laravel.com/routing\"\n)\n\n"
                "func Web(route *routing.Router, cfg *config.Config) {\n\troute.Get(\"/\", welcome.Show)\n}\n"
            )
            (go_dir / "routes").mkdir(parents=True, exist_ok=True)
            (go_dir / "routes" / "web.go").write_text(stock_web, encoding="utf-8")
            recorded: dict[str, str] = {}
            scaffold_mod._emit_go_web_routes(
                {"web_custom": [], "redirects": [], "fallbacks": []},
                "example.com/app",
                lambda rel, content: recorded.__setitem__(rel, content) or True,
                has_csrf_cookie=True,
                existing_root=go_dir,
            )
            self.assertIn("welcome.Show", recorded["routes/web.go"])
            self.assertIn("RegisterGeneratedWeb(route)", recorded["routes/web.go"])

    def test_auth_tenant_cors_csrf_schedule_and_custom_pk_parity(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            php = ws / "legacy-php"
            for rel in (
                "app/Models",
                "app/Policies",
                "app/Http/Controllers",
                "app/Http/Requests",
                "database/migrations",
                "routes",
                "config",
            ):
                (php / rel).mkdir(parents=True, exist_ok=True)
            (php / "composer.json").write_text(
                json.dumps(
                    {
                        "require": {
                            "laravel/framework": "^12.0",
                            "laravel/sanctum": "^4.0",
                            "spatie/laravel-permission": "^6.0",
                            "inertiajs/inertia-laravel": "^2.0",
                        }
                    }
                ),
                encoding="utf-8",
            )
            (php / "config" / "cors.php").write_text(
                "<?php\nreturn ['allowed_origins' => ['https://portal.example.com'], 'supports_credentials' => true];\n",
                encoding="utf-8",
            )
            (php / "config" / "filesystems.php").write_text(
                "<?php\nreturn ['default' => 's3', 'disks' => ['public' => ['driver' => 'local'], 's3' => ['driver' => 's3']]];\n",
                encoding="utf-8",
            )
            (php / "database" / "migrations" / "2024_01_01_000001_create_tenants_and_invoices.php").write_text(
                """<?php
use Illuminate\\Database\\Migrations\\Migration;
use Illuminate\\Database\\Schema\\Blueprint;
use Illuminate\\Support\\Facades\\Schema;
use Illuminate\\Support\\Facades\\DB;
return new class extends Migration {
    public function up(): void {
        Schema::create('users', function (Blueprint $t) { $t->id(); $t->string('email'); $t->string('password'); $t->foreignId('tenant_id')->nullable(); });
        Schema::create('tenants', function (Blueprint $t) { $t->id(); $t->string('name'); $t->timestamps(); });
        Schema::create('roles', function (Blueprint $t) { $t->id(); $t->string('name'); });
        Schema::create('permissions', function (Blueprint $t) { $t->id(); $t->string('name'); });
        Schema::create('model_has_roles', function (Blueprint $t) { $t->unsignedBigInteger('role_id'); $t->string('model_type'); $t->unsignedBigInteger('model_id'); });
        Schema::create('model_has_permissions', function (Blueprint $t) { $t->unsignedBigInteger('permission_id'); $t->string('model_type'); $t->unsignedBigInteger('model_id'); });
        Schema::create('role_has_permissions', function (Blueprint $t) { $t->unsignedBigInteger('permission_id'); $t->unsignedBigInteger('role_id'); });
        Schema::create('invoices', function (Blueprint $t) {
            $t->uuid('invoice_uuid')->primary();
            $t->string('code')->unique();
            $t->foreignId('tenant_id')->constrained('tenants');
            $t->string('secret_pin');
            $t->timestamps();
        });
        DB::statement('CREATE VIEW active_invoices_view AS SELECT invoice_uuid FROM invoices');
    }
};
""",
                encoding="utf-8",
            )
            (php / "app" / "Models" / "Tenant.php").write_text(
                "<?php\nnamespace App\\Models;\nuse Illuminate\\Database\\Eloquent\\Model;\nclass Tenant extends Model { protected $fillable = ['name']; }\n",
                encoding="utf-8",
            )
            (php / "app" / "Models" / "Invoice.php").write_text(
                """<?php
namespace App\\Models;
use Illuminate\\Database\\Eloquent\\Model;
class Invoice extends Model {
    protected $table = 'invoices';
    protected $primaryKey = 'invoice_uuid';
    public $incrementing = false;
    protected $keyType = 'string';
    protected $fillable = ['code', 'tenant_id', 'secret_pin'];
    protected function casts(): array { return ['secret_pin' => 'hashed']; }
    public function getRouteKeyName() { return 'code'; }
    public function tenant() { return $this->belongsTo(Tenant::class); }
}
""",
                encoding="utf-8",
            )
            (php / "app" / "Policies" / "InvoicePolicy.php").write_text(
                """<?php
namespace App\\Policies;
class InvoicePolicy {
    public function view($user, $invoice) { return $user->id === $invoice->tenant_id; }
    public function create($user) { return true; }
    public function update($user, $invoice) { return $user->id === $invoice->tenant_id; }
}
""",
                encoding="utf-8",
            )
            (php / "app" / "Http" / "Requests" / "StoreInvoiceRequest.php").write_text(
                """<?php
class StoreInvoiceRequest {
    public function rules() {
        return [
            'code' => ['required', 'string', 'regex:/^[A-Z0-9-]+$/'],
            'secret_pin' => ['required', 'string', 'confirmed'],
        ];
    }
}
""",
                encoding="utf-8",
            )
            (php / "app" / "Http" / "Requests" / "UpdateInvoiceRequest.php").write_text(
                """<?php
class UpdateInvoiceRequest {
    public function rules() {
        return ['code' => ['sometimes', 'string']];
    }
}
""",
                encoding="utf-8",
            )
            (php / "app" / "Http" / "Controllers" / "InvoiceController.php").write_text(
                """<?php
class InvoiceController {
    public function index() { return Invoice::all(); }
    public function store(StoreInvoiceRequest $request) { return response()->json([], 201); }
    public function update(UpdateInvoiceRequest $request, $invoice) { return response()->json([]); }
}
""",
                encoding="utf-8",
            )
            (php / "app" / "Http" / "Controllers" / "PortalController.php").write_text(
                """<?php
use Inertia\\Inertia;
class PortalController {
    public function index() { return Inertia::render('Portal/Home'); }
}
""",
                encoding="utf-8",
            )
            (php / "routes" / "api.php").write_text(
                """<?php
use Illuminate\\Support\\Facades\\Route;
use App\\Http\\Controllers\\InvoiceController;
Route::middleware(['auth:sanctum', 'tenant', 'role:billing'])->group(function () {
    Route::get('/invoices', [InvoiceController::class, 'index']);
    Route::put('/invoices/{invoice}', [InvoiceController::class, 'update']);
});
Route::middleware(['auth:sanctum', 'tenant', 'permission:invoices.create'])->post('/invoices', [InvoiceController::class, 'store']);
""",
                encoding="utf-8",
            )
            (php / "routes" / "web.php").write_text(
                """<?php
use Illuminate\\Support\\Facades\\Route;
use App\\Http\\Controllers\\PortalController;
Route::get('/portal', [PortalController::class, 'index']);
""",
                encoding="utf-8",
            )
            (php / "bootstrap").mkdir(parents=True, exist_ok=True)
            (php / "bootstrap" / "app.php").write_text(
                """<?php
use Illuminate\\Foundation\\Application;
return Application::configure(basePath: dirname(__DIR__))
    ->withMiddleware(function ($middleware) {
        $middleware->validateCsrfTokens(except: ['webhooks/*']);
    })
    ->create();
""",
                encoding="utf-8",
            )
            (php / "routes" / "console.php").write_text(
                "<?php\nuse Illuminate\\Support\\Facades\\Schedule;\nSchedule::command('invoices:reconcile')->dailyAt('02:30')->withoutOverlapping();\n",
                encoding="utf-8",
            )

            audit_dir = ws / ".laravel-migrate" / "audit"
            audit_mod.audit_laravel_app(php, output_dir=audit_dir, run_artisan=False)

            go_dir = ws / "legacy-go"
            (go_dir / "handlers").mkdir(parents=True)
            (go_dir / "database" / "migrations").mkdir(parents=True)
            (go_dir / "database" / "migrations" / "migrations.go").write_text("package migrations\n", encoding="utf-8")
            (go_dir / "go.mod").write_text("module example.com/legacy\n\ngo 1.25\n", encoding="utf-8")
            scaffold_mod.generate_from_audit(audit_dir, go_dir, "go", allow_overwrite=True)

            self.assertFalse(list((go_dir / "database" / "migrations").glob("*__objects__*")))

            go_inv_model = (go_dir / "models" / "invoice.go").read_text(encoding="utf-8")
            self.assertIn('ID        string     `json:"invoice_uuid" db:"invoice_uuid"`', go_inv_model)
            self.assertIn("func (Invoice) TableName() string", go_inv_model)
            self.assertIn("func (Invoice) RouteKeyName() string", go_inv_model)
            self.assertIn('json:"-"', go_inv_model)

            go_inv_handler = (go_dir / "handlers" / "invoices" / "invoices.go").read_text(encoding="utf-8")
            self.assertIn("verifyTenantMembership", go_inv_handler)
            self.assertIn("hash.Make", go_inv_handler)
            self.assertIn("SecretPinConfirmation", go_inv_handler)
            self.assertIn("rule.Regex(", go_inv_handler)
            self.assertIn("invoice_uuid", go_inv_handler)

            go_routes = (go_dir / "routes" / "laravel_migrate_generated.go").read_text(encoding="utf-8")
            cors_block = go_routes.split("resolveCorsOrigin")[1].split("func applyCorsHeaders")[0]
            self.assertNotIn("return origin", cors_block.split("CAND_END")[0] if "CAND_END" in cors_block else cors_block.splitlines()[-3])
            go_web = (go_dir / "routes" / "laravel_migrate_web_generated.go").read_text(encoding="utf-8")
            self.assertIn("ValidateCSRFToken", go_web)
            go_sched = (go_dir / "commands" / "schedule_generated.go").read_text(encoding="utf-8")
            self.assertIn('DailyAt("02:30")', go_sched)
            go_rbac = (go_dir / "middleware" / "rbac.go").read_text(encoding="utf-8")
            self.assertIn("RequireRoleOrPermission", go_rbac)
            self.assertIn('case "ability":', go_rbac)
            self.assertIn("model_has_permissions", go_rbac)

            rs_dir = ws / "legacy-rust"
            (rs_dir / "src" / "models").mkdir(parents=True)
            (rs_dir / "src" / "http" / "handlers").mkdir(parents=True)
            (rs_dir / "src" / "routes").mkdir(parents=True)
            (rs_dir / "database" / "migrations").mkdir(parents=True)
            (rs_dir / "Cargo.toml").write_text('[package]\nname = "legacy_rust"\nversion = "0.1.0"\n', encoding="utf-8")
            (rs_dir / "src" / "app.rs").write_text(
                "pub fn configure() -> ApplicationBuilder {\n    Application::configure()\n        .with_routing(routes::register)\n}\n",
                encoding="utf-8",
            )
            scaffold_mod.generate_from_audit(audit_dir, rs_dir, "rust", allow_overwrite=True)

            self.assertFalse(list((rs_dir / "database" / "migrations").glob("*__objects__*")))
            self.assertFalse((rs_dir / "src" / "models" / "__objects__.rs").exists())

            rs_inv_model = (rs_dir / "src" / "models" / "invoice.rs").read_text(encoding="utf-8")
            self.assertIn("#[key]", rs_inv_model)
            self.assertIn('#[serde(skip_serializing)]', rs_inv_model)
            self.assertIn('table = "invoices"', rs_inv_model)
            self.assertIn('route_key = "code"', rs_inv_model)

            rs_inv_handler = (rs_dir / "src" / "http" / "handlers" / "invoices.rs").read_text(encoding="utf-8")
            self.assertIn("verify_tenant", rs_inv_handler)
            self.assertIn("hash::make", rs_inv_handler)
            self.assertIn("secret_pin_confirmation", rs_inv_handler)
            self.assertIn("Ok(Json(items).into_response())", rs_inv_handler)
            self.assertIn('col("invoice_uuid").eq(item.invoice_uuid.clone())', rs_inv_handler)

            rs_app = (rs_dir / "src" / "app.rs").read_text(encoding="utf-8")
            self.assertIn("PreventRequestForgery", rs_app)
            self.assertIn("with_schedule", rs_app)

            rs_routes = (rs_dir / "src" / "routes" / "api.rs").read_text(encoding="utf-8")
            self.assertIn("fn resolve_cors_origin", rs_routes)
            rs_rbac = (rs_dir / "src" / "http" / "middleware" / "rbac.rs").read_text(encoding="utf-8")
            self.assertIn("model_has_permissions", rs_rbac)

            proc_ok = subprocess.run(
                [
                    sys.executable,
                    str(REPO_ROOT / "engine/target-adapters/scaffold_target.py"),
                    "generate-from-audit",
                    "--audit-dir",
                    str(audit_dir),
                    "--target",
                    str(rs_dir),
                    "--kind",
                    "rust",
                    "--allow-overwrite",
                    "--approved-route-removals",
                    "PUT /api/invoices/{invoice}",
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc_ok.returncode, 0, proc_ok.stderr)
            cli_out = json.loads(proc_ok.stdout)
            approved = [m for m in cli_out["route_mappings"] if m["uri"].endswith("/invoices/{invoice}") and m["method"] == "PUT"]
            self.assertEqual(approved[0]["status"], "intentionally_removed_with_approval")

    def test_session_csrf_custom_guard_verified_rbac_and_crud_policy_parity(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            php_dir = ws / "custom-guard-php"
            for d in (
                "app/Http/Controllers",
                "app/Models",
                "app/Policies",
                "config",
                "database/migrations",
                "routes",
            ):
                (php_dir / d).mkdir(parents=True, exist_ok=True)
            (php_dir / "composer.json").write_text('{"require":{"laravel/framework":"^11.0","laravel/sanctum":"^4.0"}}', encoding="utf-8")
            (php_dir / "config" / "auth.php").write_text(
                "<?php\nreturn [\n"
                "  'defaults' => ['guard' => 'admin'],\n"
                "  'guards' => ['web' => ['driver' => 'session', 'provider' => 'users'], 'admin' => ['driver' => 'session', 'provider' => 'admins']],\n"
                "  'providers' => ['admins' => ['driver' => 'eloquent', 'table' => 'admins']],\n"
                "];\n",
                encoding="utf-8",
            )
            (php_dir / "config" / "session.php").write_text(
                "<?php\nreturn ['driver' => 'cookie', 'path' => '/app', 'domain' => '.example.com', 'same_site' => 'strict'];\n",
                encoding="utf-8",
            )
            (php_dir / "config" / "sanctum.php").write_text("<?php\nreturn ['stateful' => ['localhost']];\n", encoding="utf-8")
            (php_dir / "database" / "migrations" / "2024_01_01_000001_create_admins_and_orders.php").write_text(
                "<?php\nuse Illuminate\\Database\\Migrations\\Migration;\nuse Illuminate\\Database\\Schema\\Blueprint;\nuse Illuminate\\Support\\Facades\\Schema;\n"
                "return new class extends Migration {\n  public function up(): void {\n"
                "    Schema::create('admins', function (Blueprint $table) { $table->uuid('id')->primary(); $table->string('username')->unique(); $table->string('password'); $table->string('role'); $table->timestamp('email_verified_at')->nullable(); });\n"
                "    Schema::create('orders', function (Blueprint $table) { $table->id(); $table->uuid('user_id'); $table->string('code'); });\n"
                "    Schema::create('personal_access_tokens', function (Blueprint $table) { $table->id(); $table->morphs('tokenable'); $table->string('name'); $table->string('token', 64)->unique(); $table->text('abilities')->nullable(); $table->timestamp('last_used_at')->nullable(); $table->timestamp('expires_at')->nullable(); });\n"
                "  }\n};\n",
                encoding="utf-8",
            )
            (php_dir / "app" / "Policies" / "OrderPolicy.php").write_text(
                "<?php\nnamespace App\\Policies;\nclass OrderPolicy {\n"
                "  public function view($user, $order): bool { return $user->id === $order->user_id; }\n"
                "  public function update($user, $order): bool { return $user->id === $order->user_id; }\n"
                "  public function delete($user, $order): bool { return $user->id === $order->user_id; }\n"
                "}\n",
                encoding="utf-8",
            )
            (php_dir / "app" / "Http" / "Controllers" / "OrderController.php").write_text(
                "<?php\nnamespace App\\Http\\Controllers;\nclass OrderController extends Controller {\n"
                "  public function index() { return []; }\n  public function show($id) { return []; }\n  public function store() { return []; }\n  public function update($id) { return []; }\n  public function destroy($id) { return []; }\n"
                "}\n",
                encoding="utf-8",
            )
            (php_dir / "routes" / "api.php").write_text(
                "<?php\nuse App\\Http\\Controllers\\OrderController;\nuse Illuminate\\Support\\Facades\\Route;\n"
                "Route::apiResource('orders', OrderController::class)->middleware(['auth:admin', 'verified', 'role:manager']);\n",
                encoding="utf-8",
            )
            (php_dir / "routes" / "web.php").write_text(
                "<?php\nuse Illuminate\\Support\\Facades\\Route;\n"
                "Route::get('/dashboard', fn () => view('dashboard'))->middleware(['auth:admin', 'verified']);\n",
                encoding="utf-8",
            )

            audit_dir = ws / ".laravel-migrate" / "audit"
            audit_mod.audit_laravel_app(php_dir, audit_dir)

            go_dir = ws / "custom-guard-go"
            (go_dir / "routes").mkdir(parents=True)
            (go_dir / "handlers").mkdir(parents=True)
            (go_dir / "database" / "migrations").mkdir(parents=True)
            (go_dir / "database" / "migrations" / "migrations.go").write_text("package migrations\n", encoding="utf-8")
            (go_dir / "go.mod").write_text("module example.com/customguard\n\ngo 1.25\n", encoding="utf-8")
            scaffold_mod.generate_from_audit(audit_dir, go_dir, "go", allow_overwrite=True)

            go_auth = (go_dir / "handlers" / "auth" / "auth.go").read_text(encoding="utf-8")
            self.assertIn("FROM admins WHERE LOWER(username)", go_auth)
            self.assertIn('r.Session().Put("_auth.web.id"', go_auth)
            self.assertIn("resolveSessionActorID", go_auth)

            go_sanctum = (go_dir / "middleware" / "sanctum.go").read_text(encoding="utf-8")
            self.assertIn("FROM admins WHERE id = ?", go_sanctum)
            self.assertIn("RequireVerifiedEmail", go_sanctum)

            go_rbac = (go_dir / "middleware" / "rbac.go").read_text(encoding="utf-8")
            self.assertIn("ResolveAuthActor(r)", go_rbac)
            self.assertIn("FROM admins WHERE id = ?", go_rbac)

            go_api = (go_dir / "routes" / "laravel_migrate_generated.go").read_text(encoding="utf-8")
            self.assertIn("middleware.RequireVerifiedEmail()", go_api)
            self.assertIn('middleware.RequireRoleOrPermission("role:manager")', go_api)

            go_web = (go_dir / "routes" / "laravel_migrate_web_generated.go").read_text(encoding="utf-8")
            self.assertIn("r.Session().RegenerateToken()", go_web)
            self.assertIn('Path:     "/app"', go_web)
            self.assertIn('Domain:   ".example.com"', go_web)
            self.assertIn("http.SameSiteStrictMode", go_web)
            self.assertIn("middleware.RequireVerifiedEmail()", go_web)

            go_orders = (go_dir / "handlers" / "orders" / "orders.go").read_text(encoding="utf-8")
            self.assertIn("(&policies.OrderPolicy{}).View(r.Context(), uid, item)", go_orders)
            self.assertIn("(&policies.OrderPolicy{}).Update(r.Context(), uid, item)", go_orders)
            self.assertIn("(&policies.OrderPolicy{}).Delete(r.Context(), uid, item)", go_orders)

            rs_dir = ws / "custom-guard-rust"
            (rs_dir / "src" / "models").mkdir(parents=True)
            (rs_dir / "src" / "http" / "handlers").mkdir(parents=True)
            (rs_dir / "src" / "routes").mkdir(parents=True)
            (rs_dir / "database" / "migrations").mkdir(parents=True)
            (rs_dir / "Cargo.toml").write_text('[package]\nname = "custom_guard_rust"\nversion = "0.1.0"\n', encoding="utf-8")
            (rs_dir / "src" / "app.rs").write_text(
                "pub fn configure() -> ApplicationBuilder {\n    Application::configure()\n        .with_routing(routes::register)\n}\n",
                encoding="utf-8",
            )
            scaffold_mod.generate_from_audit(audit_dir, rs_dir, "rust", allow_overwrite=True)

            rs_app = (rs_dir / "src" / "app.rs").read_text(encoding="utf-8")
            self.assertIn("PreventRequestForgery::new()", rs_app)

            rs_auth = (rs_dir / "src" / "http" / "handlers" / "auth.rs").read_text(encoding="utf-8")
            self.assertIn("FROM admins WHERE LOWER(username)", rs_auth)
            self.assertIn('sess.put("_auth.web.id"', rs_auth)
            self.assertIn("auth_session_user_id", rs_auth)

            rs_sanctum = (rs_dir / "src" / "http" / "middleware" / "sanctum.rs").read_text(encoding="utf-8")
            self.assertIn("resolve_auth_actor", rs_sanctum)
            self.assertIn("FROM admins WHERE id =", rs_sanctum)
            self.assertIn("require_verified_email", rs_sanctum)

            rs_rbac = (rs_dir / "src" / "http" / "middleware" / "rbac.rs").read_text(encoding="utf-8")
            self.assertIn("resolve_auth_actor(request)", rs_rbac)
            self.assertIn("FROM admins WHERE id =", rs_rbac)

            rs_api = (rs_dir / "src" / "routes" / "api.rs").read_text(encoding="utf-8")
            self.assertIn("require_verified_email", rs_api)
            self.assertIn("require_rbac_role_manager", rs_api)

            rs_web = (rs_dir / "src" / "routes" / "web.rs").read_text(encoding="utf-8")
            self.assertIn("sess.regenerate_token()", rs_web)
            self.assertIn("Path=/app; Domain=.example.com; SameSite=Strict", rs_web)
            self.assertIn("require_verified_email", rs_web)

            rs_orders = (rs_dir / "src" / "http" / "handlers" / "orders.rs").read_text(encoding="utf-8")
            self.assertIn("OrderPolicy::view(", rs_orders)
            self.assertIn("OrderPolicy::update(", rs_orders)
            self.assertIn("OrderPolicy::delete(", rs_orders)

    def test_signed_storage_multiprovider_webhooks_observers_and_broadcast_auth_parity(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            php_dir = ws / "webhook-storage-php"
            for d in (
                "app/Events",
                "app/Http/Controllers",
                "app/Models",
                "app/Observers",
                "config",
                "database/migrations",
                "routes",
            ):
                (php_dir / d).mkdir(parents=True, exist_ok=True)
            (php_dir / "composer.json").write_text('{"require":{"laravel/framework":"^11.0"}}', encoding="utf-8")
            (php_dir / "config" / "filesystems.php").write_text(
                "<?php\nreturn ['disks' => ['public' => ['driver' => 'local']]];\n",
                encoding="utf-8",
            )
            (php_dir / "database" / "migrations" / "2024_01_01_000001_create_orders_and_webhooks.php").write_text(
                "<?php\nuse Illuminate\\Database\\Migrations\\Migration;\nuse Illuminate\\Database\\Schema\\Blueprint;\nuse Illuminate\\Support\\Facades\\Schema;\n"
                "return new class extends Migration {\n  public function up(): void {\n"
                "    Schema::create('users', function (Blueprint $table) { $table->id(); $table->string('email'); $table->string('password'); });\n"
                "    Schema::create('orders', function (Blueprint $table) { $table->id(); $table->string('code'); });\n"
                "    Schema::create('webhook_events', function (Blueprint $table) { $table->id(); $table->string('event_id')->unique(); $table->text('payload'); $table->timestamps(); });\n"
                "  }\n};\n",
                encoding="utf-8",
            )
            (php_dir / "app" / "Models" / "Order.php").write_text(
                "<?php\nnamespace App\\Models;\nuse App\\Observers\\OrderObserver;\nuse Illuminate\\Database\\Eloquent\\Attributes\\ObservedBy;\n"
                "use Illuminate\\Database\\Eloquent\\Model;\n#[ObservedBy([OrderObserver::class])]\nclass Order extends Model { protected $fillable = ['code']; }\n",
                encoding="utf-8",
            )
            (php_dir / "app" / "Observers" / "OrderObserver.php").write_text(
                "<?php\nnamespace App\\Observers;\nclass OrderObserver { public function created($order): void {} }\n",
                encoding="utf-8",
            )
            (php_dir / "app" / "Events" / "OrderCreated.php").write_text(
                "<?php\nnamespace App\\Events;\nclass OrderCreated {}\n",
                encoding="utf-8",
            )
            (php_dir / "app" / "Http" / "Controllers" / "OrderController.php").write_text(
                "<?php\nnamespace App\\Http\\Controllers;\nclass OrderController extends Controller {\n"
                "  public function index() { return []; }\n  public function show($id) { return []; }\n"
                "  public function store() { return []; }\n  public function update($id) { return []; }\n"
                "  public function destroy($id) { return []; }\n  public function download($id) { return response()->download('a.pdf'); }\n}\n",
                encoding="utf-8",
            )
            (php_dir / "routes" / "api.php").write_text(
                "<?php\nuse App\\Http\\Controllers\\OrderController;\nuse Illuminate\\Support\\Facades\\Route;\n"
                "Route::apiResource('orders', OrderController::class);\n"
                "Route::post('/webhooks/stripe', fn () => response()->json(['ok' => true]));\n"
                "Route::post('/webhooks/shopify', fn () => response()->json(['ok' => true]));\n",
                encoding="utf-8",
            )
            (php_dir / "routes" / "channels.php").write_text(
                "<?php\nuse Illuminate\\Support\\Facades\\Broadcast;\nBroadcast::channel('orders.{orderId}', fn ($user, $orderId) => true);\n",
                encoding="utf-8",
            )

            audit_dir = ws / ".laravel-migrate" / "audit"
            audit_mod.audit_laravel_app(php_dir, audit_dir)

            go_dir = ws / "go-target"
            (go_dir / "routes").mkdir(parents=True)
            (go_dir / "handlers").mkdir(parents=True)
            (go_dir / "database" / "migrations").mkdir(parents=True)
            (go_dir / "database" / "migrations" / "migrations.go").write_text("package migrations\n", encoding="utf-8")
            (go_dir / "go.mod").write_text("module example.com/whapp\n\ngo 1.25\n", encoding="utf-8")
            scaffold_mod.generate_from_audit(audit_dir, go_dir, "go", allow_overwrite=True)

            go_stor = (go_dir / "handlers" / "storage_compat" / "storage_compat.go").read_text(encoding="utf-8")
            self.assertIn("urls.TemporarySignedURL", go_stor)
            self.assertIn("r.HasValidSignature()", go_stor)
            self.assertIn('part == ".."', go_stor)
            self.assertNotIn('strings.Contains(trimmed, "..")', go_stor)
            self.assertIn("encodeStoragePath", go_stor)

            go_wh = (go_dir / "handlers" / "webhooks" / "webhooks.go").read_text(encoding="utf-8")
            self.assertIn("VerifyStripeSignature", go_wh)
            self.assertIn("VerifySvixSignature", go_wh)
            self.assertIn("X-Shopify-Hmac-Sha256", go_wh)
            self.assertIn("X-Slack-Signature", go_wh)
            self.assertIn("InsertOrIgnore", go_wh)
            self.assertIn("events.DispatchWebhook", go_wh)

            go_orders = (go_dir / "handlers" / "orders" / "orders.go").read_text(encoding="utf-8")
            self.assertIn("(&events.OrderObserver{}).Created(", go_orders)
            self.assertIn("events.HandleOrderCreated(", go_orders)

            go_ch = (go_dir / "channels" / "laravel_migrate_generated_channels.go").read_text(encoding="utf-8")
            self.assertIn("AuthorizeHTTP", go_ch)
            go_api = (go_dir / "routes" / "laravel_migrate_generated.go").read_text(encoding="utf-8")
            self.assertIn('"/broadcasting/auth"', go_api)

            rs_dir = ws / "rust-target"
            (rs_dir / "src" / "models").mkdir(parents=True)
            (rs_dir / "src" / "http" / "handlers").mkdir(parents=True)
            (rs_dir / "src" / "routes").mkdir(parents=True)
            (rs_dir / "database" / "migrations").mkdir(parents=True)
            (rs_dir / "Cargo.toml").write_text('[package]\nname = "wh_rust"\nversion = "0.1.0"\n', encoding="utf-8")
            (rs_dir / "src" / "app.rs").write_text(
                "pub fn configure() -> ApplicationBuilder {\n    Application::configure()\n        .with_routing(routes::register)\n}\n",
                encoding="utf-8",
            )
            scaffold_mod.generate_from_audit(audit_dir, rs_dir, "rust", allow_overwrite=True)

            rs_stor = (rs_dir / "src" / "http" / "handlers" / "storage_compat.rs").read_text(encoding="utf-8")
            self.assertIn("laravel::url::temporary_signed_route", rs_stor)
            self.assertIn("request.has_valid_signature()", rs_stor)
            self.assertIn("encode_storage_rel", rs_stor)

            rs_wh = (rs_dir / "src" / "http" / "handlers" / "webhooks.rs").read_text(encoding="utf-8")
            self.assertIn("verify_stripe_sig", rs_wh)
            self.assertIn("svix-signature", rs_wh)
            self.assertIn("x-shopify-hmac-sha256", rs_wh)
            self.assertIn("x-slack-signature", rs_wh)
            self.assertIn("webhook_events", rs_wh)
            self.assertIn("crate::events::generated::dispatch_webhook", rs_wh)

            rs_orders = (rs_dir / "src" / "http" / "handlers" / "orders.rs").read_text(encoding="utf-8")
            self.assertIn("crate::events::generated::OrderObserver::created(", rs_orders)
            self.assertIn("crate::events::generated::handle_ordercreated(", rs_orders)

            rs_ch = (rs_dir / "src" / "broadcasting" / "generated.rs").read_text(encoding="utf-8")
            self.assertIn("pub async fn authorize_http", rs_ch)
            rs_api = (rs_dir / "src" / "routes" / "api.rs").read_text(encoding="utf-8")
            self.assertIn('"/broadcasting/auth"', rs_api)

    def test_eloquent_relations_encrypted_casts_validation_and_inertia_parity(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            audit_dir = ws / ".laravel-migrate" / "audit"
            audit_dir.mkdir(parents=True)
            inv = {
                "schema_details": {
                    "schema": {
                        "users": {
                            "columns": {
                                "id": {"type": "INTEGER", "pk": 1, "notnull": True},
                                "name": {"type": "VARCHAR", "notnull": True},
                                "email": {"type": "VARCHAR", "notnull": True},
                                "password": {"type": "VARCHAR", "notnull": True},
                                "tenant_id": {"type": "INTEGER", "notnull": False},
                            },
                            "primary_key": ["id"],
                            "unique_constraints": [{"name": "users_email_unique", "columns": ["email"]}],
                            "foreign_keys": [],
                        },
                        "personal_access_tokens": {
                            "columns": {
                                "id": {"type": "INTEGER", "pk": 1, "notnull": True},
                                "tokenable_type": {"type": "VARCHAR", "notnull": True},
                                "tokenable_id": {"type": "INTEGER", "notnull": True},
                                "token": {"type": "VARCHAR", "notnull": True},
                                "abilities": {"type": "TEXT", "notnull": False},
                                "expires_at": {"type": "DATETIME", "notnull": False},
                                "last_used_at": {"type": "DATETIME", "notnull": False},
                            },
                            "primary_key": ["id"],
                            "unique_constraints": [],
                            "foreign_keys": [],
                        },
                        "profiles": {
                            "columns": {
                                "profile_uuid": {"type": "VARCHAR", "pk": 1, "notnull": True},
                                "user_id": {"type": "INTEGER", "notnull": True},
                                "tenant_id": {"type": "INTEGER", "notnull": True},
                                "first_name": {"type": "VARCHAR", "notnull": True},
                                "last_name": {"type": "VARCHAR", "notnull": True},
                                "slug": {"type": "VARCHAR", "notnull": True},
                                "status": {"type": "VARCHAR", "notnull": True},
                                "payout_code": {"type": "VARCHAR", "notnull": False},
                                "secret_note": {"type": "TEXT", "notnull": True},
                                "prefs_payload": {"type": "TEXT", "notnull": False},
                                "avatar": {"type": "VARCHAR", "notnull": False},
                                "deleted_at": {"type": "DATETIME", "notnull": False},
                            },
                            "primary_key": ["profile_uuid"],
                            "unique_constraints": [{"name": "profiles_slug_unique", "columns": ["slug"]}],
                            "foreign_keys": [{"table": "users", "from": ["user_id"], "to": ["id"]}],
                        },
                    }
                },
                "database": {"default_driver": "pgsql"},
                "model_details": {
                    "app/Models/User.php": {
                        "class": "User",
                        "table": "users",
                        "casts": {"password": "hashed"},
                    },
                    "app/Models/Profile.php": {
                        "class": "Profile",
                        "table": "profiles",
                        "primary_key": "profile_uuid",
                        "key_strategy": "uuid_string",
                        "fillable": ["user_id", "tenant_id", "first_name", "last_name", "slug", "status", "payout_code", "secret_note", "prefs_payload", "avatar"],
                        "with": ["user"],
                        "appends": ["full_name"],
                        "relationships": {"belongsTo": [{"name": "user", "model": "User", "foreign_key": "user_id", "owner_key": "id"}]},
                        "casts": {"secret_note": "encrypted", "prefs_payload": "encrypted:array"},
                    },
                },
                "request_rules": {
                    "app/Http/Requests/StoreProfileRequest.php": {
                        "slug": "required|string|unique:profiles,slug,NULL,profile_uuid,status,active",
                        "status": "required|string",
                        "payout_code": "required_if:status,paid,shipped|exclude_if:status,archived|exclude_unless:status,paid",
                        "avatar": "sometimes|file|min:12|max:2048",
                    },
                    "app/Http/Requests/UpdateProfileRequest.php": {
                        "slug": "sometimes|string|unique:profiles,slug,1,profile_uuid,status,active",
                        "status": "sometimes|string",
                        "payout_code": "required_if:status,paid,shipped",
                        "avatar": "sometimes|image|min:4|max:1024",
                    },
                },
                "policies": [],
                "routes": [
                    {"method": "GET", "uri": "api/profiles", "controller": "ProfileController@index", "middleware": ["auth:sanctum"]},
                    {"method": "POST", "uri": "api/profiles", "controller": "ProfileController@store", "middleware": ["auth:sanctum"]},
                    {"method": "PATCH", "uri": "api/profiles/{profile_uuid}", "controller": "ProfileController@update", "middleware": ["auth:sanctum"]},
                    {"method": "GET", "methods": ["GET"], "uri": "dashboard", "controller": "Inertia", "inertia_component": "Dashboard", "middleware": ["web", "auth"]},
                    {"method": "POST", "methods": ["POST"], "uri": "dashboard/actions", "controller": "Inertia", "inertia_component": "DashboardActions", "middleware": ["web", "auth"]},
                    {"method": "GET|POST", "methods": ["GET", "POST"], "uri": "preview", "controller": "View", "view": "preview.page", "middleware": ["web"]},
                ],
                "webhooks": {"inbound_routes": []},
                "broadcast_channels": [],
                "config_policies": {"auth_config": {"default_guard": "web", "guards": {"web": {"driver": "session", "provider": "users"}}, "providers": {"users": {"table": "users", "model": "App\\Models\\User"}}}},
                "data_compatibility": {"auth_tokens": {"sanctum_detected": True}},
            }
            (audit_dir / "inventory.json").write_text(json.dumps(inv, indent=2), encoding="utf-8")
            (audit_dir / "database.json").write_text(
                json.dumps({"default_driver": "pgsql", "effective_schema": {"tables": inv["schema_details"]["schema"]}}, indent=2),
                encoding="utf-8",
            )

            go_dir = ws / "go-target"
            (go_dir / "routes").mkdir(parents=True)
            (go_dir / "handlers").mkdir(parents=True)
            (go_dir / "database" / "migrations").mkdir(parents=True)
            (go_dir / "database" / "migrations" / "migrations.go").write_text("package migrations\n", encoding="utf-8")
            (go_dir / "go.mod").write_text("module example.com/m127\n\ngo 1.25\n", encoding="utf-8")
            scaffold_mod.generate_from_audit(audit_dir, go_dir, "go", allow_overwrite=True)

            go_prof = (go_dir / "handlers" / "profiles" / "profiles.go").read_text(encoding="utf-8")
            self.assertIn("helpers.EncryptLaravelString", go_prof)
            self.assertIn('out["user"]', go_prof)
            self.assertIn('out["full_name"]', go_prof)
            self.assertIn("toResourceMap(r, item)", go_prof)
            self.assertIn('castType := "TEXT"', go_prof)
            self.assertIn('SELECT CAST(tenant_id AS %s)', go_prof)
            self.assertNotIn("CAST(tenant_id AS CHAR)", go_prof)
            self.assertIn('"<>"', go_prof)

            go_web = (go_dir / "routes" / "laravel_migrate_web_generated.go").read_text(encoding="utf-8")
            self.assertIn("middleware.ResolveAuthActor(r)", go_web)
            self.assertIn("public/build/manifest.json", go_web)
            self.assertIn("&#39;", go_web)
            self.assertIn('.Post("/dashboard/actions"', go_web)
            self.assertIn('.Match([]string{"GET", "POST"}, "/preview"', go_web)

            rs_dir = ws / "rust-target"
            (rs_dir / "src" / "models").mkdir(parents=True)
            (rs_dir / "src" / "http" / "handlers").mkdir(parents=True)
            (rs_dir / "src" / "routes").mkdir(parents=True)
            (rs_dir / "database" / "migrations").mkdir(parents=True)
            (rs_dir / "Cargo.toml").write_text('[package]\nname = "m127_rust"\nversion = "0.1.0"\n', encoding="utf-8")
            (rs_dir / "src" / "app.rs").write_text(
                "pub fn configure() -> ApplicationBuilder {\n    Application::configure()\n        .with_routing(routes::register)\n}\n",
                encoding="utf-8",
            )
            scaffold_mod.generate_from_audit(audit_dir, rs_dir, "rust", allow_overwrite=True)

            rs_prof = (rs_dir / "src" / "http" / "handlers" / "profiles.rs").read_text(encoding="utf-8")
            self.assertIn("encrypt_laravel_payload", rs_prof)
            self.assertIn("form.secret_note.present()", rs_prof)
            self.assertNotIn(".as_ref()", rs_prof)
            self.assertIn('out.insert("user".to_string()', rs_prof)
            self.assertIn('out.insert("full_name".to_string()', rs_prof)
            self.assertIn('required_if(status, "paid"), required_if(status, "shipped")', rs_prof)
            self.assertIn('prohibited_if(status, "archived")', rs_prof)
            self.assertIn('prohibited_unless(status, "paid")', rs_prof)
            self.assertIn("min_kilobytes(12), max_kilobytes(2048)", rs_prof)
            self.assertIn('unique("profiles", "slug", ignore = route::<Profile>("profile_uuid"), filter = col("status").eq("active"))', rs_prof)

            rs_web = (rs_dir / "src" / "routes" / "web.rs").read_text(encoding="utf-8")
            self.assertIn("verify_sanctum_user_id", rs_web)
            self.assertIn("public/build/manifest.json", rs_web)
            self.assertIn("&#39;", rs_web)
            self.assertIn('route.post("/dashboard/actions"', rs_web)
            self.assertIn('route.on(&[Method::GET, Method::POST], "/preview"', rs_web)

    def test_go_command_deduplication_and_rust_storage_scanner_pass(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            audit_dir = ws / ".laravel-migrate" / "audit"
            audit_dir.mkdir(parents=True)
            inv = {
                "command_details": [
                    {"name": "inspire", "file": "app/Console/Commands/Inspire.php", "description": "Display quote"},
                    {"name": "reports:sync", "file": "app/Console/Commands/ReportsSync.php", "description": "Sync reports"},
                ],
                "schema_details": {"schema": []},
                "routes": [{"method": "GET", "uri": "api/health", "controller": "HealthController@index"}],
                "storage_disks": ["public"],
                "model_details": {},
                "webhooks": {"inbound_routes": []},
            }
            (audit_dir / "inventory.json").write_text(json.dumps(inv), encoding="utf-8")
            (audit_dir / "database.json").write_text(json.dumps({"default_driver": "pgsql", "effective_schema": {"tables": []}}), encoding="utf-8")

            go_dir = ws / "go-app"
            (go_dir / "commands").mkdir(parents=True)
            (go_dir / "routes").mkdir(parents=True)
            (go_dir / "commands" / "inspire.go").write_text("package commands\n\ntype Inspire struct{}\n", encoding="utf-8")
            (go_dir / "commands" / "commands.go").write_text("package commands\n\nvar All = []any{}\n", encoding="utf-8")
            (go_dir / "go.mod").write_text("module example.com/cmd_dedup\n\ngo 1.25\n\nrequire go.laravel.com v0.3.0\n", encoding="utf-8")
            scaffold_mod.generate_from_audit(audit_dir, go_dir, "go", allow_overwrite=True)

            gen_cmds = (go_dir / "commands" / "laravel_migrate_generated_commands.go").read_text(encoding="utf-8")
            self.assertNotIn("type Inspire struct{}", gen_cmds)
            self.assertIn("type ReportsSync struct{}", gen_cmds)
            go_web = (go_dir / "routes" / "laravel_migrate_web_generated.go").read_text(encoding="utf-8")
            self.assertNotIn('"/storage/{path...}"', go_web)
            self.assertIn('"/storage/download/{path...}"', go_web)
            self.assertIn('"/storage/presign/{path...}"', go_web)

            rs_dir = ws / "rs-app"
            (rs_dir / "src" / "http" / "handlers").mkdir(parents=True)
            (rs_dir / "src" / "routes").mkdir(parents=True)
            (rs_dir / "src" / "console").mkdir(parents=True)
            (rs_dir / "src" / "console" / "inspire.rs").write_text(
                'use laravel::console::command;\n#[command("inspire")]\npub async fn inspire() -> laravel::Result<()> { Ok(()) }\n',
                encoding="utf-8",
            )
            (rs_dir / "src" / "console" / "mod.rs").write_text("pub mod inspire;\n", encoding="utf-8")
            (rs_dir / "Cargo.toml").write_text('[package]\nname = "cmd_dedup"\nversion = "0.1.0"\n', encoding="utf-8")
            scaffold_mod.generate_from_audit(audit_dir, rs_dir, "rust", allow_overwrite=True)
            rs_cmds = (rs_dir / "src" / "console" / "generated.rs").read_text(encoding="utf-8")
            self.assertNotIn("pub async fn inspire()", rs_cmds)
            self.assertIn("pub async fn reports_sync()", rs_cmds)
            storage_rs = (rs_dir / "src" / "http" / "handlers" / "storage_compat.rs").read_text(encoding="utf-8")
            self.assertIn("const HEX: &[u8; 16]", storage_rs)
            sec_res = sec_mod.scan_target(rs_dir, "rust")
            self.assertEqual(sec_res["status"], "verified", sec_res)


if __name__ == "__main__":
    unittest.main()
