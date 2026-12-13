"""Tests for static security/SOLID scanner and Hermes native plugin wrapper."""

from __future__ import annotations

import importlib.util
import json
import sqlite3
import sys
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


sec_mod = _load_module("security_scan", "engine/target-adapters/security_scan.py")
hermes_mod = _load_module("hermes_plugin", "hermes/__init__.py")


class _MockHermesContext:
    def __init__(self) -> None:
        self.registered: dict[str, tuple[dict, object]] = {}

    def register_tool(self, name: str, schema: dict, handler: object) -> None:
        self.registered[name] = (schema, handler)


class TestSecurityScannerAndHermes(unittest.TestCase):
    def test_security_scanner_flags_raw_sql_and_passes_clean_code(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            go_app = ws / "go-target"
            (go_app / "handlers").mkdir(parents=True)
            (go_app / "handlers" / "orders.go").write_text(
                'package handlers\n'
                'type OrderRepository interface { Find(id int) }\n'
                'func Bad(q string) string { return fmt.Sprintf("SELECT * FROM orders WHERE id=%s", q) }\n',
                encoding="utf-8",
            )

            res_bad = sec_mod.scan_target(go_app, "go")
            self.assertFalse(res_bad["passed"])
            self.assertEqual(res_bad["blocking_findings"][0]["rule"], "raw_sql_sprintf")
            self.assertEqual(
                res_bad["advisory_warnings"][0]["rule"],
                "speculative_repository_abstraction",
            )

            # Replace with parameterized query and no speculative repo
            (go_app / "handlers" / "orders.go").write_text(
                'package handlers\n'
                'func Good() string { return "SELECT * FROM orders WHERE id = $1" }\n',
                encoding="utf-8",
            )
            out_file = ws / "security.json"
            rc = sec_mod.main(["--target", str(go_app), "--kind", "go", "--output", str(out_file)])
            self.assertEqual(rc, 0)
            self.assertTrue(json.loads(out_file.read_text(encoding="utf-8"))["passed"])

    def test_security_scanner_rust_format_and_hardcoded_secret(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rust_app = Path(tmp) / "rust-target"
            (rust_app / "src").mkdir(parents=True)
            (rust_app / "src" / "orders.rs").write_text(
                'const JWT_SECRET: &str = "super_secret_prod_value";\n'
                'fn bad(id: i64) { let _ = sqlx::query(&format!("SELECT * FROM orders WHERE id={}", id)); }\n',
                encoding="utf-8",
            )
            res = sec_mod.scan_target(rust_app, "rust")
            self.assertFalse(res["passed"])
            rules = {f["rule"] for f in res["blocking_findings"]}
            self.assertIn("raw_sql_rust_format", rules)
            self.assertIn("hardcoded_secret", rules)

    def test_security_scanner_detects_non_constant_time_webhook_signature(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            go_app = Path(tmp) / "go-wh"
            (go_app / "handlers" / "webhooks").mkdir(parents=True)
            (go_app / "handlers" / "webhooks" / "stripe.go").write_text(
                "package webhooks\nfunc Handle(sig, expected string) bool { return sig == expected }\n",
                encoding="utf-8",
            )
            bad = sec_mod.scan_target(go_app, "go")
            self.assertFalse(bad["passed"])
            self.assertEqual(bad["blocking_findings"][0]["rule"], "non_constant_time_webhook_sig")

            (go_app / "handlers" / "webhooks" / "stripe.go").write_text(
                'package webhooks\nimport "crypto/hmac"\nfunc Handle(sig, expected []byte) bool { return hmac.Equal(sig, expected) }\n',
                encoding="utf-8",
            )
            good = sec_mod.scan_target(go_app, "go")
            self.assertTrue(good["passed"])
            self.assertEqual(good["advisory_warnings"], [])

    def test_hermes_plugin_wrapper_registers_and_runs_tools(self) -> None:
        yaml_path = REPO_ROOT / "hermes" / "plugin.yaml"
        self.assertTrue(yaml_path.is_file())
        ctx = _MockHermesContext()
        hermes_mod.register(ctx)
        self.assertIn("laravel_migrate_discover", ctx.registered)
        self.assertIn("laravel_migrate_audit", ctx.registered)

        # Verify plugin.yaml provides_tools matches all registered tools cleanly
        yaml_lines = yaml_path.read_text(encoding="utf-8").splitlines()
        provided = [
            ln.strip()[2:].strip()
            for ln in yaml_lines
            if ln.strip().startswith("- ")
        ]
        self.assertEqual(set(provided), set(ctx.registered.keys()))
        self.assertEqual(len(provided), len(ctx.registered))

        with tempfile.TemporaryDirectory() as tmp:
            php_app = Path(tmp) / "demo"
            php_app.mkdir()
            (php_app / "composer.json").write_text(
                json.dumps({"require": {"laravel/framework": "^12.0"}}), encoding="utf-8"
            )
            disc = json.loads(hermes_mod.laravel_migrate_discover(tmp))
            self.assertEqual(len(disc["php_sources"]), 1)
            aud = json.loads(hermes_mod.laravel_migrate_audit(str(php_app)))
            self.assertEqual(aud["composer_packages"], 1)

    def test_hermes_verify_target_and_extended_tool_wrappers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            php_app = ws / "app-php"
            go_app = ws / "app-go"
            (php_app / "routes").mkdir(parents=True)
            (php_app / "database" / "migrations").mkdir(parents=True)
            (go_app / "handlers").mkdir(parents=True)
            (go_app / "database" / "migrations").mkdir(parents=True)

            (php_app / "composer.json").write_text(
                json.dumps({"require": {"laravel/framework": "^12.0"}}), encoding="utf-8"
            )
            (php_app / "routes" / "api.php").write_text(
                "<?php\nuse Illuminate\\Support\\Facades\\Route;\nRoute::get('/orders', [OrderController::class, 'index']);\n",
                encoding="utf-8",
            )
            (go_app / "go.mod").write_text("module demo\n\ngo 1.25\n", encoding="utf-8")
            (go_app / "handlers" / "orders.go").write_text(
                'package handlers\n'
                'func Health() string { return "/up" }\n'
                'func ListOrders() string { return "SELECT * FROM orders" }\n',
                encoding="utf-8",
            )

            audit_dir = ws / ".laravel-migrate" / "audit"
            hermes_mod.laravel_migrate_audit(str(php_app), str(audit_dir))
            inv_path = audit_dir / "inventory.json"
            inv = json.loads(inv_path.read_text(encoding="utf-8"))
            inv["tenancy_and_databases"] = {
                "multi_tenancy": {"detected": True, "tenant_scoped_tables": ["orders"]}
            }
            inv_path.write_text(json.dumps(inv, indent=2), encoding="utf-8")

            # Verify target runs scan_target (not missing scan_target_security) and forwards audit inventory + workspace
            verify_res = json.loads(
                hermes_mod.laravel_migrate_verify_target(
                    str(go_app), "go", workspace=str(ws), audit_inventory_json=str(inv_path)
                )
            )
            self.assertIn("security_scan", verify_res)
            self.assertTrue(verify_res["security_scan"]["passed"])
            self.assertEqual(
                verify_res["security_scan"]["advisory_warnings"][0]["rule"],
                "tenant_scope_missing",
            )

            # Inspect target & package advisor wrappers
            insp = json.loads(hermes_mod.laravel_migrate_inspect_target(str(go_app), "go", workspace=str(ws)))
            self.assertTrue(insp["exists"])
            adv = json.loads(
                hermes_mod.laravel_migrate_package_advisor(
                    str(audit_dir / "packages.json"),
                    source=str(php_app),
                    emit_discovery_briefs=True,
                )
            )
            self.assertIn("briefs", adv)

            # State lifecycle actions
            hermes_mod.laravel_migrate_state(
                str(ws), "init", json.dumps({"source": str(php_app), "active_target": "go"})
            )
            hermes_mod.laravel_migrate_state(
                str(ws), "set-target", json.dumps({"kind": "go", "path": str(go_app), "version": "0.2.0"})
            )
            hermes_mod.laravel_migrate_state(
                str(ws), "update-milestone", json.dumps({"milestone": "audit", "status": "completed"})
            )
            hermes_mod.laravel_migrate_state(
                str(ws),
                "record-framework-evidence",
                json.dumps(
                    {
                        "feature": "orders",
                        "framework": "laravel-go",
                        "framework_version": "0.2.0",
                        "instructions": ["AGENTS.md"],
                        "reviewed": True,
                        "target": "go",
                    }
                ),
            )
            hermes_mod.laravel_migrate_state(
                str(ws), "begin-feature", json.dumps({"feature": "orders", "step": "implement", "target": "go"})
            )
            hermes_mod.laravel_migrate_state(
                str(ws),
                "complete-feature",
                json.dumps({"feature": "orders", "step": "implement", "status": "implemented", "target": "go"}),
            )
            fp_res = json.loads(
                hermes_mod.laravel_migrate_state(str(ws), "record-target-fingerprint", json.dumps({"kind": "go"}))
            )
            self.assertEqual(fp_res["target_kind"], "go")
            drift_res = json.loads(
                hermes_mod.laravel_migrate_state(str(ws), "check-target-drift", json.dumps({"kind": "go"}))
            )
            self.assertFalse(drift_res["has_drift"])
            scope_res = json.loads(
                hermes_mod.laravel_migrate_state(
                    str(ws),
                    "propose-scope-change",
                    json.dumps(
                        {
                            "kind": "new_feature",
                            "item": "orders.export",
                            "reason": "Needed by user",
                            "confirm": True,
                            "target": "go",
                        }
                    ),
                )
            )
            self.assertEqual(scope_res["scope_changes"][0]["status"], "confirmed")
            lock_res = json.loads(hermes_mod.laravel_migrate_state(str(ws), "lock-status", "{}"))
            self.assertFalse(lock_res["locked"])

            # Capture + 3-way spec + replay wrappers
            contracts_dir = ws / ".laravel-migrate" / "contracts"
            cap_res = json.loads(
                hermes_mod.laravel_migrate_capture(
                    mode="from-audit",
                    audit_dir=str(audit_dir),
                    source=str(php_app),
                    output=str(contracts_dir),
                )
            )
            self.assertGreaterEqual(len(cap_res), 1)
            three_way_out = contracts_dir / "three-way-spec.json"
            hermes_mod.laravel_migrate_capture(
                mode="synth-three-way",
                audit_dir=str(audit_dir),
                output=str(three_way_out),
            )
            self.assertTrue(three_way_out.is_file())

            # Database snapshot & schema compare wrappers
            db1 = ws / "src.sqlite"
            db2 = ws / "tgt.sqlite"
            for dbp in (db1, db2):
                conn = sqlite3.connect(dbp)
                conn.execute("CREATE TABLE orders (id INTEGER PRIMARY KEY, total TEXT)")
                conn.commit()
                conn.close()
            s1 = ws / "s1.json"
            s2 = ws / "s2.json"
            hermes_mod.laravel_migrate_compare_database(
                "snapshot-sqlite", json.dumps({"db": str(db1), "output": str(s1)})
            )
            hermes_mod.laravel_migrate_compare_database(
                "snapshot-sqlite", json.dumps({"db": str(db2), "output": str(s2)})
            )
            cmp_res = json.loads(
                hermes_mod.laravel_migrate_compare_database(
                    "compare-schemas", json.dumps({"source": str(s1), "target": str(s2)})
                )
            )
            self.assertTrue(cmp_res["compatible"])

            # Deployment generate + verify wrappers
            hermes_mod.laravel_migrate_deployment(
                action="generate",
                target=str(go_app),
                kind="go",
                app_name="demo",
                args_json=json.dumps(
                    {
                        "audit_db": str(audit_dir / "database.json"),
                        "audit_inventory": str(inv_path),
                    }
                ),
            )
            dep_ver = json.loads(
                hermes_mod.laravel_migrate_deployment(
                    action="verify",
                    target=str(go_app),
                    args_json=json.dumps({"audit_inventory": str(inv_path)}),
                )
            )
            self.assertTrue(dep_ver["ready"])

            # Orchestrate features wrapper
            fi_dir = ws / ".laravel-migrate" / "framework-intelligence" / "go"
            hermes_mod.laravel_migrate_framework_intel(str(go_app), "go", str(fi_dir), workspace=str(ws))
            plan_dir = ws / ".laravel-migrate" / "plans" / "go"
            hermes_mod.laravel_migrate_plan(
                str(audit_dir), str(fi_dir), str(contracts_dir), "go", str(plan_dir), target_path=str(go_app)
            )
            orch = json.loads(
                hermes_mod.laravel_migrate_orchestrate_features(
                    workspace=str(ws),
                    target="go",
                    verify_command=f"{sys.executable} -c \"import sys; sys.exit(0)\"",
                )
            )
            self.assertEqual(orch["status"], "verified")

    def test_security_scanner_rust_lifetimes_and_char_literals_preserve_detection(self) -> None:
        rust_snippet = (
            "pub async fn process<'a, 'b: 'a>(tx: &mut AnyTransaction<'_>, label: &'static str) {\n"
            "    let c = '\\n';\n"
            "    let q = '\\'';\n"
            "    let u = '\\u{1F600}';\n"
            "    let raw = r#\"https://example.com//not-a-comment\"#;\n"
            "    // commented out sqlx::query(&format!(\"SELECT * FROM orders\"));\n"
            "    'outer: loop { break 'outer; }\n"
            "    let _ = sqlx::query_scalar::<_, i64>(&format!(\"SELECT count(*) FROM orders WHERE id = {}\", 1));\n"
            "}\n"
        )
        cleaned = sec_mod._strip_comments_preserve_lines(rust_snippet)
        self.assertNotIn("commented out", cleaned)
        self.assertIn("sqlx::query_scalar", cleaned)
        self.assertIn("https://example.com//not-a-comment", cleaned)

        with tempfile.TemporaryDirectory() as tmp:
            rust_app = Path(tmp) / "rust-lifetimes"
            (rust_app / "src" / "http" / "handlers").mkdir(parents=True)
            (rust_app / "src" / "http" / "handlers" / "orders.rs").write_text(
                "pub fn sync_handler<'a>(tx: &mut AnyTransaction<'_>, user: &'static str) -> String {\n"
                "    let _ch = '\\x41';\n"
                "    let secret = \"sk_live_AbCdEf1234567890\";\n"
                "    let _ = laravel::db::raw!(format!(\"orders.status = '{}'\", 1));\n"
                "    let _ = db::unprepared(&format!(\"DELETE FROM orders WHERE id = {}\", 1));\n"
                "    user.parse::<i64>().unwrap().to_string()\n"
                "}\n",
                encoding="utf-8",
            )
            inv_path = Path(tmp) / "inv.json"
            inv_path.write_text(
                json.dumps({"tenancy_and_databases": {"multi_tenancy": {"detected": True, "tenant_scoped_tables": ["orders"]}}}),
                encoding="utf-8",
            )
            res = sec_mod.scan_target(rust_app, "rust", audit_inventory_json=inv_path)
            self.assertFalse(res["passed"])
            block_rules = {f["rule"] for f in res["blocking_findings"]}
            adv_rules = {f["rule"] for f in res["advisory_warnings"]}
            self.assertIn("hardcoded_secret", block_rules)
            self.assertIn("raw_sql_rust_laravel_raw", block_rules)
            self.assertIn("raw_sql_rust_unprepared", block_rules)
            self.assertIn("rust_handler_unwrap", adv_rules)
            self.assertIn("tenant_scope_missing", adv_rules)

    def test_security_scanner_expanded_file_scope_secrets_and_dsns(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            app = Path(tmp) / "go-secrets"
            (app / "resources" / "js").mkdir(parents=True)
            (app / "resources" / "views").mkdir(parents=True)
            (app / "deployment").mkdir(parents=True)

            # Safe example and commented files must pass
            (app / ".env.example").write_text(
                "# Example env\n"
                "APP_KEY=base64:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=\n"
                "DB_PASSWORD=changeme\n"
                "AWS_ACCESS_KEY_ID=AKIAIOSFODNN7EXAMPLE\n"
                "DATABASE_URL=postgres://user:pass@localhost:5432/app\n",
                encoding="utf-8",
            )
            (app / "deployment" / "docker-compose.yml").write_text(
                "services:\n  app:\n    environment:\n"
                "      POSTGRES_PASSWORD: ${DB_PASSWORD:?set DB_PASSWORD}\n"
                "      DATABASE_URL: postgres://app:${DB_PASSWORD}@db:5432/app\n",
                encoding="utf-8",
            )
            (app / "resources" / "views" / "app.blade.php").write_text(
                "{{-- const token = \"ghp_1234567890abcdef\"; --}}\n"
                "<!-- <script>const k = \"sk_live_AbCdEf1234567890\";</script> -->\n"
                "<div>Safe Template</div>\n",
                encoding="utf-8",
            )
            (app / "resources" / "js" / "app.ts").write_text(
                "// const secret = \"ghp_1234567890abcdef\";\n"
                "const apiUrl = 'https://example.com/api';\n",
                encoding="utf-8",
            )
            (app / ".github" / "workflows").mkdir(parents=True)
            (app / ".github" / "workflows" / "ci.yml").write_text(
                "services:\n  postgres:\n    env:\n      POSTGRES_PASSWORD: password\n"
                "env:\n  DATABASE_URL: postgres://postgres:password@127.0.0.1:5432/laravel\n",
                encoding="utf-8",
            )
            (app / ".env").write_text(
                "APP_ENV=local\nAPP_KEY=base64:luT4RWjvb08ZvI6OBPr/dEglfZrRCkE7wguw+NK9YOs=\n",
                encoding="utf-8",
            )
            clean_res = sec_mod.scan_target(app, "go")
            self.assertTrue(clean_res["passed"], clean_res)

            # Now introduce real leaks across .env, Dockerfile, compose, toml, html, and ts
            (app / ".env").write_text("DB_PASSWORD=ProdRealPassword99!\n", encoding="utf-8")
            (app / "Dockerfile").write_text("FROM golang:1.25\nENV AWS_ACCESS_KEY_ID=AKIA1234567890ABCDEF\n", encoding="utf-8")
            (app / "deployment" / "docker-compose.prod.yml").write_text(
                "services:\n  db:\n    environment:\n      - POSTGRES_PASSWORD=RealComposePassword1\n",
                encoding="utf-8",
            )
            (app / "config.toml").write_text('dsn = "postgres://admin:prodpass@db.internal:5432/app"\n', encoding="utf-8")
            (app / "resources" / "views" / "page.html").write_text(
                '<script>const stripeKey = "sk_live_AbCdEf1234567890";</script>\n',
                encoding="utf-8",
            )
            (app / "resources" / "js" / "leak.ts").write_text(
                'const ghToken = "ghp_1234567890abcdef1234";\nconst jwtSecret = "camelCaseSecretValue";\n',
                encoding="utf-8",
            )
            (app / ".env.example").write_text("STRIPE_SECRET=sk_live_LeakedEvenInExample1\n", encoding="utf-8")

            bad_res = sec_mod.scan_target(app, "go")
            self.assertFalse(bad_res["passed"])
            secret_files = {f["file"] for f in bad_res["blocking_findings"] if f["rule"] == "hardcoded_secret"}
            self.assertEqual(
                secret_files,
                {
                    ".env",
                    ".env.example",
                    "Dockerfile",
                    "config.toml",
                    "deployment/docker-compose.prod.yml",
                    "resources/js/leak.ts",
                    "resources/views/page.html",
                },
            )

    def test_security_scanner_expanded_sqli_cors_csrf_and_webhook_rules(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            go_app = Path(tmp) / "go-vulns"
            (go_app / "handlers" / "webhooks").mkdir(parents=True)
            (go_app / "routes").mkdir(parents=True)

            (go_app / "handlers" / "orders.go").write_text(
                "package handlers\n"
                "import (\n\t\"fmt\"\n\t\"strings\"\n)\n"
                "func BadQueries(id string, col string) {\n"
                "\t_ = db.Select(&rows, fmt.Sprintf(\"status = '%s'\", id))\n"
                "\t_ = db.SelectOne(&row, \"SELECT * FROM orders WHERE id = \" + id)\n"
                "\t_ = db.Where(\"tenant_id = \" + id)\n"
                "\t_ = db.First(&row, \"slug = \" + id)\n"
                "\tfrag := fmt.Sprintf(\"AND %s = ?\", col)\n"
                "\tvar sb strings.Builder\n"
                "\tsb.WriteString(fmt.Sprintf(\"WHERE id = %s\", id))\n"
                "\tq := \"SELECT * FROM orders \" +\n"
                "\t\t\"WHERE user_id = \" + id\n"
                "\t_, _ = frag, q\n"
                "}\n"
                "func SafeQueries(id string) {\n"
                "\t_ = db.Where(\"a + b = ?\", id)\n"
                "\t_ = db.Select(&rows, \"SELECT a + b FROM orders WHERE id = $1\", id)\n"
                "\tq := \"SELECT * FROM orders \" +\n"
                "\t\t\"WHERE id = $1\"\n"
                "\t_ = q\n"
                "}\n",
                encoding="utf-8",
            )
            (go_app / "routes" / "api.go").write_text(
                "package routes\n"
                "func resolveCorsOrigin(r *web.Request) string {\n"
                "\torigin := r.Header.Get(\"Origin\")\n"
                "\treturn origin\n"
                "}\n"
                "var badCORS = HandleCORS{\n"
                "\tAllowedOrigins: []string{\"*\"},\n"
                "\tAllowCredentials: true,\n"
                "}\n"
                "var badFunc = AllowOriginFunc: func(r *web.Request, o string) bool { return true }\n"
                "func mount(route *routing.Router) {\n"
                "\troute.Without(ValidateCSRFToken{}).Post(\"/x\", h)\n"
                "\t_ = ValidateCSRFToken{Except: []string{\"*\"}}\n"
                "}\n",
                encoding="utf-8",
            )
            (go_app / "handlers" / "webhooks" / "github.go").write_text(
                "package webhooks\n"
                "func Verify(computed string, headerVal string, a string, signature string) bool {\n"
                "\tif computed == headerVal { return true }\n"
                "\treturn a == signature\n"
                "}\n",
                encoding="utf-8",
            )

            res = sec_mod.scan_target(go_app, "go")
            self.assertFalse(res["passed"])
            rules = {f["rule"] for f in res["blocking_findings"]}
            self.assertIn("raw_sql_concat", rules)
            self.assertIn("raw_sql_sprintf", rules)
            self.assertIn("raw_sql_multiline_builder", rules)
            self.assertIn("cors_origin_reflection", rules)
            self.assertIn("wildcard_cors_with_credentials", rules)
            self.assertIn("csrf_protection_disabled", rules)
            self.assertIn("non_constant_time_webhook_sig", rules)

            # Verify safe queries on lines 18-24 did not trigger false positives
            sqli_lines = {
                f["line"]
                for f in res["blocking_findings"]
                if f["file"] == "handlers/orders.go" and f["rule"].startswith("raw_sql")
            }
            self.assertTrue(all(ln < 17 for ln in sqli_lines), sqli_lines)
            self.assertTrue({7, 8, 9, 10, 11, 13, 15}.issubset(sqli_lines), sqli_lines)

    def test_security_scanner_mass_assignment_route_downgrade_traversal_and_tenant(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            go_app = ws / "go-authz"
            (go_app / "handlers" / "orders").mkdir(parents=True)
            (go_app / "handlers" / "downloads").mkdir(parents=True)
            (go_app / "routes").mkdir(parents=True)

            (go_app / "handlers" / "orders" / "orders.go").write_text(
                "package orders\n"
                "type OrderHandler struct{}\n"
                "func (h *OrderHandler) List(r *web.Request) {\n"
                "\tif tid := r.Header.Get(\"X-Tenant-ID\"); tid != \"\" {\n"
                "\t\t_ = db.Table(\"orders\").Where(\"tenant_id\", \"=\", tid)\n"
                "\t}\n"
                "}\n"
                "func (h *OrderHandler) Update(r *web.Request) {\n"
                "\tvar order models.Order\n"
                "\t_ = r.BindInto(&order)\n"
                "\t_ = db.Table(\"orders\").Where(\"id\", r.Param(\"id\"))\n"
                "}\n"
                "func (h *OrderHandler) SafeDTO(r *web.Request) {\n"
                "\tvar form UpdateOrder\n"
                "\t_ = r.BindInto(&form)\n"
                "\t_ = tid_tenant\n"
                "}\n",
                encoding="utf-8",
            )
            (go_app / "handlers" / "downloads" / "downloads.go").write_text(
                "package downloads\n"
                "func DownloadPublic(r *web.Request) *web.Response {\n"
                "\tp := filepath.Join(\"storage\", r.PathValue(\"path\"))\n"
                "\treturn web.Download(p, \"file\")\n"
                "}\n",
                encoding="utf-8",
            )
            (go_app / "routes" / "laravel_migrate_generated.go").write_text(
                "package routes\n"
                "func RegisterGeneratedAPI(route *routing.Router) {\n"
                "\tapi := route\n"
                "\tauthAPI := api.Middleware(middleware.RequireSanctumBearer())\n"
                "\trbacAPI0 := authAPI.Middleware(middleware.RequireRoleOrPermission(\"role:admin\"))\n"
                "\tapi.Get(\"/orders\", orders.List)\n"
                "\tauthAPI.Post(\"/admin/invoices\", invoices.Store)\n"
                "\trbacAPI0.Delete(\"/admin/invoices/{id}\", invoices.Destroy)\n"
                "}\n",
                encoding="utf-8",
            )

            inv_path = ws / "inv.json"
            inv_path.write_text(
                json.dumps(
                    {
                        "tenancy_and_databases": {"multi_tenancy": {"detected": True, "tenant_scoped_tables": ["orders"]}},
                        "routes": [
                            {"method": "get", "uri": "/api/orders", "middleware": ["auth:sanctum"]},
                            {"method": "post", "uri": "/api/admin/invoices", "middleware": ["auth:sanctum", "role:admin"]},
                            {"method": "delete", "uri": "/api/admin/invoices/{id}", "middleware": ["auth:sanctum", "role:admin"]},
                        ],
                    }
                ),
                encoding="utf-8",
            )

            res = sec_mod.scan_target(go_app, "go", audit_inventory_json=inv_path)
            self.assertFalse(res["passed"])
            block_rules = {f["rule"] for f in res["blocking_findings"]}
            adv_rules = {f["rule"] for f in res["advisory_warnings"]}
            self.assertIn("mass_assignment_model_bind", block_rules)
            self.assertIn("symlink_path_traversal_risk", block_rules)
            self.assertIn("route_auth_downgrade", block_rules)
            self.assertIn("untrusted_tenant_header", adv_rules)
            self.assertIn("tenant_scope_missing", adv_rules)

            # Verify only the downgraded routes flagged (DELETE /admin/invoices/{id} has auth + role:admin so passes)
            downgrades = [f for f in res["blocking_findings"] if f["rule"] == "route_auth_downgrade"]
            self.assertEqual(len(downgrades), 2, downgrades)
            self.assertTrue(any("GET /orders" in d["snippet"] for d in downgrades))
            self.assertTrue(any("POST /admin/invoices" in d["snippet"] for d in downgrades))
            self.assertFalse(any("DELETE /admin/invoices" in d["snippet"] for d in downgrades))

            # Verify Rust route auth downgrade + sync fn tenant check
            rs_app = ws / "rust-authz"
            (rs_app / "src" / "http" / "handlers").mkdir(parents=True)
            (rs_app / "src" / "http" / "middleware").mkdir(parents=True)
            (rs_app / "src" / "routes").mkdir(parents=True)
            (rs_app / "src" / "http" / "handlers" / "orders.rs").write_text(
                "pub fn list(req: Request) -> Response {\n"
                "    let _ = sqlx::query(\"SELECT * FROM orders\");\n"
                "    Response::default()\n"
                "}\n"
                "pub async fn create(Json(body): Json<models::Order>) -> Response {\n"
                "    let _ = body;\n"
                "    Response::default()\n"
                "}\n",
                encoding="utf-8",
            )
            (rs_app / "src" / "http" / "middleware" / "rbac.rs").write_text(
                "pub async fn require_rbac_role_admin() {}\n",
                encoding="utf-8",
            )
            (rs_app / "src" / "routes" / "api.rs").write_text(
                "pub fn routes(route: &mut Router) {\n"
                "    route.get(\"/orders\", orders::list);\n"
                "    route.middleware(require_sanctum_bearer).group(|route| {\n"
                "        route.post(\"/admin/invoices\", invoices::store);\n"
                "        route.middleware(require_rbac_role_admin).group(|route| {\n"
                "            route.delete(\"/admin/invoices/{id}\", invoices::destroy);\n"
                "        });\n"
                "    });\n"
                "}\n",
                encoding="utf-8",
            )
            rs_res = sec_mod.scan_target(rs_app, "rust", audit_inventory_json=inv_path)
            self.assertFalse(rs_res["passed"])
            rs_blocks = {f["rule"] for f in rs_res["blocking_findings"]}
            rs_adv = {f["rule"] for f in rs_res["advisory_warnings"]}
            self.assertIn("mass_assignment_model_bind", rs_blocks)
            self.assertIn("route_auth_downgrade", rs_blocks)
            self.assertIn("tenant_scope_missing", rs_adv)
            rs_down = [f for f in rs_res["blocking_findings"] if f["rule"] == "route_auth_downgrade"]
            self.assertEqual(len(rs_down), 2, rs_down)

    def test_security_scanner_distinguishes_url_encoding_push_str_from_sql_builder(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            clean_rs = ws / "clean-rs"
            (clean_rs / "src" / "http" / "handlers").mkdir(parents=True)
            (clean_rs / "src" / "http" / "handlers" / "url_encode.rs").write_text(
                'fn pct(b: u8, out: &mut String) {\n'
                '    out.push_str(&format!("%{b:02X}"));\n'
                '}\n',
                encoding="utf-8",
            )
            clean_res = sec_mod.scan_target(clean_rs, "rust")
            self.assertEqual(clean_res["status"], "verified", clean_res)

            dirty_rs = ws / "dirty-rs"
            (dirty_rs / "src" / "http" / "handlers").mkdir(parents=True)
            (dirty_rs / "src" / "http" / "handlers" / "orders.rs").write_text(
                'fn build_q(uid: i64, sql: &mut String) {\n'
                '    sql.push_str(&format!(" AND user_id = {}", uid));\n'
                '}\n',
                encoding="utf-8",
            )
            dirty_res = sec_mod.scan_target(dirty_rs, "rust")
            self.assertEqual(dirty_res["status"], "failed", dirty_res)
            self.assertIn("raw_sql_multiline_builder", {f["rule"] for f in dirty_res["blocking_findings"]})


if __name__ == "__main__":
    unittest.main()
