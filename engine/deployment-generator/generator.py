#!/usr/bin/env python3
"""M6 Deployment Artifact Generator & Operational Readiness Verifier."""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

ENGINE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ENGINE_DIR / "target-adapters"))

from adapter import check_php_independence  # noqa: E402


REQUIRED_DEPLOYMENT_FILES = (
    "Dockerfile",
    "docker-compose.yml",
    "production.env.example",
    "workers/worker.conf",
    "scheduler/cron",
    "health-checks/verify-health.sh",
    "ci/ci.yml",
    "cutover-checklist.md",
    "rollback.md",
)

SECRET_KEY_RE = re.compile(r"(KEY|SECRET|PASSWORD|PASS|TOKEN|CREDENTIAL|PRIVATE)", re.IGNORECASE)


def _detect_toolchain_and_assets(target_dir: Path, kind: str) -> dict[str, Any]:
    """Inspect target go.mod / Cargo.toml / rust-toolchain.toml / runtime dirs instead of guessing versions."""
    go_version = "1.25"
    rust_version = "1.85"
    if kind == "go":
        go_mod = target_dir / "go.mod"
        if go_mod.is_file():
            m = re.search(r"^\s*go\s+(\d+\.\d+)(?:\.\d+)?", go_mod.read_text(encoding="utf-8", errors="replace"), re.MULTILINE)
            if m:
                go_version = m.group(1)
    else:
        for rt_file in (target_dir / "rust-toolchain.toml", target_dir / "rust-toolchain"):
            if rt_file.is_file():
                m = re.search(r'channel\s*=\s*["\'](\d+\.\d+(?:\.\d+)?)["\']', rt_file.read_text(encoding="utf-8", errors="replace"))
                if m:
                    rust_version = m.group(1)
                    break
        cargo = target_dir / "Cargo.toml"
        if rust_version == "1.85" and cargo.is_file():
            m = re.search(r'rust-version\s*=\s*["\'](\d+\.\d+(?:\.\d+)?)["\']', cargo.read_text(encoding="utf-8", errors="replace"))
            if m:
                rust_version = m.group(1)

    has_package_json = (target_dir / "package.json").is_file()
    if (target_dir / "pnpm-lock.yaml").is_file():
        pkg_manager = "pnpm"
        pkg_copy = "COPY package.json pnpm-lock.yaml ./\n"
        pkg_install = "RUN corepack enable && pnpm install --frozen-lockfile\n"
        pkg_build = "RUN pnpm run build\n"
    elif (target_dir / "yarn.lock").is_file():
        pkg_manager = "yarn"
        pkg_copy = "COPY package.json yarn.lock ./\n"
        pkg_install = "RUN corepack enable && yarn install --frozen-lockfile\n"
        pkg_build = "RUN yarn build\n"
    elif (target_dir / "bun.lockb").is_file() or (target_dir / "bun.lock").is_file():
        pkg_manager = "bun"
        pkg_copy = "COPY package.json bun.lock* ./\n"
        pkg_install = "RUN npm install -g bun && bun install --frozen-lockfile\n"
        pkg_build = "RUN bun run build\n"
    elif (target_dir / "package-lock.json").is_file():
        pkg_manager = "npm"
        pkg_copy = "COPY package.json package-lock.json ./\n"
        pkg_install = "RUN npm ci\n"
        pkg_build = "RUN npm run build\n"
    else:
        pkg_manager = "npm"
        pkg_copy = "COPY package.json ./\n"
        pkg_install = "RUN npm install\n"
        pkg_build = "RUN npm run build\n"

    cgo_enabled = "0"
    if kind == "go" and (target_dir / "go.mod").is_file():
        gomod_text = (target_dir / "go.mod").read_text(encoding="utf-8", errors="replace")
        if "mattn/go-sqlite3" in gomod_text or "CGO_ENABLED=1" in gomod_text:
            cgo_enabled = "1"

    runtime_dirs = [d for d in ("resources", "database", "config", "public") if (target_dir / d).is_dir()]
    return {
        "go_version": go_version,
        "rust_version": rust_version,
        "has_package_json": has_package_json,
        "pkg_manager": pkg_manager,
        "pkg_copy": pkg_copy,
        "pkg_install": pkg_install,
        "pkg_build": pkg_build,
        "cgo_enabled": cgo_enabled,
        "runtime_dirs": runtime_dirs,
    }


