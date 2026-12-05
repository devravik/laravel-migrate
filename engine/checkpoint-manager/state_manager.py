#!/usr/bin/env python3
"""Persistent state and source-fingerprint manager for .laravel-migrate/."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


STATE_SUBDIRS = (
    "audit",
    "contracts",
    "plans/go",
    "plans/rust",
    "progress",
    "verification",
    "deployment",
    "reports",
    "framework-intelligence/go",
    "framework-intelligence/rust",
)

FINGERPRINT_PATTERNS = (
    "composer.json",
    "composer.lock",
    "package.json",
    "package-lock.json",
    "pnpm-lock.yaml",
    "yarn.lock",
    "bun.lock",
    "bun.lockb",
    ".env.example",
    "artisan",
    "*.php",
    "phpunit.xml*",
    "pest.php",
    "vite.config.*",
    "webpack.mix.js",
    "Dockerfile*",
    "docker-compose*.yml",
    "bootstrap/**/*.php",
    "routes/**/*.php",
    "database/migrations/**/*.php",
    "database/seeders/**/*.php",
    "database/factories/**/*.php",
    "database/schema/**/*",
    "app/**/*.php",
    "config/**/*.php",
    "lang/**/*",
    "resources/**/*",
    "public/**/*",
    "tests/**/*.php",
)


def utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    """Write JSON atomically to avoid corrupting state on interruption."""
    path.parent.mkdir(parents=True, exist_ok=True)
    content = json.dumps(payload, indent=2, sort_keys=False) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
        os.replace(tmp_name, path)
    except Exception:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise


def compute_source_fingerprint(source_dir: Path) -> dict[str, Any]:
    """Compute SHA-256 fingerprint of key Laravel PHP source files."""
    files: dict[str, str] = {}
    for pattern in FINGERPRINT_PATTERNS:
        for file_path in sorted(source_dir.glob(pattern)):
            if file_path.is_file():
                rel = file_path.relative_to(source_dir).as_posix()
                if rel in files:
                    continue
                digest = hashlib.sha256(file_path.read_bytes()).hexdigest()
                files[rel] = digest

    aggregate = hashlib.sha256(
        "\n".join(f"{k}:{files[k]}" for k in sorted(files)).encode("utf-8")
    ).hexdigest()

    return {
        "schema_version": 1,
        "source_path": str(source_dir.resolve()),
        "generated_at": utc_now(),
        "file_count": len(files),
        "aggregate_sha256": aggregate,
        "files": files,
    }


def load_state(workspace: Path) -> dict[str, Any]:
    state_path = workspace / ".laravel-migrate" / "state.json"
    if not state_path.is_file():
        raise FileNotFoundError(f"State file not found: {state_path}")
    return json.loads(state_path.read_text(encoding="utf-8"))


def init_workspace(
    workspace: Path,
    source_path: Path | None = None,
    go_target: Path | None = None,
    rust_target: Path | None = None,
    active_target: str | None = None,
) -> dict[str, Any]:
    """Initialize .laravel-migrate/ directory tree, state.json, and source fingerprint."""
    ws = workspace.resolve()
    mig_dir = ws / ".laravel-migrate"
    for sub in STATE_SUBDIRS:
        (mig_dir / sub).mkdir(parents=True, exist_ok=True)

    state_path = mig_dir / "state.json"
    existing: dict[str, Any] = {}
    if state_path.is_file():
        existing = json.loads(state_path.read_text(encoding="utf-8"))

    now = utc_now()
    resolved_source = (
        str(source_path.resolve())
        if source_path
        else existing.get("source", {}).get("path")
    )

    targets = existing.get("targets", {"go": None, "rust": None})
    if go_target:
        targets["go"] = {"path": str(go_target.resolve()), "status": "detected"}
    if rust_target:
        targets["rust"] = {"path": str(rust_target.resolve()), "status": "detected"}

    state: dict[str, Any] = {
        "schema_version": 1,
        "workspace_root": str(ws),
        "created_at": existing.get("created_at", now),
        "updated_at": now,
        "phase": existing.get("phase", "audited" if resolved_source else "initialized"),
        "active_target": active_target or existing.get("active_target"),
        "source": {
            "path": resolved_source,
            "framework": "laravel-php",
        },
        "targets": targets,
        "milestones": existing.get(
            "milestones",
            {
                "M1_audit": "completed" if resolved_source else "pending",
                "M2_framework_intelligence": "pending",
                "M3_contracts_and_verification": "pending",
                "M4_go_migration": "pending",
                "M5_rust_migration": "pending",
                "M6_deployment_readiness": "pending",
            },
        ),
        "plan_approval": existing.get(
            "plan_approval",
            {
                "status": "pending",
                "target": None,
                "plan_sha256": None,
                "package_decisions": {},
                "approved_at": None,
            },
        ),
        "scope_changes": existing.get("scope_changes", []),
        "features": existing.get("features", {}),
    }

    atomic_write_json(state_path, state)

    if source_path and source_path.is_dir():
        fp = compute_source_fingerprint(source_path)
        atomic_write_json(mig_dir / "source-fingerprint.json", fp)

    return state


def update_target(
    workspace: Path,
    kind: str,
    target_path: Path,
    status: str = "configured",
    framework_version: str | None = None,
) -> dict[str, Any]:
    if kind not in ("go", "rust"):
        raise ValueError(f"Unsupported target kind: {kind}")

    ws = workspace.resolve()
    state = load_state(ws)
    state.setdefault("targets", {})[kind] = {
        "path": str(target_path.resolve()),
        "status": status,
        "framework_version": framework_version,
        "updated_at": utc_now(),
    }
    state["active_target"] = kind
    state["updated_at"] = utc_now()
    atomic_write_json(ws / ".laravel-migrate" / "state.json", state)
    return state


def update_feature(
    workspace: Path,
    feature_id: str,
    status: str,
    target: str | None = None,
    notes: str | None = None,
) -> dict[str, Any]:
    allowed = {
        "planned",
        "in_progress",
        "implemented",
        "verified",
        "partially_verified",
        "unverified",
        "blocked",
        "failed",
    }
    if status not in allowed:
        raise ValueError(f"Invalid status '{status}'. Expected one of: {sorted(allowed)}")

    ws = workspace.resolve()
    state = load_state(ws)
    features = state.setdefault("features", {})
    features[feature_id] = {
        "status": status,
        "target": target or state.get("active_target"),
        "notes": notes,
        "updated_at": utc_now(),
    }
    state["updated_at"] = utc_now()
    atomic_write_json(ws / ".laravel-migrate" / "state.json", state)
    return state


def update_milestone(workspace: Path, milestone: str, status: str) -> dict[str, Any]:
    allowed = {"pending", "in_progress", "completed", "blocked", "failed"}
    if status not in allowed:
        raise ValueError(f"Invalid milestone status '{status}'. Expected one of: {sorted(allowed)}")

    ws = workspace.resolve()
    state = load_state(ws)
    state.setdefault("milestones", {})[milestone] = status
    state["updated_at"] = utc_now()
    atomic_write_json(ws / ".laravel-migrate" / "state.json", state)
    return state


def check_source_drift(workspace: Path) -> dict[str, Any]:
    """Compare live PHP source files against the stored source-fingerprint.json."""
    ws = workspace.resolve()
    fp_path = ws / ".laravel-migrate" / "source-fingerprint.json"
    if not fp_path.is_file():
        raise FileNotFoundError(f"Fingerprint not found: {fp_path}")

    saved = json.loads(fp_path.read_text(encoding="utf-8"))
    source_path = Path(saved["source_path"])
    current = compute_source_fingerprint(source_path)

    old_files: dict[str, str] = saved.get("files", {})
    new_files: dict[str, str] = current.get("files", {})

    added = sorted(set(new_files) - set(old_files))
    removed = sorted(set(old_files) - set(new_files))
    modified = sorted(k for k in (set(old_files) & set(new_files)) if old_files[k] != new_files[k])

    return {
        "has_drift": bool(added or removed or modified),
        "saved_sha256": saved.get("aggregate_sha256"),
        "current_sha256": current.get("aggregate_sha256"),
        "added_files": added,
        "removed_files": removed,
        "modified_files": modified,
    }


def _plan_sha256(plan_path: Path) -> str:
    return hashlib.sha256(plan_path.read_bytes()).hexdigest()


def approve_plan(
    workspace: Path,
    target: str,
    package_decisions: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Record explicit developer approval of plan.json and all package decisions."""
    if target not in ("go", "rust"):
        raise ValueError(f"Unsupported target: {target}")

    ws = workspace.resolve()
    state = load_state(ws)
    plan_path = ws / ".laravel-migrate" / "plans" / target / "plan.json"
    if not plan_path.is_file():
        raise FileNotFoundError(f"Migration plan not found: {plan_path}")

    plan_data = json.loads(plan_path.read_text(encoding="utf-8"))
    existing_decisions = dict((state.get("plan_approval") or {}).get("package_decisions") or {})
    merged_decisions = {**existing_decisions, **(package_decisions or {})}

    required_pkgs = list(plan_data.get("decisions_required_packages") or [])
    missing = [p for p in required_pkgs if not str(merged_decisions.get(p, "")).strip()]
    if missing:
        raise ValueError(
            f"Developer decisions required before plan approval for packages: {missing}"
        )

    state["active_target"] = target
    state["plan_approval"] = {
        "status": "approved",
        "target": target,
        "plan_sha256": _plan_sha256(plan_path),
        "package_decisions": merged_decisions,
        "approved_at": utc_now(),
    }
    state["updated_at"] = utc_now()
    atomic_write_json(ws / ".laravel-migrate" / "state.json", state)
    return state


