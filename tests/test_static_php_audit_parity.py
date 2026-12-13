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

    def test_php8_attributes_heredocs_modular_controllers_and_call_graphs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            app = Path(tmp) / "laravel-app"
            for d in (
                "app/Http/Controllers/Admin",
                "app/Http/Controllers/Api/V1",
                "app/Domains/Billing/Controllers",
                "app/Actions",
                "app/Enums",
                "app/Rules",
                "app/Casts",
                "app/Models",
                "app/Observers",
                "app/Policies",
                "app/Http/Requests",
                "app/Http/Resources",
                "app/Http/Middleware",
                "app/Listeners",
                "app/Exceptions",
                "bootstrap",
                "config",
                "database/migrations",
                "database/factories",
                "database/seeders",
                "Modules/Shop/Http/Controllers",
                "resources/views/pages",
                "lang/en",
                "routes",
            ):
                (app / d).mkdir(parents=True, exist_ok=True)

            (app / "composer.json").write_text(
                json.dumps(
                    {
                        "require": {"laravel/framework": "^11.0", "livewire/volt": "^1.0", "laravel/folio": "^1.0"},
                        "autoload": {"psr-4": {"App\\": "app/", "Modules\\Shop\\": "Modules/Shop/"}},
                    }
                ),
                encoding="utf-8",
            )
            (app / ".env").write_text("DB_CONNECTION=mysql\n", encoding="utf-8")
            (app / "bootstrap" / "app.php").write_text(
                "<?php\nreturn Application::configure(basePath: dirname(__DIR__))->withRouting(web: __DIR__.'/../routes/web.php', api: __DIR__.'/../routes/api.php')->withMiddleware(function ($middleware) { $middleware->append(ForceJson::class); });\n",
                encoding="utf-8",
            )
            (app / "app" / "Enums" / "OrderStatus.php").write_text(
                "<?php\nnamespace App\\Enums;\nenum OrderStatus: string { case Pending = 'pending'; case Paid = 'paid'; }\n",
                encoding="utf-8",
            )
            (app / "app" / "Rules" / "ValidSku.php").write_text(
                "<?php\nnamespace App\\Rules;\nclass ValidSku implements ValidationRule { public function validate($a, $v, $fail): void {} }\n",
                encoding="utf-8",
            )
            (app / "app" / "Casts" / "MoneyCast.php").write_text(
                "<?php\nnamespace App\\Casts;\nclass MoneyCast implements CastsAttributes {}\n",
                encoding="utf-8",
            )
            (app / "app" / "Exceptions" / "Handler.php").write_text(
                "<?php\nnamespace App\\Exceptions;\nclass Handler extends ExceptionHandler { public function register(): void { $this->renderable(fn(DomainException $e) => response()->json([], 422)); } }\n",
                encoding="utf-8",
            )
            (app / "app" / "Models" / "BaseModel.php").write_text(
                "<?php\nnamespace App\\Models;\nabstract class BaseModel extends Model { protected $dateFormat = 'Y-m-d H:i:s.u'; public static function booted(): void { static::addGlobalScope('tenant', fn($q) => $q); } }\n",
                encoding="utf-8",
            )
            (app / "app" / "Models" / "Order.php").write_text(
                """<?php
namespace App\\Models;
use Illuminate\\Database\\Eloquent\\Attributes\\ObservedBy;
use Illuminate\\Database\\Eloquent\\Attributes\\ScopedBy;
use Illuminate\\Database\\Eloquent\\Attributes\\Scope;
use App\\Observers\\OrderObserver;
use App\\Enums\\OrderStatus;
#[ObservedBy([OrderObserver::class])]
#[ScopedBy([ActiveScope::class])]
class Order extends BaseModel {
    const DELETED_AT = 'removed_at';
    protected $appends = ['display_total'];
    protected $touches = ['customer'];
    protected $dispatchesEvents = ['saved' => OrderSaved::class];
    protected $casts = ['meta' => 'array,encrypted', 'status' => OrderStatus::class, 'amount' => \\App\\Casts\\MoneyCast::class];
    public function customer() { return $this->belongsTo(Customer::class, 'customer_id', 'id'); }
    public function tags() { return $this->belongsToMany(Tag::class, 'order_tags')->withPivot(['weight']); }
    protected function displayTotal(): Attribute {
        return Attribute::make(
            get: fn () => '$' . $this->total,
        );
    }
    #[Scope]
    protected function recent($query) { return $query->where('id', '>', 0); }
}
""",
                encoding="utf-8",
            )
            (app / "app" / "Http" / "Controllers" / "Admin" / "OrderController.php").write_text(
                """<?php
namespace App\\Http\\Controllers\\Admin;
use App\\Models\\Order;
class OrderController {
    public function __construct(private readonly BillingService $billing) {}
    public function store(StoreOrderRequest $request) {
        $sql = <<<'SQL'
SELECT 1 # not a comment
SQL;
        return DB::transaction(function () {
            Order::lockForUpdate()->first();
            ProcessOrder::dispatch();
            return $this->billing->charge();
        });
    }
    public function quick(Request $request) {
        Validator::make($request->all(), ['sku' => ['required', new ValidSku()]], ['sku.required' => 'SKU is missing'])->validate();
    }
}
""",
                encoding="utf-8",
            )
            (app / "app" / "Http" / "Controllers" / "Api" / "V1" / "OrderController.php").write_text(
                """<?php
namespace App\\Http\\Controllers\\Api\\V1;
class OrderController {
    public function show(#[CurrentUser] User $user) { return ['ok' => true]; }
}
""",
                encoding="utf-8",
            )
            (app / "app" / "Domains" / "Billing" / "Controllers" / "InvoiceController.php").write_text(
                """<?php
namespace App\\Domains\\Billing\\Controllers;
class InvoiceController {
    public static function middleware(): array { return [new Middleware('auth:sanctum', only: ['__invoke'])]; }
    public function __invoke() { Cache::lock('inv', 10)->get(); return ['inv' => true]; }
}
""",
                encoding="utf-8",
            )
            (app / "app" / "Actions" / "CreateRefundAction.php").write_text(
                "<?php\nnamespace App\\Actions;\nclass CreateRefundAction { public function __invoke() { event(new RefundIssued()); } }\n",
                encoding="utf-8",
            )
            (app / "app" / "Http" / "Requests" / "StoreOrderRequest.php").write_text(
                """<?php
namespace App\\Http\\Requests;
class StoreOrderRequest extends FormRequest {
    public function authorize(): bool { return $this->user()->can('create'); }
    protected function prepareForValidation(): void { $this->merge(['sku' => trim($this->sku)]); }
    public function withValidator($validator): void { $validator->after(fn($v) => null); }
    public function rules(): array {
        if ($this->isMethod('PUT')) {
            return ['notes' => 'nullable|string'];
        }
        return [
            'status' => ['required', Rule::enum(OrderStatus::class)],
            'email' => ['required', Rule::unique('users', 'email')->whereNull('deleted_at')->ignoreModel($this->user)],
            'extra' => Rule::when($this->has('vip'), ['required', 'string'], ['nullable']),
            'secret' => [Password::min(12)->letters()->numbers()->symbols()->uncompromised()],
            'avatar' => [File::types(['png', 'jpg'])->max(2048)],
            'reason' => [Rule::requiredIf(fn() => $this->total > 100)],
        ];
    }
}
""",
                encoding="utf-8",
            )
            (app / "app" / "Http" / "Resources" / "OrderResource.php").write_text(
                """<?php
namespace App\\Http\\Resources;
class OrderResource extends JsonResource {
    public static $wrap = null;
    public function toArray($request): array {
        return array_merge(parent::toArray($request), [
            'status' => $this->status,
            'meta' => ['nested_key' => $this->id],
        ]);
    }
}
""",
                encoding="utf-8",
            )
            (app / "app" / "Listeners" / "HandleOrderSaved.php").write_text(
                "<?php\nnamespace App\\Listeners;\nuse Symfony\\Component\\EventDispatcher\\Attribute\\AsEventListener;\n#[AsEventListener(event: OrderSaved::class)]\nclass HandleOrderSaved implements ShouldQueue { public $queue = 'orders'; public function handle(OrderSaved|OrderPaid $e): void {} }\n",
                encoding="utf-8",
            )
            (app / "app" / "Policies" / "OrderPolicy.php").write_text(
                "<?php\nnamespace App\\Policies;\nclass OrderPolicy { public function before(User $user, string $ability): ?bool { return $user->isAdmin() ? true : null; } public function view(User $u, Order $o): bool { return true; } }\n",
                encoding="utf-8",
            )
            (app / "app" / "Http" / "Middleware" / "HandleInertiaRequests.php").write_text(
                "<?php\nnamespace App\\Http\\Middleware;\nclass HandleInertiaRequests { public function share($r): array { return ['auth' => fn() => $r->user(), 'flash' => ['ok' => true]]; } }\n",
                encoding="utf-8",
            )
            (app / "config" / "hashing.php").write_text(
                "<?php\n// driver can be bcrypt, argon, argon2id\nreturn ['driver' => env('HASH_DRIVER', 'bcrypt')];\n",
                encoding="utf-8",
            )
            (app / "config" / "cors.php").write_text(
                "<?php\nreturn ['supports_credentials' => (bool) env('CORS_CREDENTIALS', true), 'allowed_origins' => array('https://app.example.com')];\n",
                encoding="utf-8",
            )
            (app / "routes" / "web.php").write_text(
                "<?php\nRoute::pattern('id', '[0-9]+');\nRoute::get('/items/{id}', [\\App\\Http\\Controllers\\Admin\\OrderController::class, 'quick']);\nRoute::get('/posts/{post?}', \\App\\Domains\\Billing\\Controllers\\InvoiceController::class);\nrequire __DIR__ . '/extra.php';\n",
                encoding="utf-8",
            )
            (app / "routes" / "extra.php").write_text(
                "<?php\nRoute::view('/about', 'about');\n",
                encoding="utf-8",
            )
            (app / "routes" / "api.php").write_text(
                "<?php\nRoute::apiResource('orders', \\App\\Http\\Controllers\\Api\\V1\\OrderController::class)->shallow()->withTrashed()->parameters(['orders' => 'order_uuid']);\n",
                encoding="utf-8",
            )
            (app / "lang" / "en" / "validation.php").write_text("<?php\nreturn ['required' => 'Custom req'];\n", encoding="utf-8")
            (app / "resources" / "views" / "pages" / "index.blade.php").write_text("@volt('counter')\n<div>hi</div>\n", encoding="utf-8")
            (app / "Modules" / "Shop" / "Http" / "Controllers" / "ShopController.php").write_text(
                "<?php\nnamespace Modules\\Shop\\Http\\Controllers;\nclass ShopController { public function index() { return []; } }\n",
                encoding="utf-8",
            )
            (app / "database" / "factories" / "OrderFactory.php").write_text("<?php\nclass OrderFactory {}\n", encoding="utf-8")
            (app / "database" / "seeders" / "OrderSeeder.php").write_text("<?php\nclass OrderSeeder {}\n", encoding="utf-8")
            (app / "database" / "migrations" / "2026_01_01_000001_create_orders.php").write_text(
                """<?php
Schema::create('orders', function (Blueprint $table) {
    $table->id();
    $table->tinyIncrements('tiny_seq');
    $table->string('email')->comment('nullable unique ignored');
    $table->decimal('tax', places: 4, total: 12);
    $table->enum('status', array_column(OrderStatus::cases(), 'value'));
    $table->foreignId('customer_id')->constrained('customers', 'cust_id')->cascadeOnDelete();
    $table->dateTimeTz('ordered_at');
    $table->timestamps(6);
    $table->unique(DB::raw('lower(email)'), 'orders_lower_email_uk');
});
DB::statement("ALTER TABLE orders ADD CONSTRAINT chk_tax CHECK (tax >= 0)");
""",
                encoding="utf-8",
            )

            res = audit_mod.audit_laravel_app(app, run_artisan=False)
            inv = res["inventory"]
            db = res["database"]

            # Cross-module keys in inventory.json
            self.assertIn("resources/views/pages/index.blade.php", inv["views"])
            self.assertEqual(inv["views"], inv["blade_views"])
            self.assertIn("app/Rules/ValidSku.php", inv["rules"])
            self.assertIn("app/Exceptions/Handler.php", inv["exceptions"])
            self.assertIn("database/seeders/OrderSeeder.php", inv["seeders"])
            self.assertIn("database/factories/OrderFactory.php", inv["factories"])
            self.assertTrue(any("Modules/Shop" in p for p in inv["modular_files"]))

            # Controller FQCN disambiguation, modular controllers, inline validation rules, and call graphs
            ctrls = inv["controller_actions"]
            self.assertIn("App\\Http\\Controllers\\Admin\\OrderController", ctrls)
            self.assertIn("App\\Http\\Controllers\\Api\\V1\\OrderController", ctrls)
            self.assertIn("InvoiceController", ctrls)
            self.assertIn("CreateRefundAction", ctrls)
            admin_ctrl = ctrls["App\\Http\\Controllers\\Admin\\OrderController"]
            self.assertTrue(admin_ctrl["methods"]["store"]["db_transaction"])
            self.assertIn("lockForUpdate", admin_ctrl["methods"]["store"]["locks"])
            self.assertIn("ProcessOrder", admin_ctrl["methods"]["store"]["dispatched_jobs"])
            self.assertIn("BillingService->charge", admin_ctrl["methods"]["store"]["service_calls"])
            # Validator::make rules extracted instead of error messages array
            self.assertEqual(admin_ctrl["methods"]["quick"]["inline_rules"]["sku"], "required|custom_rule:ValidSku")

            # FormRequest & validation extraction
            req_rules = inv["request_rules"]["app/Http/Requests/StoreOrderRequest.php"]
            req_meta = inv["request_metadata"]["app/Http/Requests/StoreOrderRequest.php"]
            self.assertIn("OrderStatus", req_rules["status"])
            self.assertIn("pending", req_meta["enum_values"]["status"])
            self.assertIn("unique:users,email", req_rules["email"])
            self.assertIn("deleted_at,NULL", req_rules["email"])
            self.assertTrue(req_meta["has_prepare_for_validation"])
            self.assertTrue(req_meta["has_with_validator"])
            self.assertIn("PUT", req_meta["method_conditional_rules"])

            # Deep Eloquent & PHP 8 attributes
            order_model = inv["model_details"]["app/Models/Order.php"]
            self.assertIn("OrderObserver", order_model["observed_by"])
            self.assertIn("ActiveScope", order_model["scoped_by"])
            self.assertIn("tenant", order_model["global_scopes"])
            self.assertIn("recent", order_model["scopes"])
            self.assertEqual(order_model["deleted_at_column"], "removed_at")
            self.assertEqual(order_model["date_format"], "Y-m-d H:i:s.u")
            self.assertIn("customer", order_model["touches"])
            self.assertIn("saved", order_model["dispatches_events"])
            self.assertEqual(order_model["casts"]["meta"], "array,encrypted")
            self.assertTrue(any("display" in str(a).lower() for a in order_model["accessors_mutators"]))
            self.assertTrue(any(r["name"] == "tags" and r["pivot_table"] == "order_tags" for r in order_model["relationship_details"]))

            # Routes, API resources, listeners, policies, frontend, hashing false positive fix
            self.assertTrue(any(r["uri"] == "/about" for r in inv["routes"]))
            item_route = next(r for r in inv["routes"] if r["uri"] == "/items/{id}")
            self.assertEqual(item_route["where"]["id"], "[0-9]+")
            self.assertTrue(any("order_uuid" in r["uri"] for r in inv["routes"] if "orders" in r["uri"]))
            order_res = next(r for r in inv["resource_details"] if r["file"] == "app/Http/Resources/OrderResource.php")
            self.assertIsNone(order_res["wrap"])
            self.assertTrue(order_res["wrap_disabled"])
            self.assertTrue(order_res["extends_parent_to_array"])
            self.assertIn("meta.nested_key", order_res["nested_wire_keys"])
            self.assertTrue(inv["roles_permissions"]["policy_hooks"]["app/Policies/OrderPolicy.php"]["has_before"])
            self.assertTrue(any(l["file"] == "app/Listeners/HandleOrderSaved.php" and "OrderSaved" in l["events"] for l in inv["listener_details"]))
            self.assertNotIn("argon2i", inv["data_compatibility"]["auth_tokens"]["hash_algorithm_hints"])
            self.assertTrue(inv["config_policies"]["cors_supports_credentials"])
            self.assertTrue(inv["frontend_stack"]["uses_volt"])
            self.assertTrue(inv["frontend_stack"]["uses_folio"])
            self.assertIn("auth", inv["frontend_stack"]["inertia_shared_props"])
            self.assertIn("lang/en/validation.php", inv["localization"]["validation_files"])

            # Hardened Blueprint + FK/CHECK dual keys
            tbl = db["effective_schema"]["orders"]
            self.assertEqual(tbl["columns"]["tax"]["type"], "NUMERIC(12,4)")
            self.assertTrue(tbl["columns"]["email"]["notnull"])
            self.assertEqual(tbl["columns"]["tiny_seq"]["type"], "TINYINT UNSIGNED")
            self.assertEqual(tbl["columns"]["ordered_at"]["type"], "TIMESTAMPTZ")
            self.assertEqual(tbl["columns"]["status"]["type"], "ENUM('pending','paid')")
            self.assertEqual(tbl["foreign_keys"][0]["references"], ["cust_id"])
            self.assertEqual(tbl["foreign_keys"][0]["referenced_columns"], ["cust_id"])
            self.assertTrue(any("chk_tax" in str(c.get("name", "")) for c in tbl["checks"]))
            self.assertIn("tax >= 0", tbl["check_constraints"])

    def test_legacy_routes_models_squashed_dumps_and_cutover_config_parity(self) -> None:
        planner_mod = _load("planner_parity_check", "engine/migration-planner/planner.py")
        discover_mod = _load("discover_parity_check", "engine/framework-intelligence/discover.py")

        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            app = ws / "legacy-php"
            for rel in (
                "app/Models",
                "app/Traits",
                "app/Http/Controllers/Api",
                "app/Http/Controllers/Web",
                "app/Domains/Billing/Requests",
                "app/Domains/Billing/Policies",
                "app/Jobs",
                "app/Mail",
                "app/Providers",
                "bootstrap",
                "config",
                "database/migrations",
                "database/schema",
                "routes",
            ):
                (app / rel).mkdir(parents=True, exist_ok=True)
            (app / "composer.json").write_text(json.dumps({"require": {"laravel/framework": "^11.0"}}), encoding="utf-8")
            (app / ".env").write_text("DB_CONNECTION=mysql\nSESSION_COOKIE=erp_sess\nREDIS_PREFIX=erp_cache_\n", encoding="utf-8")
            (app / "config" / "app.php").write_text("<?php return ['cipher' => 'AES-256-CBC', 'timezone' => 'UTC'];\n", encoding="utf-8")
            (app / "config" / "database.php").write_text(
                "<?php return ['default' => env('DB_CONNECTION', 'mysql'), 'connections' => ['mysql' => ['driver' => 'mysql', 'prefix' => 'erp_']], 'redis' => ['options' => ['prefix' => env('REDIS_PREFIX', 'laravel_database_')]]];\n",
                encoding="utf-8",
            )
            (app / "config" / "auth.php").write_text(
                "<?php return ['defaults' => ['guard' => 'admin'], 'guards' => ['web' => ['driver' => 'session', 'provider' => 'users'], 'admin' => ['driver' => 'session', 'provider' => 'admins']], 'providers' => ['admins' => ['driver' => 'eloquent', 'model' => App\\\\Models\\\\Admin::class]], 'passwords' => ['admins' => ['table' => 'admin_password_resets']]];\n",
                encoding="utf-8",
            )
            (app / "config" / "session.php").write_text(
                "<?php return ['driver' => 'redis', 'cookie' => env('SESSION_COOKIE', 'laravel_session'), 'domain' => '.example.com', 'serialization' => 'json'];\n",
                encoding="utf-8",
            )
            (app / "config" / "cache.php").write_text("<?php return ['default' => 'redis', 'prefix' => 'erp_c_'];\n", encoding="utf-8")
            (app / "bootstrap" / "app.php").write_text(
                "<?php\nreturn Application::configure(basePath: dirname(__DIR__))->withRouting(web: __DIR__.'/../routes/web.php', api: __DIR__.'/../routes/api_v2.php')->withMiddleware(function ($middleware) { $middleware->statefulApi(); $middleware->throttleWithRedis(); });\n",
                encoding="utf-8",
            )
            (app / "app" / "Providers" / "AppServiceProvider.php").write_text(
                "<?php\nnamespace App\\Providers;\nuse Illuminate\\Database\\Eloquent\\Relations\\Relation;\nuse App\\Models\\User;\nclass AppServiceProvider { public function boot(): void { Relation::enforceMorphMap(['usr' => User::class]); } }\n",
                encoding="utf-8",
            )
            (app / "app" / "Traits" / "AuditFields.php").write_text(
                "<?php\nnamespace App\\Traits;\ntrait AuditFields { use \\Illuminate\\Database\\Eloquent\\SoftDeletes; protected $casts = ['meta' => 'array']; }\n",
                encoding="utf-8",
            )
            (app / "app" / "Models" / "BaseModel.php").write_text(
                "<?php\nnamespace App\\Models;\nclass BaseModel extends Model { protected $guarded = []; }\n",
                encoding="utf-8",
            )
            (app / "app" / "Models" / "Person.php").write_text(
                "<?php\nnamespace App\\Models;\nuse Illuminate\\Database\\Eloquent\\Concerns\\HasUuids;\nclass Person extends BaseModel { use HasUuids, \\App\\Traits\\AuditFields; protected $primaryKey = 'id'; public function uniqueIds(): array { return ['public_id']; } }\n",
                encoding="utf-8",
            )
            (app / "app" / "Http" / "Controllers" / "Api" / "OrderController.php").write_text(
                "<?php\nnamespace App\\Http\\Controllers\\Api;\nclass OrderController { public function show($id) { if (!$id) { return response()->json(['message' => 'Not found'], 404); } return response()->json(['order' => ['id' => $id]], 200); } }\n",
                encoding="utf-8",
            )
            (app / "app" / "Http" / "Controllers" / "Web" / "OrderController.php").write_text(
                "<?php\nnamespace App\\Http\\Controllers\\Web;\nclass OrderController { public function index() { return view('orders.index'); } }\n",
                encoding="utf-8",
            )
            (app / "app" / "Domains" / "Billing" / "Requests" / "StoreInvoiceRequest.php").write_text(
                "<?php\nnamespace App\\Domains\\Billing\\Requests;\nclass StoreInvoiceRequest extends FormRequest { public function rules(): array { return ['sku' => 'required|not_regex:/^(a|b)$/|max:20']; } }\n",
                encoding="utf-8",
            )
            (app / "app" / "Domains" / "Billing" / "Policies" / "InvoicePolicy.php").write_text(
                "<?php\nnamespace App\\Domains\\Billing\\Policies;\nclass InvoicePolicy { public function update($u, $inv): bool { return true; } }\n",
                encoding="utf-8",
            )
            (app / "app" / "Jobs" / "SyncLedger.php").write_text("<?php\nclass SyncLedger implements ShouldQueue { public function handle(): void {} }\n", encoding="utf-8")
            (app / "app" / "Mail" / "InvoiceMail.php").write_text("<?php\nclass InvoiceMail extends Mailable { public function envelope() { return new Envelope(subject: 'Inv'); } }\n", encoding="utf-8")
            (app / "routes" / "web.php").write_text(
                "<?php\nRoute::get('/ping', ['as' => 'ping.check', 'middleware' => [RoleMiddleware::class . ':admin'], 'uses' => 'Web\\\\OrderController@index']);\nRoute::resource('orders', 'OrderController');\nRoute::redirect('/go-old', '/ping');\nRoute::get('/void-cb', function (): void { return; });\n",
                encoding="utf-8",
            )
            (app / "routes" / "api_v2.php").write_text(
                "<?php\nRoute::prefix('api/v2')->group(static function (): void { Route::apiResource('statuses', \\App\\Http\\Controllers\\Api\\OrderController::class); });\n",
                encoding="utf-8",
            )
            (app / "routes" / "console.php").write_text(
                "<?php\nArtisan::command('erp:reconcile {id}', function () {})->purpose('Reconcile ERP');\nSchedule::command('erp:reconcile')->twiceDailyAt(1, 13, 15);\n",
                encoding="utf-8",
            )
            (app / "database" / "schema" / "mysql-schema.sql").write_text(
                "CREATE TABLE `people` (`id` bigint NOT NULL AUTO_INCREMENT, PRIMARY KEY (`id`));\n"
                "INSERT INTO `migrations` VALUES (1,'2020_01_01_000000_create_people_table',1);\n",
                encoding="utf-8",
            )
            (app / "database" / "migrations" / "2024_01_01_000000_create_temp_table.php").write_text(
                "<?php\nSchema::connection('billing')->create('temp_logs', static function (Blueprint $table): void { $table->id(); $table->string('legacy'); $table->string('gone'); });\n"
                "DB::statement('ALTER TABLE temp_logs RENAME COLUMN legacy TO notes');\n",
                encoding="utf-8",
            )
            (app / "database" / "migrations" / "2024_01_02_000000_drop_temp_and_build_invoices.php").write_text(
                "<?php\nSchema::dropIfExists('temp_logs');\n"
                "Schema::create('invoices', static function (Blueprint $table) { $table->id(); $table->unsignedBigInteger('person_id'); $table->string('dead_a'); $table->string('dead_b'); $table->dropColumns(['dead_a', 'dead_b']); $table->foreign('person_id')->on('people')->references('id')->cascadeOnDelete(); });\n",
                encoding="utf-8",
            )

            audit_res = audit_mod.audit_laravel_app(app, ws / ".laravel-migrate" / "audit")
            inv = audit_res["inventory"]
            db = audit_res["database"]

            self.assertIn("2020_01_01_000000_create_people_table", [m["migration_id"] for m in db["migration_history"]])
            self.assertEqual(db["driver"], "mysql")
            self.assertEqual(db["table_prefix"], "erp_")
            self.assertNotIn("temp_logs", db["created_tables"])
            inv_tbl = db["effective_schema"]["invoices"]
            self.assertIn("person_id", inv_tbl["columns"])
            self.assertNotIn("dead_a", inv_tbl["columns"])
            self.assertEqual(inv_tbl["foreign_keys"][0]["table"], "people")
            self.assertEqual(inv_tbl["foreign_keys"][0]["references"], ["id"])

            self.assertEqual(inv["data_compatibility"]["morph_map"]["usr"], "App\\Models\\User")
            self.assertTrue(inv["mailables"])
            self.assertEqual(inv["tenancy_and_databases"]["default_driver"], "mysql")

            person = inv["model_details"]["app/Models/Person.php"]
            self.assertEqual(person["table"], "people")
            self.assertTrue(person["soft_deletes"])
            self.assertEqual(person["casts"]["meta"], "array")
            self.assertEqual(person["key_strategy"], "auto_increment_int")

            req_r = inv["request_rules"]["app/Domains/Billing/Requests/StoreInvoiceRequest.php"]
            self.assertEqual(req_r["sku"], "required|not_regex:/^(a|b)$/|max:20")
            self.assertIn("app/Domains/Billing/Policies/InvoicePolicy.php", inv["policies"])

            api_show = next(r for r in inv["routes"] if r["uri"] == "/api/v2/statuses/{id}" or r["uri"] == "/api/v2/statuses/{status}")
            self.assertFalse(api_show["uri"].startswith("/api/api/"))
            ping_rt = next(r for r in inv["routes"] if r["uri"] == "/ping")
            self.assertIn("RoleMiddleware:admin", ping_rt["middleware"])
            self.assertEqual(inv["controller_actions"]["App\\Http\\Controllers\\Api\\OrderController"]["methods"]["show"]["response_wrapper"], "order")

            self.assertEqual(inv["config_policies"]["auth_config"]["default_guard"], "admin")
            self.assertEqual(inv["config_policies"]["session_config"]["cookie"], "erp_sess")
            self.assertEqual(inv["config_policies"]["session_config"]["serialization"], "json")
            self.assertEqual(inv["config_policies"]["redis_prefix"], "erp_cache_")
            self.assertTrue(inv["config_policies"]["laravel11_stateful_api"])
            self.assertTrue(inv["config_policies"]["throttle_with_redis"])
            self.assertTrue(any(c["name"] == "erp:reconcile" for c in inv["command_details"]))
            self.assertIn("twiceDailyAt(1, 13, 15)", inv["schedules"][0]["frequencies"])

            plan_res = planner_mod.generate_migration_plan(
                audit_dir=ws / ".laravel-migrate" / "audit",
                target_kind="go",
                target_path=ws / "go-target",
                framework_intel_dir=ws / ".laravel-migrate" / "fi",
                contracts_dir=ws / ".laravel-migrate" / "contracts",
                output_dir=ws / ".laravel-migrate" / "plans" / "go",
                source_dir=app,
            )
            plan_json = json.loads((ws / ".laravel-migrate" / "plans" / "go" / "plan.json").read_text(encoding="utf-8"))
            self.assertIn("queues", [f["feature"] for f in plan_json["features"]])
            statuses_feat = next(f for f in plan_json["features"] if f["feature"] == "statuses")
            self.assertIn("app/Http/Controllers/Api/OrderController.php", statuses_feat["source"]["files"])
            self.assertNotIn("app/Http/Controllers/Web/OrderController.php", statuses_feat["source"]["files"])
            self.assertTrue((ws / ".laravel-migrate" / "plans" / "go" / "plan.json").is_file())

            # Verify Cargo workspace inheritance resolves edition & rust-version cleanly
            rs_ws = ws / "rust-ws"
            rs_crate = rs_ws / "crates" / "app"
            rs_crate.mkdir(parents=True, exist_ok=True)
            (rs_ws / "Cargo.toml").write_text('[workspace.package]\nedition = "2024"\nrust-version = "1.87"\n', encoding="utf-8")
            (rs_crate / "Cargo.toml").write_text('[package]\nname = "app"\nedition.workspace = true\nrust-version.workspace = true\n', encoding="utf-8")
            v_info = discover_mod.extract_version_info(rs_crate, "rust")
            self.assertEqual(v_info["language_edition"], "2024")
            self.assertEqual(v_info["language_version"], "1.87")


if __name__ == "__main__":
    unittest.main()