def _render_dockerfile(
    kind: str,
    app_name: str,
    toolchain: dict[str, Any] | None = None,
    has_vite: bool = False,
) -> str:
    tc = toolchain or {
        "go_version": "1.25",
        "rust_version": "1.85",
        "has_package_json": False,
        "pkg_manager": "npm",
        "pkg_copy": "COPY package.json package-lock.json* ./\n",
        "pkg_install": "RUN npm ci\n",
        "pkg_build": "RUN npm run build\n",
        "cgo_enabled": "0",
        "runtime_dirs": [],
    }
    asset_stage = ""
    copy_vite = ""
    if has_vite and tc.get("has_package_json"):
        asset_stage = (
            "FROM node:22-bookworm-slim AS frontend\n"
            "WORKDIR /app\n"
            + tc.get("pkg_copy", "COPY package.json ./\n")
            + tc.get("pkg_install", "RUN npm install\n")
            + "COPY . .\n"
            + tc.get("pkg_build", "RUN npm run build\n")
            + "\n"
        )
        copy_vite = "COPY --from=frontend /app/public/build ./public/build\n"

    if kind == "go":
        cgo = tc.get("cgo_enabled", "0")
        cgo_builder_setup = (
            "RUN apt-get update && apt-get install -y --no-install-recommends gcc libc6-dev && rm -rf /var/lib/apt/lists/*\n"
            if cgo == "1"
            else ""
        )
        runtime_base = (
            "FROM debian:bookworm-slim\n"
            "RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates && rm -rf /var/lib/apt/lists/*\n"
            if cgo == "1"
            else "FROM gcr.io/distroless/base-debian12\n"
        )
        return (
            asset_stage
            + f"FROM golang:{tc['go_version']}-bookworm AS builder\n"
            "WORKDIR /app\n"
            + cgo_builder_setup
            + "COPY go.mod go.sum* ./\n"
            "RUN go mod download\n"
            "COPY . .\n"
            f"RUN CGO_ENABLED={cgo} go build -o /out/{app_name} .\n\n"
            + runtime_base
            + "WORKDIR /app\n"
            f"COPY --from=builder /out/{app_name} /usr/local/bin/{app_name}\n"
            + copy_vite
            + "EXPOSE 8080\n"
            f'ENTRYPOINT ["/usr/local/bin/{app_name}"]\n'
        )

    copy_dirs = "".join(f"COPY {d} ./{d}\n" for d in tc.get("runtime_dirs") or ())
    copy_runtime_dirs = "".join(f"COPY --from=builder /app/{d} ./{d}\n" for d in tc.get("runtime_dirs") or ())
    return (
        asset_stage
        + f"FROM rust:{tc['rust_version']}-bookworm AS builder\n"
        "WORKDIR /app\n"
        "COPY Cargo.toml Cargo.lock* ./\n"
        "COPY src ./src\n"
        + copy_dirs
        + "RUN cargo build --release\n\n"
        "FROM debian:bookworm-slim\n"
        "RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates && rm -rf /var/lib/apt/lists/*\n"
        "WORKDIR /app\n"
        f"COPY --from=builder /app/target/release/{app_name} /usr/local/bin/{app_name}\n"
        + copy_runtime_dirs
        + copy_vite
        + "EXPOSE 8080\n"
        f'ENTRYPOINT ["/usr/local/bin/{app_name}"]\n'
    )