def propose_scope_change(
    workspace: Path,
    kind: str,
    item: str,
    reason: str,
    confirm: bool = False,
) -> dict[str, Any]:
    """Record an out-of-plan discovery (pending user confirmation or confirmed)."""
    allowed_kinds = {"new_feature", "new_package", "architecture_change", "schema_change"}
    if kind not in allowed_kinds:
        raise ValueError(f"Invalid scope change kind '{kind}'. Expected one of: {sorted(allowed_kinds)}")

    ws = workspace.resolve()
    state = load_state(ws)
    changes: list[dict[str, Any]] = list(state.get("scope_changes") or [])

    updated = False
    for entry in changes:
        if entry.get("kind") == kind and entry.get("item") == item:
            entry["reason"] = reason
            entry["status"] = "confirmed" if confirm else "pending_confirmation"
            entry["updated_at"] = utc_now()
            updated = True
            break

    if not updated:
        changes.append(
            {
                "kind": kind,
                "item": item,
                "reason": reason,
                "status": "confirmed" if confirm else "pending_confirmation",
                "created_at": utc_now(),
                "updated_at": utc_now(),
            }
        )

    state["scope_changes"] = changes
    if confirm:
        approval = state.get("plan_approval") or {}
        tgt = approval.get("target") or state.get("active_target")
        if tgt:
            plan_path = ws / ".laravel-migrate" / "plans" / str(tgt) / "plan.json"
            if plan_path.is_file() and approval.get("status") == "approved":
                approval["plan_sha256"] = _plan_sha256(plan_path)
                state["plan_approval"] = approval
    state["updated_at"] = utc_now()
    atomic_write_json(ws / ".laravel-migrate" / "state.json", state)
    return state


