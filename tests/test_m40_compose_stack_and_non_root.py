"""M40 & M33: Full multi-container Docker Compose lifecycle (app+db+redis+worker+scheduler) & non-root UID enforcement."""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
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


deploy_mod = _load("m40_deploy", "engine/deployment-generator/generator.py")


class TestM40ComposeStackAndNonRoot(unittest.TestCase):
    def test_generated_dockerfile_and_compose_enforce_non_root_and_five_services(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            for kind, name, want_user in (("go", "goapp", "nonroot:nonroot"), ("rust", "rsapp", "10001:10001")):
                tgt = ws / name
                tgt.mkdir()
                if kind == "go":
                    (tgt / "go.mod").write_text("module goapp\n\ngo 1.25.0\n", encoding="utf-8")
                else:
                    (tgt / "Cargo.toml").write_text('[package]\nname = "rsapp"\nversion = "0.1.0"\n', encoding="utf-8")
                deploy_mod.generate_deployment_artifacts(tgt, kind, name)
                df = (tgt / "deployment" / "Dockerfile").read_text(encoding="utf-8")
                comp = (tgt / "deployment" / "docker-compose.yml").read_text(encoding="utf-8")
                self.assertIn(f"USER {want_user}", df)
                for svc in ("app:", "worker:", "scheduler:", "redis:", "db:"):
                    self.assertIn(svc, comp, f"{kind} compose missing {svc}")
                ver = deploy_mod.verify_deployment(tgt)
                self.assertTrue(ver["dockerfile_non_root_user"])
                self.assertTrue(ver["ready"], ver)

            # Mutating Dockerfile back to root MUST fail verify_deployment()
            bad_df = ws / "goapp" / "deployment" / "Dockerfile"
            bad_df.write_text(bad_df.read_text(encoding="utf-8").replace("USER nonroot:nonroot", "USER root"), encoding="utf-8")
            bad_ver = deploy_mod.verify_deployment(ws / "goapp")
            self.assertFalse(bad_ver["dockerfile_non_root_user"])
            self.assertFalse(bad_ver["ready"])

    def test_live_m40_full_compose_stack_app_db_redis_worker_scheduler_non_root(self) -> None:
        if os.environ.get("TEST_DOCKER_RUNTIME", "").strip() != "1":
            self.skipTest("Set TEST_DOCKER_RUNTIME=1 to run full M40 5-service Docker Compose stack test.")
        if not shutil.which("docker"):
            self.skipTest("Requires `docker` CLI on PATH.")

        with tempfile.TemporaryDirectory() as tmp:
            tgt = Path(tmp) / "m40stack"
            tgt.mkdir()
            (tgt / "go.mod").write_text("module m40stack\n\ngo 1.25.0\n", encoding="utf-8")
            (tgt / "main.go").write_text(
                """package main
import (
	"fmt"
	"net"
	"net/http"
	"os"
	"os/signal"
	"syscall"
	"time"
)
func tcpCheck(hostPort string) error {
	c, err := net.DialTimeout("tcp", hostPort, 2*time.Second)
	if err != nil {
		return err
	}
	_ = c.Close()
	return nil
}
func main() {
	if len(os.Args) > 1 && (os.Args[1] == "queue:work" || os.Args[1] == "schedule:work") {
		if os.Geteuid() == 0 {
			os.Exit(2)
		}
		ch := make(chan os.Signal, 1)
		signal.Notify(ch, syscall.SIGTERM, syscall.SIGINT)
		<-ch
		return
	}
	if os.Geteuid() == 0 {
		os.Exit(2)
	}
	mux := http.NewServeMux()
	mux.HandleFunc("/up", func(w http.ResponseWriter, r *http.Request) {
		w.WriteHeader(200)
		_, _ = w.Write([]byte("ok"))
	})
	mux.HandleFunc("/orders", func(w http.ResponseWriter, r *http.Request) {
		dbAddr := os.Getenv("DB_HOST") + ":" + os.Getenv("DB_PORT")
		rdAddr := os.Getenv("REDIS_HOST") + ":" + os.Getenv("REDIS_PORT")
		if err := tcpCheck(dbAddr); err != nil {
			http.Error(w, "db unreachable: "+err.Error(), 500)
			return
		}
		if err := tcpCheck(rdAddr); err != nil {
			http.Error(w, "redis unreachable: "+err.Error(), 500)
			return
		}
		w.Header().Set("Content-Type", "application/json")
		_, _ = fmt.Fprintf(w, `{"status":"connected","uid":%d,"db":"%s","redis":"%s"}`, os.Geteuid(), dbAddr, rdAddr)
	})
	srv := &http.Server{Addr: "0.0.0.0:8080", Handler: mux}
	go func() { _ = srv.ListenAndServe() }()
	ch := make(chan os.Signal, 1)
	signal.Notify(ch, syscall.SIGTERM, syscall.SIGINT)
	<-ch
	_ = srv.Close()
}
""",
                encoding="utf-8",
            )
            deploy_mod.generate_deployment_artifacts(tgt, "go", "m40stack")
            (tgt / "deployment" / ".env").write_text(
                "APP_ENV=production\n"
                "APP_KEY=base64:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=\n"
                "DB_CONNECTION=pgsql\n"
                "DB_HOST=db\n"
                "DB_PORT=5432\n"
                "DB_DATABASE=app\n"
                "DB_USERNAME=app\n"
                "DB_PASSWORD=m40_compose_secret\n"
                "REDIS_HOST=redis\n"
                "REDIS_PORT=6379\n",
                encoding="utf-8",
            )

            ver = deploy_mod.verify_deployment_runtime(
                tgt,
                compose_up=True,
                business_route="/orders",
            )
            self.assertTrue(ver["ready"], json.dumps(ver, indent=2))
            for key in (
                "compose_config_verified",
                "compose_services_verified",
                "compose_stack_start_verified",
                "non_root_container_verified",
                "health_endpoint_verified",
                "business_endpoint_verified",
                "database_connectivity_verified",
                "worker_execution_verified",
                "scheduler_execution_verified",
                "graceful_shutdown_verified",
            ):
                self.assertEqual(ver["runtime_check_statuses"][key], "passed", f"{key}: {json.dumps(ver, indent=2)}")


if __name__ == "__main__":
    unittest.main()
