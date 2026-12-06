"""Offline Verification for M74-M78 Practical Legacy Laravel PHP -> Go & Rust Parity."""

from __future__ import annotations

import http.server
import importlib.util
import json
import socketserver
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from typing import Any


REPO_ROOT = Path(__file__).resolve().parent.parent


def _load(name: str, rel: str):
    spec = importlib.util.spec_from_file_location(name, REPO_ROOT / rel)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


audit_mod = _load("m74_audit", "engine/source-analysis/audit_laravel.py")
pkg_mod = _load("m74_pkg", "engine/source-analysis/package_advisor.py")
db_mod = _load("m75_db", "engine/database-comparator/compare_database.py")
scaffold_mod = _load("m76_scaffold", "engine/target-adapters/scaffold_target.py")
capture_mod = _load("m77_capture", "engine/behaviour-capture/capture.py")
runner_mod = _load("m77_runner", "engine/differential-runner/runner.py")
state_mod = _load("m78_state", "engine/checkpoint-manager/state_manager.py")
report_mod = _load("m78_report", "engine/reporting/parity_report.py")


def _write_rich_legacy_app(php_dir: Path) -> None:
    for d in (
        "app/Models",
        "app/Http/Controllers",
        "app/Http/Requests",
        "app/Policies",
        "app/Console/Commands",
        "app/Jobs",
        "database/schema",
        "database/migrations",
        "resources/views",
        "routes",
    ):
        (php_dir / d).mkdir(parents=True, exist_ok=True)

    (php_dir / "composer.json").write_text(
        json.dumps(
            {
                "name": "acme/legacy-commerce",
                "require": {
                    "php": "^8.1",
                    "laravel/framework": "^10.0",
                    "laravel/sanctum": "^3.2",
                    "laravel/passport": "^11.0",
                    "spatie/laravel-medialibrary": "^10.0",
                    "maatwebsite/excel": "^3.1",
                },
            },
            indent=2,
        ),
        encoding="utf-8",
    )

    (php_dir / "app" / "Http" / "Kernel.php").write_text(
        """<?php
namespace App\\Http;
class Kernel {
    protected $middlewareAliases = [
        'auth' => \\App\\Http\\Middleware\\Authenticate::class,
        'tenant' => \\App\\Http\\Middleware\\ResolveTenant::class,
    ];
}
""",
        encoding="utf-8",
    )

    (php_dir / "database" / "schema" / "pgsql-schema.sql").write_text(
        """
CREATE TABLE public.users (
    id bigint NOT NULL,
    name character varying(255) NOT NULL,
    email character varying(255) NOT NULL,
    password character varying(255) NOT NULL,
    created_at timestamp(0) without time zone,
    updated_at timestamp(0) without time zone
);
ALTER TABLE ONLY public.users ADD CONSTRAINT users_pkey PRIMARY KEY (id);
ALTER TABLE ONLY public.users ADD CONSTRAINT users_email_unique UNIQUE (email);

CREATE TABLE public.tenants (
    id bigint NOT NULL,
    slug character varying(80) NOT NULL
);
ALTER TABLE ONLY public.tenants ADD CONSTRAINT tenants_pkey PRIMARY KEY (id);

CREATE TABLE public.tenant_memberships (
    tenant_id bigint NOT NULL,
    user_id bigint NOT NULL,
    PRIMARY KEY (tenant_id, user_id),
    FOREIGN KEY (tenant_id, user_id) REFERENCES public.tenants (id, id) ON DELETE CASCADE
);
""",
        encoding="utf-8",
    )

    (php_dir / "database" / "migrations" / "2024_03_01_000001_create_invoices_table.php").write_text(
        """<?php
use App\\Models\\User;
use Illuminate\\Database\\Migrations\\Migration;
use Illuminate\\Database\\Schema\\Blueprint;
use Illuminate\\Support\\Facades\\DB;
use Illuminate\\Support\\Facades\\Schema;

return new class extends Migration {
    public function up(): void {
        Schema::connection('pgsql')->create('invoices', function (Blueprint $table) {
            $table->bigIncrements('id');
            $table->string('tenant_id', 64)->default('default');
            $table->foreignIdFor(User::class)->constrained();
            $table->string('slug', 80)->unique();
            $table->string('secret_token', 255)->nullable();
            $table->tinyInteger('is_paid')->default(0);
            $table->ipAddress('client_ip')->nullable();
            $table->string('legacy_code', 32)->index('invoices_legacy_code_idx');
            $table->timestamps();
            $table->softDeletes();
        });
        DB::statement("SELECT 'semicolon;inside_quote'");
    }
};
""",
        encoding="utf-8",
    )

    (php_dir / "database" / "migrations" / "2024_06_15_000002_drop_legacy_code_index.php").write_text(
        """<?php
use Illuminate\\Database\\Migrations\\Migration;
use Illuminate\\Database\\Schema\\Blueprint;
use Illuminate\\Support\\Facades\\Schema;

return new class extends Migration {
    public function up(): void {
        Schema::table('invoices', function (Blueprint $table) {
            $table->dropIndex('invoices_legacy_code_idx');
            $table->dropColumn('legacy_code');
        });
    }
};
""",
        encoding="utf-8",
    )

    (php_dir / "app" / "Models" / "Invoice.php").write_text(
        """<?php
namespace App\\Models;
use Illuminate\\Database\\Eloquent\\Model;
use Illuminate\\Database\\Eloquent\\SoftDeletes;
use Illuminate\\Support\\Facades\\URL;

class Invoice extends Model {
    use SoftDeletes;
    protected $perPage = 25;
    protected $fillable = ['tenant_id', 'user_id', 'slug', 'secret_token', 'is_paid', 'client_ip'];
    protected $visible = ['id', 'tenant_id', 'slug', 'is_paid', 'created_at', 'updated_at'];
    protected $casts = [
        'secret_token' => 'encrypted',
        'is_paid' => 'boolean',
    ];
    public function getRouteKeyName(): string { return 'slug'; }
    public function scopePaid($q) { return $q->where('is_paid', true); }
    public function user() { return $this->belongsTo(User::class); }
    public function signedUrl() { return URL::temporarySignedRoute('invoices.show', now()->addMinutes(5), ['id' => $this->id]); }
}
""",
        encoding="utf-8",
    )

    (php_dir / "app" / "Policies" / "InvoicePolicy.php").write_text(
        """<?php
namespace App\\Policies;
class InvoicePolicy {
    public function viewAny($user): bool { return true; }
    public function update($user, $invoice): bool { return true; }
}
""",
        encoding="utf-8",
    )

    (php_dir / "app" / "Http" / "Controllers" / "InvoiceController.php").write_text(
        """<?php
namespace App\\Http\\Controllers;
use App\\Http\\Resources\\InvoiceResource;
use App\\Models\\Invoice;
use Illuminate\\Http\\Request;

class InvoiceController extends Controller {
    public function __construct() {
        $this->middleware('auth:sanctum')->except(['healthPing']);
    }
    public function index(Request $request) {
        return InvoiceResource::collection(Invoice::query()->simplePaginate(25));
    }
    public function store(Request $request) {
        $data = $request->validate([
            'slug' => ['required', 'string', 'max:80', 'unique:invoices,slug'],
            'is_paid' => ['boolean'],
        ]);
        return response()->json(Invoice::create($data), 201);
    }
}
""",
        encoding="utf-8",
    )

    (php_dir / "app" / "Http" / "Controllers" / "StripeWebhookController.php").write_text(
        """<?php
namespace App\\Http\\Controllers;
use Illuminate\\Http\\Request;

class StripeWebhookController extends Controller {
    public function handle(Request $request) {
        hash_hmac('sha256', $request->getContent(), config('services.stripe.webhook_secret'));
        return response()->json(['ok' => true]);
    }
}
""",
        encoding="utf-8",
    )

    (php_dir / "resources" / "views" / "welcome.blade.php").write_text(
        "<html><head><title>Legacy Store</title></head><body><form method=\"POST\" action=\"/checkout\">@csrf @method('PUT')</form>@error('email')err@enderror</body></html>",
        encoding="utf-8",
    )

    (php_dir / "routes" / "web.php").write_text(
        """<?php
use Illuminate\\Support\\Facades\\Route;
Route::view('/welcome', 'welcome')->name('welcome');
Route::match(['get', 'post'], '/checkout', fn () => 'ok')->name('checkout');
""",
        encoding="utf-8",
    )

    (php_dir / "routes" / "api.php").write_text(
        """<?php
use App\\Http\\Controllers\\InvoiceController;
use App\\Http\\Controllers\\StripeWebhookController;
use Illuminate\\Support\\Facades\\Route;

Route::group(['prefix' => 'v1', 'as' => 'v1.'], function () {
    Route::apiResource('invoices', InvoiceController::class);
});
Route::post('/webhooks/stripe', [StripeWebhookController::class, 'handle']);
Route::post('/webhooks/invoices', [StripeWebhookController::class, 'handle']);
""",
        encoding="utf-8",
    )