def _render_compose(app_name: str, db_driver: str) -> str:
    db_service = ""
    depends_db = ""
    if db_driver in ("pgsql", "postgres", "postgresql"):
        db_service = (
            "  db:\n"
            "    image: postgres:16-alpine\n"
            "    environment:\n"
            "      POSTGRES_DB: ${DB_DATABASE:-app}\n"
            "      POSTGRES_USER: ${DB_USERNAME:-app}\n"
            "      POSTGRES_PASSWORD: ${DB_PASSWORD:?set DB_PASSWORD in .env}\n"
            "    healthcheck:\n"
            '      test: ["CMD-SHELL", "pg_isready -U ${DB_USERNAME:-app} -d ${DB_DATABASE:-app}"]\n'
            "      interval: 5s\n"
            "      timeout: 3s\n"
            "      retries: 10\n"
            "    volumes:\n"
            "      - db_data:/var/lib/postgresql/data\n"
        )
        depends_db = "      db:\n        condition: service_healthy\n"
    elif db_driver in ("mysql", "mariadb"):
        db_service = (
            "  db:\n"
            "    image: mysql:8.4\n"
            "    environment:\n"
            "      MYSQL_DATABASE: ${DB_DATABASE:-app}\n"
            "      MYSQL_USER: ${DB_USERNAME:-app}\n"
            "      MYSQL_PASSWORD: ${DB_PASSWORD:?set DB_PASSWORD in .env}\n"
            "      MYSQL_ROOT_PASSWORD: ${DB_ROOT_PASSWORD:?set DB_ROOT_PASSWORD in .env}\n"
            "    healthcheck:\n"
            '      test: ["CMD", "mysqladmin", "ping", "-h", "127.0.0.1"]\n'
            "      interval: 5s\n"
            "      timeout: 3s\n"
            "      retries: 10\n"
            "    volumes:\n"
            "      - db_data:/var/lib/mysql\n"
        )
        depends_db = "      db:\n        condition: service_healthy\n"
    volumes_block = "volumes:\n  db_data:\n" if db_service else ""
    return (
        "# Copy deployment/production.env.example to .env and populate real secrets before starting.\n"
        "services:\n"
        "  app:\n"
        "    build:\n"
        "      context: ..\n"
        "      dockerfile: deployment/Dockerfile\n"
        "    env_file:\n"
        "      - .env\n"
        "    depends_on:\n"
        "      redis:\n        condition: service_healthy\n"
        + depends_db
        + "    ports:\n"
        '      - "8080:8080"\n'
        "    stop_grace_period: 30s\n"
        "  worker:\n"
        "    build:\n"
        "      context: ..\n"
        "      dockerfile: deployment/Dockerfile\n"
        "    env_file:\n"
        "      - .env\n"
        "    depends_on:\n"
        "      redis:\n        condition: service_healthy\n"
        + depends_db
        + '    command: ["queue:work"]\n'
        "    stop_grace_period: 60s\n"
        "  redis:\n"
        "    image: redis:7-alpine\n"
        "    healthcheck:\n"
        '      test: ["CMD", "redis-cli", "ping"]\n'
        "      interval: 5s\n"
        "      timeout: 3s\n"
        "      retries: 10\n"
        + db_service
        + volumes_block
    )


def _render_env_example(
    env_keys: list[str],
    db_driver: str,
    storage_disks: list[str] | None = None,
    has_broadcast: bool = False,
    has_webhooks: bool = False,
) -> str:
    extra_keys: set[str] = {
        "APP_ENV",
        "APP_KEY",
        "APP_PORT",
        "DB_CONNECTION",
        "DB_HOST",
        "DB_PORT",
        "DB_DATABASE",
        "DB_USERNAME",
        "DB_PASSWORD",
        "LOG_CHANNEL",
        "LOG_LEVEL",
        "REDIS_URL",
    }
    if storage_disks and any(d != "local" for d in storage_disks):
        extra_keys.update({"FILESYSTEM_DISK", "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_DEFAULT_REGION", "AWS_BUCKET"})
    if has_broadcast:
        extra_keys.update({"BROADCAST_CONNECTION", "REVERB_APP_KEY", "REVERB_APP_SECRET"})
    if has_webhooks:
        extra_keys.add("WEBHOOK_SIGNING_SECRET")
    keys = sorted(set(env_keys) | extra_keys)
    lines: list[str] = ["# Production environment contract (populate via secret manager; never commit real secrets)"]
    default_db_port = "3306" if db_driver in ("mysql", "mariadb") else ("5432" if db_driver in ("pgsql", "postgres", "postgresql") else "")
    for k in keys:
        if k == "APP_ENV":
            lines.append("APP_ENV=production")
        elif k == "APP_PORT":
            lines.append("APP_PORT=8080")
        elif k == "DB_CONNECTION":
            lines.append(f"DB_CONNECTION={db_driver}")
        elif k == "DB_HOST":
            lines.append("DB_HOST=db" if db_driver != "sqlite" else "DB_HOST=")
        elif k == "DB_PORT":
            lines.append(f"DB_PORT={default_db_port}")
        elif k == "DB_DATABASE":
            lines.append("DB_DATABASE=app")
        elif k == "DB_USERNAME":
            lines.append("DB_USERNAME=app")
        elif k == "LOG_CHANNEL":
            lines.append("LOG_CHANNEL=json")
        elif k == "LOG_LEVEL":
            lines.append("LOG_LEVEL=info")
        elif SECRET_KEY_RE.search(k):
            lines.append(f"{k}=")
        else:
            lines.append(f"{k}=")
    return "\n".join(lines) + "\n"