def check_plan_gate(workspace: Path, target: str | None = None) -> dict[str, Any]:
    """Verify plan is approved, unmodified since approval, and has no unconfirmed scope changes."""
    ws = workspace.resolve()
    state = load_state(ws)
    approval = state.get("plan_approval") or {}
    tgt = target or state.get("active_target") or approval.get("target")

    pending_changes = [
        c for c in (state.get("scope_changes") or []) if c.get("status") == "pending_confirmation"
    ]
    if pending_changes:
        return {
            "allowed": False,
            "reason": f"Unconfirmed out-of-plan scope change(s): {[c['item'] for c in pending_changes]}. Inform user and confirm before proceeding.",
            "pending_scope_changes": pending_changes,
        }

    if approval.get("status") != "approved":
        return {
            "allowed": False,
            "reason": "Migration plan is not approved yet. Present plan and package decisions to developer and run approve-plan first.",
            "pending_scope_changes": [],
        }

    if tgt and approval.get("target") and approval.get("target") != tgt:
        return {
            "allowed": False,
            "reason": f"Approved plan target is '{approval.get('target')}', not '{tgt}'.",
            "pending_scope_changes": [],
        }

    if tgt:
        plan_path = ws / ".laravel-migrate" / "plans" / str(tgt) / "plan.json"
        if plan_path.is_file() and approval.get("plan_sha256") != _plan_sha256(plan_path):
            return {
                "allowed": False,
                "reason": "plan.json changed after approval. Re-present changes to developer and re-run approve-plan.",
                "pending_scope_changes": [],
            }

    return {"allowed": True, "reason": "", "pending_scope_changes": []}