class _ThreadingHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True


class _HtmlMockServer:
    def __init__(self, html_body: str, redirect_loc: str, inertia: bool = False) -> None:
        self.html_body = html_body
        self.redirect_loc = redirect_loc
        self.inertia = inertia
        self.httpd: _ThreadingHTTPServer | None = None
        self.thread: threading.Thread | None = None
        self.base_url = ""

    def __enter__(self) -> "_HtmlMockServer":
        parent = self

        class _H(http.server.BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:
                return

            def do_GET(self) -> None:
                path = self.path.split("?", 1)[0]
                if path == "/welcome":
                    raw = parent.html_body.encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                    return
                if path == "/redirect":
                    self.send_response(302)
                    self.send_header("Location", parent.redirect_loc)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if path == "/inertia":
                    raw = json.dumps({"component": "Dashboard", "props": {"count": 3}, "url": "/inertia"}).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    if parent.inertia:
                        self.send_header("X-Inertia", "true")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                    return
                self.send_response(404)
                self.end_headers()

        self.httpd = _ThreadingHTTPServer(("127.0.0.1", 0), _H)
        self.base_url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        if self.httpd:
            self.httpd.shutdown()
            self.httpd.server_close()
        if self.thread:
            self.thread.join(timeout=2)


class TestM74ToM78PracticalLegacyParity(unittest.TestCase):
    def test_m74_m75_legacy_audit_advisor_and_sql_dump_fixes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            php_dir = ws / "legacy-php"
            _write_rich_legacy_app(php_dir)
            audit_dir = ws / ".laravel-migrate" / "audit"
            res = audit_mod.audit_laravel_app(php_dir, audit_dir)
            inv = res["inventory"]
            db = res["database"]

            # M74: Legacy Route::group(['prefix'=>'v1']), constructor auth:sanctum, Route::match, Route::view
            routes = inv["routes"]
            inv_list = [r for r in routes if r["uri"] == "/api/v1/invoices" and r["method"].upper() == "GET"]
            self.assertEqual(len(inv_list), 1, routes)
            self.assertIn("auth:sanctum", inv_list[0]["middleware"])
            self.assertTrue(any(r["uri"] == "/welcome" and r.get("view") == "welcome" for r in routes))
            self.assertEqual(
                sorted(r["method"] for r in routes if r["uri"] == "/checkout"),
                ["get", "post"],
            )

            # M74: Kernel aliases, Blade form features, model route_key_name, per_page, scopes, relationships
            self.assertTrue(inv["config_policies"]["http_kernel_present"])
            self.assertIn("tenant", inv["config_policies"]["middleware_aliases"])
            self.assertTrue(inv["frontend_stack"]["blade_features"]["uses_csrf"])
            self.assertTrue(inv["frontend_stack"]["blade_features"]["uses_method_spoofing"])
            m_inv = inv["model_details"]["app/Models/Invoice.php"]
            self.assertEqual(m_inv["route_key_name"], "slug")
            self.assertEqual(m_inv["per_page"], 25)
            self.assertIn("Paid", m_inv["scopes"])
            self.assertIn("belongsTo", m_inv["relationships"])

            # M74: Blueprint Schema::connection, bigIncrements, foreignIdFor, ipAddress, dropIndex + dropColumn
            eff_inv = db["effective_schema"]["invoices"]
            self.assertNotIn("legacy_code", eff_inv["columns"])
            self.assertFalse(
                any(ix.get("name") == "invoices_legacy_code_idx" for ix in eff_inv["indexes"])
            )
            self.assertIn("user_id", eff_inv["columns"])
            self.assertIn("client_ip", eff_inv["columns"])
            self.assertIn("tenants", db["schema_dump_tables"])

            # M74 / M80: Capability-driven package advisor extracts capabilities without hardcoded 3P mappings
            pkg_recs = {p["package"]: p for p in res["package_recommendations"]["packages"]}
            self.assertTrue(pkg_recs["laravel/passport"]["requires_developer_decision"])
            self.assertIn("oauth2_server", pkg_recs["laravel/passport"]["required_capabilities"])
            self.assertEqual(pkg_recs["laravel/passport"]["verification_status"], "unverified")
            self.assertIn("spreadsheet_xlsx_import_export", pkg_recs["maatwebsite/excel"]["required_capabilities"])

            # M75: parse_sql_ddl_schema handles composite FKs without KeyError and ALTER TABLE UNIQUE
            parsed_pg = db_mod.parse_sql_ddl_schema((php_dir / "database" / "schema" / "pgsql-schema.sql").read_text(encoding="utf-8"), dialect="pgsql")
            self.assertEqual(len(parsed_pg["tenant_memberships"]["foreign_keys"]), 1)
            self.assertTrue(any(ix["unique"] and ix["columns"] == ["email"] for ix in parsed_pg["users"]["indexes"]))

            parsed_my = db_mod.parse_sql_ddl_schema(
                "/*!40101 SET NAMES utf8mb4 */;\nCREATE TABLE `items` (`id` bigint NOT NULL, `code` varchar(191) NOT NULL, PRIMARY KEY (`id`), KEY `idx_code` (`code`(64)));",
                dialect="mysql",
            )
            self.assertEqual(parsed_my["items"]["indexes"][0]["columns"], ["code"])

    def test_m75_m76_codegen_ordering_tenant_sanctum_prefix_routekey_and_helpers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            php_dir = ws / "legacy-php"
            _write_rich_legacy_app(php_dir)
            audit_dir = ws / ".laravel-migrate" / "audit"
            audit_mod.audit_laravel_app(php_dir, audit_dir)

            go_dir = ws / "legacy-go"
            (go_dir / "bootstrap").mkdir(parents=True)
            (go_dir / "go.mod").write_text("module legacyapp\n\ngo 1.25\n\nrequire go.laravel.com v0.2.0\n", encoding="utf-8")

            rust_dir = ws / "legacy-rust"
            (rust_dir / "src" / "http" / "handlers").mkdir(parents=True)
            (rust_dir / "src" / "http" / "middleware").mkdir(parents=True)
            (rust_dir / "src" / "models").mkdir(parents=True)
            (rust_dir / "src" / "routes").mkdir(parents=True)
            (rust_dir / "src" / "lib.rs").write_text("pub mod http;\npub mod models;\npub mod routes;\n", encoding="utf-8")
            (rust_dir / "Cargo.toml").write_text('[package]\nname = "legacy_rust"\nversion = "0.1.0"\n\n[dependencies]\nlaravel-rust = "0.2"\n', encoding="utf-8")

            go_res = scaffold_mod.generate_from_audit(audit_dir, go_dir, "go", allow_overwrite=True)
            rs_res = scaffold_mod.generate_from_audit(audit_dir, rust_dir, "rust", allow_overwrite=True)

            # M75: Squashed dump table `tenants` precedes incremental `2024_03_01_000001_create_invoices_table`
            go_migs = sorted(p.name for p in (go_dir / "database" / "migrations").glob("*_create_*_table.go"))
            rs_migs = sorted(p.name for p in (rust_dir / "database" / "migrations").glob("*_create_*_table.rs"))
            self.assertLess(
                next(i for i, n in enumerate(go_migs) if "tenants" in n),
                next(i for i, n in enumerate(go_migs) if "invoices" in n),
                go_migs,
            )
            self.assertLess(
                next(i for i, n in enumerate(rs_migs) if "tenants" in n),
                next(i for i, n in enumerate(rs_migs) if "invoices" in n),
                rs_migs,
            )

            # M76 Go checks: sub-prefix /v1/invoices, route_key slug, $visible redaction, $casts bool, helpers/policies/webhooks
            go_handler = (go_dir / "handlers" / "invoices" / "invoices.go").read_text(encoding="utf-8")
            go_model = (go_dir / "models" / "invoice.go").read_text(encoding="utf-8")
            go_routes = (go_dir / "routes" / "laravel_migrate_generated.go").read_text(encoding="utf-8")
            self.assertIn('FromRouteBy(r, "id", "slug")', go_handler)
            self.assertIn("SimplePaginate", go_handler)
            self.assertIn('map[string]any{"data": items}', go_handler)
            self.assertRegex(go_model, r'SecretToken\s+\*string\s+`json:"-"`')
            self.assertRegex(go_model, r"IsPaid\s+bool")
            self.assertIn('"/v1/invoices"', go_routes)
            self.assertNotIn('"/webhooks/invoices/{id}"', go_routes)
            self.assertIn('webhooks.HandleInbound', go_routes)
            self.assertTrue((go_dir / "helpers" / "crypto_compat.go").is_file())
            self.assertTrue((go_dir / "policies" / "laravel_migrate_generated_policies.go").is_file())
            self.assertTrue((go_dir / "handlers" / "webhooks" / "webhooks.go").is_file())

            # M76 Rust checks: tenant isolation in update(), Sanctum abilities & deleted user check, per_page, helpers
            rs_handler = (rust_dir / "src" / "http" / "handlers" / "invoices.rs").read_text(encoding="utf-8")
            rs_model = (rust_dir / "src" / "models" / "invoice.rs").read_text(encoding="utf-8")
            rs_sanctum = (rust_dir / "src" / "http" / "middleware" / "sanctum.rs").read_text(encoding="utf-8")
            rs_routes = (rust_dir / "src" / "routes" / "api.rs").read_text(encoding="utf-8")
            self.assertIn("ValidRequest<UpdateInvoice>", rs_handler)
            self.assertIn('q.filter(col("tenant_id").eq(tid.to_string()))', rs_handler.split("pub async fn update")[1])
            self.assertIn("simple_paginate(per_page)", rs_handler)
            self.assertIn('col("slug").eq(id', rs_handler)
            self.assertIn("pub is_paid: bool", rs_model)
            self.assertIn("#[serde(skip_serializing)]", rs_model)
            self.assertIn("Invalid ability provided.", rs_sanctum)
            self.assertIn("SELECT COUNT(*) FROM users WHERE id =", rs_sanctum)
            self.assertIn('"/v1/invoices"', rs_routes)
            self.assertNotIn('"/webhooks/invoices/{id}"', rs_routes)
            self.assertIn("webhooks::handle_inbound", rs_routes)
            self.assertTrue((rust_dir / "src" / "support" / "crypto_compat.rs").is_file())
            self.assertTrue((rust_dir / "src" / "policies" / "generated.rs").is_file())
            self.assertTrue((rust_dir / "src" / "http" / "handlers" / "webhooks.rs").is_file())
            self.assertIn("webhooks.Handle", [m["target_handler"] for m in go_res["route_mappings"]])
            self.assertIn("webhooks.Handle", [m["target_handler"] for m in rs_res["route_mappings"]])

    def test_m77_m78_html_inertia_redirect_synth_three_way_and_dual_target_report(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            php_dir = ws / "legacy-php"
            _write_rich_legacy_app(php_dir)
            mig = ws / ".laravel-migrate"
            audit_dir = mig / "audit"
            audit_mod.audit_laravel_app(php_dir, audit_dir)

            # M77: Auto-synthesize runnable 3-way spec from audit
            spec = capture_mod.generate_three_way_spec_from_audit(audit_dir, mig / "contracts" / "three-way-spec.json")
            self.assertTrue(any(r["expected_status"] == 401 for r in spec["requests"]), spec)
            self.assertTrue(any(s["backend"] == "rust" for s in spec["handoff_steps"]), spec)

            # M77: HTML CSRF/Vite normalization + redirect origin normalization + X-Inertia check
            php_html = '<html><head><title>Store</title><script src="/build/assets/app-abc12345.js"></script></head><body><form method="POST" action="http://127.0.0.1:8001/checkout"><input type="hidden" name="_token" value="TOKEN_PHP">Pay</form></body></html>'
            go_html = '<html><head><title>Store</title><script src="/build/assets/app-xyz98765.js"></script></head><body><form method="POST" action="http://127.0.0.1:8002/checkout"><input type="hidden" name="_token" value="TOKEN_GO">Pay</form></body></html>'
            rust_html = '<html><head><title>Store</title><script src="/build/assets/app-qrs11122.js"></script></head><body><form method="POST" action="/checkout"><input type="hidden" name="_token" value="TOKEN_RUST">Pay</form></body></html>'

            with (
                _HtmlMockServer(php_html, "http://127.0.0.1:8001/login", inertia=True) as s_php,
                _HtmlMockServer(go_html, "http://127.0.0.1:8002/login", inertia=True) as s_go,
                _HtmlMockServer(rust_html, "/login", inertia=True) as s_rust,
            ):
                tw_ok = runner_mod.compare_three_way_runtimes(
                    s_php.base_url,
                    s_go.base_url,
                    s_rust.base_url,
                    requests_spec=[
                        {"name": "welcome_html", "method": "GET", "uri": "/welcome", "expected_status": 200},
                        {"name": "redirect_norm", "method": "GET", "uri": "/redirect", "expected_status": 302},
                        {"name": "inertia_hdr", "method": "GET", "uri": "/inertia", "headers": {"X-Inertia": "true"}, "expected_status": 200},
                    ],
                    output_path=mig / "verification" / "three-way-parity.json",
                )
                self.assertEqual(tw_ok["overall_status"], "verified", tw_ok)

            # Missing X-Inertia header must fail
            with (
                _HtmlMockServer(php_html, "/login", inertia=True) as s_php,
                _HtmlMockServer(go_html, "/login", inertia=True) as s_go,
                _HtmlMockServer(rust_html, "/login", inertia=False) as s_rust_bad,
            ):
                tw_bad = runner_mod.compare_three_way_runtimes(
                    s_php.base_url,
                    s_go.base_url,
                    s_rust_bad.base_url,
                    requests_spec=[{"name": "inertia_hdr", "method": "GET", "uri": "/inertia", "headers": {"X-Inertia": "true"}}],
                )
                self.assertEqual(tw_bad["overall_status"], "failed", tw_bad)

            # M78: Dual-target summary in parity_report.py when both Go and Rust targets are configured
            go_dir = ws / "legacy-go"
            rust_dir = ws / "legacy-rust"
            (go_dir / "bootstrap").mkdir(parents=True)
            (rust_dir / "src").mkdir(parents=True)
            state_mod.init_workspace(ws, source_path=php_dir, go_target=go_dir, rust_target=rust_dir, active_target="go")
            (mig / "plans" / "go").mkdir(parents=True, exist_ok=True)
            (mig / "plans" / "rust").mkdir(parents=True, exist_ok=True)
            (mig / "plans" / "go" / "plan.json").write_text(json.dumps({"features": []}), encoding="utf-8")
            (mig / "plans" / "rust" / "plan.json").write_text(json.dumps({"features": []}), encoding="utf-8")
            (mig / "generated" / "go").mkdir(parents=True, exist_ok=True)
            (mig / "generated" / "rust").mkdir(parents=True, exist_ok=True)
            rm = {"routes": [{"method": "GET", "uri": "/api/v1/invoices", "status": "implemented"}]}
            (mig / "generated" / "go" / "route-mapping.json").write_text(json.dumps(rm), encoding="utf-8")
            (mig / "generated" / "rust" / "route-mapping.json").write_text(json.dumps(rm), encoding="utf-8")

            rep = report_mod.build_parity_report(ws)
            self.assertTrue(rep["dual_target_summary"]["both_targets_configured"])
            self.assertEqual(rep["dual_target_summary"]["dual_target_status"], "verified")
            self.assertIn("Dual-Target Summary (Go & Rust)", (mig / "reports" / "parity-report.md").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