def _render_ci_workflow(
    kind: str,
    app_name: str,
    toolchain: dict[str, Any] | None = None,
    has_vite: bool = False,
) -> str:
    tc = toolchain or {"go_version": "1.25", "has_package_json": False, "pkg_manager": "npm"}
    frontend_job = ""
    if has_vite and tc.get("has_package_json"):
        pm = tc.get("pkg_manager", "npm")
        if pm == "pnpm":
            install_step = "      - run: corepack enable && pnpm install --frozen-lockfile\n      - run: pnpm run build\n"
        elif pm == "yarn":
            install_step = "      - run: corepack enable && yarn install --frozen-lockfile\n      - run: yarn build\n"
        elif pm == "bun":
            install_step = "      - uses: oven-sh/setup-bun@v2\n      - run: bun install --frozen-lockfile\n      - run: bun run build\n"
        elif "npm ci" in tc.get("pkg_install", ""):
            install_step = "      - run: npm ci\n      - run: npm run build\n"
        else:
            install_step = "      - run: npm install\n      - run: npm run build\n"
        frontend_job = (
            "  frontend:\n    runs-on: ubuntu-latest\n    steps:\n"
            "      - uses: actions/checkout@v4\n"
            "      - uses: actions/setup-node@v4\n        with:\n          node-version: '22'\n"
            + install_step
        )

    if kind == "go":
        return (
            f"name: {app_name}-ci\n\n"
            "on:\n  push:\n    branches: [main]\n  pull_request:\n\n"
            "jobs:\n  test:\n    runs-on: ubuntu-latest\n    steps:\n"
            "      - uses: actions/checkout@v4\n"
            f"      - uses: actions/setup-go@v5\n        with:\n          go-version: '{tc['go_version']}'\n"
            "      - run: go vet ./...\n"
            "      - run: go test -race ./...\n"
            + frontend_job
        )
    return (
        f"name: {app_name}-ci\n\n"
        "on:\n  push:\n    branches: [main]\n  pull_request:\n\n"
        "jobs:\n  test:\n    runs-on: ubuntu-latest\n    steps:\n"
        "      - uses: actions/checkout@v4\n"
        "      - uses: dtolnay/rust-toolchain@stable\n"
        "      - run: cargo fmt --all -- --check\n"
        "      - run: cargo clippy --all-targets -- -D warnings\n"
        "      - run: cargo test\n"
        + frontend_job
    )


def _render_cutover_checklist(
    app_name: str,
    kind: str,
    db_driver: str,
    queues: list[str],
    inv: dict[str, Any] | None,
) -> str:
    data_compat = (inv or {}).get("data_compatibility") or {}
    ser = data_compat.get("serialization_surfaces") or {}
    enc = data_compat.get("encryption") or {}
    auth_tok = data_compat.get("auth_tokens") or {}
    morph = data_compat.get("polymorphic") or {}

    queue_list = ", ".join(queues) if queues else "default"
    needs_drain = bool(ser.get("cutover_drain_required", True))
    needs_app_key = bool(enc.get("encrypted_model_fields") or enc.get("crypt_call_files") or auth_tok.get("signed_url_files"))
    lines = [
        f"# Pre-Cutover Readiness Checklist ({app_name} -> Laravel {kind.capitalize()})",
        "",
        "## 1. Database & Migration Cutover",
        f"- Driver: `{db_driver}`",
        "- [ ] Take verified snapshot backup of production DB and test restore in isolated staging.",
        "- [ ] Run `compare-migrations` and `compare-applied-migrations` so historical PHP migrations match `migrations` table rows 1:1.",
    ]
    if morph.get("uses_php_fqcn_risk"):
        lines.append("- [ ] Confirm polymorphic `*_type` columns preserve literal PHP FQCN strings or morph map keys.")

    lines.extend(["", "## 2. Queue Drain, Sessions & Cryptography"])
    if needs_drain:
        lines.append(
            f"- [ ] Drain pending PHP-serialized jobs on queue(s) `{queue_list}` (`QUEUE_CONNECTION={ser.get('queue_driver', 'unknown')}`) during write-freeze window before starting Go/Rust workers."
        )
    else:
        lines.append(f"- [ ] Verify queues (`{queue_list}`) are idle during cutover.")
    lines.append(
        f"- [ ] Confirm session cutover strategy (`SESSION_DRIVER={ser.get('session_driver', 'unknown')}`): invalidate PHP-serialized sessions or bridge auth tokens cleanly."
    )
    if needs_app_key:
        lines.append("- [ ] Copy exact `APP_KEY` into target secret store so existing encrypted columns and signed URLs remain valid.")
    if auth_tok.get("sanctum_detected"):
        lines.append("- [ ] Verify Sanctum `{id}|{plainText}` SHA-256 token validation works against existing `personal_access_tokens` rows.")

    lines.extend(
        [
            "",
            "## 3. Health Checks & Observability Parity",
            "- [ ] Confirm target serves `/up` (or `/health`) matching `deployment/health-checks/verify-health.sh`.",
            "- [ ] Confirm structured JSON logs (`LOG_CHANNEL=json`) include request IDs, latency, and status codes.",
            "- [ ] Verify scheduler (`deployment/scheduler/cron`), workers (`deployment/workers/worker.conf`), and rollback path (`deployment/rollback.md`).",
        ]
    )
    return "\n".join(lines) + "\n"


