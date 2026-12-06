"""Shared legacy Laravel ERP fixture with SQL schema dump, array validation, $hidden, SoftDeletes & async tasks."""

from __future__ import annotations

import json
from pathlib import Path


def _write_legacy_erp_fixture(php_dir: Path) -> None:
    """Create a realistic legacy Laravel PHP app with SQL dump, array validation, $hidden, SoftDeletes & async."""
    (php_dir / "app" / "Models").mkdir(parents=True, exist_ok=True)
    (php_dir / "app" / "Http" / "Controllers").mkdir(parents=True, exist_ok=True)
    (php_dir / "app" / "Http" / "Requests").mkdir(parents=True, exist_ok=True)
    (php_dir / "app" / "Console" / "Commands").mkdir(parents=True, exist_ok=True)
    (php_dir / "app" / "Jobs").mkdir(parents=True, exist_ok=True)
    (php_dir / "database" / "schema").mkdir(parents=True, exist_ok=True)
    (php_dir / "database" / "migrations").mkdir(parents=True, exist_ok=True)
    (php_dir / "routes").mkdir(parents=True, exist_ok=True)

    (php_dir / "composer.json").write_text(
        json.dumps(
            {
                "name": "acme/legacy-erp",
                "require": {
                    "php": "^8.2",
                    "laravel/framework": "^11.0",
                    "laravel/sanctum": "^4.0",
                },
            },
            indent=2,
        ),
        encoding="utf-8",
    )

    # M68: Schema SQL dump (historical tables squashed)
    (php_dir / "database" / "schema" / "pgsql-schema.sql").write_text(
        """
CREATE TABLE public.users (
    id bigint NOT NULL,
    name character varying(255) NOT NULL,
    email character varying(255) NOT NULL,
    password character varying(255) NOT NULL,
    remember_token character varying(100),
    created_at timestamp(0) without time zone,
    updated_at timestamp(0) without time zone,
    PRIMARY KEY (id),
    CONSTRAINT users_email_unique UNIQUE (email)
);
CREATE TABLE public.tenants (
    id bigint NOT NULL,
    slug character varying(80) NOT NULL,
    PRIMARY KEY (id)
);
""",
        encoding="utf-8",
    )

    # Incremental migration on top of SQL dump
    (php_dir / "database" / "migrations" / "2025_01_10_000001_create_orders_table.php").write_text(
        """<?php
use Illuminate\\Database\\Migrations\\Migration;
use Illuminate\\Database\\Schema\\Blueprint;
use Illuminate\\Support\\Facades\\DB;
use Illuminate\\Support\\Facades\\Schema;

return new class extends Migration {
    public function up(): void {
        Schema::create('orders', function (Blueprint $table) {
            $table->id();
            $table->string('tenant_id', 64)->default('default');
            $table->string('reference', 80)->unique();
            $table->string('internal_note', 255)->nullable();
            $table->enum('status', ['pending', 'paid', 'cancelled'])->default('pending');
            $table->decimal('subtotal', 12, 2);
            $table->decimal('tax', 12, 2)->default('0.00');
            $table->decimal('total', 12, 2)->storedAs('subtotal + tax');
            $table->timestamps();
            $table->softDeletes();
            $table->index(['tenant_id', 'status'], 'orders_tenant_status_idx');
        });
        DB::statement("ALTER TABLE orders ADD CONSTRAINT orders_subtotal_positive CHECK (subtotal >= 0)");
    }
};
""",
        encoding="utf-8",
    )

    (php_dir / "app" / "Models" / "User.php").write_text(
        """<?php
namespace App\\Models;
use Illuminate\\Foundation\\Auth\\User as Authenticatable;
use Laravel\\Sanctum\\HasApiTokens;

class User extends Authenticatable {
    use HasApiTokens;
    protected $fillable = ['name', 'email', 'password'];
    protected $hidden = ['password', 'remember_token'];
}
""",
        encoding="utf-8",
    )

    (php_dir / "app" / "Models" / "Order.php").write_text(
        """<?php
namespace App\\Models;
use Illuminate\\Database\\Eloquent\\Model;
use Illuminate\\Database\\Eloquent\\SoftDeletes;

class Order extends Model {
    use SoftDeletes;
    protected $fillable = ['tenant_id', 'reference', 'internal_note', 'status', 'subtotal', 'tax'];
    protected $hidden = ['internal_note'];
}
""",
        encoding="utf-8",
    )

    # M68: Array-syntax validation + Rule::unique()->ignore()
    (php_dir / "app" / "Http" / "Requests" / "UpdateOrderRequest.php").write_text(
        """<?php
namespace App\\Http\\Requests;
use Illuminate\\Foundation\\Http\\FormRequest;
use Illuminate\\Validation\\Rule;

class UpdateOrderRequest extends FormRequest {
    public function rules(): array {
        return [
            'reference' => [
                'required',
                'string',
                'max:80',
                Rule::unique('orders', 'reference')->ignore($this->route('order')),
            ],
            'status' => ['required', Rule::in(['pending', 'paid', 'cancelled'])],
            'subtotal' => ['required', 'numeric', 'min:0'],
        ];
    }
}
""",
        encoding="utf-8",
    )

    # M68: Controller with inline validate + paginate
    (php_dir / "app" / "Http" / "Controllers" / "OrderController.php").write_text(
        """<?php
namespace App\\Http\\Controllers;
use App\\Models\\Order;
use Illuminate\\Http\\Request;

class OrderController extends Controller {
    public function index(Request $request) {
        return Order::query()->latest('id')->paginate(15);
    }

    public function store(Request $request) {
        $validated = $request->validate([
            'reference' => ['required', 'string', 'max:80', 'unique:orders,reference'],
            'subtotal' => 'required|numeric|min:0',
        ]);
        return response()->json(Order::create($validated), 201);
    }
}
""",
        encoding="utf-8",
    )

    (php_dir / "app" / "Console" / "Commands" / "PruneStaleOrders.php").write_text(
        """<?php
namespace App\\Console\\Commands;
use Illuminate\\Console\\Command;

class PruneStaleOrders extends Command {
    protected $signature = 'orders:prune';
    protected $description = 'Archive stale unpaid orders';
    public function handle(): int { return 0; }
}
""",
        encoding="utf-8",
    )

    (php_dir / "app" / "Jobs" / "DispatchOrderReceipt.php").write_text(
        """<?php
namespace App\\Jobs;
use Illuminate\\Contracts\\Queue\\ShouldQueue;

class DispatchOrderReceipt implements ShouldQueue {
    public int $tries = 3;
    public string $queue = 'emails';
    public function handle(): void {}
}
""",
        encoding="utf-8",
    )

    (php_dir / "routes" / "api.php").write_text(
        """<?php
use App\\Http\\Controllers\\OrderController;
use Illuminate\\Support\\Facades\\Route;

Route::middleware('auth:sanctum')->group(function () {
    Route::apiResource('orders', OrderController::class);
});
""",
        encoding="utf-8",
    )

    (php_dir / "routes" / "console.php").write_text(
        """<?php
use Illuminate\\Support\\Facades\\Schedule;
Schedule::command('orders:prune')->daily()->withoutOverlapping()->onOneServer();
""",
        encoding="utf-8",
    )
