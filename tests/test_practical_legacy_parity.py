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
sec_mod = _load("m85_sec", "engine/target-adapters/security_scan.py")
deploy_mod = _load("m89_deploy", "engine/deployment-generator/generator.py")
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


class TestPracticalLegacyParity(unittest.TestCase):
    def test_legacy_audit_advisor_and_sql_dump_fixes(self) -> None:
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

    def test_codegen_ordering_tenant_sanctum_prefix_routekey_and_helpers(self) -> None:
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
            self.assertIn("request.validate::<UpdateInvoice>()", rs_handler)
            self.assertIn('q.filter(col("tenant_id").eq(tenant_val.clone()))', rs_handler.split("pub async fn update")[1])
            self.assertIn("verify_tenant(&request)", rs_handler.split("pub async fn update")[1])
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

    def test_html_inertia_redirect_synth_three_way_and_dual_target_report(self) -> None:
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
            inv_doc_dual = json.loads((mig / "audit" / "inventory.json").read_text(encoding="utf-8"))
            rm = {
                "routes": [
                    {"method": str(ar.get("method") or "GET").upper(), "uri": "/" + str(ar.get("uri") or "/").strip("/"), "status": "implemented"}
                    for ar in (inv_doc_dual.get("routes") or [])
                    if isinstance(ar, dict)
                ]
            }
            (mig / "generated" / "go" / "route-mapping.json").write_text(json.dumps(rm), encoding="utf-8")
            (mig / "generated" / "rust" / "route-mapping.json").write_text(json.dumps(rm), encoding="utf-8")

            # Unapproved / unverified dual target must NOT claim verified
            rep_partial = report_mod.build_parity_report(ws)
            self.assertTrue(rep_partial["dual_target_summary"]["both_targets_configured"])
            self.assertEqual(rep_partial["dual_target_summary"]["dual_target_status"], "partially_verified")

            # Approve both plans and record scoped native-gates, security-scan, db parity, rehearsals, and partial-feature check
            state_mod.approve_plan(ws, "go")
            state_mod.approve_plan(ws, "rust")
            state_mod.update_feature(ws, "feat_a", "verified", target="go")
            state_mod.update_feature(ws, "feat_b", "unverified", target="go")
            state_mod.update_feature(ws, "feat_a", "verified", target="rust")
            for tk in ("go", "rust"):
                t_ver = mig / "verification" / tk
                t_ver.mkdir(parents=True, exist_ok=True)
                (t_ver / "native-gates.json").write_text(json.dumps({"overall_status": "passed"}), encoding="utf-8")
                (t_ver / "security-scan.json").write_text(json.dumps({"status": "verified", "passed": True}), encoding="utf-8")
                (t_ver / "database-parity.json").write_text(json.dumps({"parity": True, "compatible": True, "status": "verified"}), encoding="utf-8")
                (t_ver / "rollback-rehearsal.json").write_text(json.dumps({"status": "verified", "rollback_tested": True}), encoding="utf-8")
                (t_ver / "cutover-rehearsal.json").write_text(json.dumps({"status": "verified", "cutover_ready": True}), encoding="utf-8")
                (t_ver / "latency-query-gates.json").write_text(json.dumps({"passed": True, "status": "verified"}), encoding="utf-8")
                sc_bounds = {
                    str(b.get("boundary_id")): {"verification_status": "verified"}
                    for b in (inv_doc_dual.get("state_compatibility") or [])
                    if isinstance(b, dict) and b.get("boundary_id")
                }
                (t_ver / "state-compatibility.json").write_text(json.dumps({"boundaries": sc_bounds}), encoding="utf-8")

            # 1 of 2 features unverified in Go must keep dual_target_status partially_verified
            rep_half = report_mod.build_parity_report(ws)
            self.assertNotEqual(rep_half["dual_target_summary"]["dual_target_status"], "verified")

            state_mod.update_feature(ws, "feat_b", "verified", target="go")
            rep = report_mod.build_parity_report(ws)
            self.assertTrue(rep["dual_target_summary"]["both_targets_configured"])
            self.assertEqual(rep["dual_target_summary"]["dual_target_status"], "verified", rep["dual_target_summary"])
            self.assertIn("Dual-Target Summary (Go & Rust)", (mig / "reports" / "parity-report.md").read_text(encoding="utf-8"))

    def test_m82_to_m85_redirects_cors_filters_restore_auth_csrf_and_iso8601_parity(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            php_dir = ws / "legacy-php"
            _write_rich_legacy_app(php_dir)
            (php_dir / "config").mkdir(parents=True, exist_ok=True)
            (php_dir / "config" / "cors.php").write_text(
                """<?php
return [
    'paths' => ['api/*', 'sanctum/csrf-cookie'],
    'allowed_methods' => ['*'],
    'allowed_origins' => ['https://app.example.com'],
    'allowed_headers' => ['*'],
    'exposed_headers' => ['X-Request-Id'],
    'supports_credentials' => true,
];
""",
                encoding="utf-8",
            )
            (php_dir / "app" / "Http" / "Requests" / "StoreInvoiceRequest.php").write_text(
                """<?php
namespace App\\Http\\Requests;
class StoreInvoiceRequest {
    public function authorize(): bool { return true; }
    protected function prepareForValidation(): void {}
    public function rules(): array { return ['slug' => ['required', 'string', 'unique:invoices,slug']]; }
    public function messages(): array { return ['slug.unique' => 'Invoice slug must be unique.']; }
    public function attributes(): array { return ['slug' => 'invoice code']; }
}
""",
                encoding="utf-8",
            )
            (php_dir / "app" / "Http" / "Controllers" / "InvoiceController.php").write_text(
                """<?php
namespace App\\Http\\Controllers;
use App\\Http\\Requests\\StoreInvoiceRequest;
use App\\Http\\Resources\\InvoiceResource;
use App\\Models\\Invoice;
use Illuminate\\Http\\Request;

class InvoiceController extends Controller {
    public function __construct() {
        $this->middleware('auth:sanctum')->except(['healthPing']);
    }
    public function index(Request $request) {
        $q = Invoice::query()->with(['user']);
        if ($request->filled('is_paid')) { $q->where('is_paid', $request->boolean('is_paid')); }
        return InvoiceResource::collection($q->orderBy('id')->simplePaginate(25));
    }
    public function store(StoreInvoiceRequest $request) {
        return response()->json(Invoice::create($request->validated()), 201);
    }
    public function restore($id) {
        $item = Invoice::withTrashed()->findOrFail($id);
        $item->restore();
        return response()->json($item);
    }
    public function cancel(Request $request, $id) {
        return response()->json(['cancelled' => $id]);
    }
}
""",
                encoding="utf-8",
            )
            (php_dir / "routes" / "web.php").write_text(
                """<?php
use Illuminate\\Support\\Facades\\Route;
Route::view('/welcome', 'welcome')->name('welcome');
Route::redirect('/old-home', '/welcome');
Route::permanentRedirect('/legacy-portal', '/v1/invoices');
Route::match(['get', 'post'], '/checkout', fn () => 'ok')->name('checkout');
Route::fallback(fn () => response('Not Found', 404));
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
    Route::post('invoices/{id}/cancel', [InvoiceController::class, 'cancel'])->middleware('auth:sanctum');
});
Route::post('/webhooks/invoices', [StripeWebhookController::class, 'handle']);
""",
                encoding="utf-8",
            )
            (php_dir / "database" / "migrations" / "2024_07_01_000003_add_meta_to_invoices.php").write_text(
                """<?php
use Illuminate\\Database\\Migrations\\Migration;
use Illuminate\\Database\\Schema\\Blueprint;
use Illuminate\\Support\\Facades\\Schema;
return new class extends Migration {
    public function up(): void {
        Schema::table('invoices', function (Blueprint $table) {
            $table->jsonb('metadata')->nullable();
            $table->timestampTz('published_at')->nullable();
        });
    }
};
""",
                encoding="utf-8",
            )

            mig = ws / ".laravel-migrate"
            audit_dir = mig / "audit"
            res = audit_mod.audit_laravel_app(php_dir, audit_dir)
            inv = res["inventory"]

            # M82 audit assertions
            cors_p = inv["config_policies"]["cors_policy"]
            self.assertTrue(cors_p["supports_credentials"])
            self.assertEqual(cors_p["allowed_origins"], ["https://app.example.com"])
            self.assertIn("X-Request-Id", cors_p["exposed_headers"])
            self.assertIn("app/Http/Requests/StoreInvoiceRequest.php", inv["request_metadata"])
            self.assertEqual(
                inv["request_metadata"]["app/Http/Requests/StoreInvoiceRequest.php"]["messages"].get("slug.unique"),
                "Invoice slug must be unique.",
            )
            inv_ctrl = inv["controller_actions"]["InvoiceController"]
            self.assertIn("is_paid", inv_ctrl["query_filters"])
            self.assertIn("id", inv_ctrl["allowed_sorts"])
            self.assertIn("user", inv_ctrl["eager_loads"])
            self.assertTrue(inv_ctrl["has_restore_action"])
            self.assertTrue(any(r.get("route_kind") == "redirect" and r.get("status_code") == 301 for r in inv["routes"]))
            self.assertTrue(any(r.get("route_kind") == "fallback" for r in inv["routes"]))
            self.assertIn("published_at", res["database"]["effective_schema"]["invoices"]["columns"])

            # M83 Go & Rust generation assertions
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

            scaffold_mod.generate_from_audit(audit_dir, go_dir, "go", allow_overwrite=True)
            scaffold_mod.generate_from_audit(audit_dir, rust_dir, "rust", allow_overwrite=True)

            go_api = (go_dir / "routes" / "laravel_migrate_generated.go").read_text(encoding="utf-8")
            go_inv = (go_dir / "handlers" / "invoices" / "invoices.go").read_text(encoding="utf-8")
            go_web = (go_dir / "routes" / "laravel_migrate_web_generated.go").read_text(encoding="utf-8")
            self.assertIn("https://app.example.com", go_api)
            self.assertIn('Access-Control-Allow-Credentials", "true"', go_api)
            self.assertNotIn('"Access-Control-Allow-Origin", "*"', go_api)
            self.assertIn("func Restore(", go_inv)
            self.assertIn("OrderByDesc(sortCol)", go_inv)
            self.assertIn("/v1/invoices/{id}/cancel", go_api)
            self.assertIn("custom.CustomPOSTV1InvoicesIDCancel", go_api)
            self.assertTrue((go_dir / "handlers" / "auth" / "auth.go").is_file())
            self.assertIn('WithStatus(301)', go_web)
            self.assertIn("route.Fallback", go_web)

            rs_api = (rust_dir / "src" / "routes" / "api.rs").read_text(encoding="utf-8")
            rs_inv = (rust_dir / "src" / "http" / "handlers" / "invoices.rs").read_text(encoding="utf-8")
            rs_web = (rust_dir / "src" / "routes" / "web.rs").read_text(encoding="utf-8")
            self.assertIn('unique("invoices", "slug", ignore = route::<Invoice>("id"))', rs_inv)
            self.assertIn("pub async fn restore(", rs_inv)
            self.assertIn('col("is_paid").eq(bv)', rs_inv)
            self.assertIn('access-control-allow-credentials", "true"', rs_api)
            self.assertIn("https://app.example.com", rs_api)
            self.assertNotIn('"access-control-allow-origin", "*"', rs_api)
            self.assertTrue((rust_dir / "src" / "http" / "handlers" / "auth.rs").is_file())
            self.assertIn("permanent_redirect", rs_web)
            self.assertIn("route.fallback(", rs_web)

            # M84: synth-three-way honors /api/v1/invoices, redirects, and login/logout handoff
            spec = capture_mod.generate_three_way_spec_from_audit(audit_dir)
            uris_in_handoff = [s["uri"] for s in spec["handoff_steps"]]
            self.assertIn("/api/v1/invoices", uris_in_handoff)
            self.assertIn("/api/login", uris_in_handoff)
            self.assertIn("/api/logout", uris_in_handoff)
            self.assertTrue(any(r.get("expected_status") == 301 for r in spec["requests"]))

            # M84: runner datetime_iso8601 equivalence & csrf/regex session extraction
            ev_iso_ok = runner_mod.evaluate_response(
                {
                    "expected_response": {
                        "status": 200,
                        "json_body": {"published_at": "2026-12-06T15:00:00.000000Z"},
                        "field_policies": {"published_at": {"policy": "datetime_iso8601"}},
                    },
                    "capture_mode": "live_http",
                },
                200,
                {"Content-Type": "application/json"},
                json.dumps({"published_at": "2026-12-06T15:00:00+00:00"}),
            )
            self.assertEqual(ev_iso_ok["status"], "verified", ev_iso_ok)
            ev_iso_bad = runner_mod.evaluate_response(
                {
                    "expected_response": {
                        "status": 200,
                        "json_body": {"published_at": "2026-12-06T15:00:00Z"},
                        "field_policies": {"published_at": {"policy": "datetime_iso8601"}},
                    },
                    "capture_mode": "live_http",
                },
                200,
                {"Content-Type": "application/json"},
                json.dumps({"published_at": "2026-12-06T16:00:00Z"}),
            )
            self.assertEqual(ev_iso_bad["status"], "failed", ev_iso_bad)

            with _HtmlMockServer(
                '<html><body><form method="POST" action="/checkout"><input type="hidden" name="_token" value="CSRF_SECRET_42"></form></body></html>',
                "/welcome",
            ) as s_web:
                hc = runner_mod.HttpSessionClient()
                step_get = hc.execute(s_web.base_url, {"method": "GET", "uri": "/welcome", "extract": {"csrf": "csrf:_token", "act": "regex:action=\"([^\"]+)\""}})
                self.assertEqual(step_get["status"], 200)
                self.assertEqual(hc.variables.get("csrf"), "CSRF_SECRET_42")
                self.assertEqual(hc.variables.get("act"), "/checkout")

            # M85: security_scan passes origin-safe CORS & catches wildcard CORS when supports_credentials=true
            sec_ok = sec_mod.scan_target(go_dir, "go", audit_inventory_json=audit_dir / "inventory.json")
            self.assertTrue(sec_ok["passed"], sec_ok)
            (go_dir / "routes" / "bad_cors.go").write_text(
                'package routes\nfunc bad() string { return "access-control-allow-origin", "*" }\n',
                encoding="utf-8",
            )
            sec_bad = sec_mod.scan_target(go_dir, "go", audit_inventory_json=audit_dir / "inventory.json")
            self.assertFalse(sec_bad["passed"])
            self.assertTrue(any(f["rule"] == "wildcard_cors_with_credentials" for f in sec_bad["blocking_findings"]))

    def test_m87_to_m90_legacy_models_rbac_throttle_csrf_storage_resources_and_db_sync(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            php_dir = ws / "legacy-php"
            _write_rich_legacy_app(php_dir)
            for d in ("app/Providers", "app/Http/Resources", "config"):
                (php_dir / d).mkdir(parents=True, exist_ok=True)

            # M87: Legacy Laravel 5/6/7 top-level app/Account.php with $dates & SoftDeletes
            (php_dir / "app" / "Account.php").write_text(
                "<?php\nnamespace App;\nuse Illuminate\\Database\\Eloquent\\Model;\nuse Illuminate\\Database\\Eloquent\\SoftDeletes;\n"
                "class Account extends Model {\n  use SoftDeletes;\n  protected $table = 'accounts';\n  protected $dates = ['verified_at'];\n}\n",
                encoding="utf-8",
            )
            (php_dir / "app" / "Providers" / "AppServiceProvider.php").write_text(
                "<?php\nnamespace App\\Providers;\nuse Illuminate\\Http\\Resources\\Json\\JsonResource;\nuse Illuminate\\Support\\Facades\\Gate;\nuse Illuminate\\Support\\Facades\\Schema;\nuse Illuminate\\Support\\ServiceProvider;\n"
                "class AppServiceProvider extends ServiceProvider {\n  public function boot(): void {\n    JsonResource::withoutWrapping();\n    Gate::policy(Account::class, AccountPolicy::class);\n    Schema::defaultStringLength(191);\n  }\n}\n",
                encoding="utf-8",
            )
            (php_dir / "config" / "app.php").write_text(
                "<?php\nreturn ['timezone' => 'Asia/Kolkata', 'locale' => 'fr', 'fallback_locale' => 'en'];\n",
                encoding="utf-8",
            )
            (php_dir / "config" / "cors.php").write_text(
                "<?php\nreturn ['allowed_origins' => ['https://spa.example.com'], 'supports_credentials' => true];\n",
                encoding="utf-8",
            )
            (php_dir / "config" / "sanctum.php").write_text(
                "<?php\nreturn ['stateful' => ['localhost', 'spa.example.com']];\n",
                encoding="utf-8",
            )
            (php_dir / "config" / "filesystems.php").write_text(
                "<?php\nreturn ['default' => 'public', 'disks' => ['local' => [], 'public' => ['driver' => 'local']]];\n",
                encoding="utf-8",
            )
            (php_dir / "app" / "Http" / "Resources" / "InvoiceResource.php").write_text(
                "<?php\nnamespace App\\Http\\Resources;\nuse Illuminate\\Http\\Resources\\Json\\JsonResource;\n"
                "class InvoiceResource extends JsonResource {\n  public function toArray($request): array {\n    return ['id' => $this->id, 'slug' => $this->slug, 'amount' => $this->amount];\n  }\n}\n",
                encoding="utf-8",
            )
            (php_dir / "app" / "Http" / "Controllers" / "InvoiceController.php").write_text(
                "<?php\nnamespace App\\Http\\Controllers;\nuse Illuminate\\Http\\Request;\nuse Illuminate\\Support\\Facades\\Storage;\n"
                "class InvoiceController extends Controller {\n"
                "  public function index(Request $request) { return InvoiceResource::collection(Invoice::query()->orderBy('id')->get()); }\n"
                "  public function download($id) { return Storage::disk('public')->download('invoices/' . $id . '.pdf'); }\n"
                "  public function restore($id) { return Invoice::withTrashed()->findOrFail($id); }\n"
                "}\n",
                encoding="utf-8",
            )
            (php_dir / "routes" / "api.php").write_text(
                "<?php\nuse App\\Http\\Controllers\\InvoiceController;\nuse Illuminate\\Support\\Facades\\Route;\n"
                "Route::middleware(['throttle:30,1'])->group(function () {\n"
                "  Route::apiResource('invoices', InvoiceController::class)->except(['destroy'])->middleware(['auth:sanctum', 'role:admin|manager']);\n"
                "  Route::apiResource('customers.orders', OrderController::class)->only(['index', 'show']);\n"
                "});\n",
                encoding="utf-8",
            )

            audit_dir = ws / ".laravel-migrate" / "audit"
            inv = audit_mod.audit_laravel_app(php_dir, audit_dir)["inventory"]

            # M87 checks
            self.assertIn("app/Account.php", inv["models"])
            acc_meta = inv["model_details"]["app/Account.php"]
            self.assertEqual(acc_meta["casts"].get("verified_at"), "datetime")
            self.assertTrue(acc_meta["soft_deletes"])
            cfg_pol = inv["config_policies"]
            self.assertTrue(cfg_pol["json_without_wrapping"])
            self.assertEqual(cfg_pol["app_timezone"], "Asia/Kolkata")
            self.assertEqual(cfg_pol["app_locale"], "fr")
            self.assertEqual(cfg_pol["default_string_length"], 191)
            self.assertEqual(cfg_pol["policy_mappings"].get("Account"), "AccountPolicy")
            route_pairs = [(r["method"], r["uri"]) for r in inv["routes"]]
            self.assertIn(("get", "/api/customers/{customer}/orders"), route_pairs)
            self.assertIn(("get", "/api/customers/{customer}/orders/{id}"), route_pairs)
            self.assertNotIn(("post", "/api/customers/{customer}/orders"), route_pairs)
            self.assertNotIn(("delete", "/api/invoices/{invoice}"), route_pairs)

            # M88 + M89 Go & Rust scaffold generation checks
            go_dir = ws / "legacy-go"
            rust_dir = ws / "legacy-rust"
            (go_dir / "bootstrap").mkdir(parents=True)
            (rust_dir / "src").mkdir(parents=True)
            (go_dir / "go.mod").write_text("module legacygo\n\ngo 1.24\n", encoding="utf-8")
            (rust_dir / "Cargo.toml").write_text('[package]\nname = "legacy_rust"\nversion = "0.1.0"\nedition = "2024"\n', encoding="utf-8")

            scaffold_mod.generate_from_audit(audit_dir, go_dir, "go", allow_overwrite=True)
            scaffold_mod.generate_from_audit(audit_dir, rust_dir, "rust", allow_overwrite=True)

            # M88 Go checks
            self.assertTrue((go_dir / "middleware" / "rbac.go").is_file())
            self.assertTrue((go_dir / "middleware" / "throttle.go").is_file())
            go_api = (go_dir / "routes" / "laravel_migrate_generated.go").read_text(encoding="utf-8")
            go_web = (go_dir / "routes" / "laravel_migrate_web_generated.go").read_text(encoding="utf-8")
            go_inv = (go_dir / "handlers" / "invoices" / "invoices.go").read_text(encoding="utf-8")
            self.assertIn("middleware.Throttle(30, 60)", go_api)
            self.assertIn('middleware.RequireRoleOrPermission("role:admin|manager")', go_api)
            self.assertIn("/sanctum/csrf-cookie", go_web)
            self.assertIn("/storage/{path...}", go_web)
            self.assertIn("func toResourceMap(", go_inv)
            self.assertIn("web.JSON(toResourceList(r, items))", go_inv)
            self.assertTrue((go_dir / "handlers" / "storage_compat" / "storage_compat.go").is_file())

            # M88 + M89 Rust checks
            self.assertTrue((rust_dir / "src" / "http" / "middleware" / "rbac.rs").is_file())
            self.assertTrue((rust_dir / "src" / "http" / "middleware" / "throttle.rs").is_file())
            self.assertTrue((rust_dir / "src" / "http" / "handlers" / "storage_compat.rs").is_file())
            rs_api = (rust_dir / "src" / "routes" / "api.rs").read_text(encoding="utf-8")
            rs_web = (rust_dir / "src" / "routes" / "web.rs").read_text(encoding="utf-8")
            rs_inv = (rust_dir / "src" / "http" / "handlers" / "invoices.rs").read_text(encoding="utf-8")
            self.assertIn("throttle_api", rs_api)
            self.assertIn("require_rbac_role_admin_manager", rs_api)
            self.assertIn("/sanctum/csrf-cookie", rs_web)
            self.assertIn("/storage/{*path}", rs_web)
            self.assertIn("fn to_resource_value(", rs_inv)

            # M89 Deployment env & nginx checks
            deploy_mod.generate_deployment_artifacts(
                go_dir,
                "go",
                "legacygo",
                audit_database_json=audit_dir / "database.json",
                audit_inventory_json=audit_dir / "inventory.json",
                force=True,
            )
            env_txt = (go_dir / "deployment" / "production.env.example").read_text(encoding="utf-8")
            nginx_txt = (go_dir / "deployment" / "gateway" / "nginx.conf").read_text(encoding="utf-8")
            self.assertIn("APP_TIMEZONE=Asia/Kolkata", env_txt)
            self.assertIn("TRUSTED_PROXIES=127.0.0.1,10.0.0.0/8,172.16.0.0/12,192.168.0.0/16", env_txt)
            self.assertIn("CORS_ALLOWED_ORIGINS=https://spa.example.com", env_txt)
            self.assertIn("client_max_body_size 50m;", nginx_txt)
            self.assertIn("X-Forwarded-Prefix", nginx_txt)

            # M90: HttpSessionClient doseq query encoding, 204 zero-body assertion, set_unordered policy, Postgres setval SQL
            class _EchoHandler(http.server.BaseHTTPRequestHandler):
                def do_GET(self) -> None:
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(json.dumps({"path": self.path}).encode("utf-8"))

                def log_message(self, format: str, *args: Any) -> None:
                    return

            with socketserver.ThreadingTCPServer(("127.0.0.1", 0), _EchoHandler) as srv:
                port = srv.server_address[1]
                th = threading.Thread(target=srv.serve_forever, daemon=True)
                th.start()
                try:
                    hc = runner_mod.HttpSessionClient()
                    res = hc.execute(f"http://127.0.0.1:{port}", {"method": "GET", "uri": "/search", "query": {"tag[]": ["a", "b"]}})
                    self.assertIn("tag%5B%5D=a&tag%5B%5D=b", json.loads(res["body"])["path"])
                finally:
                    srv.shutdown()

            ev_204_ok = runner_mod.evaluate_response({"expected_response": {"status": 204}, "capture_mode": "live_http"}, 204, {}, "")
            self.assertEqual(ev_204_ok["status"], "verified", ev_204_ok)
            ev_204_bad = runner_mod.evaluate_response({"expected_response": {"status": 204}, "capture_mode": "live_http"}, 204, {}, "{}")
            self.assertEqual(ev_204_bad["status"], "failed", ev_204_bad)
            self.assertTrue(any("204 No Content response must have an empty body" in m for m in ev_204_bad["mismatches"]))

            ev_set_ok = runner_mod.evaluate_response(
                {
                    "expected_response": {
                        "status": 200,
                        "json_body": {"tags": ["beta", "alpha"]},
                        "field_policies": {"tags": {"policy": "set_unordered"}},
                    },
                    "capture_mode": "live_http",
                },
                200,
                {"Content-Type": "application/json"},
                json.dumps({"tags": ["alpha", "beta"]}),
            )
            self.assertEqual(ev_set_ok["status"], "verified", ev_set_ok)

            sync_sql = db_mod.generate_postgres_sequence_sync_sql(
                {
                    "tables": {
                        "orders": {"primary_key": ["id"], "columns": {"id": {"type": "BIGINT", "auto_increment": True}}},
                        "uuids": {"primary_key": ["id"], "columns": {"id": {"type": "UUID", "auto_increment": False}}},
                    }
                }
            )
            self.assertIn("pg_get_serial_sequence('\"orders\"', 'id')", sync_sql)
            self.assertNotIn("uuids", sync_sql)

    def test_custom_sanctum_guard_without_composer_sanctum_never_duplicates_login_route(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            php_dir = ws / "php-app"
            for d in ("routes", "app/Http/Controllers", "app/Models", "database/migrations"):
                (php_dir / d).mkdir(parents=True, exist_ok=True)
            (php_dir / "composer.json").write_text(
                json.dumps({"name": "acme/custom-sanctum", "require": {"php": "^8.2", "laravel/framework": "^12.0"}}),
                encoding="utf-8",
            )
            (php_dir / "database" / "migrations" / "2026_01_01_000001_create_orders_table.php").write_text(
                "<?php\nSchema::create('orders', function (Blueprint $table) { $table->id(); $table->string('code'); $table->timestamps(); });\n",
                encoding="utf-8",
            )
            (php_dir / "routes" / "api.php").write_text(
                "<?php\nuse Illuminate\\Support\\Facades\\Route;\n"
                "Route::post('/login', fn () => response()->json(['token' => '1|abc']));\n"
                "Route::middleware('auth:sanctum')->group(function () { Route::apiResource('orders', OrderController::class); });\n",
                encoding="utf-8",
            )
            audit_dir = ws / ".laravel-migrate" / "audit"
            audit_mod.audit_laravel_app(php_dir, audit_dir)

            go_dir = ws / "go-app"
            rust_dir = ws / "rust-app"
            (go_dir / "bootstrap").mkdir(parents=True)
            (go_dir / "go.mod").write_text("module customgo\n\ngo 1.24\n", encoding="utf-8")
            (rust_dir / "src").mkdir(parents=True)
            (rust_dir / "Cargo.toml").write_text('[package]\nname = "custom_rust"\nversion = "0.1.0"\nedition = "2024"\n', encoding="utf-8")

            scaffold_mod.generate_from_audit(audit_dir, go_dir, "go", allow_overwrite=True)
            scaffold_mod.generate_from_audit(audit_dir, rust_dir, "rust", allow_overwrite=True)

            go_api = (go_dir / "routes" / "laravel_migrate_generated.go").read_text(encoding="utf-8")
            rs_api = (rust_dir / "src" / "routes" / "api.rs").read_text(encoding="utf-8")
            self.assertEqual(go_api.count('"/login"'), 1, go_api)
            self.assertNotIn("custom.CustomPostLogin", go_api)
            self.assertNotIn("handlers/custom", go_api)
            self.assertEqual(rs_api.count('"/login"'), 1, rs_api)
            self.assertNotIn("custom::custom_post_login", rs_api)
            self.assertNotIn("handlers::custom", rs_api)


if __name__ == "__main__":
    unittest.main()