def generate_deployment_artifacts(
    target_dir: Path,
    kind: str,
    app_name: str,
    audit_database_json: Path | None = None,
    force: bool = False,
    audit_inventory_json: Path | None = None,
) -> dict[str, Any]:
    """Generate deployment/ artifacts inside target_dir without clobbering existing files."""
    if kind not in ("go", "rust"):
        raise ValueError(f"Unsupported kind: {kind}")

    db_driver = "pgsql"
    env_keys: list[str] = []
    if audit_database_json and audit_database_json.is_file():
        db_info = json.loads(audit_database_json.read_text(encoding="utf-8"))
        db_driver = str((db_info.get("env_metadata") or {}).get("DB_CONNECTION", "pgsql") or "pgsql")
        env_keys = list(db_info.get("env_keys_present") or [])

    schedules: list[dict[str, Any]] = []
    queues: list[str] = []
    storage_disks: list[str] = []
    has_broadcast = False
    has_webhooks = False
    inv: dict[str, Any] | None = None
    if audit_inventory_json and audit_inventory_json.is_file():
        inv = json.loads(audit_inventory_json.read_text(encoding="utf-8"))
        schedules = list(inv.get("schedules") or [])
        queues = sorted(
            {
                str(j["queue"])
                for j in (inv.get("job_details") or [])
                if j.get("queue")
            }
        )
        storage_disks = list(inv.get("storage_disks") or [])
        has_broadcast = bool(inv.get("broadcast_channels"))
        wh = inv.get("webhooks") or {}
        has_webhooks = bool(wh.get("inbound_routes") or wh.get("signature_verification_files"))

    queue_flag = f" --queue={','.join(queues)},default" if queues else ""
    sched_comments = "".join(
        f"#   - {s.get('target')} ({', '.join(s.get('frequencies') or ['unspecified'])})\n"
        for s in schedules
    )
    cron_header = (
        f"# Discovered Laravel schedules:\n{sched_comments}"
        if sched_comments
        else "# Schedule runner entrypoint\n"
    )

    toolchain = _detect_toolchain_and_assets(target_dir.resolve(), kind)
    has_vite = bool(((inv or {}).get("frontend_stack") or {}).get("uses_vite"))

    dep_dir = target_dir.resolve() / "deployment"
    files_to_write: dict[str, str] = {
        "Dockerfile": _render_dockerfile(kind, app_name, toolchain=toolchain, has_vite=has_vite),
        "docker-compose.yml": _render_compose(app_name, db_driver),
        "production.env.example": _render_env_example(
            env_keys,
            db_driver,
            storage_disks=storage_disks,
            has_broadcast=has_broadcast,
            has_webhooks=has_webhooks,
        ),
        f"service/{app_name}.service": (
            "[Unit]\n"
            f"Description={app_name} (Laravel {kind.capitalize()})\n"
            "After=network.target\n\n"
            "[Service]\n"
            "Type=simple\n"
            f"ExecStart=/usr/local/bin/{app_name}\n"
            "Restart=on-failure\n"
            "TimeoutStopSec=30\n"
            "KillSignal=SIGTERM\n\n"
            "[Install]\n"
            "WantedBy=multi-user.target\n"
        ),
        "workers/worker.conf": (
            f"# Queue worker invocation for {app_name}\n"
            f"command=/usr/local/bin/{app_name} queue:work{queue_flag}\n"
            "stop_signal=SIGTERM\n"
            "stop_wait_secs=60\n"
        ),
        "scheduler/cron": (
            cron_header
            + f"* * * * * /usr/local/bin/{app_name} schedule:run >> /var/log/{app_name}-scheduler.log 2>&1\n"
        ),
        "health-checks/verify-health.sh": (
            "#!/usr/bin/env bash\n"
            "set -euo pipefail\n"
            'URL="${1:-http://127.0.0.1:8080/up}"\n'
            'curl -fsS --max-time 5 "${URL}"\n'
        ),
        "ci/ci.yml": _render_ci_workflow(kind, app_name, toolchain=toolchain, has_vite=has_vite),
        "cutover-checklist.md": _render_cutover_checklist(
            app_name=app_name,
            kind=kind,
            db_driver=db_driver,
            queues=queues,
            inv=inv,
        ),
        "rollback.md": (
            f"# Cutover & Rollback Runbook ({app_name})\n\n"
            "## Safe Production Cutover Sequence\n\n"
            "1. Validate fresh production database backup & test restore on staging.\n"
            "2. Enable maintenance / write-freeze window on the legacy PHP app.\n"
            "3. Verify final database consistency and pending queue drain.\n"
            f"4. Switch traffic to `{app_name}` ({kind}) using the existing production database.\n"
            "5. Run smoke tests and monitor error logs, latency, and queue throughput.\n\n"
            "## Rollback Procedure\n\n"
            "1. Drain traffic away from the Go/Rust binary.\n"
            "2. Re-enable traffic routing to the preserved Laravel PHP application.\n"
            "3. Inspect failed requests/jobs before attempting another cutover.\n"
        ),
    }

    written: list[str] = []
    skipped_existing: list[str] = []
    for rel, content in files_to_write.items():
        dest = dep_dir / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        if dest.exists() and not force:
            skipped_existing.append(rel)
            continue
        dest.write_text(content, encoding="utf-8")
        if dest.suffix == ".sh":
            dest.chmod(0o755)
        written.append(rel)

    return {
        "deployment_dir": str(dep_dir),
        "written": written,
        "skipped_existing": skipped_existing,
    }


