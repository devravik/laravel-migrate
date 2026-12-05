"""M50 (Dependency-Aware Feature Verification Orchestration) & M35 (Laravel Semantic Regression Suite)."""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import tempfile
import unittest
import urllib.parse
from pathlib import Path
from typing import Any


REPO_ROOT = Path(__file__).resolve().parent.parent


def _load(name: str, rel: str):
    spec = importlib.util.spec_from_file_location(name, REPO_ROOT / rel)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


planner_mod = _load("m5035_planner", "engine/migration-planner/planner.py")
state_mod = _load("m5035_state", "engine/checkpoint-manager/state_manager.py")
deploy_mod = _load("m5035_deploy", "engine/deployment-generator/generator.py")


class TestM50AndM35OrchestrationAndSemantics(unittest.TestCase):
    def test_m50_dependency_aware_orchestration_waves_and_upstream_block_propagation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            php = ws / "php-app"
            go = ws / "go-app"
            php.mkdir()
            go.mkdir()
            (php / "composer.json").write_text('{"require":{"laravel/framework":"^12.0"}}', encoding="utf-8")
            (go / "go.mod").write_text("module app\n\ngo 1.26\n\nrequire go.laravel.com v0.2.0\n", encoding="utf-8")
            state_mod.init_workspace(ws, source_path=php, go_target=go, active_target="go")

            plan_dir = ws / ".laravel-migrate" / "plans" / "go"
            plan_dir.mkdir(parents=True, exist_ok=True)
            plan_payload = {
                "target": "go",
                "features": [
                    {"feature": "billing", "depends_on": ["orders"]},
                    {"feature": "orders", "depends_on": ["catalog"]},
                    {"feature": "catalog", "depends_on": ["core_auth"]},
                    {"feature": "core_auth", "depends_on": []},
                ],
            }
            (plan_dir / "plan.json").write_text(json.dumps(plan_payload, indent=2), encoding="utf-8")

            seen_ok: list[str] = []

            def _verify_all_ok(entry: dict[str, Any]) -> dict[str, Any]:
                seen_ok.append(str(entry["feature"]))
                return {"status": "verified"}

            res_ok = planner_mod.orchestrate_dependency_verified_features(ws, _verify_all_ok)
            self.assertEqual(res_ok["status"], "verified", res_ok)
            self.assertEqual(seen_ok, ["core_auth", "catalog", "orders", "billing"])
            self.assertEqual(res_ok["waves"], [["core_auth"], ["catalog"], ["orders"], ["billing"]])

            # Upstream failure at `catalog` MUST block downstream `orders` & `billing` without executing them
            seen_fail: list[str] = []

            def _verify_catalog_fail(entry: dict[str, Any]) -> dict[str, Any]:
                fn = str(entry["feature"])
                seen_fail.append(fn)
                if fn == "catalog":
                    return {"status": "failed", "notes": "catalog SKU uniqueness check failed"}
                return {"status": "verified"}

            res_fail = planner_mod.orchestrate_dependency_verified_features(ws, _verify_catalog_fail)
            self.assertEqual(res_fail["status"], "failed", res_fail)
            self.assertEqual(seen_fail, ["core_auth", "catalog"])
            self.assertEqual(res_fail["failed_features"], ["catalog"])
            self.assertEqual(res_fail["blocked_features"], ["orders", "billing"])
            self.assertFalse(res_fail["results"]["orders"]["executed"])
            self.assertEqual(res_fail["results"]["orders"]["blocked_by"], ["catalog"])
            st = state_mod.load_state(ws)
            self.assertEqual(st["features"]["orders"]["status"], "blocked")
            self.assertEqual(st["features"]["billing"]["status"], "blocked")

    def test_m35_laravel_semantic_regressions_live_composer_and_redis_locks(self) -> None:
        # Always verify Redis atomic lock/TTL semantics when TEST_REDIS_URL is configured
        redis_url = os.environ.get("TEST_REDIS_URL", "").strip()
        if redis_url:
            parsed = urllib.parse.urlparse(redis_url)
            host = parsed.hostname or "127.0.0.1"
            port = parsed.port or 6379
            key = f"lm:m35:lock:{os.getpid()}"
            a = deploy_mod._redis_resp_cmd(host, port, "SET", key, "owner-1", "NX", "PX", "2000")
            self.assertEqual(a, "+OK")
            b = deploy_mod._redis_resp_cmd(host, port, "SET", key, "owner-2", "NX", "PX", "2000")
            self.assertEqual(b, "")  # Mutex acquired by owner-1 rejects owner-2 cleanly
            deploy_mod._redis_resp_cmd(host, port, "DEL", key)
            c = deploy_mod._redis_resp_cmd(host, port, "SET", key, "owner-2", "NX", "PX", "2000")
            self.assertEqual(c, "+OK")
            deploy_mod._redis_resp_cmd(host, port, "DEL", key)

        php_bin = shutil.which("php")
        composer_bin = shutil.which("composer")
        if not php_bin or not composer_bin:
            self.skipTest("Requires `php` and `composer` installed on PATH for M35 Laravel kernel semantic suite.")

        with tempfile.TemporaryDirectory() as tmp:
            php_app = Path(tmp) / "m35-php"
            net_env = {k: v for k, v in os.environ.items() if k.lower() not in ("http_proxy", "https_proxy")}
            cp = subprocess.run(
                [composer_bin, "create-project", "--no-interaction", "-q", "laravel/laravel", str(php_app)],
                env=net_env,
                capture_output=True,
                text=True,
                timeout=180,
                check=False,
            )
            if cp.returncode != 0:
                self.skipTest(f"Unable to install laravel/laravel: {cp.stderr}")

            (php_app / ".env").write_text(
                "APP_NAME=M35Semantics\nAPP_ENV=testing\nAPP_KEY=base64:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=\n"
                "DB_CONNECTION=sqlite\nDB_DATABASE=:memory:\nSESSION_DRIVER=array\nCACHE_STORE=array\nQUEUE_CONNECTION=sync\n",
                encoding="utf-8",
            )

            sem_php = r"""
require __DIR__ . '/vendor/autoload.php';
$app = require __DIR__ . '/bootstrap/app.php';
$kernel = $app->make(Illuminate\Contracts\Console\Kernel::class);
$kernel->bootstrap();

$log = [];

// 1. Middleware ordering + terminable response lifecycle via HTTP Kernel pipeline
class SemMw1 {
    public function handle($req, $next) {
        $GLOBALS['m35_log'][] = 'mw1_before';
        $res = $next($req);
        $GLOBALS['m35_log'][] = 'mw1_after';
        return $res;
    }
    public function terminate($req, $res) {
        $GLOBALS['m35_log'][] = 'mw1_terminate';
    }
}
class SemMw2 {
    public function handle($req, $next) {
        $GLOBALS['m35_log'][] = 'mw2_before';
        $res = $next($req);
        $GLOBALS['m35_log'][] = 'mw2_after';
        return $res;
    }
}
$GLOBALS['m35_log'] = [];
$req = Illuminate\Http\Request::create('/sem', 'GET');
$pipelineRes = (new Illuminate\Pipeline\Pipeline($app))
    ->send($req)
    ->through([SemMw1::class, SemMw2::class])
    ->then(function () {
        $GLOBALS['m35_log'][] = 'handler';
        return response()->json(['ok' => true]);
    });
(new SemMw1())->terminate($req, $pipelineRes);
$mwOrder = $GLOBALS['m35_log'];

// 2. Service container singleton vs scoped vs transient bindings
$counter = 0;
$app->singleton('m35.singleton', function () use (&$counter) { return (object)['n' => ++$counter]; });
$app->scoped('m35.scoped', function () use (&$counter) { return (object)['n' => ++$counter]; });
$s1 = $app->make('m35.singleton')->n;
$c1 = $app->make('m35.scoped')->n;
$s2 = $app->make('m35.singleton')->n;
$c2 = $app->make('m35.scoped')->n;
$app->forgetScopedInstances();
$s3 = $app->make('m35.singleton')->n;
$c3 = $app->make('m35.scoped')->n;

// 3. Nested wildcard validation
$val = Illuminate\Support\Facades\Validator::make(
    ['items' => [['sku' => 'OK-1', 'qty' => 0], ['sku' => '', 'qty' => 2]]],
    ['items.*.sku' => 'required|string', 'items.*.qty' => 'required|integer|min:1']
);
$valFailed = $val->fails();
$valKeys = $val->errors()->keys();

// 4. Gate::before super-admin + Gate::after + Policy ability
class SemDoc { public int $ownerId; public function __construct(int $o) { $this->ownerId = $o; } }
Illuminate\Support\Facades\Gate::before(fn ($user, $ability) => ($user->role ?? '') === 'super' ? true : null);
Illuminate\Support\Facades\Gate::define('edit-doc', fn ($user, SemDoc $d) => $user->id === $d->ownerId);
$admin = (object)['id' => 99, 'role' => 'super'];
$owner = (object)['id' => 7, 'role' => 'member'];
$stranger = (object)['id' => 8, 'role' => 'member'];
$doc = new SemDoc(7);
$gateAdmin = Illuminate\Support\Facades\Gate::forUser($admin)->allows('edit-doc', $doc);
$gateOwner = Illuminate\Support\Facades\Gate::forUser($owner)->allows('edit-doc', $doc);
$gateStranger = Illuminate\Support\Facades\Gate::forUser($stranger)->allows('edit-doc', $doc);

// 5. Event subscriber
class SemEvent { public string $tag; public function __construct(string $t) { $this->tag = $t; } }
class SemSubscriber {
    public static array $seen = [];
    public function handleSem(SemEvent $e): void { self::$seen[] = $e->tag; }
    public function subscribe($events): array { return [SemEvent::class => 'handleSem']; }
}
Illuminate\Support\Facades\Event::subscribe(SemSubscriber::class);
event(new SemEvent('evt-1'));

// 6. JsonResource conditional when() wrapping
class SemResource extends Illuminate\Http\Resources\Json\JsonResource {
    public function toArray($request): array {
        return [
            'id' => $this->resource['id'],
            'secret' => $this->when($this->resource['is_admin'], 'top-secret'),
        ];
    }
}
$resAdmin = (new SemResource(['id' => 1, 'is_admin' => true]))->resolve();
$resUser = (new SemResource(['id' => 2, 'is_admin' => false]))->resolve();

echo json_encode([
    'mw_order' => $mwOrder,
    'container' => ['s' => [$s1, $s2, $s3], 'c' => [$c1, $c2, $c3]],
    'val_failed' => $valFailed,
    'val_keys' => $valKeys,
    'gates' => ['admin' => $gateAdmin, 'owner' => $gateOwner, 'stranger' => $gateStranger],
    'subscriber_seen' => SemSubscriber::$seen,
    'resource_admin' => $resAdmin,
    'resource_user' => $resUser,
]);
"""
            res = json.loads(subprocess.run([php_bin, "-r", sem_php], cwd=str(php_app), env=net_env, check=True, capture_output=True, text=True).stdout)
            self.assertEqual(res["mw_order"], ["mw1_before", "mw2_before", "handler", "mw2_after", "mw1_after", "mw1_terminate"])
            self.assertEqual(len(set(res["container"]["s"])), 1)
            self.assertEqual(res["container"]["c"][0], res["container"]["c"][1])
            self.assertNotEqual(res["container"]["c"][1], res["container"]["c"][2])
            self.assertTrue(res["val_failed"])
            self.assertEqual(sorted(res["val_keys"]), ["items.0.qty", "items.1.sku"])
            self.assertEqual(res["gates"], {"admin": True, "owner": True, "stranger": False})
            self.assertEqual(res["subscriber_seen"], ["evt-1"])
            self.assertEqual(res["resource_admin"], {"id": 1, "secret": "top-secret"})
            self.assertEqual(res["resource_user"], {"id": 2})


if __name__ == "__main__":
    unittest.main()
