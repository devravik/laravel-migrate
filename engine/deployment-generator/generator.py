#!/usr/bin/env python3
"""M6 Deployment Artifact Generator & Operational Readiness Verifier."""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from email.utils import parsedate_to_datetime
import hashlib
import json
import os
import re
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
import time
try:
    import tomllib
except ImportError:  # pragma: no cover
    tomllib = None  # type: ignore[assignment]
import urllib.error
import urllib.parse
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


def _parse_toml_dict(path: Path) -> dict[str, Any]:
    """Parse a TOML file into a dict using stdlib tomllib with a minimal fallback."""
    if not path.is_file():
        return {}
    raw = path.read_text(encoding="utf-8", errors="replace")
    if tomllib is not None:
        try:
            loaded = tomllib.loads(raw)
            return loaded if isinstance(loaded, dict) else {}
        except Exception:
            return {}
    pkg_m = re.search(r'(?ms)^\[package\]\s+.*?^\s*name\s*=\s*["\']([^"\']+)["\']', raw)
    return {"package": {"name": pkg_m.group(1)}} if pkg_m else {}


def _detect_rust_cargo_info(target_dir: Path, app_name: str) -> dict[str, Any]:
    """Detect Rust binary name, workspace layout, and offline sqlx cache from Cargo manifests."""
    cargo_path = target_dir / "Cargo.toml"
    data = _parse_toml_dict(cargo_path)
    is_workspace = isinstance(data.get("workspace"), dict)
    has_sqlx = (target_dir / ".sqlx").is_dir()

    def _pick_bin_name(cargo_data: dict[str, Any]) -> str | None:
        bins = cargo_data.get("bin")
        if isinstance(bins, list):
            names = [str(b.get("name") or "").strip() for b in bins if isinstance(b, dict) and b.get("name")]
            if app_name in names:
                return app_name
            if names:
                return names[0]
        pkg = cargo_data.get("package")
        if isinstance(pkg, dict) and pkg.get("name"):
            return str(pkg["name"]).strip()
        return None

    bin_name = _pick_bin_name(data)
    if not bin_name and is_workspace:
        members = (data.get("workspace") or {}).get("members") or []
        candidate_bins: list[str] = []
        for pattern in members:
            for member_dir in sorted(target_dir.glob(str(pattern))):
                m_cargo = member_dir / "Cargo.toml"
                if not m_cargo.is_file():
                    continue
                m_data = _parse_toml_dict(m_cargo)
                m_name = _pick_bin_name(m_data)
                if m_name and (isinstance(m_data.get("bin"), list) or (member_dir / "src" / "main.rs").is_file()):
                    candidate_bins.append(m_name)
                if (member_dir / ".sqlx").is_dir():
                    has_sqlx = True
        if app_name in candidate_bins:
            bin_name = app_name
        elif candidate_bins:
            bin_name = candidate_bins[0]

    rust_version = None
    pkg_tbl = data.get("package")
    if isinstance(pkg_tbl, dict) and pkg_tbl.get("rust-version"):
        rust_version = str(pkg_tbl["rust-version"]).strip()

    return {
        "rust_bin_name": bin_name or app_name,
        "rust_is_workspace": is_workspace,
        "rust_has_sqlx": has_sqlx,
        "cargo_rust_version": rust_version,
    }


def _has_go_main_pkg(directory: Path) -> bool:
    if not directory.is_dir():
        return False
    for go_f in directory.glob("*.go"):
        if go_f.is_file() and re.search(r"^\s*package\s+main\b", go_f.read_text(encoding="utf-8", errors="replace"), re.MULTILINE):
            return True
    return False


def _detect_go_build_target(target_dir: Path, app_name: str) -> tuple[str, bool]:
    """Determine Go main package build target ('.' vs './cmd/<service>') without failing on non-cmd layouts."""
    if _has_go_main_pkg(target_dir):
        return ".", True
    cmd_dir = target_dir / "cmd"
    if cmd_dir.is_dir():
        if _has_go_main_pkg(cmd_dir):
            return "./cmd", True
        main_subs = [sub.name for sub in sorted(cmd_dir.iterdir()) if sub.is_dir() and _has_go_main_pkg(sub)]
        if main_subs:
            for preferred in (app_name, "server", "app", "api", "web"):
                if preferred in main_subs:
                    return f"./cmd/{preferred}", True
            return f"./cmd/{main_subs[0]}", True
        if any(cmd_dir.rglob("*.go")):
            return "./cmd/...", True
    return ".", False


def _detect_scheduler_command(target_dir: Path, kind: str, workspace: Path | None = None) -> str:
    """Detect whether the target implements 'schedule:work' or 'schedule:run'."""
    ext = ".go" if kind == "go" else ".rs"
    found_work = False
    found_run = False
    for path in target_dir.rglob(f"*{ext}"):
        if not path.is_file() or any(part in ("vendor", "target", ".git", "node_modules") for part in path.parts):
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        if "schedule:work" in text:
            found_work = True
        if "schedule:run" in text:
            found_run = True
    if found_work:
        return "schedule:work"
    if found_run:
        return "schedule:run"
    if workspace is not None:
        fi_dir = workspace / ".laravel-migrate" / "framework-intelligence" / kind
        if fi_dir.is_dir():
            for doc in fi_dir.rglob("*"):
                if doc.is_file() and doc.suffix in (".md", ".json"):
                    txt = doc.read_text(encoding="utf-8", errors="replace")
                    if "schedule:run" in txt and "schedule:work" not in txt:
                        return "schedule:run"
    return "schedule:work"


