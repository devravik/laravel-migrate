"""Toolchain Compile Verification for Generated Legacy Laravel Go / Rust CRUD, Auth, and Async Scaffolds."""

from __future__ import annotations

import importlib.util
import os
import shutil
import subprocess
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


audit_mod = _load("tc_audit", "engine/source-analysis/audit_laravel.py")
scaffold_mod = _load("tc_scaffold", "engine/target-adapters/scaffold_target.py")
legacy_fx = _load("tc_legacy_fx", "tests/helpers/legacy_erp_fixture.py")
_write_legacy_erp_fixture = legacy_fx._write_legacy_erp_fixture


class TestGoToolchainCrudCompile(unittest.TestCase):
    def test_legacy_go_crud_async_compiles_cleanly(self) -> None:
        self.assertIsNotNone(shutil.which("laravel"), "Requires official `laravel` CLI on PATH.")
        self.assertIsNotNone(shutil.which("go"), "Requires `go` toolchain on PATH.")
        net_env = {k: v for k, v in os.environ.items() if k.lower() not in ("http_proxy", "https_proxy")}
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            php_dir = ws / "legacy-php"
            _write_legacy_erp_fixture(php_dir)
            audit_dir = ws / ".laravel-migrate" / "audit"
            audit_mod.audit_laravel_app(php_dir, audit_dir)

            go_dir = ws / "legacy-go"
            subprocess.run(["laravel", "new", "legacy-go", "--go"], cwd=str(ws), env=net_env, check=True, capture_output=True)
            scaffold_mod.generate_from_audit(audit_dir, go_dir, "go", allow_overwrite=True)

            bld = subprocess.run(["go", "build", "./..."], cwd=str(go_dir), env=net_env, capture_output=True, text=True, check=False)
            self.assertEqual(bld.returncode, 0, f"Go build failed:\n{bld.stderr}\n{bld.stdout}")
            vet = subprocess.run(["go", "vet", "./..."], cwd=str(go_dir), env=net_env, capture_output=True, text=True, check=False)
            self.assertEqual(vet.returncode, 0, f"go vet failed:\n{vet.stderr}\n{vet.stdout}")

    def test_cors_credentials_redirect_fallback_custom_restore_go_compiles(self) -> None:
        self.assertIsNotNone(shutil.which("laravel"), "Requires official `laravel` CLI on PATH.")
        self.assertIsNotNone(shutil.which("go"), "Requires `go` toolchain on PATH.")
        rich_fx = _load("rich_fx_go_m83", "tests/test_practical_legacy_parity.py")
        net_env = {k: v for k, v in os.environ.items() if k.lower() not in ("http_proxy", "https_proxy")}
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            php_dir = ws / "legacy-php"
            rich_fx._write_rich_legacy_app(php_dir)
            (php_dir / "config").mkdir(parents=True, exist_ok=True)
            (php_dir / "config" / "cors.php").write_text("<?php\nreturn ['allowed_origins' => ['https://app.example.com'], 'supports_credentials' => true];\n", encoding="utf-8")
            (php_dir / "routes" / "web.php").write_text("<?php\nuse Illuminate\\Support\\Facades\\Route;\nRoute::redirect('/old', '/welcome');\nRoute::permanentRedirect('/legacy', '/v1/invoices');\nRoute::fallback(fn () => response('missing', 404));\n", encoding="utf-8")
            (php_dir / "routes" / "api.php").write_text("<?php\nuse App\\Http\\Controllers\\InvoiceController;\nuse Illuminate\\Support\\Facades\\Route;\nRoute::group(['prefix' => 'v1'], function () { Route::apiResource('invoices', InvoiceController::class); Route::post('invoices/{id}/cancel', [InvoiceController::class, 'cancel'])->middleware('auth:sanctum'); });\n", encoding="utf-8")
            (php_dir / "app" / "Http" / "Controllers" / "InvoiceController.php").write_text("<?php\nnamespace App\\Http\\Controllers;\nuse Illuminate\\Http\\Request;\nclass InvoiceController extends Controller {\n  public function index(Request $request) { if ($request->filled('is_paid')) {} return InvoiceResource::collection(Invoice::query()->orderBy('id')->simplePaginate(25)); }\n  public function restore($id) { return Invoice::withTrashed()->findOrFail($id); }\n  public function cancel($id) { return response()->json(['cancelled' => $id]); }\n}\n", encoding="utf-8")
            audit_dir = ws / ".laravel-migrate" / "audit"
            audit_mod.audit_laravel_app(php_dir, audit_dir)
            go_dir = ws / "legacy-go"
            subprocess.run(["laravel", "new", "legacy-go", "--go"], cwd=str(ws), env=net_env, check=True, capture_output=True)
            scaffold_mod.generate_from_audit(audit_dir, go_dir, "go", allow_overwrite=True)
            bld = subprocess.run(["go", "build", "./..."], cwd=str(go_dir), env=net_env, capture_output=True, text=True, check=False)
            self.assertEqual(bld.returncode, 0, f"Go build failed:\n{bld.stderr}\n{bld.stdout}")
            vet = subprocess.run(["go", "vet", "./..."], cwd=str(go_dir), env=net_env, capture_output=True, text=True, check=False)
            self.assertEqual(vet.returncode, 0, f"go vet failed:\n{vet.stderr}\n{vet.stdout}")

    def test_rich_legacy_go_with_prefix_routekey_crypto_policies_webhooks_compiles(self) -> None:
        self.assertIsNotNone(shutil.which("laravel"), "Requires official `laravel` CLI on PATH.")
        self.assertIsNotNone(shutil.which("go"), "Requires `go` toolchain on PATH.")
        rich_fx = _load("rich_fx_go", "tests/test_practical_legacy_parity.py")
        net_env = {k: v for k, v in os.environ.items() if k.lower() not in ("http_proxy", "https_proxy")}
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            php_dir = ws / "legacy-php"
            rich_fx._write_rich_legacy_app(php_dir)
            audit_dir = ws / ".laravel-migrate" / "audit"
            audit_mod.audit_laravel_app(php_dir, audit_dir)

            go_dir = ws / "legacy-go"
            subprocess.run(["laravel", "new", "legacy-go", "--go"], cwd=str(ws), env=net_env, check=True, capture_output=True)
            scaffold_mod.generate_from_audit(audit_dir, go_dir, "go", allow_overwrite=True)

            bld = subprocess.run(["go", "build", "./..."], cwd=str(go_dir), env=net_env, capture_output=True, text=True, check=False)
            self.assertEqual(bld.returncode, 0, f"Go build failed:\n{bld.stderr}\n{bld.stdout}")
            vet = subprocess.run(["go", "vet", "./..."], cwd=str(go_dir), env=net_env, capture_output=True, text=True, check=False)
            self.assertEqual(vet.returncode, 0, f"go vet failed:\n{vet.stderr}\n{vet.stdout}")

    def test_rbac_throttle_csrf_storage_and_without_wrapping_resource_go_compiles(self) -> None:
        self.assertIsNotNone(shutil.which("laravel"), "Requires official `laravel` CLI on PATH.")
        self.assertIsNotNone(shutil.which("go"), "Requires `go` toolchain on PATH.")
        rich_fx = _load("rich_fx_go_m88", "tests/test_practical_legacy_parity.py")
        net_env = {k: v for k, v in os.environ.items() if k.lower() not in ("http_proxy", "https_proxy")}
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            php_dir = ws / "legacy-php"
            rich_fx._write_rich_legacy_app(php_dir)
            for d in ("app/Providers", "app/Http/Resources", "config"):
                (php_dir / d).mkdir(parents=True, exist_ok=True)
            (php_dir / "app" / "Account.php").write_text(
                "<?php\nnamespace App;\nuse Illuminate\\Database\\Eloquent\\Model;\nuse Illuminate\\Database\\Eloquent\\SoftDeletes;\n"
                "class Account extends Model {\n  use SoftDeletes;\n  protected $dates = ['verified_at'];\n}\n",
                encoding="utf-8",
            )
            (php_dir / "app" / "Providers" / "AppServiceProvider.php").write_text(
                "<?php\nnamespace App\\Providers;\nuse Illuminate\\Http\\Resources\\Json\\JsonResource;\nuse Illuminate\\Support\\ServiceProvider;\n"
                "class AppServiceProvider extends ServiceProvider { public function boot(): void { JsonResource::withoutWrapping(); } }\n",
                encoding="utf-8",
            )
            (php_dir / "config" / "cors.php").write_text("<?php\nreturn ['allowed_origins' => ['https://app.example.com'], 'supports_credentials' => true];\n", encoding="utf-8")
            (php_dir / "config" / "sanctum.php").write_text("<?php\nreturn ['stateful' => ['localhost']];\n", encoding="utf-8")
            (php_dir / "config" / "filesystems.php").write_text("<?php\nreturn ['disks' => ['public' => ['driver' => 'local']]];\n", encoding="utf-8")
            (php_dir / "app" / "Http" / "Resources" / "InvoiceResource.php").write_text(
                "<?php\nnamespace App\\Http\\Resources;\nuse Illuminate\\Http\\Resources\\Json\\JsonResource;\n"
                "class InvoiceResource extends JsonResource { public function toArray($request): array { return ['id' => $this->id, 'slug' => $this->slug]; } }\n",
                encoding="utf-8",
            )
            (php_dir / "routes" / "api.php").write_text(
                "<?php\nuse App\\Http\\Controllers\\InvoiceController;\nuse Illuminate\\Support\\Facades\\Route;\n"
                "Route::middleware(['throttle:30,1'])->group(function () {\n"
                "  Route::apiResource('invoices', InvoiceController::class)->middleware(['auth:sanctum', 'role:admin|manager']);\n"
                "});\n",
                encoding="utf-8",
            )
            (php_dir / "routes" / "web.php").write_text(
                "<?php\nuse Illuminate\\Support\\Facades\\Route;\nuse Inertia\\Inertia;\n"
                "Route::middleware(['auth'])->get('/dashboard', fn () => Inertia::render('Dashboard'));\n"
                "Route::post('/dashboard/action', fn () => Inertia::render('DashboardAction'));\n"
                "Route::match(['GET', 'POST'], '/preview', fn () => view('preview'));\n",
                encoding="utf-8",
            )
            audit_dir = ws / ".laravel-migrate" / "audit"
            audit_mod.audit_laravel_app(php_dir, audit_dir)
            go_dir = ws / "legacy-go"
            subprocess.run(["laravel", "new", "legacy-go", "--go"], cwd=str(ws), env=net_env, check=True, capture_output=True)
            scaffold_mod.generate_from_audit(audit_dir, go_dir, "go", allow_overwrite=True)
            bld = subprocess.run(["go", "build", "./..."], cwd=str(go_dir), env=net_env, capture_output=True, text=True, check=False)
            self.assertEqual(bld.returncode, 0, f"Go build failed:\n{bld.stderr}\n{bld.stdout}")
            vet = subprocess.run(["go", "vet", "./..."], cwd=str(go_dir), env=net_env, capture_output=True, text=True, check=False)
            self.assertEqual(vet.returncode, 0, f"go vet failed:\n{vet.stderr}\n{vet.stdout}")


if __name__ == "__main__":
    unittest.main()