def record_framework_evidence(
    workspace: Path,
    feature_id: str,
    framework: str,
    framework_version: str,
    loaded_instructions: list[str],
    documentation_references: list[str] | None = None,
    implementation_reviewed: bool = True,
) -> dict[str, Any]:
    """Persist auditable per-feature Framework Intelligence instruction evidence."""
    ws = workspace.resolve()
    state = load_state(ws)
    evidence = state.setdefault("framework_evidence", {})
    evidence[feature_id] = {
        "feature": feature_id,
        "framework": framework,
        "framework_version": framework_version,
        "loaded_instructions": sorted({str(x) for x in loaded_instructions if str(x).strip()}),
        "documentation_references": sorted({str(x) for x in (documentation_references or []) if str(x).strip()}),
        "implementation_reviewed": bool(implementation_reviewed),
        "updated_at": utc_now(),
    }
    state["updated_at"] = utc_now()
    atomic_write_json(ws / ".laravel-migrate" / "state.json", state)
    return state


def _validate_evidence_artifact(ws: Path, artifact_path: Path) -> tuple[str, str]:
    """Validate that an evidence JSON artifact exists, is valid JSON, and records a passing run."""
    cand = artifact_path if artifact_path.is_absolute() else (ws / artifact_path)
    resolved = cand.resolve()
    if not resolved.is_file():
        raise ValueError(f"State evidence artifact does not exist: {artifact_path}")
    raw_bytes = resolved.read_bytes()
    sha256 = hashlib.sha256(raw_bytes).hexdigest()
    try:
        payload = json.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as err:
        raise ValueError(f"State evidence artifact is invalid JSON ({artifact_path}): {err}") from err
    if not isinstance(payload, dict):
        raise ValueError(f"State evidence artifact must be a JSON object: {artifact_path}")

    passing_signals = (
        payload.get("exit_code") == 0,
        payload.get("overall_status") in ("verified", "passed"),
        payload.get("status") in ("verified", "passed"),
        payload.get("compatible") is True and payload.get("parity") is not False,
        payload.get("parity") is True and payload.get("compatible") is not False,
        payload.get("ready") is True,
        payload.get("cutover_ready") is True,
        payload.get("passed") is True,
        payload.get("isolated") is True,
    )
    failing_signals = (
        isinstance(payload.get("exit_code"), int) and payload.get("exit_code") != 0,
        payload.get("overall_status") in ("failed", "blocked"),
        payload.get("status") in ("failed", "blocked"),
        payload.get("compatible") is False,
        payload.get("parity") is False,
        payload.get("passed") is False,
        payload.get("cutover_ready") is False,
    )
    if any(failing_signals) or not any(passing_signals):
        raise ValueError(f"State evidence artifact did not pass verification checks: {artifact_path}")

    try:
        stored_path = resolved.relative_to(ws).as_posix()
    except ValueError:
        stored_path = str(resolved)
    return stored_path, sha256