def _scan_observability(root: Path, dep_dir: Path) -> dict[str, Any]:
    health_sh = dep_dir / "health-checks" / "verify-health.sh"
    health_script_ok = False
    if health_sh.is_file():
        h_text = health_sh.read_text(encoding="utf-8", errors="replace")
        health_script_ok = "/up" in h_text or "/health" in h_text

    has_health_route = False
    has_structured_logging = False
    has_queue_work = False
    has_schedule_run = False
    for path in root.rglob("*"):
        if not path.is_file() or path.suffix not in (".go", ".rs"):
            continue
        if any(part in ("vendor", "target", ".git", "node_modules") for part in path.parts):
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        if re.search(r'["\']/(?:up|health|healthz)["\']', text):
            has_health_route = True
        if any(tok in text for tok in ("log/slog", "slog.", "tracing::", "env_logger", "prometheus", "/metrics")):
            has_structured_logging = True
        if "queue:work" in text:
            has_queue_work = True
        if "schedule:run" in text:
            has_schedule_run = True

    return {
        "health_check_script_configured": health_script_ok,
        "target_health_route_detected": has_health_route,
        "structured_logging_or_metrics_detected": has_structured_logging,
        "queue_work_subcommand_detected": has_queue_work,
        "schedule_run_subcommand_detected": has_schedule_run,
    }