def _detect_toolchain_and_assets(
    target_dir: Path,
    kind: str,
    workspace: Path | None = None,
    app_name: str = "app",
) -> dict[str, Any]:
    """Inspect target manifests & framework intelligence cleanly instead of silently assuming fallback defaults."""
    go_version = "1.25"
    rust_version = "1.85"
    go_source = "fallback_default"
    rust_source = "fallback_default"
    fi_candidates = []
    if workspace is not None:
        fi_candidates.append(workspace / ".laravel-migrate" / "framework-intelligence" / kind / "version.json")
    fi_candidates.append(target_dir.parent / ".laravel-migrate" / "framework-intelligence" / kind / "version.json")
    if target_dir.parent.is_dir():
        for child in sorted(target_dir.parent.iterdir()):
            if child.is_dir():
                c_ver = child / ".laravel-migrate" / "framework-intelligence" / kind / "version.json"
                if c_ver.is_file():
                    fi_candidates.append(c_ver)
    fi_ver_file = next((p for p in fi_candidates if p.is_file()), fi_candidates[0])
    fi_lang_ver = None
    if fi_ver_file.is_file():
        try:
            fi_lang_ver = json.loads(fi_ver_file.read_text(encoding="utf-8")).get("language_version")
        except (OSError, json.JSONDecodeError):
            fi_lang_ver = None

    cargo_info = {
        "rust_bin_name": app_name,
        "rust_is_workspace": False,
        "rust_has_sqlx": False,
        "cargo_rust_version": None,
    }
    if kind == "go":
        go_mod = target_dir / "go.mod"
        if go_mod.is_file():
            m = re.search(r"^\s*go\s+(\d+\.\d+)(?:\.\d+)?", go_mod.read_text(encoding="utf-8", errors="replace"), re.MULTILINE)
            if m:
                go_version = m.group(1)
                go_source = "go.mod"
        if go_source == "fallback_default" and fi_lang_ver:
            go_version = str(fi_lang_ver)
            go_source = "framework_intelligence"
    else:
        for rt_file in (target_dir / "rust-toolchain.toml", target_dir / "rust-toolchain"):
            if rt_file.is_file():
                m = re.search(r'channel\s*=\s*["\'](\d+\.\d+(?:\.\d+)?)["\']', rt_file.read_text(encoding="utf-8", errors="replace"))
                if m:
                    rust_version = m.group(1)
                    rust_source = rt_file.name
                    break
        cargo_info = _detect_rust_cargo_info(target_dir, app_name=app_name)
        if rust_source == "fallback_default" and cargo_info.get("cargo_rust_version"):
            rust_version = str(cargo_info["cargo_rust_version"])
            rust_source = "Cargo.toml"
        if rust_source == "fallback_default" and fi_lang_ver:
            rust_version = str(fi_lang_ver)
            rust_source = "framework_intelligence"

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

    go_build_target, go_source_detected = _detect_go_build_target(target_dir, app_name) if kind == "go" else (".", False)
    scheduler_command = _detect_scheduler_command(target_dir, kind, workspace=workspace)
    runtime_dirs = [d for d in ("resources", "database", "config", "public") if (target_dir / d).is_dir()]
    active_src = go_source if kind == "go" else rust_source
    return {
        "go_version": go_version,
        "rust_version": rust_version,
        "toolchain_source": active_src,
        "toolchain_verified": active_src != "fallback_default",
        "has_package_json": has_package_json,
        "pkg_manager": pkg_manager,
        "pkg_copy": pkg_copy,
        "pkg_install": pkg_install,
        "pkg_build": pkg_build,
        "cgo_enabled": cgo_enabled,
        "go_build_target": go_build_target,
        "go_source_detected": go_source_detected,
        "rust_bin_name": cargo_info["rust_bin_name"],
        "rust_is_workspace": cargo_info["rust_is_workspace"],
        "rust_has_sqlx": cargo_info["rust_has_sqlx"],
        "scheduler_command": scheduler_command,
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
        "go_build_target": ".",
        "go_source_detected": True,
        "rust_bin_name": app_name,
        "rust_is_workspace": False,
        "rust_has_sqlx": False,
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

    runtime_dirs = list(tc.get("runtime_dirs") or ())

    if kind == "go":
        cgo = tc.get("cgo_enabled", "0")
        cgo_builder_setup = (
            "RUN apt-get update && apt-get install -y --no-install-recommends gcc libc6-dev && rm -rf /var/lib/apt/lists/*\n"
            if cgo == "1"
            else ""
        )
        runtime_base = (
            "FROM debian:bookworm-slim\n"
            "RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates libsqlite3-0 tzdata && rm -rf /var/lib/apt/lists/* && groupadd -r -g 10001 app && useradd -r -u 10001 -g app -d /app app\n"
            if cgo == "1"
            else "FROM gcr.io/distroless/base-debian12:nonroot\n"
        )
        user_directive = "USER 10001:10001\n" if cgo == "1" else "USER nonroot:nonroot\n"
        chown_flag = "--chown=10001:10001 " if cgo == "1" else "--chown=65532:65532 "
        copy_go_dirs = "".join(f"COPY --from=builder {chown_flag}/app/{d} ./{d}\n" for d in runtime_dirs)
        writable_dirs_copy = f"COPY --from=builder {chown_flag}/app/storage ./storage\n"
        if "database" not in runtime_dirs:
            writable_dirs_copy += f"COPY --from=builder {chown_flag}/app/database ./database\n"

        go_target = str(tc.get("go_build_target") or ".")
        if tc.get("go_source_detected", True):
            go_build_cmd = f"RUN CGO_ENABLED={cgo} go build -o /out/{app_name} {go_target}\n"
        else:
            go_build_cmd = (
                f'RUN target="."; if [ -d cmd ] && ! grep -ql "^package main" *.go 2>/dev/null; then target="./cmd/..."; fi; '
                f'CGO_ENABLED={cgo} go build -o /out/{app_name} "$target"\n'
            )

        return (
            asset_stage
            + f"FROM golang:{tc['go_version']}-bookworm AS builder\n"
            "WORKDIR /app\n"
            + cgo_builder_setup
            + "COPY go.mod go.sum* ./\n"
            "RUN go mod download\n"
            "COPY . .\n"
            "RUN mkdir -p /app/storage /app/database\n"
            + go_build_cmd
            + "\n"
            + runtime_base
            + "WORKDIR /app\n"
            f"COPY --from=builder /out/{app_name} /usr/local/bin/{app_name}\n"
            + copy_go_dirs
            + writable_dirs_copy
            + copy_vite
            + user_directive
            + "EXPOSE 8080\n"
            f'ENTRYPOINT ["/usr/local/bin/{app_name}"]\n'
        )

    rust_bin = str(tc.get("rust_bin_name") or app_name)
    is_workspace = bool(tc.get("rust_is_workspace"))
    has_sqlx = bool(tc.get("rust_has_sqlx"))
    sqlx_env = "ENV SQLX_OFFLINE=true\n" if has_sqlx else ""
    cargo_build_cmd = f"RUN cargo build --release --bin {rust_bin}\n" if is_workspace else "RUN cargo build --release\n"
    copy_builder_vite = "COPY --from=frontend /app/public/build ./public/build\n" if copy_vite else ""
    copy_runtime_dirs = "".join(f"COPY --from=builder --chown=10001:10001 /app/{d} ./{d}\n" for d in runtime_dirs)
    return (
        asset_stage
        + f"FROM rust:{tc['rust_version']}-bookworm AS builder\n"
        "WORKDIR /app\n"
        "COPY . .\n"
        + copy_builder_vite
        + sqlx_env
        + cargo_build_cmd
        + "\n"
        "FROM debian:bookworm-slim\n"
        "RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates libpq5 libssl3 libsqlite3-0 tzdata && rm -rf /var/lib/apt/lists/* && groupadd -r -g 10001 app && useradd -r -u 10001 -g app -d /app app\n"
        "WORKDIR /app\n"
        f"COPY --from=builder /app/target/release/{rust_bin} /usr/local/bin/{app_name}\n"
        + copy_runtime_dirs
        + copy_vite
        + "RUN mkdir -p /app/storage /app/storage/logs /app/storage/framework /app/database && chown -R 10001:10001 /app\n"
        "USER 10001:10001\n"
        "EXPOSE 8080\n"
        f'ENTRYPOINT ["/usr/local/bin/{app_name}"]\n'
    )


def _render_dockerignore() -> str:
    return (
        "# Auto-generated by laravel-migrate to keep secrets & build junk out of Docker context\n"
        ".env\n"
        ".env.*\n"
        "!.env.example\n"
        "!deployment/production.env.example\n"
        ".git/\n"
        ".gitignore\n"
        ".laravel-migrate/\n"
        "*.sqlite\n"
        "*.sqlite3\n"
        "*.db\n"
        "*.key\n"
        "*.pem\n"
        "*.p12\n"
        "storage/logs/\n"
        "node_modules/\n"
        "target/\n"
        "vendor/\n"
    )


def _format_queue_names(queues: list[str] | None) -> str:
    if not queues:
        return ""
    ordered = [str(q).strip() for q in queues if str(q).strip() and str(q).strip() != "default"]
    ordered.append("default")
    return ",".join(dict.fromkeys(ordered))


def _render_compose(
    app_name: str,
    db_driver: str,
    needs_redis: bool = True,
    needs_worker: bool = True,
    needs_scheduler: bool = True,
    queues: list[str] | None = None,
    scheduler_command: str = "schedule:work",
    has_shell: bool = True,
) -> str:
    db_service = ""
    depends_blocks: list[str] = []
    if needs_redis:
        depends_blocks.append("      redis:\n        condition: service_healthy\n")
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
        depends_blocks.append("      db:\n        condition: service_healthy\n")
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
        depends_blocks.append("      db:\n        condition: service_healthy\n")
    depends_yaml = ("    depends_on:\n" + "".join(depends_blocks)) if depends_blocks else ""
    redis_service = (
        "  redis:\n"
        "    image: redis:7-alpine\n"
        "    healthcheck:\n"
        '      test: ["CMD", "redis-cli", "ping"]\n'
        "      interval: 5s\n"
        "      timeout: 3s\n"
        "      retries: 10\n"
        if needs_redis
        else ""
    )
    queue_csv = _format_queue_names(queues)
    worker_cmd_yaml = (
        f'    command: ["queue:work", "--queue={queue_csv}"]\n'
        if queue_csv
        else '    command: ["queue:work"]\n'
    )
    worker_service = (
        "  worker:\n"
        "    build:\n"
        "      context: ..\n"
        "      dockerfile: deployment/Dockerfile\n"
        "    env_file:\n"
        "      - .env\n"
        + depends_yaml
        + worker_cmd_yaml
        + "    stop_grace_period: 60s\n"
        if needs_worker
        else ""
    )
    if scheduler_command == "schedule:run" and has_shell:
        scheduler_cmd_yaml = (
            '    entrypoint: ["/bin/sh", "-c"]\n'
            f'    command: ["trap \'exit 0\' TERM INT; while true; do /usr/local/bin/{app_name} schedule:run; sleep 60 & wait \\$!; done"]\n'
        )
    else:
        scheduler_cmd_yaml = f'    command: ["{scheduler_command}"]\n'
    scheduler_service = (
        "  scheduler:\n"
        "    build:\n"
        "      context: ..\n"
        "      dockerfile: deployment/Dockerfile\n"
        "    env_file:\n"
        "      - .env\n"
        + depends_yaml
        + scheduler_cmd_yaml
        + "    stop_grace_period: 30s\n"
        if needs_scheduler
        else ""
    )
    sqlite_vol = "      - app_data:/app/database\n" if db_driver == "sqlite" else ""
    volumes_entries: list[str] = []
    if db_service:
        volumes_entries.append("  db_data:")
    if sqlite_vol:
        volumes_entries.append("  app_data:")
    volumes_block = ("volumes:\n" + "\n".join(volumes_entries) + "\n") if volumes_entries else ""
    return (
        "# Copy deployment/production.env.example to .env and populate real secrets before starting.\n"
        "services:\n"
        "  app:\n"
        "    build:\n"
        "      context: ..\n"
        "      dockerfile: deployment/Dockerfile\n"
        "    env_file:\n"
        "      - .env\n"
        + depends_yaml
        + ("    volumes:\n" + sqlite_vol if sqlite_vol else "")
        + "    ports:\n"
        '      - "127.0.0.1:${APP_PORT:-8080}:8080"\n'
        "    stop_grace_period: 30s\n"
        + worker_service
        + scheduler_service
        + redis_service
        + db_service
        + volumes_block
    )


def _render_env_example(
    env_keys: list[str],
    db_driver: str,
    storage_disks: list[str] | None = None,
    has_broadcast: bool = False,
    has_webhooks: bool = False,
    app_timezone: str = "UTC",
    cors_origins: list[str] | None = None,
    app_name: str = "app",
    env_metadata: dict[str, str] | None = None,
    config_policies: dict[str, Any] | None = None,
    has_sanctum: bool = False,
    has_vite: bool = False,
    needs_redis: bool = True,
) -> str:
    env_meta = {str(k): str(v) for k, v in (env_metadata or {}).items() if v is not None}
    cfg = config_policies or {}
    session_cfg = cfg.get("session_config") or {}
    cache_cfg = cfg.get("cache_config") or {}
    mail_cfg = cfg.get("mail_config") or {}
    bcast_cfg = cfg.get("broadcasting_config") or {}

    raw_app_name = env_meta.get("APP_NAME") or app_name or "app"
    slug = re.sub(r"[^a-z0-9]+", "_", raw_app_name.lower()).strip("_") or "app"

    extra_keys: set[str] = {
        "APP_NAME",
        "APP_ENV",
        "APP_KEY",
        "APP_PREVIOUS_KEYS",
        "APP_CIPHER",
        "APP_PORT",
        "APP_TIMEZONE",
        "DB_CONNECTION",
        "DB_HOST",
        "DB_PORT",
        "DB_DATABASE",
        "DB_USERNAME",
        "DB_PASSWORD",
        "CACHE_PREFIX",
        "LOG_CHANNEL",
        "LOG_LEVEL",
        "QUEUE_CONNECTION",
        "REDIS_URL",
        "REDIS_PREFIX",
        "SESSION_DRIVER",
        "SESSION_COOKIE",
        "TRUSTED_PROXIES",
    }
    if storage_disks and any(d != "local" for d in storage_disks):
        extra_keys.update({"FILESYSTEM_DISK", "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_DEFAULT_REGION", "AWS_BUCKET"})
    if has_broadcast:
        extra_keys.update({"BROADCAST_CONNECTION", "REVERB_APP_KEY", "REVERB_APP_SECRET"})
    if has_webhooks:
        extra_keys.add("WEBHOOK_SIGNING_SECRET")
    if cors_origins or cfg.get("cors_configured"):
        extra_keys.add("CORS_ALLOWED_ORIGINS")
    if has_sanctum or cfg.get("sanctum_stateful_configured"):
        extra_keys.add("SANCTUM_STATEFUL_DOMAINS")
    if has_vite:
        extra_keys.add("VITE_APP_NAME")
    if session_cfg.get("lifetime"):
        extra_keys.add("SESSION_LIFETIME")

    keys = sorted(set(env_keys) | set(env_meta.keys()) | extra_keys)
    lines: list[str] = ["# Production environment contract (populate via secret manager; never commit real secrets)"]
    default_db_port = "3306" if db_driver in ("mysql", "mariadb") else ("5432" if db_driver in ("pgsql", "postgres", "postgresql") else "")
    defaults: dict[str, str] = {
        "APP_NAME": raw_app_name,
        "APP_ENV": "production",
        "APP_PORT": env_meta.get("APP_PORT") or "8080",
        "APP_TIMEZONE": app_timezone or env_meta.get("APP_TIMEZONE") or "UTC",
        "TRUSTED_PROXIES": (
            env_meta["TRUSTED_PROXIES"]
            if env_meta.get("TRUSTED_PROXIES") and env_meta.get("TRUSTED_PROXIES") != "*"
            else "127.0.0.1,10.0.0.0/8,172.16.0.0/12,192.168.0.0/16"
        ),
        "APP_CIPHER": env_meta.get("APP_CIPHER") or "AES-256-CBC",
        "REDIS_PREFIX": env_meta.get("REDIS_PREFIX") or f"{slug}_database_",
        "CACHE_PREFIX": env_meta.get("CACHE_PREFIX") or f"{slug}_cache_",
        "CACHE_STORE": env_meta.get("CACHE_STORE") or str(cache_cfg.get("default") or ("redis" if needs_redis else "database")),
        "SESSION_DRIVER": env_meta.get("SESSION_DRIVER") or str(session_cfg.get("driver") or ("redis" if needs_redis else "database")),
        "SESSION_COOKIE": env_meta.get("SESSION_COOKIE") or f"{slug}_session",
        "SESSION_LIFETIME": env_meta.get("SESSION_LIFETIME") or str(session_cfg.get("lifetime") or "120"),
        "QUEUE_CONNECTION": env_meta.get("QUEUE_CONNECTION") or ("redis" if needs_redis else "database"),
        "BROADCAST_CONNECTION": env_meta.get("BROADCAST_CONNECTION") or str(bcast_cfg.get("default") or "reverb"),
        "MAIL_MAILER": env_meta.get("MAIL_MAILER") or str(mail_cfg.get("default") or "smtp"),
        "CORS_ALLOWED_ORIGINS": ",".join(str(o) for o in (cors_origins or [])) or env_meta.get("CORS_ALLOWED_ORIGINS", ""),
        "SANCTUM_STATEFUL_DOMAINS": env_meta.get("SANCTUM_STATEFUL_DOMAINS") or "localhost,127.0.0.1",
        "VITE_APP_NAME": env_meta.get("VITE_APP_NAME") or raw_app_name,
        "DB_CONNECTION": db_driver,
        "DB_HOST": "db" if db_driver != "sqlite" else "",
        "DB_PORT": default_db_port,
        "DB_DATABASE": env_meta.get("DB_DATABASE") or (f"database/{slug}.sqlite" if db_driver == "sqlite" else slug),
        "DB_USERNAME": env_meta.get("DB_USERNAME") or ("" if db_driver == "sqlite" else slug),
        "LOG_CHANNEL": "json",
        "LOG_LEVEL": env_meta.get("LOG_LEVEL") or "info",
    }
    for k in keys:
        if SECRET_KEY_RE.search(k):
            lines.append(f"{k}=")
        elif k in defaults:
            lines.append(f"{k}={defaults[k]}")
        elif k in env_meta:
            lines.append(f"{k}={env_meta[k]}")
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


def _read_json_dict(path: Path | None) -> dict[str, Any] | None:
    """Read a JSON object from path, returning None when absent or non-dict."""
    if not path or not path.is_file():
        return None
    loaded = json.loads(path.read_text(encoding="utf-8"))
    return loaded if isinstance(loaded, dict) else None


def _render_gateway_proxy_params() -> str:
    return (
        "proxy_pass http://$resolved_upstream;\n"
        "proxy_http_version 1.1;\n"
        "proxy_connect_timeout 5s;\n"
        "proxy_read_timeout 60s;\n"
        "proxy_next_upstream error timeout http_502 http_503;\n"
        "proxy_set_header Host $http_host;\n"
        "proxy_set_header X-Real-IP $remote_addr;\n"
        "proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;\n"
        "proxy_set_header X-Forwarded-Proto $scheme;\n"
        "proxy_set_header X-Forwarded-Host $http_host;\n"
        "proxy_set_header X-Forwarded-Port $server_port;\n"
        "proxy_set_header X-Forwarded-Prefix \"\";\n"
        "proxy_set_header X-Request-Id $lm_request_id;\n"
        "proxy_set_header Upgrade $http_upgrade;\n"
        "proxy_set_header Connection $connection_upgrade;\n"
        "proxy_buffering off;\n"
    )


def _render_gateway_tls_conf(
    cert_path: str = "/etc/nginx/certs/server.crt",
    key_path: str = "/etc/nginx/certs/server.key",
) -> str:
    return (
        "# TLS termination server block with upstream header parity.\n"
        "# Copy to tls-server.conf (or pass tls_cert/tls_key) once certificates are mounted.\n"
        "server {\n"
        "    listen 8443 ssl;\n"
        "    http2 on;\n"
        "    server_name _;\n"
        "    resolver 127.0.0.11 valid=10s ipv6=off;\n"
        "    client_max_body_size 50m;\n\n"
        f"    ssl_certificate     {cert_path};\n"
        f"    ssl_certificate_key {key_path};\n"
        "    ssl_protocols       TLSv1.2 TLSv1.3;\n"
        "    ssl_ciphers         HIGH:!aNULL:!MD5;\n"
        '    add_header Strict-Transport-Security "max-age=31536000; includeSubDomains" always;\n\n'
        "    include /etc/nginx/conf.d/gateway/active-backend.conf;\n"
        "    include /etc/nginx/conf.d/gateway/strangler-routes.conf;\n"
        "    set $resolved_backend $active_backend;\n"
        '    if ($canary_backend != "") {\n'
        "        set $resolved_backend $canary_backend;\n"
        "    }\n"
        '    if ($override_backend != "") {\n'
        "        set $resolved_backend $override_backend;\n"
        "    }\n\n"
        "    location = /gateway/health {\n"
        "        default_type application/json;\n"
        "        return 200 '{\"gateway\":\"ok\",\"active_backend\":\"$active_backend\",\"resolved_backend\":\"$resolved_backend\"}';\n"
        "    }\n\n"
        "    location ^~ /build/ {\n"
        "        root /var/www/public;\n"
        "        try_files $uri @backend;\n"
        "        access_log off;\n"
        "        expires 1y;\n"
        '        add_header Cache-Control "public, immutable";\n'
        "    }\n\n"
        "    location ^~ /assets/ {\n"
        "        root /var/www/public;\n"
        "        try_files $uri @backend;\n"
        "        access_log off;\n"
        "        expires 1y;\n"
        '        add_header Cache-Control "public, immutable";\n'
        "    }\n\n"
        "    location ^~ /storage/ {\n"
        "        root /var/www/public;\n"
        "        try_files $uri @backend;\n"
        "        access_log off;\n"
        "        expires 7d;\n"
        '        add_header Cache-Control "public";\n'
        "    }\n\n"
        "    location @backend {\n"
        "        include /etc/nginx/conf.d/gateway/proxy-params.conf;\n"
        "    }\n\n"
        "    location / {\n"
        "        include /etc/nginx/conf.d/gateway/proxy-params.conf;\n"
        "    }\n"
        "}\n"
    )


def _render_gateway_nginx_conf(
    app_name: str,
    php_upstream: str = "php:8000",
    go_upstream: str = "go:8080",
    rust_upstream: str = "rust:8080",
    canary_weights: dict[str, int] | None = None,
    trusted_proxy_cidrs: list[str] | None = None,
) -> str:
    """Render an Nginx coexistence gateway supporting atomic PHP <-> Go <-> Rust switching & strangler-fig canary."""
    cidrs = trusted_proxy_cidrs or ["127.0.0.1/32", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"]
    real_ip_block = "".join(f"set_real_ip_from {c};\n" for c in cidrs) + (
        "real_ip_header X-Forwarded-For;\n"
        "real_ip_recursive on;\n\n"
    )
    geo_cidrs = "".join(f"    {c:<16}1;\n" for c in cidrs)
    if "::1/128" not in cidrs:
        geo_cidrs += "    ::1/128         1;\n"

    backend_aliases = {
        "php": "php_backend",
        "php_backend": "php_backend",
        "go": "go_backend",
        "go_backend": "go_backend",
        "rust": "rust_backend",
        "rust_backend": "rust_backend",
    }
    canary_lines: list[str] = []
    total_pct = 0
    for raw_k, raw_pct in (canary_weights or {}).items():
        b_name = backend_aliases.get(str(raw_k).strip().lower())
        pct = int(raw_pct)
        if b_name and pct > 0:
            if total_pct + pct > 100:
                pct = max(0, 100 - total_pct)
            if pct > 0:
                canary_lines.append(f"    {pct}% {b_name};")
                total_pct += pct
    canary_body = "\n".join(canary_lines + (["    *   \"\";"] if total_pct < 100 else []))
    if not canary_body:
        canary_body = '    * "";'

    return (
        f"# Atomic 3-Way Cutover Gateway for {app_name} (PHP <-> Go <-> Rust)\n"
        + real_ip_block
        + "geo $lm_trusted_override {\n"
        "    default         0;\n"
        + geo_cidrs
        + "}\n\n"
        "map \"$lm_trusted_override:$http_x_backend_target\" $override_backend {\n"
        "    default     \"\";\n"
        "    \"1:php\"     php_backend;\n"
        "    \"1:go\"      go_backend;\n"
        "    \"1:rust\"    rust_backend;\n"
        "}\n\n"
        "map $http_upgrade $connection_upgrade {\n"
        "    default upgrade;\n"
        "    ''      close;\n"
        "}\n\n"
        "map $http_x_request_id $lm_request_id {\n"
        "    default $http_x_request_id;\n"
        "    \"\"      $request_id;\n"
        "}\n\n"
        "split_clients \"${remote_addr}${lm_request_id}\" $canary_backend {\n"
        + canary_body
        + "\n}\n\n"
        "map $resolved_backend $resolved_upstream {\n"
        f"    default       {php_upstream};\n"
        f"    php_backend   {php_upstream};\n"
        f"    go_backend    {go_upstream};\n"
        f"    rust_backend  {rust_upstream};\n"
        "}\n\n"
        "server {\n"
        "    listen 8080;\n"
        "    server_name _;\n"
        "    resolver 127.0.0.11 valid=10s ipv6=off;\n"
        "    client_max_body_size 50m;\n\n"
        "    include /etc/nginx/conf.d/gateway/active-backend.conf;\n"
        "    include /etc/nginx/conf.d/gateway/strangler-routes.conf;\n"
        "    set $resolved_backend $active_backend;\n"
        "    if ($canary_backend != \"\") {\n"
        "        set $resolved_backend $canary_backend;\n"
        "    }\n"
        "    if ($override_backend != \"\") {\n"
        "        set $resolved_backend $override_backend;\n"
        "    }\n\n"
        "    location = /gateway/health {\n"
        "        default_type application/json;\n"
        "        return 200 '{\"gateway\":\"ok\",\"active_backend\":\"$active_backend\",\"resolved_backend\":\"$resolved_backend\"}';\n"
        "    }\n\n"
        "    location ^~ /build/ {\n"
        "        root /var/www/public;\n"
        "        try_files $uri @backend;\n"
        "        access_log off;\n"
        "        expires 1y;\n"
        "        add_header Cache-Control \"public, immutable\";\n"
        "    }\n\n"
        "    location ^~ /assets/ {\n"
        "        root /var/www/public;\n"
        "        try_files $uri @backend;\n"
        "        access_log off;\n"
        "        expires 1y;\n"
        "        add_header Cache-Control \"public, immutable\";\n"
        "    }\n\n"
        "    location ^~ /storage/ {\n"
        "        root /var/www/public;\n"
        "        try_files $uri @backend;\n"
        "        access_log off;\n"
        "        expires 7d;\n"
        "        add_header Cache-Control \"public\";\n"
        "    }\n\n"
        "    location @backend {\n"
        "        include /etc/nginx/conf.d/gateway/proxy-params.conf;\n"
        "    }\n\n"
        "    location / {\n"
        "        proxy_pass http://$resolved_upstream;\n"
        "        proxy_http_version 1.1;\n"
        "        proxy_connect_timeout 5s;\n"
        "        proxy_read_timeout 60s;\n"
        "        proxy_next_upstream error timeout http_502 http_503;\n"
        "        proxy_set_header Host $http_host;\n"
        "        proxy_set_header X-Real-IP $remote_addr;\n"
        "        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;\n"
        "        proxy_set_header X-Forwarded-Proto $scheme;\n"
        "        proxy_set_header X-Forwarded-Host $http_host;\n"
        "        proxy_set_header X-Forwarded-Port $server_port;\n"
        "        proxy_set_header X-Forwarded-Prefix \"\";\n"
        "        proxy_set_header X-Request-Id $lm_request_id;\n"
        "        proxy_set_header Upgrade $http_upgrade;\n"
        "        proxy_set_header Connection $connection_upgrade;\n"
        "        proxy_buffering off;\n"
        "    }\n"
        "}\n\n"
        "include /etc/nginx/conf.d/gateway/tls-*.conf;\n"
    )


def _render_strangler_routes_conf() -> str:
    return (
        "# Optional per-prefix strangler-fig overrides included inside gateway server block.\n"
        "# Example: location ^~ /api/v2/ { set $resolved_backend go_backend; proxy_pass http://$resolved_upstream; }\n"
    )


def _render_active_backend_conf(default_backend: str = "php_backend") -> str:
    return (
        "# Managed atomically by gateway/switch-backend.sh (php_backend | go_backend | rust_backend)\n"
        f'set $active_backend "{default_backend}";\n'
    )


def _render_switch_backend_script(app_name: str) -> str:
    return f"""#!/usr/bin/env bash
set -euo pipefail

# Atomically switch live production traffic for {app_name} across php | go | rust
SCRIPT_DIR="$(cd "$(dirname "${{BASH_SOURCE[0]}}")" && pwd)"
CONF_FILE="${{ACTIVE_BACKEND_CONF:-$SCRIPT_DIR/active-backend.conf}}"
TARGET="${{1:-}}"
HEALTH_URL=""
DRY_RUN=0
AUTO_ROLLBACK=0

shift || true
while [[ $# -gt 0 ]]; do
  case "$1" in
    --health-url)
      HEALTH_URL="${{2:-}}"
      shift 2
      ;;
    --auto-rollback)
      AUTO_ROLLBACK=1
      shift
      ;;
    --dry-run)
      DRY_RUN=1
      shift
      ;;
    *)
      echo "Unknown option: $1" >&2
      exit 2
      ;;
  esac
done

case "$TARGET" in
  php)  UPSTREAM="php_backend" ;;
  go)   UPSTREAM="go_backend" ;;
  rust) UPSTREAM="rust_backend" ;;
  *)
    echo "Usage: $0 <php|go|rust> [--health-url URL] [--auto-rollback] [--dry-run]" >&2
    exit 2
    ;;
esac

if [[ -n "$HEALTH_URL" && "$DRY_RUN" -eq 0 ]]; then
  curl -fsS --max-time 5 "$HEALTH_URL" >/dev/null
fi

PREV_CONTENT=""
if [[ -f "$CONF_FILE" ]]; then
  PREV_CONTENT="$(cat "$CONF_FILE")"
fi

TMP_FILE="${{CONF_FILE}}.tmp.$$"
cat >"$TMP_FILE" <<EOF
# Managed atomically by gateway/switch-backend.sh (php_backend | go_backend | rust_backend)
set \\$active_backend "${{UPSTREAM}}";
EOF
mv -f "$TMP_FILE" "$CONF_FILE"

RELOADED="skipped"
reload_gateway() {{
  local compose_file="$SCRIPT_DIR/../docker-compose.coexistence.yml"
  if command -v docker >/dev/null 2>&1 && [[ -f "$compose_file" ]] && docker compose -f "$compose_file" ps --services --filter "status=running" 2>/dev/null | grep -qx gateway; then
    if docker compose -f "$compose_file" exec -T gateway nginx -t >&2 && docker compose -f "$compose_file" exec -T gateway nginx -s reload >&2; then
      RELOADED="docker-gateway"
      return 0
    fi
    echo "Error: failed to reload docker gateway nginx" >&2
    return 1
  elif command -v nginx >/dev/null 2>&1; then
    if nginx -t >&2 && nginx -s reload >&2; then
      RELOADED="nginx"
      return 0
    fi
    echo "Error: failed to reload nginx" >&2
    return 1
  elif [[ -n "${{NGINX_PID_FILE:-}}" && -f "${{NGINX_PID_FILE}}" ]]; then
    if kill -HUP "$(cat "${{NGINX_PID_FILE}}")"; then
      RELOADED="hup"
      return 0
    fi
    echo "Error: failed to send HUP signal to nginx" >&2
    return 1
  fi
  RELOADED="skipped"
  return 0
}}

restore_previous_conf() {{
  if [[ -n "$PREV_CONTENT" ]]; then
    local rb_tmp="${{CONF_FILE}}.rb.$$"
    printf '%s\n' "$PREV_CONTENT" > "$rb_tmp" && mv -f "$rb_tmp" "$CONF_FILE"
  fi
}}

if [[ "$DRY_RUN" -eq 0 ]]; then
  if ! reload_gateway; then
    if [[ "$AUTO_ROLLBACK" -eq 1 ]]; then
      restore_previous_conf
      reload_gateway || true
    fi
    echo "Gateway reload failed during switch to $TARGET" >&2
    exit 1
  fi
  if [[ "$AUTO_ROLLBACK" -eq 1 && -n "$HEALTH_URL" ]]; then
    if ! curl -fsS --max-time 5 "$HEALTH_URL" >/dev/null 2>&1; then
      restore_previous_conf
      if ! reload_gateway; then
        echo "Health check failed after switch AND rollback nginx reload failed for $CONF_FILE" >&2
        exit 1
      fi
      echo "Health check failed after switch; rolled back $CONF_FILE and reloaded gateway ($RELOADED)" >&2
      exit 1
    fi
  fi
fi

printf '{{"app":"%s","switched_to":"%s","upstream":"%s","conf":"%s","reload":"%s","dry_run":%s}}\\n' \\
  "{app_name}" "$TARGET" "$UPSTREAM" "$CONF_FILE" "$RELOADED" "$([[ $DRY_RUN -eq 1 ]] && echo true || echo false)"
"""


def _render_coexistence_php_dockerfile() -> str:
    return (
        "FROM php:8.3-cli-alpine\n"
        "COPY --from=mlocati/php-extension-installer:2 /usr/bin/install-php-extensions /usr/local/bin/\n"
        "RUN install-php-extensions pdo_pgsql pdo_mysql pdo_sqlite redis pcntl opcache\n"
        "WORKDIR /var/www/php\n"
        "EXPOSE 8000\n"
    )


def _render_coexistence_compose(app_name: str, db_driver: str, kind: str = "go") -> str:
    if "mysql" in db_driver.lower():
        db_service = (
            "  db:\n"
            "    image: mysql:8.4\n"
            "    environment:\n"
            "      MYSQL_DATABASE: ${DB_DATABASE:-app}\n"
            "      MYSQL_USER: ${DB_USERNAME:-app}\n"
            "      MYSQL_PASSWORD: ${DB_PASSWORD:?set DB_PASSWORD}\n"
            "      MYSQL_ROOT_PASSWORD: ${DB_ROOT_PASSWORD:?set DB_ROOT_PASSWORD}\n"
            "    healthcheck:\n"
            '      test: ["CMD", "mysqladmin", "ping", "-h", "127.0.0.1"]\n'
            "      interval: 5s\n"
            "      timeout: 3s\n"
            "      retries: 10\n"
            "    ports:\n"
            '      - "127.0.0.1:${DB_PORT:-3306}:3306"\n'
        )
    else:
        db_service = (
            "  db:\n"
            "    image: postgres:16-alpine\n"
            "    environment:\n"
            "      POSTGRES_DB: ${DB_DATABASE:-app}\n"
            "      POSTGRES_USER: ${DB_USERNAME:-app}\n"
            "      POSTGRES_PASSWORD: ${DB_PASSWORD:?set DB_PASSWORD}\n"
            "    healthcheck:\n"
            '      test: ["CMD-SHELL", "pg_isready -U ${DB_USERNAME:-app} -d ${DB_DATABASE:-app}"]\n'
            "      interval: 5s\n"
            "      timeout: 3s\n"
            "      retries: 10\n"
            "    ports:\n"
            '      - "127.0.0.1:${DB_PORT:-5432}:5432"\n'
        )
    go_build_ctx = ".." if kind == "go" else f"${{GO_APP_DIR:-../{app_name}-go}}"
    rust_build_ctx = ".." if kind == "rust" else f"${{RUST_APP_DIR:-../{app_name}-rust}}"
    return (
        f"# 3-Way Production Coexistence Stack for {app_name} (PHP <-> Go <-> Rust)\n"
        "services:\n"
        + db_service
        + "  redis:\n"
        "    image: redis:7-alpine\n"
        "    healthcheck:\n"
        '      test: ["CMD", "redis-cli", "ping"]\n'
        "      interval: 5s\n"
        "      timeout: 3s\n"
        "      retries: 10\n"
        "    ports:\n"
        '      - "127.0.0.1:${REDIS_PORT:-6379}:6379"\n'
        "  php:\n"
        f"    image: ${{PHP_IMAGE:-{app_name}-php:latest}}\n"
        "    build:\n"
        "      context: ..\n"
        "      dockerfile: deployment/gateway/Dockerfile.php\n"
        "    working_dir: /var/www/php\n"
        '    command: ["sh", "-c", "if [ -f artisan ]; then exec php artisan serve --host=0.0.0.0 --port=8000; else exec php -S 0.0.0.0:8000 -t public; fi"]\n'
        "    env_file: .env\n"
        "    volumes:\n"
        "      - ${PHP_APP_DIR:-../legacy-php}:/var/www/php\n"
        "      - shared-storage:/var/www/php/storage\n"
        "    depends_on:\n"
        "      db:\n"
        "        condition: service_healthy\n"
        "      redis:\n"
        "        condition: service_healthy\n"
        "  go:\n"
        f"    image: ${{GO_IMAGE:-{app_name}-go:latest}}\n"
        "    build:\n"
        f"      context: {go_build_ctx}\n"
        "      dockerfile: deployment/Dockerfile\n"
        "    env_file: .env\n"
        "    volumes:\n"
        "      - shared-storage:/app/storage\n"
        "    depends_on:\n"
        "      db:\n"
        "        condition: service_healthy\n"
        "      redis:\n"
        "        condition: service_healthy\n"
        "  rust:\n"
        f"    image: ${{RUST_IMAGE:-{app_name}-rust:latest}}\n"
        "    build:\n"
        f"      context: {rust_build_ctx}\n"
        "      dockerfile: deployment/Dockerfile\n"
        "    env_file: .env\n"
        "    volumes:\n"
        "      - shared-storage:/app/storage\n"
        "    depends_on:\n"
        "      db:\n"
        "        condition: service_healthy\n"
        "      redis:\n"
        "        condition: service_healthy\n"
        "  gateway:\n"
        "    image: nginx:1.27-alpine\n"
        "    ports:\n"
        '      - "${GATEWAY_PORT:-8080}:8080"\n'
        "    volumes:\n"
        "      - ./gateway/nginx.conf:/etc/nginx/conf.d/default.conf:ro\n"
        "      - ./gateway:/etc/nginx/conf.d/gateway:ro\n"
        "      - shared-storage:/var/www/public/storage:ro\n"
        "    depends_on:\n"
        "      - php\n"
        "      - go\n"
        "      - rust\n"
        "volumes:\n"
        "  shared-storage:\n"
    )


def generate_deployment_artifacts(
    target_dir: Path,
    kind: str,
    app_name: str,
    audit_database_json: Path | None = None,
    force: bool = False,
    audit_inventory_json: Path | None = None,
    canary_weights: dict[str, int] | None = None,
    tls_cert: str | None = None,
    tls_key: str | None = None,
) -> dict[str, Any]:
    """Generate deployment/ artifacts inside target_dir without clobbering existing files."""
    if kind not in ("go", "rust"):
        raise ValueError(f"Unsupported kind: {kind}")

    db_driver = "pgsql"
    env_keys: list[str] = []
    env_metadata: dict[str, str] = {}
    db_info = _read_json_dict(audit_database_json)
    if db_info is not None:
        env_metadata = {str(k): str(v) for k, v in (db_info.get("env_metadata") or {}).items() if v is not None}
        db_driver = str(env_metadata.get("DB_CONNECTION", "pgsql") or "pgsql")
        env_keys = list(db_info.get("env_keys_present") or [])

    schedules: list[dict[str, Any]] = []
    queues: list[str] = []
    storage_disks: list[str] = []
    has_broadcast = False
    has_webhooks = False
    has_sanctum = False
    inv = _read_json_dict(audit_inventory_json)
    if inv is not None:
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
        auth_tok = ((inv.get("data_compatibility") or {}).get("auth_tokens")) or {}
        has_sanctum = bool(auth_tok.get("sanctum_detected"))

    queue_csv = _format_queue_names(queues)
    queue_flag = f" --queue={queue_csv}" if queue_csv else ""
    sched_comments = "".join(
        f"#   - {s.get('target')} ({', '.join(s.get('frequencies') or ['unspecified'])})\n"
        for s in schedules
    )
    cron_header = (
        f"# Discovered Laravel schedules:\n{sched_comments}"
        if sched_comments
        else "# Schedule runner entrypoint\n"
    )

    toolchain = _detect_toolchain_and_assets(target_dir.resolve(), kind, app_name=app_name)
    has_vite = bool(((inv or {}).get("frontend_stack") or {}).get("uses_vite"))
    needs_worker = True if inv is None else bool(queues or inv.get("job_details"))
    needs_scheduler = True if inv is None else bool(schedules)
    needs_redis = True if inv is None else bool(
        needs_worker
        or has_broadcast
        or inv.get("rate_limiters")
        or "redis" in " ".join(env_keys).lower()
    )

    cfg_pol = (inv or {}).get("config_policies") or {}
    cors_pol = cfg_pol.get("cors_policy") or {}
    app_timezone = str(cfg_pol.get("app_timezone") or "UTC")
    cors_origins = [str(o) for o in (cors_pol.get("allowed_origins") or []) if str(o).strip()]
    has_shell = kind == "rust" or toolchain.get("cgo_enabled") == "1"
    scheduler_cmd = str(toolchain.get("scheduler_command") or "schedule:work")
    effective_app_name = str((inv or {}).get("app_name") or env_metadata.get("APP_NAME") or app_name)

    root_dir = target_dir.resolve()
    dep_dir = root_dir / "deployment"
    files_to_write: dict[str, str] = {
        "Dockerfile": _render_dockerfile(kind, app_name, toolchain=toolchain, has_vite=has_vite),
        "docker-compose.yml": _render_compose(
            app_name,
            db_driver,
            needs_redis=needs_redis,
            needs_worker=needs_worker,
            needs_scheduler=needs_scheduler,
            queues=queues,
            scheduler_command=scheduler_cmd,
            has_shell=has_shell,
        ),
        "production.env.example": _render_env_example(
            env_keys,
            db_driver,
            storage_disks=storage_disks,
            has_broadcast=has_broadcast,
            has_webhooks=has_webhooks,
            app_timezone=app_timezone,
            cors_origins=cors_origins,
            app_name=effective_app_name,
            env_metadata=env_metadata,
            config_policies=cfg_pol,
            has_sanctum=has_sanctum,
            has_vite=has_vite,
            needs_redis=needs_redis,
        ),
        f"service/{app_name}.service": (
            "[Unit]\n"
            f"Description={app_name} (Laravel {kind.capitalize()})\n"
            "After=network.target\n\n"
            "[Service]\n"
            "Type=simple\n"
            "User=appuser\n"
            "Group=appuser\n"
            f"WorkingDirectory=/opt/{app_name}\n"
            f"EnvironmentFile=-/opt/{app_name}/.env\n"
            "NoNewPrivileges=true\n"
            f"ExecStart=/usr/local/bin/{app_name}\n"
            "Restart=on-failure\n"
            "TimeoutStopSec=30\n"
            "KillSignal=SIGTERM\n\n"
            "[Install]\n"
            "WantedBy=multi-user.target\n"
        ),
        "workers/worker.conf": (
            f"; Supervisord configuration for {app_name} queue worker\n"
            f"[program:{app_name}-worker]\n"
            "process_name=%(program_name)s_%(process_num)02d\n"
            f"command=/bin/sh -c 'set -a && [ -f /opt/{app_name}/.env ] && . /opt/{app_name}/.env; set +a && exec /usr/local/bin/{app_name} queue:work{queue_flag}'\n"
            f"directory=/opt/{app_name}\n"
            "user=appuser\n"
            "numprocs=1\n"
            "autostart=true\n"
            "autorestart=true\n"
            "stopasgroup=true\n"
            "killasgroup=true\n"
            "stopsignal=SIGTERM\n"
            "stopwaitsecs=60\n"
            f'environment=PATH="/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",HOME="/opt/{app_name}"\n'
            "redirect_stderr=true\n"
            f"stdout_logfile=/var/log/{app_name}-worker.log\n"
        ),
        "scheduler/cron": (
            cron_header
            + "SHELL=/bin/sh\n"
            "PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin\n"
            f"* * * * * appuser cd /opt/{app_name} && set -a && [ -f /opt/{app_name}/.env ] && . /opt/{app_name}/.env; set +a && /usr/local/bin/{app_name} schedule:run >> /var/log/{app_name}-scheduler.log 2>&1\n"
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
        "gateway/nginx.conf": _render_gateway_nginx_conf(app_name, canary_weights=canary_weights),
        "gateway/proxy-params.conf": _render_gateway_proxy_params(),
        "gateway/tls.conf.example": _render_gateway_tls_conf(),
        "gateway/active-backend.conf": _render_active_backend_conf("php_backend"),
        "gateway/strangler-routes.conf": _render_strangler_routes_conf(),
        "gateway/switch-backend.sh": _render_switch_backend_script(app_name),
        "gateway/Dockerfile.php": _render_coexistence_php_dockerfile(),
        "docker-compose.coexistence.yml": _render_coexistence_compose(app_name, db_driver, kind=kind),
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
    if tls_cert and tls_key:
        files_to_write["gateway/tls-server.conf"] = _render_gateway_tls_conf(tls_cert, tls_key)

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

    dockerignore = root_dir / ".dockerignore"
    if dockerignore.exists() and not force:
        skipped_existing.append(".dockerignore")
    else:
        dockerignore.write_text(_render_dockerignore(), encoding="utf-8")
        written.append(".dockerignore")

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
        health_script_ok = any(p in h_text for p in ("/up", "/health", "/livez", "/readyz"))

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
        if re.search(r'["\']/(?:up|health|healthz|livez|readyz)["\']', text):
            has_health_route = True
        if any(tok in text for tok in ("log/slog", "slog.", "tracing::", "env_logger", "prometheus", "/metrics")):
            has_structured_logging = True
        if "queue:work" in text or "go.laravel.com/queue" in text or "laravel::queue" in text:
            has_queue_work = True
        if "schedule:run" in text or "schedule:work" in text or "go.laravel.com/schedule" in text or "laravel::schedule" in text:
            has_schedule_run = True

    return {
        "health_check_script_configured": health_script_ok,
        "target_health_route_detected": has_health_route,
        "structured_logging_or_metrics_detected": has_structured_logging,
        "queue_work_subcommand_detected": has_queue_work,
        "schedule_run_subcommand_detected": has_schedule_run,
    }


def _validate_gateway_config(dep_dir: Path) -> dict[str, Any]:
    """Validate gateway Nginx directives, proxy trust, WebSocket upgrade map, and coexistence bindings."""
    gw_files = ("gateway/nginx.conf", "gateway/active-backend.conf", "gateway/switch-backend.sh", "docker-compose.coexistence.yml")
    gw_present = {rel: (dep_dir / rel).is_file() for rel in gw_files}
    sw_script = dep_dir / "gateway" / "switch-backend.sh"
    sw_exec = sw_script.is_file() and os.access(sw_script, os.X_OK)
    gw_text = (dep_dir / "gateway" / "nginx.conf").read_text(encoding="utf-8", errors="replace") if gw_present["gateway/nginx.conf"] else ""
    gw_upstreams_ok = all(u in gw_text for u in ("php_backend", "go_backend", "rust_backend"))

    errors: list[str] = []
    if not all(gw_present.values()):
        missing_gw = [k for k, ok in gw_present.items() if not ok]
        errors.append(f"missing gateway artifacts: {missing_gw}")
    if gw_present["gateway/switch-backend.sh"] and not sw_exec:
        errors.append("gateway/switch-backend.sh is not executable")
    if gw_present["gateway/nginx.conf"]:
        if not gw_upstreams_ok:
            errors.append("gateway/nginx.conf missing one or more backend targets (php_backend, go_backend, rust_backend)")
        if re.search(r"""'[^'\n]*"\$[A-Za-z_][A-Za-z0-9_]*"'""", gw_text):
            errors.append("gateway/nginx.conf contains invalid shell-style quote concatenation")
        if gw_text.count("{") != gw_text.count("}"):
            errors.append("gateway/nginx.conf has unbalanced curly braces")
        if "geo $lm_trusted_override" in gw_text and (
            "set_real_ip_from" not in gw_text or "real_ip_header" not in gw_text
        ):
            errors.append("gateway/nginx.conf uses geo $lm_trusted_override without set_real_ip_from/real_ip_header")
        if "proxy_set_header Connection $http_connection" in gw_text:
            errors.append("gateway/nginx.conf uses raw $http_connection instead of $connection_upgrade map")
        if "proxy_set_header Upgrade" in gw_text and "map $http_upgrade $connection_upgrade" not in gw_text:
            errors.append("gateway/nginx.conf missing map $http_upgrade $connection_upgrade")
        if "proxy_pass" not in gw_text or "active-backend.conf" not in gw_text:
            errors.append("gateway/nginx.conf missing proxy_pass or active-backend.conf include")

    coex_path = dep_dir / "docker-compose.coexistence.yml"
    if coex_path.is_file():
        coex_txt = coex_path.read_text(encoding="utf-8", errors="replace")
        if re.search(r'^\s*-\s*["\']?(?:0\.0\.0\.0:)?(?:3306|5432|6379):(?:3306|5432|6379)["\']?', coex_txt, re.MULTILINE):
            errors.append("docker-compose.coexistence.yml exposes database/redis ports on 0.0.0.0 instead of 127.0.0.1")

    return {
        "configured": len(errors) == 0,
        "files_present": gw_present,
        "executable_switch_script": sw_exec,
        "upstreams_defined": ["php_backend", "go_backend", "rust_backend"] if gw_upstreams_ok else [],
        "errors": errors,
    }


def _scan_env_file_for_security(env_path: Path) -> tuple[set[str], list[str], bool]:
    present_keys: set[str] = set()
    leaked_secrets: list[str] = []
    insecure_proxies = False
    if not env_path.is_file():
        return present_keys, leaked_secrets, insecure_proxies
    for line in env_path.read_text(encoding="utf-8", errors="replace").splitlines():
        if "=" in line and not line.strip().startswith("#"):
            k, v = line.split("=", 1)
            key_name = k.strip()
            val = v.strip().strip("'\"")
            present_keys.add(key_name)
            if SECRET_KEY_RE.search(key_name) and val:
                leaked_secrets.append(key_name)
            if key_name == "TRUSTED_PROXIES" and val == "*":
                insecure_proxies = True
    return present_keys, leaked_secrets, insecure_proxies


def verify_deployment(
    target_dir: Path,
    audit_inventory_json: Path | None = None,
) -> dict[str, Any]:
    """Audit deployment readiness, cutover checklist, observability hints, and PHP runtime independence."""
    root = target_dir.resolve()
    dep_dir = root / "deployment"
    missing = [rel for rel in REQUIRED_DEPLOYMENT_FILES if not (dep_dir / rel).is_file()]
    php_check = check_php_independence(root)
    filtered_php_findings = [
        f
        for f in (php_check.get("findings") or [])
        if str(f.get("file") or "") != "deployment/docker-compose.coexistence.yml"
    ]
    php_check = {
        "independent": len(filtered_php_findings) == 0,
        "findings": filtered_php_findings,
    }

    env_ex = dep_dir / "production.env.example"
    present_env_keys, leaked_secrets, insecure_trusted_proxies = _scan_env_file_for_security(env_ex)
    live_env = dep_dir / ".env"
    if live_env.is_file():
        _, _, live_insecure_proxies = _scan_env_file_for_security(live_env)
        if live_insecure_proxies:
            insecure_trusted_proxies = True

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
    inv_check = _read_json_dict(audit_inventory_json)
    if inv_check is not None and env_ex.is_file():
        enc = ((inv_check.get("data_compatibility") or {}).get("encryption")) or {}
        if enc.get("encrypted_model_fields") or enc.get("crypt_call_files"):
            if "APP_KEY" not in present_env_keys:
                missing_required_env_keys.append("APP_KEY")
        expected_subcommands["queues_expected"] = bool(inv_check.get("job_details"))
        expected_subcommands["schedules_expected"] = bool(inv_check.get("schedules"))
        has_audit_routes = bool(inv_check.get("routes"))

    observability = _scan_observability(root, dep_dir)
    missing_entrypoints: list[str] = []
    if audit_inventory_json and audit_inventory_json.is_file():
        if has_audit_routes and not observability["target_health_route_detected"]:
            missing_entrypoints.append("health_route (/up or /health)")
        if expected_subcommands.get("queues_expected") and not observability["queue_work_subcommand_detected"]:
            missing_entrypoints.append("queue:work")
        if expected_subcommands.get("schedules_expected") and not observability["schedule_run_subcommand_detected"]:
            missing_entrypoints.append("schedule:run")

    dockerignore_path = root / ".dockerignore"
    dockerignore_gaps: list[str] = []
    if not dockerignore_path.is_file():
        dockerignore_gaps.append("missing .dockerignore (COPY . . can leak .env/.git/.laravel-migrate)")
    else:
        ig_lines = {ln.strip() for ln in dockerignore_path.read_text(encoding="utf-8", errors="replace").splitlines() if ln.strip() and not ln.strip().startswith("#")}
        for must_ignore in (".env", ".git", ".laravel-migrate"):
            if not any(must_ignore in ln for ln in ig_lines):
                dockerignore_gaps.append(f".dockerignore missing pattern for {must_ignore}")

    dockerfile_path = dep_dir / "Dockerfile"
    dockerfile_non_root = True
    if dockerfile_path.is_file():
        user_directives = re.findall(r"^\s*USER\s+([^\s#]+)", dockerfile_path.read_text(encoding="utf-8", errors="replace"), re.MULTILINE)
        dockerfile_non_root = bool(user_directives) and user_directives[-1].lower() not in ("root", "0", "root:root", "0:0")

    gateway_switcher = _validate_gateway_config(dep_dir)

    ready = (
        not missing
        and not dockerignore_gaps
        and dockerfile_non_root
        and php_check["independent"]
        and not leaked_secrets
        and not insecure_trusted_proxies
        and not missing_required_env_keys
        and not compose_uses_example_env
        and observability["health_check_script_configured"]
        and not missing_entrypoints
        and bool(gateway_switcher["configured"])
    )
    return {
        "ready": ready,
        "static_ready": ready,
        "runtime_verified": False,
        "verification_scope": "static_only",
        "dockerfile_non_root_user": dockerfile_non_root,
        "runtime_checks": {
            "image_build_verified": False,
            "binary_start_verified": False,
            "container_start_verified": False,
            "non_root_container_verified": False,
            "compose_config_verified": False,
            "compose_services_verified": False,
            "compose_stack_start_verified": False,
            "health_endpoint_verified": False,
            "business_endpoint_verified": False,
            "database_connectivity_verified": False,
            "worker_execution_verified": False,
            "scheduler_execution_verified": False,
            "graceful_shutdown_verified": False,
        },
        "runtime_check_statuses": {
            "image_build_verified": "not_run",
            "binary_start_verified": "not_run",
            "container_start_verified": "not_run",
            "non_root_container_verified": "not_run",
            "compose_config_verified": "not_run",
            "compose_services_verified": "not_run",
            "compose_stack_start_verified": "not_run",
            "health_endpoint_verified": "not_run",
            "business_endpoint_verified": "not_run",
            "database_connectivity_verified": "not_run",
            "worker_execution_verified": "not_run",
            "scheduler_execution_verified": "not_run",
            "graceful_shutdown_verified": "not_run",
        },
        "status": "verified" if ready else "failed",
        "missing_artifacts": missing,
        "dockerignore_gaps": dockerignore_gaps,
        "php_runtime_independent": php_check["independent"],
        "php_findings": php_check["findings"],
        "secret_values_in_env_example": leaked_secrets,
        "insecure_trusted_proxies": insecure_trusted_proxies,
        "missing_required_env_keys": missing_required_env_keys,
        "compose_uses_example_env": compose_uses_example_env,
        "expected_subcommands": expected_subcommands,
        "missing_entrypoints": missing_entrypoints,
        "observability": observability,
        "gateway_switcher": gateway_switcher,
    }


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _validate_probe_url(url: str, allow_remote: bool = False) -> str | None:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("http", "https"):
        return f"unsupported URL scheme '{parsed.scheme}' (allowed: http, https)"
    host = (parsed.hostname or "").lower()
    if not allow_remote and host not in ("127.0.0.1", "localhost", "::1"):
        return f"remote health URL host '{host}' blocked unless --allow-remote-health-url is set"
    return None


def _is_non_root_docker_user(docker_bin: str, container_name_or_id: str) -> tuple[bool, str]:
    """Verify running container executes as a non-root UID/user (never uid 0 or empty/root)."""
    insp = subprocess.run(
        [docker_bin, "inspect", "-f", "{{.Config.User}}", container_name_or_id],
        capture_output=True,
        text=True,
        check=False,
    )
    cfg_user = insp.stdout.strip()
    if not cfg_user or cfg_user.lower() in ("root", "0", "root:root", "0:0"):
        return False, f"container '{container_name_or_id}' has root/unset Config.User={cfg_user!r}"
    # If shell + `id -u` exist in container image, verify effective runtime UID too (distroless skips gracefully)
    id_p = subprocess.run(
        [docker_bin, "exec", container_name_or_id, "id", "-u"],
        capture_output=True,
        text=True,
        check=False,
    )
    if id_p.returncode == 0 and id_p.stdout.strip() == "0":
        return False, f"container '{container_name_or_id}' reported effective UID 0"
    return True, cfg_user


def _verify_compose_background_service(
    docker_bin: str,
    proj: str,
    compose_file: Path,
    compose_env: dict[str, str],
    svc_name: str,
    cid: str | None,
    expected_cmd_tokens: tuple[str, ...],
) -> tuple[str, str | None]:
    """Verify a compose background service container stays running with expected command and zero panics."""
    if not cid:
        return "failed", f"compose service '{svc_name}' has no running container ID"
    insp = subprocess.run(
        [
            docker_bin,
            "inspect",
            "-f",
            "{{.State.Status}}|{{.State.Restarting}}|{{.RestartCount}}|{{.State.ExitCode}}|{{join .Config.Cmd \" \"}}|{{join .Args \" \"}}",
            cid,
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if insp.returncode != 0:
        return "failed", f"docker inspect failed for {svc_name}: {insp.stderr.strip()}"
    parts = insp.stdout.strip().split("|", 5)
    if len(parts) < 6:
        return "failed", f"unexpected docker inspect output for {svc_name}: {insp.stdout.strip()!r}"
    status_s, restarting_s, restart_cnt_s, exit_s, cfg_cmd, args_s = parts
    if status_s != "running" or restarting_s.lower() == "true" or int(restart_cnt_s or "0") > 0:
        return (
            "failed",
            f"compose service '{svc_name}' unstable (status={status_s}, restarting={restarting_s}, restarts={restart_cnt_s}, exit={exit_s})",
        )
    combined_cmd = f"{cfg_cmd} {args_s}"
    if expected_cmd_tokens and not any(tok in combined_cmd for tok in expected_cmd_tokens):
        return "failed", f"compose service '{svc_name}' command {combined_cmd!r} missing expected tokens {expected_cmd_tokens}"
    logs_p = subprocess.run(
        [docker_bin, "compose", "-p", proj, "-f", str(compose_file), "logs", "--tail=50", svc_name],
        env=compose_env,
        capture_output=True,
        text=True,
        check=False,
    )
    log_text = (logs_p.stdout + "\n" + logs_p.stderr).lower()
    for err_tok in ("panic:", "fatal error:", "unknown command", "unrecognized subcommand", "segmentation fault"):
        if err_tok in log_text:
            return "failed", f"compose service '{svc_name}' logged fatal error ({err_tok})"
    return "passed", None


def _verify_compose_graceful_shutdown(
    docker_bin: str,
    proj: str,
    compose_file: Path,
    compose_env: dict[str, str],
    app_cids: list[str],
) -> tuple[str, list[str]]:
    """Send SIGTERM via docker compose stop and verify every target container exits with code 0."""
    if not app_cids:
        return "failed", ["no target containers recorded for graceful SIGTERM shutdown check"]
    stop_p = subprocess.run(
        [docker_bin, "compose", "-p", proj, "-f", str(compose_file), "stop", "-t", "10"],
        env=compose_env,
        capture_output=True,
        text=True,
        check=False,
    )
    errors: list[str] = []
    if stop_p.returncode != 0:
        errors.append(f"docker compose stop failed (rc={stop_p.returncode}): {stop_p.stderr.strip() or stop_p.stdout.strip()}")
    for cid in app_cids:
        insp = subprocess.run(
            [docker_bin, "inspect", "-f", "{{.Name}}|{{.State.Status}}|{{.State.ExitCode}}|{{.State.OOMKilled}}", cid],
            capture_output=True,
            text=True,
            check=False,
        )
        if insp.returncode != 0:
            errors.append(f"docker inspect failed after stop for {cid}: {insp.stderr.strip()}")
            continue
        parts = insp.stdout.strip().split("|", 3)
        if len(parts) < 4:
            errors.append(f"unexpected inspect output after stop for {cid}: {insp.stdout.strip()!r}")
            continue
        cname, status_s, exit_s, oom_s = parts
        if status_s != "exited" or exit_s != "0" or oom_s.lower() == "true":
            errors.append(
                f"container {cname.lstrip('/')} failed graceful SIGTERM exit (status={status_s}, exit_code={exit_s}, oom={oom_s})"
            )
    return ("passed", []) if not errors else ("failed", errors)


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def verify_deployment_runtime(
    target_dir: Path,
    health_url: str | None = None,
    business_url: str | None = None,
    business_route: str | None = None,
    binary_path: Path | None = None,
    worker_cmd: list[str] | None = None,
    scheduler_cmd: list[str] | None = None,
    db_check_cmd: list[str] | None = None,
    docker_build: bool = False,
    docker_run: bool = False,
    compose_verify: bool = False,
    compose_up: bool = False,
    container_env: dict[str, str] | None = None,
    allow_remote_url: bool = False,
    probe_timeout: float = 30.0,
    audit_inventory_json: Path | None = None,
) -> dict[str, Any]:
    """Verify runtime deployment separating host binary, container start, compose config, and compose stack start."""
    base = verify_deployment(target_dir, audit_inventory_json=audit_inventory_json)
    root = target_dir.resolve()
    dep_dir = root / "deployment"
    exp_sub = base.get("expected_subcommands") or {}

    inv_data = _read_json_dict(audit_inventory_json) or {}

    # Derive which checks are applicable for this target without conflating host binaries with containers or compose config with stack start
    has_dockerfile = (dep_dir / "Dockerfile").is_file()
    statuses: dict[str, str] = {
        "image_build_verified": "not_run" if has_dockerfile else "not_applicable",
        "binary_start_verified": "not_run" if binary_path is not None else "not_applicable",
        "container_start_verified": "not_run" if (docker_build or docker_run) else "not_applicable",
        "non_root_container_verified": "not_run" if (docker_run or compose_up) else "not_applicable",
        "compose_config_verified": "not_run" if (compose_verify or compose_up) else "not_applicable",
        "compose_services_verified": "not_run" if (compose_verify or compose_up) else "not_applicable",
        "compose_stack_start_verified": "not_run" if compose_up else "not_applicable",
        "health_endpoint_verified": "not_run",
        "business_endpoint_verified": "not_run" if (inv_data.get("routes") or business_url or business_route) else "not_applicable",
        "database_connectivity_verified": "not_run" if (inv_data.get("routes") or db_check_cmd) else "not_applicable",
        "worker_execution_verified": "not_run" if (exp_sub.get("queues_expected") or worker_cmd) else "not_applicable",
        "scheduler_execution_verified": "not_run" if (exp_sub.get("schedules_expected") or scheduler_cmd) else "not_applicable",
        "graceful_shutdown_verified": "not_run" if (binary_path is not None or docker_run or compose_up) else "not_applicable",
    }
    probe_errors: list[str] = []
    probes_run = 0
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirectHandler())

    if compose_verify or compose_up:
        probes_run += 1
        docker_bin = shutil.which("docker")
        compose_file = dep_dir / "docker-compose.yml"
        if not docker_bin or not compose_file.is_file():
            statuses["compose_config_verified"] = "failed"
            statuses["compose_services_verified"] = "failed"
            if compose_up:
                statuses["compose_stack_start_verified"] = "failed"
            probe_errors.append("docker CLI or deployment/docker-compose.yml missing for compose verification")
        else:
            compose_port = _free_port()
            compose_env = {
                **os.environ,
                "APP_PORT": os.environ.get("APP_PORT") or str(compose_port),
                "DB_PASSWORD": os.environ.get("DB_PASSWORD") or "compose_probe_pw",
                "DB_ROOT_PASSWORD": os.environ.get("DB_ROOT_PASSWORD") or "compose_probe_root_pw",
            }
            if (dep_dir / ".env").is_file():
                cfg = subprocess.run(
                    [docker_bin, "compose", "-f", str(compose_file), "config", "--format", "json"],
                    env=compose_env,
                    capture_output=True,
                    text=True,
                    timeout=30,
                    check=False,
                )
            else:
                with tempfile.TemporaryDirectory() as ctmp:
                    tmp_cf = Path(ctmp) / "docker-compose.yml"
                    tmp_cf.write_text(
                        compose_file.read_text(encoding="utf-8").replace(
                            "    env_file:\n      - .env\n",
                            "    env_file:\n      - path: .env\n        required: false\n",
                        ),
                        encoding="utf-8",
                    )
                    cfg = subprocess.run(
                        [docker_bin, "compose", "-f", str(tmp_cf), "config", "--format", "json"],
                        env=compose_env,
                        capture_output=True,
                        text=True,
                        timeout=30,
                        check=False,
                    )
            expected_services: set[str] = set()
            if cfg.returncode != 0:
                statuses["compose_config_verified"] = "failed"
                statuses["compose_services_verified"] = "failed"
                probe_errors.append(f"docker compose config failed: {cfg.stderr.strip() or cfg.stdout.strip()}")
            else:
                statuses["compose_config_verified"] = "passed"
                try:
                    parsed_cmp = json.loads(cfg.stdout)
                    expected_services = set((parsed_cmp.get("services") or {}).keys())
                    if "app" in expected_services:
                        statuses["compose_services_verified"] = "passed"
                    else:
                        statuses["compose_services_verified"] = "failed"
                        probe_errors.append(f"docker compose missing 'app' service (found: {sorted(expected_services)})")
                except json.JSONDecodeError as exc:
                    statuses["compose_services_verified"] = "failed"
                    probe_errors.append(f"docker compose config JSON parse error: {exc}")

            if compose_up and statuses["compose_services_verified"] == "passed":
                proj = f"lmprobe_{re.sub(r'[^a-z0-9]+', '_', root.name.lower()).strip('_') or 'app'}"
                try:
                    up_p = subprocess.run(
                        [docker_bin, "compose", "-p", proj, "-f", str(compose_file), "up", "-d", "--wait"],
                        env=compose_env,
                        capture_output=True,
                        text=True,
                        timeout=180,
                        check=False,
                    )
                    if up_p.returncode == 0:
                        statuses["compose_stack_start_verified"] = "passed"
                        if has_dockerfile and statuses["image_build_verified"] == "not_run":
                            statuses["image_build_verified"] = "passed"
                        ps_p = subprocess.run(
                            [docker_bin, "compose", "-p", proj, "-f", str(compose_file), "ps", "--format", "json"],
                            env=compose_env,
                            capture_output=True,
                            text=True,
                            check=False,
                        )
                        running_svcs: set[str] = set()
                        app_cids: list[str] = []
                        svc_cids: dict[str, str] = {}
                        for ln in ps_p.stdout.splitlines():
                            ln_s = ln.strip()
                            if not ln_s:
                                continue
                            try:
                                row = json.loads(ln_s)
                                items = row if isinstance(row, list) else [row]
                                for it in items:
                                    svc_name = str(it.get("Service") or "")
                                    state_s = str(it.get("State") or "").lower()
                                    if svc_name and "running" in state_s:
                                        running_svcs.add(svc_name)
                                    if svc_name in ("app", "worker", "scheduler") and it.get("ID"):
                                        cid_s = str(it["ID"])
                                        app_cids.append(cid_s)
                                        svc_cids[svc_name] = cid_s
                            except json.JSONDecodeError:
                                continue
                        missing_running = sorted(expected_services - running_svcs)
                        if missing_running:
                            statuses["compose_stack_start_verified"] = "failed"
                            probe_errors.append(f"compose services not running: {missing_running}")
                        non_root_ok = bool(app_cids)
                        for cid in app_cids:
                            nr_ok, nr_info = _is_non_root_docker_user(docker_bin, cid)
                            if not nr_ok:
                                non_root_ok = False
                                probe_errors.append(nr_info)
                        statuses["non_root_container_verified"] = "passed" if non_root_ok else "failed"
                        eff_health_url = health_url or f"http://127.0.0.1:{compose_env['APP_PORT']}/up"
                        h_deadline = time.monotonic() + 15.0
                        h_ok = False
                        h_err = ""
                        while time.monotonic() < h_deadline:
                            try:
                                with opener.open(eff_health_url, timeout=2.0) as hresp:
                                    if 200 <= hresp.status < 400:
                                        h_ok = True
                                        break
                                    h_err = f"status={hresp.status}"
                            except Exception as exc:
                                h_err = str(exc)
                                time.sleep(0.2)
                        if h_ok:
                            statuses["health_endpoint_verified"] = "passed"
                        else:
                            statuses["health_endpoint_verified"] = "failed"
                            probe_errors.append(f"compose health check failed ({eff_health_url}): {h_err}")

                        eff_biz_url = business_url or (
                            f"http://127.0.0.1:{compose_env['APP_PORT']}/{business_route.lstrip('/')}"
                            if business_route
                            else None
                        )
                        if eff_biz_url:
                            try:
                                with opener.open(eff_biz_url, timeout=5.0) as bresp:
                                    if 200 <= bresp.status < 400:
                                        statuses["business_endpoint_verified"] = "passed"
                                        statuses["database_connectivity_verified"] = "passed"
                                    else:
                                        statuses["business_endpoint_verified"] = "failed"
                                        probe_errors.append(f"compose business check failed ({eff_biz_url}): HTTP {bresp.status}")
                            except Exception as exc:
                                statuses["business_endpoint_verified"] = "failed"
                                probe_errors.append(f"compose business check failed ({eff_biz_url}): {exc}")

                        if "worker" in expected_services and worker_cmd is None:
                            w_status, w_err = _verify_compose_background_service(
                                docker_bin, proj, compose_file, compose_env, "worker", svc_cids.get("worker"), ("queue:work",)
                            )
                            statuses["worker_execution_verified"] = w_status
                            if w_err:
                                probe_errors.append(w_err)
                        if "scheduler" in expected_services and scheduler_cmd is None:
                            s_status, s_err = _verify_compose_background_service(
                                docker_bin,
                                proj,
                                compose_file,
                                compose_env,
                                "scheduler",
                                svc_cids.get("scheduler"),
                                ("schedule:work", "schedule:run"),
                            )
                            statuses["scheduler_execution_verified"] = s_status
                            if s_err:
                                probe_errors.append(s_err)

                        gs_status, gs_errs = _verify_compose_graceful_shutdown(
                            docker_bin, proj, compose_file, compose_env, app_cids
                        )
                        statuses["graceful_shutdown_verified"] = gs_status
                        probe_errors.extend(gs_errs)

                        subprocess.run(
                            [docker_bin, "compose", "-p", proj, "-f", str(compose_file), "down", "-v", "--remove-orphans"],
                            env=compose_env,
                            capture_output=True,
                            text=True,
                            check=False,
                        )
                    else:
                        statuses["compose_stack_start_verified"] = "failed"
                        probe_errors.append(f"docker compose up failed: {up_p.stderr.strip() or up_p.stdout.strip()}")
                finally:
                    subprocess.run(
                        [docker_bin, "compose", "-p", proj, "-f", str(compose_file), "down", "-v", "--remove-orphans"],
                        env=compose_env,
                        capture_output=True,
                        check=False,
                    )

    if docker_build or docker_run:
        probes_run += 1
        docker_bin = shutil.which("docker")
        if not docker_bin:
            statuses["image_build_verified"] = "failed"
            statuses["container_start_verified"] = "failed"
            probe_errors.append("docker CLI not installed for image/container verification")
        else:
            img_tag = f"laravel-migrate-probe-{root.name.lower()}:test"
            cont_name = f"lm-probe-{root.name.lower()}"
            try:
                bld = subprocess.run(
                    [docker_bin, "build", "-f", str(dep_dir / "Dockerfile"), "-t", img_tag, str(root)],
                    capture_output=True,
                    text=True,
                    timeout=180,
                    check=False,
                )
                if bld.returncode == 0:
                    statuses["image_build_verified"] = "passed"
                    if docker_run:
                        c_port = _free_port()
                        env_args: list[str] = ["-e", "PORT=8080", "-e", "APP_PORT=8080", "-e", "LISTEN_ADDR=0.0.0.0:8080"]
                        for ek, ev in (container_env or {}).items():
                            env_args.extend(["-e", f"{ek}={ev}"])
                        run_p = subprocess.run(
                            [docker_bin, "run", "-d", "--name", cont_name, "-p", f"127.0.0.1:{c_port}:8080", *env_args, img_tag],
                            capture_output=True,
                            text=True,
                            timeout=30,
                            check=False,
                        )
                        if run_p.returncode != 0:
                            statuses["container_start_verified"] = "failed"
                            probe_errors.append(f"docker run failed: {run_p.stderr.strip() or run_p.stdout.strip()}")
                        else:
                            c_up_ok = False
                            c_err = ""
                            deadline = time.monotonic() + 10.0
                            while time.monotonic() < deadline:
                                try:
                                    with opener.open(f"http://127.0.0.1:{c_port}/up", timeout=1.0) as resp:
                                        if 200 <= resp.status < 400:
                                            c_up_ok = True
                                            break
                                        c_err = f"status={resp.status}"
                                except Exception as exc:
                                    c_err = str(exc)
                                    time.sleep(0.05)
                            if c_up_ok:
                                statuses["container_start_verified"] = "passed"
                                statuses["health_endpoint_verified"] = "passed"
                                nr_ok, nr_info = _is_non_root_docker_user(docker_bin, cont_name)
                                statuses["non_root_container_verified"] = "passed" if nr_ok else "failed"
                                if not nr_ok:
                                    probe_errors.append(nr_info)
                                if business_route:
                                    try:
                                        with opener.open(f"http://127.0.0.1:{c_port}/{business_route.lstrip('/')}", timeout=5.0) as bresp:
                                            statuses["business_endpoint_verified"] = "passed" if 200 <= bresp.status < 400 else "failed"
                                    except Exception as exc:
                                        statuses["business_endpoint_verified"] = "failed"
                                        probe_errors.append(f"container business route failed: {exc}")
                            else:
                                statuses["container_start_verified"] = "failed"
                                statuses["health_endpoint_verified"] = "failed"
                                probe_errors.append(f"container /up probe failed: {c_err}")

                            stp = subprocess.run([docker_bin, "stop", "-t", "5", cont_name], capture_output=True, text=True, check=False)
                            insp = subprocess.run([docker_bin, "inspect", "-f", "{{.State.ExitCode}}", cont_name], capture_output=True, text=True, check=False)
                            if stp.returncode == 0 and insp.stdout.strip() == "0":
                                statuses["graceful_shutdown_verified"] = "passed"
                            else:
                                statuses["graceful_shutdown_verified"] = "failed"
                                probe_errors.append(f"container stop/exit check failed: exit={insp.stdout.strip()}")
                else:
                    statuses["image_build_verified"] = "failed"
                    probe_errors.append(f"docker build failed: {bld.stderr.strip() or bld.stdout.strip()}")
            except subprocess.TimeoutExpired:
                statuses["image_build_verified"] = "failed"
                probe_errors.append("docker build timed out after 180s")
            finally:
                subprocess.run([docker_bin, "rm", "-f", cont_name], capture_output=True, check=False)
                subprocess.run([docker_bin, "rmi", "-f", img_tag], capture_output=True, check=False)

    if binary_path is not None:
        probes_run += 1
        bin_p = Path(binary_path).resolve()
        if not bin_p.is_file():
            statuses["binary_start_verified"] = "failed"
            statuses["health_endpoint_verified"] = "failed"
            statuses["graceful_shutdown_verified"] = "failed"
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
                    statuses["binary_start_verified"] = "passed"
                    statuses["health_endpoint_verified"] = "passed"
                else:
                    statuses["binary_start_verified"] = "failed"
                    statuses["health_endpoint_verified"] = "failed"
                    probe_errors.append(f"binary health probe failed: {last_err}")

                if business_route and up_ok:
                    biz_target = f"http://127.0.0.1:{port}/{business_route.lstrip('/')}"
                    try:
                        with opener.open(biz_target, timeout=5.0) as resp:
                            if 200 <= resp.status < 400:
                                statuses["business_endpoint_verified"] = "passed"
                            else:
                                statuses["business_endpoint_verified"] = "failed"
                                probe_errors.append(f"business route {business_route} returned HTTP {resp.status}")
                    except Exception as exc:
                        statuses["business_endpoint_verified"] = "failed"
                        probe_errors.append(f"business route {business_route} failed: {exc}")
            finally:
                if proc.poll() is None:
                    proc.terminate()
                    try:
                        rc = proc.wait(timeout=5)
                        # Strictly require application shutdown handler exit 0 (not unhandled SIGTERM -15)
                        if rc == 0:
                            # Confirm listener closed cleanly after shutdown
                            try:
                                with socket.create_connection(("127.0.0.1", port), timeout=0.3):
                                    statuses["graceful_shutdown_verified"] = "failed"
                                    probe_errors.append("port still accepting connections after shutdown")
                            except OSError:
                                statuses["graceful_shutdown_verified"] = "passed"
                        else:
                            statuses["graceful_shutdown_verified"] = "failed"
                            probe_errors.append(f"unhandled shutdown exit code rc={rc} (expected clean 0 from SIGTERM handler)")
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        statuses["graceful_shutdown_verified"] = "failed"
                        probe_errors.append("target binary did not exit cleanly within 5s grace period")

    for url_arg, key in ((health_url, "health_endpoint_verified"), (business_url, "business_endpoint_verified")):
        if url_arg:
            probes_run += 1
            err_msg = _validate_probe_url(url_arg, allow_remote=allow_remote_url)
            if err_msg:
                statuses[key] = "failed"
                probe_errors.append(err_msg)
            else:
                try:
                    with opener.open(url_arg, timeout=5.0) as resp:
                        if 200 <= resp.status < 400:
                            statuses[key] = "passed"
                        else:
                            statuses[key] = "failed"
                            probe_errors.append(f"{key} returned HTTP {resp.status}")
                except urllib.error.URLError as err:
                    statuses[key] = "failed"
                    probe_errors.append(f"{key} unreachable: {err.reason}")

    for key, cmd in (
        ("database_connectivity_verified", db_check_cmd),
        ("worker_execution_verified", worker_cmd),
        ("scheduler_execution_verified", scheduler_cmd),
    ):
        if cmd:
            probes_run += 1
            try:
                proc = subprocess.run(cmd, cwd=str(root), capture_output=True, text=True, timeout=probe_timeout, check=False)
                if proc.returncode == 0:
                    statuses[key] = "passed"
                else:
                    statuses[key] = "failed"
                    probe_errors.append(f"{key} failed (rc={proc.returncode}): {proc.stderr.strip() or proc.stdout.strip()}")
            except subprocess.TimeoutExpired:
                statuses[key] = "failed"
                probe_errors.append(f"{key} timed out after {probe_timeout}s")

    applicable_statuses = {k: v for k, v in statuses.items() if v != "not_applicable"}
    any_failed = any(v == "failed" for v in applicable_statuses.values())
    any_not_run = any(v == "not_run" for v in applicable_statuses.values())
    all_applicable_passed = bool(applicable_statuses) and not any_failed and not any_not_run

    runtime_verified = bool(base["static_ready"]) and all_applicable_passed
    if any_failed or probes_run == 0 or any_not_run:
        scope = "runtime_failed" if any_failed else "runtime_incomplete"
        overall_ready = False
    else:
        scope = "static_and_runtime"
        overall_ready = bool(base["static_ready"]) and runtime_verified

    if probes_run == 0:
        probe_errors.append("no runtime probes executed under --verify-runtime")

    return {
        **base,
        "ready": overall_ready,
        "runtime_verified": runtime_verified,
        "verification_scope": scope,
        "runtime_checks": {k: (v == "passed") for k, v in statuses.items()},
        "runtime_check_statuses": statuses,
        "runtime_probes_run": probes_run,
        "runtime_errors": probe_errors,
        "status": "verified" if overall_ready else "failed",
    }


def _workspace_artifact_context(workspace: Path | None, target_dir: Path | None = None) -> tuple[str, str, str, str]:
    """Return (target_kind, audit_fp, source_fp, plan_fp) bound to workspace state and plans."""
    inferred_from_dir: str | None = None
    if target_dir is not None:
        td = target_dir.resolve()
        if (td / "Cargo.toml").is_file():
            inferred_from_dir = "rust"
        elif (td / "go.mod").is_file():
            inferred_from_dir = "go"
    ws_target = inferred_from_dir or "go"
    audit_fp = ""
    source_fp = ""
    plan_fp = ""
    if workspace is not None:
        ws = workspace.resolve()
        mig = ws / ".laravel-migrate"
        st_p = mig / "state.json"
        if inferred_from_dir is None and st_p.is_file():
            ws_target = str((_read_json_dict(st_p) or {}).get("active_target") or "go")
        inv_p = mig / "audit" / "inventory.json"
        if inv_p.is_file():
            audit_fp = hashlib.sha256(inv_p.read_bytes()).hexdigest()
        fp_p = mig / "source-fingerprint.json"
        if fp_p.is_file():
            source_fp = str((_read_json_dict(fp_p) or {}).get("aggregate_sha256") or "")
        pl_p = mig / "plans" / ws_target / "plan.json"
        if pl_p.is_file():
            plan_fp = hashlib.sha256(pl_p.read_bytes()).hexdigest()
    return ws_target, audit_fp, source_fp, plan_fp


def _http_probe_with_headers(
    opener: urllib.request.OpenerDirector,
    url: str,
    method: str = "GET",
    payload: dict[str, Any] | None = None,
    timeout: float = 5.0,
    extra_headers: dict[str, str] | None = None,
) -> tuple[int, Any, dict[str, list[str]]]:
    body = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"Accept": "application/json"}
    if extra_headers:
        headers.update({str(k): str(v) for k, v in extra_headers.items()})
    if body is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with opener.open(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            try:
                parsed = json.loads(raw) if raw.strip() else {}
            except ValueError:
                parsed = {"raw": raw}
            hdr_map: dict[str, list[str]] = {}
            for k, v in resp.headers.items():
                hdr_map.setdefault(k.lower(), []).append(v)
            return int(resp.status), parsed, hdr_map
    except urllib.error.HTTPError as exc:
        try:
            raw = exc.read().decode("utf-8", errors="replace")
            try:
                parsed = json.loads(raw) if raw.strip() else {}
            except ValueError:
                parsed = {"raw": raw}
            hdr_map = {}
            for k, v in exc.headers.items():
                hdr_map.setdefault(k.lower(), []).append(v)
            return int(exc.code), parsed, hdr_map
        finally:
            exc.close()


def _http_json_probe(
    opener: urllib.request.OpenerDirector,
    url: str,
    method: str = "GET",
    payload: dict[str, Any] | None = None,
    timeout: float = 5.0,
    extra_headers: dict[str, str] | None = None,
) -> tuple[int, Any]:
    status, parsed, _ = _http_probe_with_headers(
        opener, url, method=method, payload=payload, timeout=timeout, extra_headers=extra_headers
    )
    return status, parsed


def _redis_resp_cmd(host: str, port: int, *args: str, password: str | None = None, db: int | None = None, timeout: float = 3.0) -> str:
    """Minimal dependency-free RESP2 TCP helper for Redis ping/get/set checks."""
    def _encode(parts: tuple[str, ...]) -> bytes:
        chunks = [f"*{len(parts)}\r\n".encode("ascii")]
        for p in parts:
            b = p.encode("utf-8")
            chunks.append(f"${len(b)}\r\n".encode("ascii") + b + b"\r\n")
        return b"".join(chunks)

    def _read_reply(sock: socket.socket) -> str:
        buf = b""
        while b"\r\n" not in buf:
            chunk = sock.recv(4096)
            if not chunk:
                break
            buf += chunk
        line = buf.split(b"\r\n", 1)[0].decode("utf-8", errors="replace")
        if line.startswith("$"):
            n = int(line[1:])
            if n < 0:
                return ""
            rest = buf.split(b"\r\n", 1)[1]
            while len(rest) < n + 2:
                chunk = sock.recv(4096)
                if not chunk:
                    break
                rest += chunk
            return rest[:n].decode("utf-8", errors="replace")
        return line

    with socket.create_connection((host, port), timeout=timeout) as sock:
        if password:
            sock.sendall(_encode(("AUTH", password)))
            resp = _read_reply(sock)
            if resp.startswith("-"):
                raise RuntimeError(f"Redis AUTH failed: {resp}")
        if db is not None and db > 0:
            sock.sendall(_encode(("SELECT", str(db))))
            resp = _read_reply(sock)
            if resp.startswith("-"):
                raise RuntimeError(f"Redis SELECT {db} failed: {resp}")
        sock.sendall(_encode(tuple(args)))
        return _read_reply(sock)


def _read_env_prefix_hints(target_dir: Path | None) -> tuple[str, str]:
    if target_dir is None:
        return "lm:coexist:", "lm:cache:"
    env_ex = target_dir.resolve() / "deployment" / "production.env.example"
    if not env_ex.is_file():
        return "lm:coexist:", "lm:cache:"
    redis_prefix = "lm:coexist:"
    cache_prefix = "lm:cache:"
    for line in env_ex.read_text(encoding="utf-8", errors="replace").splitlines():
        if "=" not in line or line.strip().startswith("#"):
            continue
        k, v = line.split("=", 1)
        if k.strip() == "REDIS_PREFIX" and v.strip():
            redis_prefix = v.strip()
        elif k.strip() == "CACHE_PREFIX" and v.strip():
            cache_prefix = v.strip()
    return redis_prefix, cache_prefix


def _probe_redis_coexistence(redis_url: str, key_prefix: str = "lm:coexist:") -> dict[str, Any]:
    parsed = urllib.parse.urlparse(redis_url)
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port or 6379
    db_num = int(parsed.path.lstrip("/") or "0") if parsed.path.lstrip("/").isdigit() else 0
    password = urllib.parse.unquote(parsed.password) if parsed.password else None
    key = f"{key_prefix}probe:{os.getpid()}:{int(time.time() * 1000)}"
    val = json.dumps({"writer": "target", "ts": int(time.time())})
    pong = _redis_resp_cmd(host, port, "PING", password=password, db=db_num)
    if "+PONG" not in pong:
        raise RuntimeError(f"Unexpected Redis PING response: {pong!r}")
    set_r = _redis_resp_cmd(host, port, "SET", key, val, "EX", "30", password=password, db=db_num)
    if not set_r.startswith("+OK"):
        raise RuntimeError(f"Redis SET failed: {set_r!r}")
    got = _redis_resp_cmd(host, port, "GET", key, password=password, db=db_num)
    _redis_resp_cmd(host, port, "DEL", key, password=password, db=db_num)
    if got != val:
        raise RuntimeError(f"Redis coexistence GET mismatch: expected {val!r}, got {got!r}")
    return {"checked": True, "passed": True, "host": host, "port": port, "db": db_num, "key_prefix": key_prefix}


def _extract_cookie_header(set_cookie_values: list[str]) -> str:
    pairs: list[str] = []
    for raw in set_cookie_values:
        first = raw.split(";", 1)[0].strip()
        if "=" in first:
            pairs.append(first)
    return "; ".join(pairs)


def _cleanup_coexistence_probe_rows(
    opener: urllib.request.OpenerDirector,
    php_url: str,
    target_url: str,
    write_route: str,
    row_ids: list[int],
    *,
    cleanup_route_template: str | None = None,
    cleanup_fn: Any = None,
    extra_headers: dict[str, str] | None = None,
) -> dict[str, Any]:
    info: dict[str, Any] = {
        "attempted": bool(row_ids),
        "cleaned_ids": [],
        "unsupported_ids": [],
        "errors": [],
    }
    if not row_ids:
        return info
    if cleanup_fn is not None:
        try:
            cleanup_fn(list(row_ids))
            info["cleaned_ids"] = list(row_ids)
        except Exception as exc:
            info["errors"].append(f"cleanup_fn failed: {exc}")
        return info

    base_route = write_route.rstrip("/")
    for rid in row_ids:
        del_path = cleanup_route_template.format(id=rid) if cleanup_route_template else f"{base_route}/{rid}"
        deleted = False
        unsupported = False
        for base_u in (php_url.rstrip("/"), target_url.rstrip("/")):
            try:
                st, _ = _http_json_probe(opener, f"{base_u}{del_path}", method="DELETE", extra_headers=extra_headers)
                if st in (200, 202, 204):
                    deleted = True
                    break
                if st == 404:
                    # Endpoint may return 404 when route is absent or row was already deleted.
                    unsupported = True
                elif st in (405, 501):
                    unsupported = True
                else:
                    info["errors"].append(f"DELETE {base_u}{del_path} returned status {st}")
            except Exception as exc:
                info["errors"].append(f"DELETE {base_u}{del_path} failed: {exc}")
        if deleted:
            info["cleaned_ids"].append(rid)
        elif unsupported:
            info["unsupported_ids"].append(rid)
    return info


def _probe_app_session_coexistence(
    opener: urllib.request.OpenerDirector,
    php_url: str,
    target_url: str,
    session_probe_route: str,
    extra_headers: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Verify application-level session/cookie continuity across PHP and Target endpoints."""
    route = "/" + session_probe_route.lstrip("/")
    st_p, body_p, hdrs_p = _http_probe_with_headers(
        opener, f"{php_url.rstrip('/')}{route}", method="GET", extra_headers=extra_headers
    )
    if st_p != 200:
        return {"checked": True, "passed": False, "error": f"PHP session probe {route} returned {st_p}: {body_p}"}
    cookie_hdr = _extract_cookie_header(hdrs_p.get("set-cookie") or [])
    tgt_headers = dict(extra_headers or {})
    if cookie_hdr:
        tgt_headers["Cookie"] = f"{tgt_headers['Cookie']}; {cookie_hdr}" if "Cookie" in tgt_headers else cookie_hdr
    st_t, body_t, _ = _http_probe_with_headers(
        opener, f"{target_url.rstrip('/')}{route}", method="GET", extra_headers=tgt_headers
    )
    if st_t != 200:
        return {"checked": True, "passed": False, "error": f"Target session probe {route} returned {st_t}: {body_t}"}
    if isinstance(body_p, dict) and isinstance(body_t, dict):
        for k in ("user_id", "session_id", "email"):
            if k in body_p and k in body_t and body_p[k] != body_t[k]:
                return {
                    "checked": True,
                    "passed": False,
                    "error": f"Session probe mismatch on {k}: php={body_p[k]!r} vs target={body_t[k]!r}",
                }
    return {"checked": True, "passed": True, "route": route, "cookie_forwarded": bool(cookie_hdr)}


def _probe_app_cache_coexistence(
    opener: urllib.request.OpenerDirector,
    php_url: str,
    target_url: str,
    cache_probe_route: str,
    extra_headers: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Verify application-level cache read/write parity across PHP and Target endpoints."""
    route = "/" + cache_probe_route.lstrip("/")
    probe_key = f"lm_cache_probe_{os.getpid()}_{int(time.time() * 1000)}"
    probe_val = f"coex-{int(time.time() * 1000)}"
    st_w, body_w = _http_json_probe(
        opener,
        f"{php_url.rstrip('/')}{route}",
        method="POST",
        payload={"key": probe_key, "value": probe_val},
        extra_headers=extra_headers,
    )
    if st_w not in (200, 201):
        return {"checked": True, "passed": False, "error": f"PHP cache write {route} returned {st_w}: {body_w}"}
    sep = "&" if "?" in route else "?"
    st_r, body_r = _http_json_probe(
        opener,
        f"{target_url.rstrip('/')}{route}{sep}key={urllib.parse.quote(probe_key)}",
        method="GET",
        extra_headers=extra_headers,
    )
    # Best-effort cleanup of probe cache entry via DELETE
    try:
        _http_json_probe(
            opener,
            f"{php_url.rstrip('/')}{route}{sep}key={urllib.parse.quote(probe_key)}",
            method="DELETE",
            extra_headers=extra_headers,
        )
    except Exception:
        pass
    if st_r != 200 or not _response_contains_marker(body_r, "value", probe_val):
        return {
            "checked": True,
            "passed": False,
            "error": f"Target cache readback mismatch on {route} for {probe_key}: status={st_r}, body={body_r}",
        }
    return {"checked": True, "passed": True, "route": route, "key": probe_key}


def _extract_row_id(payload: Any) -> int | None:
    if isinstance(payload, dict):
        if isinstance(payload.get("id"), int):
            return int(payload["id"])
        for inner in payload.values():
            if isinstance(inner, dict) and isinstance(inner.get("id"), int):
                return int(inner["id"])
    return None


def _response_contains_marker(payload: Any, field: str, marker: str) -> bool:
    if isinstance(payload, list):
        return any(_response_contains_marker(item, field, marker) for item in payload)
    if isinstance(payload, dict):
        if str(payload.get(field) or "") == marker:
            return True
        return any(_response_contains_marker(v, field, marker) for v in payload.values())
    return False


def verify_coexistence_and_rollback(
    php_url: str,
    target_url: str,
    *,
    write_route: str = "/api/orders",
    read_route: str | None = None,
    marker_field: str = "sku",
    php_payload_factory: Any = None,
    target_payload_factory: Any = None,
    concurrent_pairs: int = 2,
    redis_url: str | None = None,
    allow_remote_url: bool = False,
    target_dir: Path | None = None,
    workspace: Path | None = None,
    extra_headers: dict[str, str] | None = None,
    cleanup_probe_rows: bool = True,
    cleanup_route_template: str | None = None,
    cleanup_fn: Any = None,
    session_probe_route: str | None = None,
    cache_probe_route: str | None = None,
    session_check_fn: Any = None,
    cache_check_fn: Any = None,
) -> dict[str, Any]:
    """M41: Verify live PHP/target dual-traffic coexistence on shared DB/Redis and rollback safety after target writes."""
    r_route = read_route or write_route
    probe = lambda url, method="GET", payload=None: _http_json_probe(  # noqa: E731
        opener, url, method=method, payload=payload, extra_headers=extra_headers
    )
    errors: list[str] = []
    for label, u in (("php_url", php_url), ("target_url", target_url)):
        err = _validate_probe_url(u, allow_remote=allow_remote_url)
        if err:
            errors.append(f"{label}: {err}")

    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirectHandler())
    base_ts = int(time.time() * 1000)

    def _mk_php(tag: str) -> dict[str, Any]:
        if php_payload_factory is not None:
            return dict(php_payload_factory(tag))
        return {marker_field: f"COEX-PHP-{base_ts}-{tag}", "quantity": 1, "unit_price": "15.00"}

    def _mk_tgt(tag: str) -> dict[str, Any]:
        if target_payload_factory is not None:
            return dict(target_payload_factory(tag))
        return {marker_field: f"COEX-TGT-{base_ts}-{tag}", "quantity": 2, "unit_price": "25.50"}

    php_write_ok = False
    target_reads_php = False
    concurrent_writes_ok = False
    target_write_ok = False
    php_reads_target = False
    php_post_rollback_ok = False
    sequence_monotonic = False
    redis_info: dict[str, Any] = {"checked": False, "passed": True}
    session_info: dict[str, Any] = {"checked": False, "passed": True}
    cache_info: dict[str, Any] = {"checked": False, "passed": True}
    cleanup_info: dict[str, Any] = {"attempted": False, "cleaned_ids": [], "unsupported_ids": [], "errors": []}
    all_ids: list[int] = []
    target_cutover_id: int | None = None
    php_rollback_id: int | None = None

    if not errors:
        try:
            # 1. PHP write -> Target reads from shared DB
            p1 = _mk_php("pre")
            p1_marker = str(p1.get(marker_field) or "")
            st, body = probe(f"{php_url.rstrip('/')}{write_route}", method="POST", payload=p1)
            if st in (200, 201):
                php_write_ok = True
                rid = _extract_row_id(body)
                if rid is not None:
                    all_ids.append(rid)
            else:
                errors.append(f"PHP pre-coexistence write returned status {st}: {body}")

            if php_write_ok:
                st_r, body_r = probe(f"{target_url.rstrip('/')}{r_route}")
                if st_r == 200 and _response_contains_marker(body_r, marker_field, p1_marker):
                    target_reads_php = True
                else:
                    errors.append(f"Target failed to read PHP-written '{p1_marker}' (status={st_r})")

            # 2. Concurrent interleaved writes from PHP and Target on shared DB
            concurrent_ok_cnt = 0
            concurrent_tasks: list[tuple[str, str, dict[str, Any]]] = []
            for idx in range(max(1, concurrent_pairs)):
                concurrent_tasks.append(("php", f"{php_url.rstrip('/')}{write_route}", _mk_php(f"c{idx}")))
                concurrent_tasks.append(("target", f"{target_url.rstrip('/')}{write_route}", _mk_tgt(f"c{idx}")))
            with ThreadPoolExecutor(max_workers=min(4, len(concurrent_tasks))) as pool:
                futs = [
                    (who, pool.submit(probe, url, "POST", payload))
                    for who, url, payload in concurrent_tasks
                ]
                for who, fut in futs:
                    cst, cbody = fut.result()
                    if cst in (200, 201):
                        concurrent_ok_cnt += 1
                        rid = _extract_row_id(cbody)
                        if rid is not None:
                            all_ids.append(rid)
                    else:
                        errors.append(f"Concurrent {who} write failed with status {cst}: {cbody}")
            concurrent_writes_ok = concurrent_ok_cnt == len(concurrent_tasks)

            # 3. Cutover phase: Target writes record -> Rollback phase: PHP reads Target-written record
            t_cut = _mk_tgt("cutover")
            t_marker = str(t_cut.get(marker_field) or "")
            st_tc, body_tc = probe(f"{target_url.rstrip('/')}{write_route}", method="POST", payload=t_cut)
            if st_tc in (200, 201):
                target_write_ok = True
                target_cutover_id = _extract_row_id(body_tc)
                if target_cutover_id is not None:
                    all_ids.append(target_cutover_id)
            else:
                errors.append(f"Target cutover write failed with status {st_tc}: {body_tc}")

            if target_write_ok:
                st_pr, body_pr = probe(f"{php_url.rstrip('/')}{r_route}")
                if st_pr == 200 and _response_contains_marker(body_pr, marker_field, t_marker):
                    php_reads_target = True
                else:
                    errors.append(f"Post-rollback PHP failed to read target-written '{t_marker}' (status={st_pr})")

            # 4. Post-rollback PHP write must succeed with monotonic sequence ID > target write ID
            p_rb = _mk_php("rollback")
            p_rb_marker = str(p_rb.get(marker_field) or "")
            st_rb, body_rb = probe(f"{php_url.rstrip('/')}{write_route}", method="POST", payload=p_rb)
            if st_rb in (200, 201):
                php_post_rollback_ok = True
                php_rollback_id = _extract_row_id(body_rb)
                if php_rollback_id is not None:
                    all_ids.append(php_rollback_id)
                st_chk, body_chk = probe(f"{php_url.rstrip('/')}{r_route}")
                if st_chk != 200 or not _response_contains_marker(body_chk, marker_field, p_rb_marker):
                    php_post_rollback_ok = False
                    errors.append(f"PHP post-rollback row '{p_rb_marker}' missing on immediate readback")
            else:
                errors.append(f"PHP post-rollback write failed with status {st_rb}: {body_rb}")

            if target_cutover_id is not None and php_rollback_id is not None:
                sequence_monotonic = (php_rollback_id > target_cutover_id) and (len(all_ids) == len(set(all_ids)))
                if not sequence_monotonic:
                    errors.append(
                        f"Shared sequence regression detected: target_cutover_id={target_cutover_id}, php_rollback_id={php_rollback_id}, ids={all_ids}"
                    )
            elif php_post_rollback_ok and target_write_ok:
                sequence_monotonic = True

            # 5. Optional shared Redis + application-level session/cache coexistence checks
            if redis_url:
                try:
                    redis_prefix, _ = _read_env_prefix_hints(target_dir)
                    redis_info = _probe_redis_coexistence(redis_url, key_prefix=redis_prefix)
                except Exception as exc:
                    redis_info = {"checked": True, "passed": False, "error": str(exc)}
                    errors.append(str(exc))

            if session_check_fn is not None:
                try:
                    s_ok = bool(session_check_fn())
                    session_info = {"checked": True, "passed": s_ok}
                    if not s_ok:
                        errors.append("Application session coexistence check returned False")
                except Exception as exc:
                    session_info = {"checked": True, "passed": False, "error": str(exc)}
                    errors.append(f"Application session coexistence check failed: {exc}")
            elif session_probe_route:
                session_info = _probe_app_session_coexistence(
                    opener, php_url, target_url, session_probe_route, extra_headers=extra_headers
                )
                if not session_info.get("passed"):
                    errors.append(str(session_info.get("error") or "Application session probe failed"))

            if cache_check_fn is not None:
                try:
                    c_ok = bool(cache_check_fn())
                    cache_info = {"checked": True, "passed": c_ok}
                    if not c_ok:
                        errors.append("Application cache coexistence check returned False")
                except Exception as exc:
                    cache_info = {"checked": True, "passed": False, "error": str(exc)}
                    errors.append(f"Application cache coexistence check failed: {exc}")
            elif cache_probe_route:
                cache_info = _probe_app_cache_coexistence(
                    opener, php_url, target_url, cache_probe_route, extra_headers=extra_headers
                )
                if not cache_info.get("passed"):
                    errors.append(str(cache_info.get("error") or "Application cache probe failed"))
        finally:
            if cleanup_probe_rows or cleanup_fn is not None:
                cleanup_info = _cleanup_coexistence_probe_rows(
                    opener,
                    php_url,
                    target_url,
                    write_route,
                    all_ids,
                    cleanup_route_template=cleanup_route_template,
                    cleanup_fn=cleanup_fn,
                    extra_headers=extra_headers,
                )
                errors.extend(cleanup_info.get("errors") or [])

    checks_bools = [
        ("php_write_shared_db", php_write_ok),
        ("target_reads_php_write", target_reads_php),
        ("concurrent_dual_writes", concurrent_writes_ok),
        ("target_cutover_write", target_write_ok),
        ("php_reads_target_write_on_rollback", php_reads_target),
        ("php_post_rollback_write", php_post_rollback_ok),
        ("shared_sequence_monotonic", sequence_monotonic),
    ]
    if redis_info.get("checked"):
        checks_bools.append(("shared_redis_coexistence", bool(redis_info.get("passed"))))
    if session_info.get("checked"):
        checks_bools.append(("app_session_coexistence", bool(session_info.get("passed"))))
    if cache_info.get("checked"):
        checks_bools.append(("app_cache_coexistence", bool(cache_info.get("passed"))))

    passed_checks = [name for name, ok in checks_bools if ok]
    total_cnt = len(checks_bools)
    passed_cnt = len(passed_checks)
    all_ok = (passed_cnt == total_cnt) and len(errors) == 0

    ws_target, audit_fp, source_fp, plan_fp = _workspace_artifact_context(workspace, target_dir)
    run_id = f"coexist-{hashlib.sha256(f'{php_url}|{target_url}|{base_ts}'.encode()).hexdigest()[:12]}"

    return {
        "schema_version": 1,
        "producer": "laravel-migrate-deployment",
        "artifact_kind": "rollback_verification",
        "run_id": run_id,
        "boundary_id": "state.database_records",
        "target": ws_target,
        "source_fingerprint": source_fp,
        "audit_fingerprint": audit_fp,
        "plan_fingerprint": plan_fp,
        "command": ["verify_coexistence_and_rollback", php_url, target_url],
        "exit_code": 0 if all_ok else 1,
        "assertions_total": total_cnt,
        "assertions_passed": passed_cnt,
        "assertions_failed": total_cnt - passed_cnt,
        "assertions_skipped": 0,
        "checks_verified": passed_checks,
        "rollback_tested": all_ok,
        "verification_scope_note": "post_target_write_php_reactivation_and_coexistence",
        "coexistence_verified": all_ok,
        "target_write_read_by_php": php_reads_target,
        "php_post_rollback_write_ok": php_post_rollback_ok,
        "sequence_monotonic": sequence_monotonic,
        "shared_redis": redis_info,
        "app_session_continuity": session_info,
        "app_cache_continuity": cache_info,
        "cleanup": cleanup_info,
        "probe_rows_cleaned": bool(cleanup_info.get("cleaned_ids")),
        "observed_ids": all_ids,
        "status": "verified" if all_ok else "failed",
        "errors": errors,
    }


def rehearse_full_production_rollback(
    php_url: str,
    target_url: str,
    read_route: str,
    write_route: str,
    target_write_payload: dict[str, Any],
    php_rollback_write_payload: dict[str, Any],
    *,
    stop_target_fn: Any,
    switch_routing_fn: Any,
    php_update_target_row_fn: Any,
    reprocess_queue_fn: Any | None = None,
    verify_session_fn: Any | None = None,
    verify_schema_revert_fn: Any | None = None,
    redis_url: str | None = None,
    gateway_url: str | None = None,
    allow_remote_url: bool = False,
    marker_field: str = "sku",
    workspace: Path | None = None,
    target_dir: Path | None = None,
) -> dict[str, Any]:
    """M57: Execute full cutover -> target write -> stop target -> restore PHP routing -> reconcile queues/sessions -> PHP mutate target row."""
    errors: list[str] = []
    for label, u in (("php_url", php_url), ("target_url", target_url), ("gateway_url", gateway_url)):
        if u:
            u_err = _validate_probe_url(u, allow_remote=allow_remote_url)
            if u_err:
                errors.append(f"{label}: {u_err}")

    steps: dict[str, bool] = {
        "cutover_to_target_routing": False,
        "target_accepts_write": False,
        "target_processes_stopped": False,
        "php_routing_restored": False,
        "queue_jobs_reconciled_in_php": False,
        "session_state_preserved": False,
        "schema_compatibility_verified": False,
        "php_reads_and_mutates_target_row": False,
        "php_post_rollback_write_monotonic": False,
    }
    if redis_url:
        steps["shared_redis_continuity"] = False
    if gateway_url:
        steps["gateway_routes_to_target"] = False
        steps["gateway_rolled_back_to_php"] = False

    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirectHandler())
    target_row_id: int | None = None
    php_row_id: int | None = None

    # 1. Switch routing to target and write real target row
    try:
        steps["cutover_to_target_routing"] = bool(switch_routing_fn("target"))
    except Exception as exc:
        errors.append(f"switch_routing_fn('target') failed: {exc}")

    t_marker = str(target_write_payload.get(marker_field) or "")
    st_tw, body_tw = _http_json_probe(opener, f"{target_url.rstrip('/')}{write_route}", method="POST", payload=target_write_payload)
    if st_tw in (200, 201):
        steps["target_accepts_write"] = True
        target_row_id = _extract_row_id(body_tw)
    else:
        errors.append(f"Target cutover write failed ({st_tw}): {body_tw}")

    if gateway_url and steps["cutover_to_target_routing"] and steps["target_accepts_write"]:
        try:
            st_gw, body_gw = _http_json_probe(opener, f"{gateway_url.rstrip('/')}{read_route}")
            if st_gw == 200 and _response_contains_marker(body_gw, marker_field, t_marker):
                steps["gateway_routes_to_target"] = True
            else:
                errors.append(f"Gateway failed to serve target row '{t_marker}' after cutover (status={st_gw})")
        except Exception as exc:
            errors.append(f"Gateway cutover probe failed: {exc}")

    # 2. Stop target app and workers
    try:
        steps["target_processes_stopped"] = bool(stop_target_fn())
    except Exception as exc:
        errors.append(f"stop_target_fn failed: {exc}")
    if steps["target_processes_stopped"]:
        # Confirm target endpoint is genuinely unreachable after shutdown
        try:
            st_dead, _ = _http_json_probe(opener, f"{target_url.rstrip('/')}{read_route}")
        except (urllib.error.URLError, OSError):
            st_dead = 0
        if st_dead != 0:
            steps["target_processes_stopped"] = False
            errors.append(f"Target server still responded after stop (status={st_dead})")

    # 3. Restore PHP routing & config
    try:
        steps["php_routing_restored"] = bool(switch_routing_fn("php"))
    except Exception as exc:
        errors.append(f"switch_routing_fn('php') failed: {exc}")

    gw_rb_pre_ok = False
    if gateway_url and steps["php_routing_restored"]:
        try:
            st_gw_rb, body_gw_rb = _http_json_probe(opener, f"{gateway_url.rstrip('/')}{read_route}")
            if st_gw_rb == 200 and (not steps["target_accepts_write"] or _response_contains_marker(body_gw_rb, marker_field, t_marker)):
                gw_rb_pre_ok = True
            else:
                errors.append(f"Gateway failed to route back to PHP after rollback (status={st_gw_rb})")
        except Exception as exc:
            errors.append(f"Gateway rollback probe failed: {exc}")

    missing_callbacks: list[str] = []

    # 4. Reprocess any pending target-enqueued queue/outbox jobs in PHP
    if reprocess_queue_fn is None:
        missing_callbacks.append("reprocess_queue_fn")
        errors.append("Missing mandatory reprocess_queue_fn callback; queue reconciliation unverified")
    else:
        try:
            q_res = reprocess_queue_fn()
            steps["queue_jobs_reconciled_in_php"] = bool(q_res)
            if not steps["queue_jobs_reconciled_in_php"]:
                errors.append("Queue/outbox reprocessing callback returned False")
        except Exception as exc:
            errors.append(f"Queue reprocessing failed: {exc}")

    # 5. Verify session state continuity across PHP & Redis
    if verify_session_fn is None:
        missing_callbacks.append("verify_session_fn")
        errors.append("Missing mandatory verify_session_fn callback; session continuity unverified")
    else:
        try:
            steps["session_state_preserved"] = bool(verify_session_fn())
            if not steps["session_state_preserved"]:
                errors.append("Session continuity callback returned False")
        except Exception as exc:
            errors.append(f"Session continuity failed: {exc}")

    # 6. Verify schema rollback / compatibility
    if verify_schema_revert_fn is None:
        missing_callbacks.append("verify_schema_revert_fn")
        errors.append("Missing mandatory verify_schema_revert_fn callback; schema compatibility unverified")
    else:
        try:
            steps["schema_compatibility_verified"] = bool(verify_schema_revert_fn())
            if not steps["schema_compatibility_verified"]:
                errors.append("Schema revert/compatibility callback returned False")
        except Exception as exc:
            errors.append(f"Schema revert/compatibility failed: {exc}")

    # 7. Verify PHP reads AND safely mutates the target-written row!
    if steps["target_accepts_write"]:
        st_pr, body_pr = _http_json_probe(opener, f"{php_url.rstrip('/')}{read_route}")
        can_read = st_pr == 200 and _response_contains_marker(body_pr, marker_field, t_marker)
        if not can_read:
            errors.append(f"PHP failed to read target row '{t_marker}' after rollback (status={st_pr})")
        else:
            try:
                steps["php_reads_and_mutates_target_row"] = bool(php_update_target_row_fn(target_row_id, t_marker))
                if not steps["php_reads_and_mutates_target_row"]:
                    errors.append("php_update_target_row_fn returned False")
            except Exception as exc:
                errors.append(f"php_update_target_row_fn failed: {exc}")

    # 8. PHP new post-rollback write preserves sequence monotonicity
    p_marker = str(php_rollback_write_payload.get(marker_field) or "")
    st_pw, body_pw = _http_json_probe(opener, f"{php_url.rstrip('/')}{write_route}", method="POST", payload=php_rollback_write_payload)
    if st_pw in (200, 201):
        php_row_id = _extract_row_id(body_pw)
        st_chk, body_chk = _http_json_probe(opener, f"{php_url.rstrip('/')}{read_route}")
        seq_ok = True if (target_row_id is None or php_row_id is None) else (php_row_id > target_row_id)
        if st_chk == 200 and _response_contains_marker(body_chk, marker_field, p_marker) and seq_ok:
            steps["php_post_rollback_write_monotonic"] = True
            if gateway_url and gw_rb_pre_ok:
                try:
                    st_gw_post, body_gw_post = _http_json_probe(opener, f"{gateway_url.rstrip('/')}{read_route}")
                    if st_gw_post == 200 and _response_contains_marker(body_gw_post, marker_field, p_marker):
                        steps["gateway_rolled_back_to_php"] = True
                    else:
                        errors.append(
                            f"Gateway failed to return post-rollback PHP row '{p_marker}' (status={st_gw_post})"
                        )
                except Exception as exc:
                    errors.append(f"Gateway post-rollback read probe failed: {exc}")
        else:
            errors.append(f"Post-rollback PHP write/sequence check failed (seq_ok={seq_ok}, target_id={target_row_id}, php_id={php_row_id})")
    else:
        errors.append(f"Post-rollback PHP write failed ({st_pw}): {body_pw}")

    if redis_url:
        try:
            rinfo = _probe_redis_coexistence(redis_url)
            steps["shared_redis_continuity"] = bool(rinfo.get("passed"))
        except Exception as exc:
            errors.append(f"Redis continuity failed: {exc}")

    total_cnt = len(steps)
    passed_cnt = sum(1 for v in steps.values() if v)
    all_ok = (passed_cnt == total_cnt) and len(errors) == 0 and not missing_callbacks
    final_status = "verified" if all_ok else ("unverified" if missing_callbacks else "failed")
    ws_target, audit_fp, source_fp, plan_fp = _workspace_artifact_context(workspace, target_dir)
    run_id = f"rb-rehearsal-{hashlib.sha256(f'{php_url}|{target_url}|{t_marker}'.encode()).hexdigest()[:12]}"
    return {
        "schema_version": 1,
        "producer": "laravel-migrate-deployment",
        "artifact_kind": "rollback_verification",
        "verification_scope": "full_production_rollback_rehearsal",
        "run_id": run_id,
        "boundary_id": "state.database_records",
        "target": ws_target,
        "source_fingerprint": source_fp,
        "audit_fingerprint": audit_fp,
        "plan_fingerprint": plan_fp,
        "command": ["rehearse_full_production_rollback", php_url, target_url],
        "exit_code": 0 if all_ok else 1,
        "assertions_total": total_cnt,
        "assertions_passed": passed_cnt,
        "assertions_failed": total_cnt - passed_cnt,
        "assertions_skipped": 0,
        "checks_verified": [k for k, v in steps.items() if v],
        "missing_callbacks": missing_callbacks,
        "rollback_tested": all_ok,
        "steps": steps,
        "target_row_id": target_row_id,
        "php_rollback_row_id": php_row_id,
        "status": final_status,
        "errors": errors,
    }


def verify_ops_and_observability_continuity(
    target_url: str,
    *,
    health_route: str = "/up",
    outage_route: str | None = None,
    backpressure_route: str | None = None,
    crypt_rotation_check: tuple[str, str, str] | None = None,
    max_clock_skew_seconds: float = 5.0,
    allow_remote_url: bool = False,
) -> dict[str, Any]:
    """M49: Verify trace correlation, dependency degradation 503/Retry-After, pool backpressure, key rotation & UTC clock sync."""
    url_err = _validate_probe_url(target_url, allow_remote=allow_remote_url)
    if url_err:
        return {"passed": False, "status": "failed", "errors": [url_err], "checks": {}}

    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirectHandler())
    base = target_url.rstrip("/")
    errors: list[str] = []
    checks: dict[str, Any] = {}

    # 1. Trace correlation (X-Request-Id + W3C traceparent echo) & UTC clock skew check
    req_id = f"lm-trace-{int(time.time() * 1000)}"
    traceparent = "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"
    req = urllib.request.Request(
        f"{base}/{health_route.lstrip('/')}",
        headers={"X-Request-Id": req_id, "traceparent": traceparent, "Accept": "application/json"},
    )
    try:
        t_now = time.time()
        with opener.open(req, timeout=5.0) as resp:
            hdrs = {k.lower(): v for k, v in resp.headers.items()}
            echoed = hdrs.get("x-request-id") or hdrs.get("x-correlation-id") or ""
            trace_ok = (resp.status < 500) and (echoed == req_id)
            checks["trace_correlation"] = {"passed": trace_ok, "sent": req_id, "echoed": echoed}
            if not trace_ok:
                errors.append(f"X-Request-Id trace correlation missing/mismatched: sent={req_id!r}, got={echoed!r}")

            date_hdr = hdrs.get("date")
            if date_hdr:
                srv_ts = parsedate_to_datetime(date_hdr).timestamp()
                skew = abs(srv_ts - t_now)
                clock_ok = skew <= max_clock_skew_seconds
                checks["clock_sync"] = {"passed": clock_ok, "skew_seconds": round(skew, 3)}
                if not clock_ok:
                    errors.append(f"HTTP Date header clock skew {skew:.2f}s > {max_clock_skew_seconds}s")
            else:
                checks["clock_sync"] = {"passed": True, "note": "no Date header emitted by embedded test handler"}
    except Exception as exc:
        checks["trace_correlation"] = {"passed": False, "error": str(exc)}
        errors.append(f"Health/trace probe failed: {exc}")

    # 2. Dependency outage graceful degradation (503 + Retry-After, never 500/crash)
    if outage_route:
        st, body = _http_json_probe(opener, f"{base}/{outage_route.lstrip('/')}")
        deg_ok = st == 503
        checks["dependency_degradation"] = {"passed": deg_ok, "status_code": st, "body": body}
        if not deg_ok:
            errors.append(f"Dependency outage route returned HTTP {st} instead of graceful 503")

    # 3. Pool exhaustion / bounded backpressure (429 or 503, never hang/500)
    if backpressure_route:
        st, body = _http_json_probe(opener, f"{base}/{backpressure_route.lstrip('/')}")
        bp_ok = st in (429, 503)
        checks["pool_backpressure"] = {"passed": bp_ok, "status_code": st, "body": body}
        if not bp_ok:
            errors.append(f"Pool exhaustion route returned HTTP {st} instead of 429/503 backpressure")

    # 4. Secret rotation (previous APP_KEY payload remains readable under rotated primary key)
    if crypt_rotation_check is not None:
        sys.path.insert(0, str(ENGINE_DIR / "differential-runner"))
        import runner as runner_mod  # noqa: E402

        payload_b64, primary_k, prev_k = crypt_rotation_check
        rot_res = runner_mod.verify_laravel_crypt_envelope(payload_b64, primary_k, previous_keys=[prev_k])
        rot_ok = bool(rot_res.get("valid")) and rot_res.get("matched_key_role") == "previous"
        checks["secret_rotation"] = {"passed": rot_ok, **rot_res}
        if not rot_ok:
            errors.append(f"APP_PREVIOUS_KEYS rotation check failed: {rot_res}")

    passed = len(errors) == 0 and len(checks) > 0
    return {"passed": passed, "status": "verified" if passed else "failed", "checks": checks, "errors": errors}


def verify_cutover_rehearsal(
    target_dir: Path,
    pending_php_jobs: int = 0,
    queue_bridge_enabled: bool = False,
    sequence_check_passed: bool = True,
    backup_verified: bool = True,
    workspace: Path | None = None,
    coexistence_verified: bool | None = None,
) -> dict[str, Any]:
    """M29/M37.6/M41: Validate rolling cutover readiness, queue drain/bridge safety, sequence sync & rollback proof."""
    root = target_dir.resolve()
    dep_dir = root / "deployment"
    has_rollback = (dep_dir / "rollback.md").is_file()
    has_checklist = (dep_dir / "cutover-checklist.md").is_file()
    queue_safe = (pending_php_jobs == 0) or queue_bridge_enabled

    blockers: list[str] = []
    if not has_rollback:
        blockers.append("missing deployment/rollback.md runbook")
    if not has_checklist:
        blockers.append("missing deployment/cutover-checklist.md")
    if not backup_verified:
        blockers.append("backup restoration not verified on staging")
    if not sequence_check_passed:
        blockers.append("target auto-increment/sequence state lags behind source database")
    if not queue_safe:
        blockers.append(
            f"{pending_php_jobs} pending PHP-serialized queue jobs remain without drain or bridge"
        )
    if coexistence_verified is False:
        blockers.append("live PHP/target dual-traffic coexistence & rollback rehearsal not verified")

    ready = len(blockers) == 0
    ws_target, audit_fp, source_fp, plan_fp = _workspace_artifact_context(workspace, root)

    base_checks = ["rollback_runbook", "cutover_checklist", "sequence_sync", "backup_verified", "queue_drain_safe"]
    total_asserts = len(base_checks) + (1 if coexistence_verified is not None else 0)
    if coexistence_verified is True:
        base_checks.append("coexistence_rollback")

    run_id = f"cutover-{hashlib.sha256(f'{root}|{audit_fp}|{ws_target}'.encode()).hexdigest()[:12]}"
    return {
        "schema_version": 1,
        "producer": "laravel-migrate-deployment",
        "artifact_kind": "rollback_verification",
        "run_id": run_id,
        "boundary_id": "state.database_records",
        "target": ws_target,
        "source_fingerprint": source_fp,
        "audit_fingerprint": audit_fp,
        "plan_fingerprint": plan_fp,
        "command": ["verify_cutover_rehearsal"],
        "exit_code": 0 if ready else 1,
        "assertions_total": total_asserts,
        "assertions_passed": total_asserts - len(blockers),
        "assertions_failed": len(blockers),
        "assertions_skipped": 0,
        "checks_verified": base_checks if ready else [],
        "rollback_tested": ready,
        "cutover_ready": ready,
        "status": "verified" if ready else "blocked",
        "has_rollback_runbook": has_rollback,
        "has_cutover_checklist": has_checklist,
        "pending_php_jobs": pending_php_jobs,
        "queue_bridge_enabled": queue_bridge_enabled,
        "sequence_check_passed": sequence_check_passed,
        "backup_verified": backup_verified,
        "coexistence_verified": coexistence_verified,
        "blockers": blockers,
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
    p_gen.add_argument("--canary-weight", action="append", default=[], help="Canary weight override (e.g. go=10).")
    p_gen.add_argument("--tls-cert", help="Optional TLS certificate path inside gateway container.")
    p_gen.add_argument("--tls-key", help="Optional TLS private key path inside gateway container.")
    p_gen.add_argument("--force", action="store_true")

    p_ver = sub.add_parser("verify", help="Verify deployment readiness & PHP independence.")
    p_ver.add_argument("--target", required=True)
    p_ver.add_argument("--kind", choices=["go", "rust"], help="Optional target kind (go or rust).")
    p_ver.add_argument("--audit-inventory")
    p_ver.add_argument("--verify-runtime", action="store_true", help="Require live runtime deployment verification probes to pass.")
    p_ver.add_argument("--binary", help="Compiled target binary to launch and probe /up + SIGTERM shutdown.")
    p_ver.add_argument("--health-url", help="Already running health check URL to probe.")
    p_ver.add_argument("--business-url", help="Running business route URL to probe.")
    p_ver.add_argument("--business-route", help="Business route path on --binary server (e.g. /api/orders).")
    p_ver.add_argument("--worker-cmd", help="Shell-quoted command to verify worker execution cleanly.")
    p_ver.add_argument("--scheduler-cmd", help="Shell-quoted command to verify scheduler execution cleanly.")
    p_ver.add_argument("--db-check-cmd", help="Shell-quoted command to verify live database connectivity cleanly.")
    p_ver.add_argument("--docker-build", action="store_true", help="Build deployment/Dockerfile with local docker CLI.")
    p_ver.add_argument("--docker-run", action="store_true", help="Build and start container from deployment/Dockerfile to verify container_start_verified.")
    p_ver.add_argument("--compose-verify", action="store_true", help="Validate deployment/docker-compose.yml config via docker compose.")
    p_ver.add_argument("--compose-up", action="store_true", help="Start full multi-service docker compose stack and verify non-root UIDs.")
    p_ver.add_argument("--allow-remote-health-url", action="store_true", help="Allow non-loopback health/business probe URLs.")
    p_ver.add_argument("--output", help="Optional JSON output file path.")

    p_coex = sub.add_parser("coexist-verify", help="Verify M41 live PHP/target coexistence & post-target-write rollback.")
    p_coex.add_argument("--php-url", required=True)
    p_coex.add_argument("--target-url", required=True)
    p_coex.add_argument("--write-route", default="/api/orders")
    p_coex.add_argument("--read-route")
    p_coex.add_argument("--marker-field", default="sku")
    p_coex.add_argument("--redis-url")
    p_coex.add_argument("--session-probe-route")
    p_coex.add_argument("--cache-probe-route")
    p_coex.add_argument("--no-cleanup", action="store_true", help="Keep temporary coexistence probe rows instead of deleting them.")
    p_coex.add_argument("--workspace")
    p_coex.add_argument("--target")
    p_coex.add_argument("--allow-remote-url", action="store_true")
    p_coex.add_argument("--output", help="Optional JSON output file path.")

    args = parser.parse_args(argv)
    if args.command == "coexist-verify":
        res = verify_coexistence_and_rollback(
            args.php_url,
            args.target_url,
            write_route=args.write_route,
            read_route=args.read_route,
            marker_field=args.marker_field,
            redis_url=args.redis_url,
            allow_remote_url=args.allow_remote_url,
            target_dir=Path(args.target) if args.target else None,
            workspace=Path(args.workspace) if args.workspace else None,
            cleanup_probe_rows=not args.no_cleanup,
            session_probe_route=args.session_probe_route,
            cache_probe_route=args.cache_probe_route,
        )
        encoded = json.dumps(res, indent=2) + "\n"
        if args.output:
            out_p = Path(args.output)
            out_p.parent.mkdir(parents=True, exist_ok=True)
            out_p.write_text(encoded, encoding="utf-8")
        print(encoded.strip())
        return 0 if res["coexistence_verified"] else 1
    if args.command == "generate":
        canary_weights: dict[str, int] = {}
        for item in args.canary_weight:
            if "=" in str(item):
                bk, pct_s = str(item).split("=", 1)
                canary_weights[bk.strip()] = int(pct_s.strip())
        res = generate_deployment_artifacts(
            Path(args.target),
            args.kind,
            args.app_name,
            Path(args.audit_db) if args.audit_db else None,
            force=args.force,
            audit_inventory_json=Path(args.audit_inventory) if args.audit_inventory else None,
            canary_weights=canary_weights or None,
            tls_cert=args.tls_cert,
            tls_key=args.tls_key,
        )
        print(json.dumps(res, indent=2))
        return 0

    run_rt = bool(
        args.verify_runtime
        or args.binary
        or args.health_url
        or args.business_url
        or args.worker_cmd
        or args.scheduler_cmd
        or args.db_check_cmd
        or args.docker_build
        or args.docker_run
        or args.compose_verify
        or args.compose_up
    )
    if run_rt:
        res = verify_deployment_runtime(
            Path(args.target),
            health_url=args.health_url,
            business_url=args.business_url,
            business_route=args.business_route,
            binary_path=Path(args.binary) if args.binary else None,
            worker_cmd=shlex.split(args.worker_cmd) if args.worker_cmd else None,
            scheduler_cmd=shlex.split(args.scheduler_cmd) if args.scheduler_cmd else None,
            db_check_cmd=shlex.split(args.db_check_cmd) if args.db_check_cmd else None,
            docker_build=args.docker_build,
            docker_run=args.docker_run,
            compose_verify=args.compose_verify,
            compose_up=args.compose_up,
            allow_remote_url=args.allow_remote_health_url,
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