def record_state_verification(
    workspace: Path,
    boundary_id: str,
    strategy_selected: str,
    implementation_status: str = "pending",
    verification_status: str = "unverified",
    rollback_verified: bool = False,
    approved: bool = False,
    evidence_artifact: Path | None = None,
    rollback_artifact: Path | None = None,
    test_suite: str = "",
    command: str = "",
    exit_code: int | None = None,
    approved_by: str = "",
    strategy_override_approved: bool = False,
    override_reason: str = "",
) -> dict[str, Any]:
    """Record M37.1 evidence-backed state boundary verification, binding artifact SHA-256, audit SHA-256, source fingerprint & planned strategy."""
    ws = workspace.resolve()
    mig = ws / ".laravel-migrate"
    inv_path = mig / "audit" / "inventory.json"
    if not inv_path.is_file():
        raise ValueError("Cannot verify state boundary before audit/inventory.json exists.")
    inv_bytes = inv_path.read_bytes()
    audit_sha256 = hashlib.sha256(inv_bytes).hexdigest()
    inv_data = json.loads(inv_bytes.decode("utf-8"))
    audited_boundaries = {
        str(b.get("boundary_id")): b
        for b in (inv_data.get("state_compatibility") or [])
        if isinstance(b, dict) and b.get("boundary_id")
    }
    if boundary_id not in audited_boundaries:
        raise ValueError(f"Unknown boundary_id '{boundary_id}' not present in current audit/inventory.json")

    state = load_state(ws)
    active_target = state.get("active_target")
    planned_strategy: str | None = None
    if active_target:
        plan_path = mig / "plans" / str(active_target) / "plan.json"
        if plan_path.is_file():
            plan_data = json.loads(plan_path.read_text(encoding="utf-8"))
            for pb in plan_data.get("state_boundaries") or []:
                if isinstance(pb, dict) and pb.get("boundary_id") == boundary_id:
                    planned_strategy = str(pb.get("strategy_selected") or pb.get("strategy") or "")
                    break

    if planned_strategy and strategy_selected != planned_strategy:
        if not (strategy_override_approved and approved_by.strip() and override_reason.strip()):
            raise ValueError(
                f"Strategy '{strategy_selected}' does not match planned strategy '{planned_strategy}' "
                "without explicit strategy_override_approved=True, approved_by, and override_reason"
            )

    fp_path = mig / "source-fingerprint.json"
    source_fp_sha = ""
    if fp_path.is_file():
        source_fp_sha = str(json.loads(fp_path.read_text(encoding="utf-8")).get("aggregate_sha256") or "")

    evidence_obj: dict[str, Any] | None = None
    if verification_status in ("verified", "partially_verified"):
        if evidence_artifact is None:
            raise ValueError(f"verification_status='{verification_status}' requires a real JSON evidence_artifact")
        ev_rel, ev_sha = _validate_evidence_artifact(ws, Path(evidence_artifact))
        evidence_obj = {
            "artifact": ev_rel,
            "sha256": ev_sha,
            "test_suite": test_suite,
            "command": command,
            "exit_code": 0 if exit_code is None else int(exit_code),
            "verified_at": utc_now(),
        }
        if evidence_obj["exit_code"] != 0:
            raise ValueError(f"Cannot record passing state verification with non-zero exit_code={evidence_obj['exit_code']}")
    elif evidence_artifact is not None:
        ev_rel, ev_sha = _validate_evidence_artifact(ws, Path(evidence_artifact))
        evidence_obj = {
            "artifact": ev_rel,
            "sha256": ev_sha,
            "test_suite": test_suite,
            "command": command,
            "exit_code": 0 if exit_code is None else int(exit_code),
            "verified_at": utc_now(),
        }

    rollback_obj: dict[str, Any] = {"verified": False, "artifact": None, "sha256": None}
    if rollback_verified:
        if rollback_artifact is None:
            raise ValueError("rollback_verified=True requires a real JSON rollback_artifact")
        rb_rel, rb_sha = _validate_evidence_artifact(ws, Path(rollback_artifact))
        rollback_obj = {
            "verified": True,
            "artifact": rb_rel,
            "sha256": rb_sha,
            "verified_at": utc_now(),
        }

    ver_path = mig / "verification" / "state-compatibility.json"
    existing = json.loads(ver_path.read_text(encoding="utf-8")) if ver_path.is_file() else {"schema_version": 1, "boundaries": {}}
    boundaries = existing.setdefault("boundaries", {})
    boundaries[boundary_id] = {
        "boundary_id": boundary_id,
        "strategy_selected": strategy_selected,
        "planned_strategy": planned_strategy,
        "strategy_override_approved": bool(strategy_override_approved),
        "override_reason": override_reason,
        "approved_by": approved_by,
        "implementation_status": implementation_status,
        "verification_status": verification_status,
        "rollback_verified": bool(rollback_obj["verified"]),
        "approved": bool(approved),
        "source_fingerprint_sha256": source_fp_sha,
        "audit_sha256": audit_sha256,
        "evidence": evidence_obj,
        "rollback": rollback_obj,
        "updated_at": utc_now(),
    }
    existing["updated_at"] = utc_now()
    atomic_write_json(ver_path, existing)
    return existing


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Manage .laravel-migrate persistent state.")
    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init", help="Initialize .laravel-migrate state directory.")
    p_init.add_argument("--workspace", default=".")
    p_init.add_argument("--source", help="Path to Laravel PHP source directory.")
    p_init.add_argument("--go-target", help="Optional path to Laravel Go target.")
    p_init.add_argument("--rust-target", help="Optional path to Laravel Rust target.")
    p_init.add_argument("--active-target", choices=["go", "rust"])

    p_status = sub.add_parser("status", help="Show current state.json.")
    p_status.add_argument("--workspace", default=".")

    p_target = sub.add_parser("set-target", help="Register Go or Rust target.")
    p_target.add_argument("--workspace", default=".")
    p_target.add_argument("--kind", required=True, choices=["go", "rust"])
    p_target.add_argument("--path", required=True)
    p_target.add_argument("--status", default="configured")
    p_target.add_argument("--version", dest="framework_version")

    p_feat = sub.add_parser("update-feature", help="Update a feature status.")
    p_feat.add_argument("--workspace", default=".")
    p_feat.add_argument("--feature", required=True)
    p_feat.add_argument("--status", required=True)
    p_feat.add_argument("--target", choices=["go", "rust"])
    p_feat.add_argument("--notes")

    p_mile = sub.add_parser("update-milestone", help="Update a milestone status.")
    p_mile.add_argument("--workspace", default=".")
    p_mile.add_argument("--milestone", required=True)
    p_mile.add_argument("--status", required=True)

    p_drift = sub.add_parser("check-drift", help="Check if PHP source changed since audit.")
    p_drift.add_argument("--workspace", default=".")

    p_app = sub.add_parser("approve-plan", help="Record developer approval of plan & package decisions.")
    p_app.add_argument("--workspace", default=".")
    p_app.add_argument("--target", required=True, choices=["go", "rust"])
    p_app.add_argument(
        "--decision",
        action="append",
        default=[],
        help="Package decision in 'vendor/pkg=strategy' format (repeatable).",
    )

    p_scope = sub.add_parser("propose-scope-change", help="Log or confirm an out-of-plan scope change.")
    p_scope.add_argument("--workspace", default=".")
    p_scope.add_argument(
        "--kind",
        required=True,
        choices=["new_feature", "new_package", "architecture_change", "schema_change"],
    )
    p_scope.add_argument("--item", required=True)
    p_scope.add_argument("--reason", required=True)
    p_scope.add_argument("--confirm", action="store_true")

    p_gate = sub.add_parser("check-plan-gate", help="Verify plan approval & no pending scope changes.")
    p_gate.add_argument("--workspace", default=".")
    p_gate.add_argument("--target", choices=["go", "rust"])

    p_fwe = sub.add_parser("record-framework-evidence", help="Record per-feature loaded target skill instructions.")
    p_fwe.add_argument("--workspace", default=".")
    p_fwe.add_argument("--feature", required=True)
    p_fwe.add_argument("--framework", required=True, choices=["laravel-go", "laravel-rust"])
    p_fwe.add_argument("--framework-version", required=True)
    p_fwe.add_argument("--instruction", action="append", default=[])
    p_fwe.add_argument("--doc-ref", action="append", default=[])
    p_fwe.add_argument("--reviewed", action="store_true")

    p_st = sub.add_parser("verify-state", help="Record M37.1 evidence-backed state boundary verification & rollback proof.")
    p_st.add_argument("--workspace", default=".")
    p_st.add_argument("--boundary-id", required=True)
    p_st.add_argument("--strategy", required=True, choices=["preserve", "transform", "drain", "bridge", "invalidate_with_approval"])
    p_st.add_argument("--implementation-status", default="pending", choices=["pending", "implemented", "failed"])
    p_st.add_argument("--verification-status", default="unverified", choices=["unverified", "partially_verified", "verified", "failed"])
    p_st.add_argument("--rollback-verified", action="store_true")
    p_st.add_argument("--approved", action="store_true")
    p_st.add_argument("--evidence-artifact", help="Path to passing verification JSON artifact.")
    p_st.add_argument("--rollback-artifact", help="Path to passing rollback verification JSON artifact.")
    p_st.add_argument("--test-suite", default="")
    p_st.add_argument("--command", default="")
    p_st.add_argument("--exit-code", type=int)
    p_st.add_argument("--approved-by", default="")
    p_st.add_argument("--strategy-override-approved", action="store_true")
    p_st.add_argument("--override-reason", default="")

    args = parser.parse_args(argv)
    ws = Path(args.workspace)

    if args.command == "init":
        res = init_workspace(
            ws,
            source_path=Path(args.source) if args.source else None,
            go_target=Path(args.go_target) if args.go_target else None,
            rust_target=Path(args.rust_target) if args.rust_target else None,
            active_target=args.active_target,
        )
    elif args.command == "status":
        res = load_state(ws)
    elif args.command == "set-target":
        res = update_target(
            ws,
            kind=args.kind,
            target_path=Path(args.path),
            status=args.status,
            framework_version=args.framework_version,
        )
    elif args.command == "update-feature":
        res = update_feature(
            ws,
            feature_id=args.feature,
            status=args.status,
            target=args.target,
            notes=args.notes,
        )
    elif args.command == "update-milestone":
        res = update_milestone(ws, milestone=args.milestone, status=args.status)
    elif args.command == "check-drift":
        res = check_source_drift(ws)
    elif args.command == "approve-plan":
        decisions: dict[str, str] = {}
        for item in args.decision:
            if "=" not in item:
                raise ValueError(f"Expected 'package=decision', got '{item}'")
            k, v = item.split("=", 1)
            decisions[k.strip()] = v.strip()
        res = approve_plan(ws, target=args.target, package_decisions=decisions)
    elif args.command == "propose-scope-change":
        res = propose_scope_change(
            ws, kind=args.kind, item=args.item, reason=args.reason, confirm=args.confirm
        )
    elif args.command == "check-plan-gate":
        res = check_plan_gate(ws, target=args.target)
        print(json.dumps(res, indent=2))
        return 0 if res["allowed"] else 1
    elif args.command == "record-framework-evidence":
        res = record_framework_evidence(
            ws,
            feature_id=args.feature,
            framework=args.framework,
            framework_version=args.framework_version,
            loaded_instructions=args.instruction,
            documentation_references=args.doc_ref,
            implementation_reviewed=args.reviewed,
        )
    elif args.command == "verify-state":
        res = record_state_verification(
            ws,
            boundary_id=args.boundary_id,
            strategy_selected=args.strategy,
            implementation_status=args.implementation_status,
            verification_status=args.verification_status,
            rollback_verified=args.rollback_verified,
            approved=args.approved,
            evidence_artifact=Path(args.evidence_artifact) if args.evidence_artifact else None,
            rollback_artifact=Path(args.rollback_artifact) if args.rollback_artifact else None,
            test_suite=args.test_suite,
            command=args.command,
            exit_code=args.exit_code,
            approved_by=args.approved_by,
            strategy_override_approved=args.strategy_override_approved,
            override_reason=args.override_reason,
        )
    else:
        return 1

    print(json.dumps(res, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
