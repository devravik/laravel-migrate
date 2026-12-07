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


if __name__ == "__main__":
    unittest.main()