def verify_deployment(
    target_dir: Path,
    audit_inventory_json: Path | None = None,
) -> dict[str, Any]:
    """Audit deployment readiness, cutover checklist, observability hints, and PHP runtime independence."""
    root = target_dir.resolve()
    dep_dir = root / "deployment"
    missing = [rel for rel in REQUIRED_DEPLOYMENT_FILES if not (dep_dir / rel).is_file()]
    php_check = check_php_independence(root)

    leaked_secrets: list[str] = []
    present_env_keys: set[str] = set()
    env_ex = dep_dir / "production.env.example"
    if env_ex.is_file():
        for line in env_ex.read_text(encoding="utf-8").splitlines():
            if "=" in line and not line.strip().startswith("#"):
                k, v = line.split("=", 1)
                key_name = k.strip()
                present_env_keys.add(key_name)
                if SECRET_KEY_RE.search(key_name) and v.strip():
                    leaked_secrets.append(key_name)

    compose_uses_example_env = False
    compose_file = dep_dir / "docker-compose.yml"
    if compose_file.is_file():
        compose_text = compose_file.read_text(encoding="utf-8", errors="replace")
        compose_uses_example_env = bool(
            re.search(r"^\s*-?\s*(?:env_file:\s*)?production\.env\.example\b", compose_text, re.MULTILINE)
        )

    missing_required_env_keys: list[str] = []
    expected_subcommands: dict[str, bool] = {}
    has_audit_routes = False
    if audit_inventory_json and audit_inventory_json.is_file() and env_ex.is_file():
        inv = json.loads(audit_inventory_json.read_text(encoding="utf-8"))
        enc = ((inv.get("data_compatibility") or {}).get("encryption")) or {}
        if enc.get("encrypted_model_fields") or enc.get("crypt_call_files"):
            if "APP_KEY" not in present_env_keys:
                missing_required_env_keys.append("APP_KEY")
        expected_subcommands["queues_expected"] = bool(inv.get("job_details"))
        expected_subcommands["schedules_expected"] = bool(inv.get("schedules"))
        has_audit_routes = bool(inv.get("routes"))

    observability = _scan_observability(root, dep_dir)
    missing_entrypoints: list[str] = []
    if audit_inventory_json and audit_inventory_json.is_file():
        if has_audit_routes and not observability["target_health_route_detected"]:
            missing_entrypoints.append("health_route (/up or /health)")
        if expected_subcommands.get("queues_expected") and not observability["queue_work_subcommand_detected"]:
            missing_entrypoints.append("queue:work")
        if expected_subcommands.get("schedules_expected") and not observability["schedule_run_subcommand_detected"]:
            missing_entrypoints.append("schedule:run")

    ready = (
        not missing
        and php_check["independent"]
        and not leaked_secrets
        and not missing_required_env_keys
        and not compose_uses_example_env
        and observability["health_check_script_configured"]
        and not missing_entrypoints
    )
    return {
        "ready": ready,
        "static_ready": ready,
        "runtime_verified": False,
        "verification_scope": "static_only",
        "runtime_checks": {
            "image_build_verified": False,
            "container_start_verified": False,
            "health_verified": False,
            "database_connectivity_verified": False,
            "worker_verified": False,
            "scheduler_verified": False,
        },
        "status": "verified" if ready else "failed",
        "missing_artifacts": missing,
        "php_runtime_independent": php_check["independent"],
        "php_findings": php_check["findings"],
        "secret_values_in_env_example": leaked_secrets,
        "missing_required_env_keys": missing_required_env_keys,
        "compose_uses_example_env": compose_uses_example_env,
        "expected_subcommands": expected_subcommands,
        "missing_entrypoints": missing_entrypoints,
        "observability": observability,
    }


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def verify_deployment_runtime(
    target_dir: Path,
    health_url: str | None = None,
    binary_path: Path | None = None,
    worker_cmd: list[str] | None = None,
    scheduler_cmd: list[str] | None = None,
    db_check_cmd: list[str] | None = None,
    docker_build: bool = False,
    audit_inventory_json: Path | None = None,
) -> dict[str, Any]:
    """Run static deployment checks plus requested live container/binary/health/worker/scheduler probes."""
    base = verify_deployment(target_dir, audit_inventory_json=audit_inventory_json)
    root = target_dir.resolve()
    dep_dir = root / "deployment"
    checks = dict(base["runtime_checks"])
    checks["graceful_shutdown_verified"] = False
    probe_errors: list[str] = []
    probes_run = 0

    if docker_build:
        probes_run += 1
        docker_bin = shutil.which("docker")
        if not docker_bin:
            probe_errors.append("docker CLI not installed for image build verification")
        else:
            img_tag = f"laravel-migrate-probe-{root.name.lower()}:test"
            bld = subprocess.run(
                [docker_bin, "build", "-f", str(dep_dir / "Dockerfile"), "-t", img_tag, str(root)],
                capture_output=True,
                text=True,
                check=False,
            )
            if bld.returncode == 0:
                checks["image_build_verified"] = True
            else:
                probe_errors.append(f"docker build failed: {bld.stderr.strip() or bld.stdout.strip()}")

    if binary_path is not None:
        probes_run += 1
        bin_p = Path(binary_path).resolve()
        if not bin_p.is_file():
            probe_errors.append(f"target binary not found: {bin_p}")
        else:
            port = _free_port()
            proc = subprocess.Popen(
                [str(bin_p)],
                cwd=str(root),
                env={**os.environ, "PORT": str(port), "APP_PORT": str(port), "LISTEN_ADDR": f"127.0.0.1:{port}"},
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            try:
                opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                deadline = time.monotonic() + 8.0
                up_ok = False
                last_err = ""
                while time.monotonic() < deadline:
                    try:
                        with opener.open(f"http://127.0.0.1:{port}/up", timeout=1.0) as resp:
                            if 200 <= resp.status < 400:
                                up_ok = True
                                break
                            last_err = f"status={resp.status}"
                    except Exception as exc:
                        last_err = str(exc)
                        time.sleep(0.05)
                if proc.poll() is None and up_ok:
                    checks["container_start_verified"] = True
                    checks["health_verified"] = True
                else:
                    probe_errors.append(f"binary health probe failed: {last_err}")
            finally:
                if proc.poll() is None:
                    proc.terminate()
                    try:
                        rc = proc.wait(timeout=5)
                        checks["graceful_shutdown_verified"] = rc in (0, -15, 143)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        probe_errors.append("target binary did not terminate cleanly on SIGTERM")

    if health_url:
        probes_run += 1
        try:
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            with opener.open(health_url, timeout=5.0) as resp:
                if 200 <= resp.status < 400:
                    checks["health_verified"] = True
                else:
                    probe_errors.append(f"health URL returned HTTP {resp.status}")
        except urllib.error.URLError as err:
            probe_errors.append(f"health URL unreachable: {err.reason}")

    for key, cmd in (
        ("database_connectivity_verified", db_check_cmd),
        ("worker_verified", worker_cmd),
        ("scheduler_verified", scheduler_cmd),
    ):
        if cmd:
            probes_run += 1
            proc = subprocess.run(cmd, cwd=str(root), capture_output=True, text=True, check=False)
            if proc.returncode == 0:
                checks[key] = True
            else:
                probe_errors.append(f"{key} command failed (rc={proc.returncode}): {proc.stderr.strip() or proc.stdout.strip()}")

    runtime_ok = probes_run > 0 and not probe_errors
    overall_ready = bool(base["static_ready"]) and (runtime_ok if probes_run > 0 else True)
    scope = "static_and_runtime" if runtime_ok else ("runtime_failed" if probe_errors else "static_only")

    return {
        **base,
        "ready": overall_ready,
        "runtime_verified": runtime_ok,
        "verification_scope": scope,
        "runtime_checks": checks,
        "runtime_probes_run": probes_run,
        "runtime_errors": probe_errors,
        "status": "verified" if overall_ready else "failed",
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Generate or verify target deployment artifacts.")
    sub = parser.add_subparsers(dest="command", required=True)

    p_gen = sub.add_parser("generate", help="Generate deployment artifacts in target/deployment/.")
    p_gen.add_argument("--target", required=True)
    p_gen.add_argument("--kind", required=True, choices=["go", "rust"])
    p_gen.add_argument("--app-name", required=True)
    p_gen.add_argument("--audit-db")
    p_gen.add_argument("--audit-inventory")
    p_gen.add_argument("--force", action="store_true")

    p_ver = sub.add_parser("verify", help="Verify deployment readiness & PHP independence.")
    p_ver.add_argument("--target", required=True)
    p_ver.add_argument("--audit-inventory")
    p_ver.add_argument("--verify-runtime", action="store_true", help="Run live runtime deployment verification probes.")
    p_ver.add_argument("--binary", help="Compiled target binary to launch and probe /up + SIGTERM shutdown.")
    p_ver.add_argument("--health-url", help="Already running health check URL to probe.")
    p_ver.add_argument("--docker-build", action="store_true", help="Build deployment/Dockerfile with local docker CLI.")
    p_ver.add_argument("--output", help="Optional JSON output file path.")

    args = parser.parse_args(argv)
    if args.command == "generate":
        res = generate_deployment_artifacts(
            Path(args.target),
            args.kind,
            args.app_name,
            Path(args.audit_db) if args.audit_db else None,
            force=args.force,
            audit_inventory_json=Path(args.audit_inventory) if args.audit_inventory else None,
        )
        print(json.dumps(res, indent=2))
        return 0

    if args.verify_runtime or args.binary or args.health_url or args.docker_build:
        res = verify_deployment_runtime(
            Path(args.target),
            health_url=args.health_url,
            binary_path=Path(args.binary) if args.binary else None,
            docker_build=args.docker_build,
            audit_inventory_json=Path(args.audit_inventory) if args.audit_inventory else None,
        )
    else:
        res = verify_deployment(
            Path(args.target),
            audit_inventory_json=Path(args.audit_inventory) if args.audit_inventory else None,
        )
    encoded = json.dumps(res, indent=2) + "\n"
    if args.output:
        out_p = Path(args.output)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(encoded, encoding="utf-8")
    print(encoded.strip())
    return 0 if res["ready"] else 1


if __name__ == "__main__":
    sys.exit(main())
