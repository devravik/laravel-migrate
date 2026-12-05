"""Live PHP CLI & real Composer-installed Laravel framework interoperability tests."""

from __future__ import annotations

import base64
import hashlib
import hmac
import importlib.util
import json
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


runner_mod = _load("live_php_runner", "engine/differential-runner/runner.py")
audit_mod = _load("live_php_audit", "engine/source-analysis/audit_laravel.py")


class TestLivePhpInterop(unittest.TestCase):
    def test_php_generated_crypt_rotation_signed_url_sanctum_and_serialize(self) -> None:
        php_bin = shutil.which("php")
        if not php_bin:
            self.skipTest("Requires `php` CLI installed on PATH.")

        php_script = r"""
$primaryBytes = random_bytes(32);
$prevBytes = random_bytes(32);
$primaryKey = 'base64:' . base64_encode($primaryBytes);
$prevKey = 'base64:' . base64_encode($prevBytes);

$makeCbc = function (string $plaintext, string $keyBytes): string {
    $iv = random_bytes(16);
    $value = openssl_encrypt($plaintext, 'aes-256-cbc', $keyBytes, 0, $iv);
    $ivB64 = base64_encode($iv);
    $mac = hash_hmac('sha256', $ivB64 . $value, $keyBytes);
    return base64_encode(json_encode(['iv' => $ivB64, 'value' => $value, 'mac' => $mac, 'tag' => '']));
};

$makeGcm = function (string $plaintext, string $keyBytes): string {
    $iv = random_bytes(12);
    $tag = '';
    $value = openssl_encrypt($plaintext, 'aes-256-gcm', $keyBytes, 0, $iv, $tag);
    return base64_encode(json_encode(['iv' => base64_encode($iv), 'value' => $value, 'mac' => '', 'tag' => base64_encode($tag)]));
};

$futureExp = time() + 600;
$pastExp = time() - 600;
$baseRoute = 'https://app.example.test/invoices/42';
$validUnsigned = $baseRoute . '?expires=' . $futureExp;
$validSig = hash_hmac('sha256', $validUnsigned, $primaryBytes);
$validSignedUrl = $validUnsigned . '&signature=' . $validSig;

$expiredUnsigned = $baseRoute . '?expires=' . $pastExp;
$expiredSig = hash_hmac('sha256', $expiredUnsigned, $primaryBytes);
$expiredSignedUrl = $expiredUnsigned . '&signature=' . $expiredSig;

$sanctumPlain = '7|laravel_live_php_token_secret_987';
$sanctumStored = hash('sha256', explode('|', $sanctumPlain, 2)[1]);
$bcryptHash = password_hash('SecretPass123!', PASSWORD_BCRYPT);

$sessionSerialized = serialize(['user_id' => 42, 'role' => 'admin']);
$obj = new stdClass();
$obj->jobId = 99;
$objectSerialized = serialize($obj);

echo json_encode([
    'primary_key' => $primaryKey,
    'prev_key' => $prevKey,
    'cbc_primary' => $makeCbc('hello-primary', $primaryBytes),
    'cbc_prev' => $makeCbc('hello-rotated', $prevBytes),
    'gcm_primary' => $makeGcm('hello-gcm', $primaryBytes),
    'valid_signed_url' => $validSignedUrl,
    'expired_signed_url' => $expiredSignedUrl,
    'sanctum_plain' => $sanctumPlain,
    'sanctum_stored' => $sanctumStored,
    'bcrypt_hash' => $bcryptHash,
    'session_serialized' => $sessionSerialized,
    'object_serialized' => $objectSerialized,
]);
"""
        proc = subprocess.run([php_bin, "-r", php_script], capture_output=True, text=True, check=True)
        fx = json.loads(proc.stdout)

        res_primary = runner_mod.verify_laravel_crypt_envelope(fx["cbc_primary"], fx["primary_key"])
        self.assertTrue(res_primary["valid"])
        self.assertEqual(res_primary["matched_key_role"], "primary")
        self.assertEqual(res_primary["cipher_mode"], "cbc_hmac")

        res_prev_rejected = runner_mod.verify_laravel_crypt_envelope(fx["cbc_prev"], fx["primary_key"])
        self.assertFalse(res_prev_rejected["valid"])

        res_prev_rotated = runner_mod.verify_laravel_crypt_envelope(
            fx["cbc_prev"], fx["primary_key"], previous_keys=[fx["prev_key"]]
        )
        self.assertTrue(res_prev_rotated["valid"])
        self.assertEqual(res_prev_rotated["matched_key_role"], "previous")

        res_gcm = runner_mod.verify_laravel_crypt_envelope(fx["gcm_primary"], fx["primary_key"])
        self.assertTrue(res_gcm["valid"])
        self.assertEqual(res_gcm["cipher_mode"], "aead_gcm")
        self.assertTrue(res_gcm["tag_present"])

        self.assertTrue(runner_mod.verify_laravel_signed_url(fx["valid_signed_url"], fx["primary_key"])["valid"])
        expired_res = runner_mod.verify_laravel_signed_url(fx["expired_signed_url"], fx["primary_key"])
        self.assertFalse(expired_res["valid"])
        self.assertTrue(expired_res["expired"])

        self.assertTrue(runner_mod.verify_sanctum_token_hash(fx["sanctum_plain"], fx["sanctum_stored"]))
        pwd = runner_mod.classify_php_password_hash(fx["bcrypt_hash"])
        self.assertTrue(pwd["supported"])
        self.assertEqual(pwd["algorithm"], "bcrypt")
        self.assertEqual(pwd["php_prefix"], "$2y$")

        sess_info = runner_mod.inspect_php_serialized_payload(fx["session_serialized"])
        self.assertEqual(sess_info["kind"], "array")
        self.assertTrue(sess_info["json_convertible"])

        obj_info = runner_mod.inspect_php_serialized_payload(fx["object_serialized"])
        self.assertEqual(obj_info["kind"], "object")
        self.assertEqual(obj_info["class_name"], "stdClass")
        self.assertTrue(obj_info["requires_drain_or_php_bridge"])

    def test_real_composer_laravel_framework_encrypter_urls_hasher_and_artisan(self) -> None:
        if os.environ.get("TEST_LARAVEL_FRAMEWORK_INTEROP", "").strip() != "1":
            self.skipTest("Set TEST_LARAVEL_FRAMEWORK_INTEROP=1 to run full Composer-installed Laravel framework interop test.")
        php_bin = shutil.which("php")
        composer_bin = shutil.which("composer")
        if not php_bin or not composer_bin:
            self.skipTest("Requires `php` and `composer` installed on PATH.")

        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            app_dir = ws / "laravel-real"
            env = {k: v for k, v in os.environ.items() if k.lower() not in ("http_proxy", "https_proxy")}

            create_proc = subprocess.run(
                [composer_bin, "create-project", "--no-interaction", "-q", "laravel/laravel", str(app_dir)],
                env=env,
                capture_output=True,
                text=True,
                timeout=120,
                check=False,
            )
            if create_proc.returncode != 0 or not (app_dir / "vendor" / "laravel" / "framework").is_dir():
                self.skipTest(f"Unable to install laravel/laravel via composer: {create_proc.stderr.strip()}")

            # Add named route for temporarySignedRoute + run real php artisan migrate against SQLite
            (app_dir / "routes" / "web.php").write_text(
                "<?php\n"
                "use Illuminate\\Support\\Facades\\Route;\n"
                "Route::get('/invoices/{id}', fn (string $id) => response()->json(['invoice' => $id]))->name('invoices.show');\n",
                encoding="utf-8",
            )
            db_file = app_dir / "database" / "database.sqlite"
            db_file.touch()
            primary_bytes = os.urandom(32)
            prev_bytes = os.urandom(32)
            primary_b64 = "base64:" + base64.b64encode(primary_bytes).decode("ascii")
            prev_b64 = "base64:" + base64.b64encode(prev_bytes).decode("ascii")
            (app_dir / ".env").write_text(
                f"APP_NAME=LaravelInterop\nAPP_ENV=testing\nAPP_KEY={primary_b64}\n"
                f"APP_PREVIOUS_KEYS={prev_b64}\nDB_CONNECTION=sqlite\nDB_DATABASE={db_file}\n",
                encoding="utf-8",
            )
            has_pdo_sqlite = (
                subprocess.run([php_bin, "-r", "echo extension_loaded('pdo_sqlite') ? '1' : '0';"], capture_output=True, text=True, check=True).stdout.strip()
                == "1"
            )
            if has_pdo_sqlite:
                mig_proc = subprocess.run(
                    [php_bin, "artisan", "migrate", "--force"],
                    cwd=str(app_dir),
                    env={**env, "APP_ENV": "testing", "APP_KEY": primary_b64, "DB_CONNECTION": "sqlite", "DB_DATABASE": str(db_file)},
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(mig_proc.returncode, 0, f"artisan migrate failed: {mig_proc.stdout}\n{mig_proc.stderr}")

            # Boot real Laravel framework classes (Encrypter with previousKeys, UrlGenerator, Hasher)

            laravel_gen = r"""
require __DIR__ . '/vendor/autoload.php';
$app = require __DIR__ . '/bootstrap/app.php';
$kernel = $app->make(Illuminate\Contracts\Console\Kernel::class);
$kernel->bootstrap();

$primaryBytes = base64_decode(explode('base64:', getenv('LM_PRIMARY_KEY'), 2)[1]);
$prevBytes = base64_decode(explode('base64:', getenv('LM_PREV_KEY'), 2)[1]);

$app['config']->set('app.key', getenv('LM_PRIMARY_KEY'));
$app['config']->set('app.previous_keys', [getenv('LM_PREV_KEY')]);

$enc = new Illuminate\Encryption\Encrypter($primaryBytes, 'AES-256-CBC');
$enc->previousKeys([$prevBytes]);
$oldEnc = new Illuminate\Encryption\Encrypter($prevBytes, 'AES-256-CBC');

$fromPrimary = $enc->encryptString('real-laravel-encrypter-primary');
$fromPrev = $oldEnc->encryptString('real-laravel-encrypter-previous');
$decryptedByLaravel = $enc->decryptString($fromPrev);

$urlGen = $app->make('url');
$urlGen->setKeyResolver(fn () => $primaryBytes);
$validSigned = $urlGen->temporarySignedRoute('invoices.show', now()->addMinutes(10), ['id' => 77]);
$expiredSigned = $urlGen->temporarySignedRoute('invoices.show', now()->subMinutes(5), ['id' => 77]);

$reqValid = Illuminate\Http\Request::create($validSigned, 'GET');
$reqExpired = Illuminate\Http\Request::create($expiredSigned, 'GET');
$hash = Illuminate\Support\Facades\Hash::make('LaravelRealSecret#99');

echo json_encode([
    'from_primary' => $fromPrimary,
    'from_prev' => $fromPrev,
    'decrypted_by_laravel_prev_key' => $decryptedByLaravel,
    'valid_signed_url' => $validSigned,
    'expired_signed_url' => $expiredSigned,
    'laravel_valid_sig_check' => $urlGen->hasValidSignature($reqValid),
    'laravel_expired_sig_check' => $urlGen->hasValidSignature($reqExpired),
    'bcrypt_hash' => $hash,
]);
"""
            fx_proc = subprocess.run(
                [php_bin, "-r", laravel_gen],
                cwd=str(app_dir),
                env={**env, "APP_ENV": "testing", "LM_PRIMARY_KEY": primary_b64, "LM_PREV_KEY": prev_b64},
                capture_output=True,
                text=True,
                check=True,
            )
            fx = json.loads(fx_proc.stdout)

            self.assertEqual(fx["decrypted_by_laravel_prev_key"], "real-laravel-encrypter-previous")
            self.assertTrue(fx["laravel_valid_sig_check"])
            self.assertFalse(fx["laravel_expired_sig_check"])

            # Verify real Laravel Encrypter payloads in Python (primary + previous_keys rotation + wrong key fail)
            p_res = runner_mod.verify_laravel_crypt_envelope(fx["from_primary"], primary_b64)
            self.assertTrue(p_res["valid"])
            self.assertEqual(p_res["matched_key_role"], "primary")

            r_fail = runner_mod.verify_laravel_crypt_envelope(fx["from_prev"], primary_b64)
            self.assertFalse(r_fail["valid"])
            r_ok = runner_mod.verify_laravel_crypt_envelope(fx["from_prev"], primary_b64, previous_keys=[prev_b64])
            self.assertTrue(r_ok["valid"])
            self.assertEqual(r_ok["matched_key_role"], "previous")

            # Verify real Laravel URL::temporarySignedRoute signatures & expiration in Python
            self.assertTrue(runner_mod.verify_laravel_signed_url(fx["valid_signed_url"], primary_b64)["valid"])
            exp_res = runner_mod.verify_laravel_signed_url(fx["expired_signed_url"], primary_b64)
            self.assertFalse(exp_res["valid"])
            self.assertTrue(exp_res["expired"])

            # Verify tampered signed URL rejected in Python
            tampered_url = fx["valid_signed_url"].replace("/77?", "/78?")
            self.assertFalse(runner_mod.verify_laravel_signed_url(tampered_url, primary_b64)["valid"])

            # Bidirectional: generate CBC payload matching Laravel format via PHP OpenSSL/Python HMAC and decrypt in real Laravel Encrypter
            iv = os.urandom(16)
            iv_b64 = base64.b64encode(iv).decode("ascii")
            # Encrypt exact PHP serialize / string using PHP openssl_encrypt with previous key, build envelope in Python, decrypt in Laravel!
            cipher_b64 = subprocess.run(
                [php_bin, "-r", f"echo openssl_encrypt('target-to-php-rolling', 'aes-256-cbc', base64_decode('{base64.b64encode(prev_bytes).decode()}'), 0, base64_decode('{iv_b64}'));"],
                capture_output=True,
                text=True,
                check=True,
            ).stdout.strip()
            mac_hex = hmac.new(prev_bytes, (iv_b64 + cipher_b64).encode("utf-8"), hashlib.sha256).hexdigest()
            py_envelope = base64.b64encode(json.dumps({"iv": iv_b64, "value": cipher_b64, "mac": mac_hex, "tag": ""}).encode("utf-8")).decode("ascii")

            dec_check = r"""
require __DIR__ . '/vendor/autoload.php';
$primaryBytes = base64_decode(explode('base64:', getenv('LM_PRIMARY_KEY'), 2)[1]);
$prevBytes = base64_decode(explode('base64:', getenv('LM_PREV_KEY'), 2)[1]);
$enc = new Illuminate\Encryption\Encrypter($primaryBytes, 'AES-256-CBC');
$enc->previousKeys([$prevBytes]);
echo $enc->decryptString(getenv('LM_ENVELOPE'));
"""
            dec_out = subprocess.run(
                [php_bin, "-r", dec_check],
                cwd=str(app_dir),
                env={**env, "LM_PRIMARY_KEY": primary_b64, "LM_PREV_KEY": prev_b64, "LM_ENVELOPE": py_envelope},
                capture_output=True,
                text=True,
                check=True,
            ).stdout.strip()
            self.assertEqual(dec_out, "target-to-php-rolling")

            # Verify password hash classification & real audit_laravel_app(run_artisan=True) on booted app
            self.assertTrue(runner_mod.classify_php_password_hash(fx["bcrypt_hash"])["supported"])
            audit = audit_mod.audit_laravel_app(app_dir, run_artisan=True)
            self.assertIn(audit["inventory"]["runtime_info"]["status"], ("completed", "partial"))
            self.assertTrue(audit["inventory"]["state_compatibility"])


if __name__ == "__main__":
    unittest.main()
