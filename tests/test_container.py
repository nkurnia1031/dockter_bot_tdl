import unittest
import tempfile
import json
from pathlib import Path
from unittest.mock import patch

import build
import yaml
from run import GATEWAY_LITE_LOCAL_SERVICES

PROJECT_ROOT = Path(__file__).resolve().parents[1]


class ContainerBuildTests(unittest.TestCase):
    def test_leave_helper_builder_matches_module_go_version(self) -> None:
        basefile = (PROJECT_ROOT / "Dockerfile.base").read_text(encoding="utf-8")
        go_mod = (PROJECT_ROOT / "leave-helper/go.mod").read_text(encoding="utf-8")
        module_version = next(
            line.split()[1] for line in go_mod.splitlines() if line.startswith("go ")
        )
        builder_version = ".".join(module_version.split(".")[:2])

        self.assertIn(
            f"FROM --platform=${{BUILDPLATFORM}} golang:{builder_version} AS leave-builder",
            basefile,
        )

    def test_worker_image_installs_the_7z_rar_module_without_unrar(self) -> None:
        dockerfile = (PROJECT_ROOT / "Dockerfile").read_text(encoding="utf-8")
        worker_stage = dockerfile.split("FROM runtime-base AS worker", 1)[1]

        self.assertIn("p7zip-rar", worker_stage)
        self.assertIn("command -v 7z", worker_stage)
        self.assertNotIn("unrar", worker_stage)

    def test_dockerfile_prefers_host_tdl_with_fixed_fallback(self) -> None:
        dockerfile = (PROJECT_ROOT / "Dockerfile").read_text(encoding="utf-8")
        basefile = (PROJECT_ROOT / "Dockerfile.base").read_text(encoding="utf-8")

        self.assertIn("ARG TME3BOT_BASE_IMAGE=", dockerfile)
        self.assertIn("The base image contains Python dependencies", dockerfile)
        self.assertIn("COPY .docker/tdl/ /tmp/host-tdl/", basefile)
        self.assertIn("Trying tdl copied from the Docker host", basefile)
        self.assertIn("ARG TDL_FALLBACK_VERSION=0.20.3", basefile)
        self.assertIn("tdl_Linux_${tdl_arch}.tar.gz", basefile)
        self.assertIn("tdl version", basefile)
        self.assertIn("USER root", basefile)
        self.assertIn('test "$(id -u)" = "0"', basefile)
        self.assertIn("! id user1 >/dev/null 2>&1", basefile)
        self.assertNotIn("useradd --create-home --home-dir /home/user1", basefile)
        for filename in (
            ".env.backend.example",
            ".env.telegram.example",
            ".env.worker.local.example",
        ):
            env_example = (PROJECT_ROOT / filename).read_text(encoding="utf-8")
            self.assertNotIn("TDL_EXPORT_USER", env_example)
            self.assertNotIn("TDL_DOWNLOAD_USER", env_example)
        self.assertIn("ARG TARGETARCH", basefile)
        self.assertIn("ARG BUILDPLATFORM=linux/amd64", basefile)
        self.assertIn("ARG RCLONE_VERSION=1.76.2", basefile)
        self.assertIn(
            "ARG RCLONE_SHA256_AMD64=3fdec1092bb18b6768f0a4e4b6f66c9e8a25f14e363684838fe523ddd30ae26a",
            basefile,
        )
        self.assertIn(
            "ARG RCLONE_SHA256_ARM64=fb31106c1c27b6a81fa2618195dedefe70d529b5f526377c1ce437abb518f660",
            basefile,
        )
        self.assertIn(
            "github.com/BenjiThatFoxGuy/bclone/releases/download/v${RCLONE_VERSION}/${deb_name}",
            basefile,
        )
        self.assertIn("sha256sum -c -", basefile)
        self.assertIn("env -u RCLONE_VERSION rclone version", basefile)
        self.assertNotIn("        rclone \\\n", basefile)
        self.assertIn("FROM --platform=${BUILDPLATFORM}", basefile)
        self.assertIn("RUN go mod download", basefile)
        self.assertIn("go build -mod=mod -p=1", basefile)
        self.assertNotIn("go mod tidy", dockerfile)
        self.assertNotIn("docs.iyear.me/tdl/install.sh", dockerfile)
        self.assertNotIn("wget", dockerfile)

    def test_compose_does_not_force_platform_or_tdl_version(self) -> None:
        compose = (PROJECT_ROOT / "docker-compose.yml").read_text(encoding="utf-8")

        self.assertNotIn("platform:", compose)
        self.assertNotIn("TDL_VERSION", compose)

    def test_split_compose_files_define_backend_telegram_and_worker_targets(self) -> None:
        gateway = (PROJECT_ROOT / "docker-compose.gateway.yml").read_text(encoding="utf-8")
        worker = (PROJECT_ROOT / "docker-compose.worker.yml").read_text(encoding="utf-8")
        gateway_services = yaml.safe_load(gateway)["services"]
        dockerfile = (PROJECT_ROOT / "Dockerfile").read_text(encoding="utf-8")

        self.assertIn("backend:", gateway)
        self.assertEqual(
            gateway_services["backend"]["environment"]["SAFELINK_RESOLVER_ENABLED"],
            "false",
        )
        self.assertEqual(
            gateway_services["backend"]["environment"]["GATEWAY_MODE"],
            "${GATEWAY_MODE:-full}",
        )
        self.assertEqual(
            gateway_services["backend"]["environment"]["GATEWAY_LITE_LOCAL_STACK"],
            "${GATEWAY_LITE_LOCAL_STACK:-true}",
        )
        self.assertNotIn("web:", gateway)
        self.assertIn("telegram:", gateway)
        self.assertEqual(gateway_services["telegram"]["profiles"], ["full"])
        self.assertEqual(gateway_services["worker-local"]["profiles"], ["full", "lite-local"])
        self.assertEqual(
            gateway_services["worker-local"]["ports"],
            [
                "127.0.0.1:${WORKER_LOCAL_HOST_PORT:-18080}:"
                "${WORKER_LOCAL_CONTAINER_PORT:-8080}"
            ],
        )
        self.assertEqual(
            gateway_services["worker-local"]["environment"]["WORKER_PORT"],
            "${WORKER_LOCAL_CONTAINER_PORT:-8080}",
        )
        self.assertEqual(
            gateway_services["worker-local"]["environment"]["BACKEND_API_URL"],
            "${WORKER_LOCAL_BACKEND_API_URL:-http://backend:${BACKEND_PORT:-8080}}",
        )
        self.assertEqual(gateway_services["aria2"]["profiles"], ["full", "lite-local"])
        for name in ("tts-1", "tts-2", "tts-3"):
            self.assertEqual(gateway_services[name]["profiles"], ["full", "lite-local"])
        self.assertEqual(
            {
                name
                for name, service in gateway_services.items()
                if "lite-local" in service.get("profiles", [])
            },
            set(GATEWAY_LITE_LOCAL_SERVICES),
        )
        login_bot = gateway_services["telegram-login"]
        self.assertEqual(login_bot["profiles"], ["lite"])
        self.assertEqual(login_bot["environment"]["APP_ROLE"], "telegram-login")
        self.assertNotIn("volumes", login_bot)
        self.assertEqual(gateway.count("target: gateway"), 1)
        backend_publish = (
            '"${BACKEND_BIND_HOST:-0.0.0.0}:'
            '${BACKEND_HOST_PORT:-${BACKEND_PORT:-8080}}:'
            '${BACKEND_PORT:-8080}"'
        )
        self.assertIn(backend_publish, gateway)
        gateway_here = (PROJECT_ROOT / ".env.gateway-here.example").read_text(
            encoding="utf-8"
        )
        self.assertIn("COMPOSE_PROJECT_NAME=tme3bot-gateway", gateway_here)
        self.assertIn("BACKEND_HOST_PORT=8080", gateway_here)
        self.assertIn(
            "WORKER_LOCAL_BACKEND_API_URL=https://ui.utama.naufix.space",
            gateway_here,
        )
        local_worker_env = (PROJECT_ROOT / ".env.worker.local.example").read_text(
            encoding="utf-8"
        )
        self.assertIn("BACKUP_NODE_NAME=bot.utama.naufix.space", local_worker_env)
        telegram_service = gateway.split("  telegram:", 1)[1].split(
            "  worker-local:", 1
        )[0]
        self.assertNotIn("volumes:", telegram_service)
        self.assertNotIn("/data", telegram_service)
        self.assertIn("target: worker", gateway)
        self.assertIn("target: worker", worker)
        self.assertIn('127.0.0.1:${WORKER_PORT:-8080}:${WORKER_PORT:-8080}', worker)
        self.assertIn("APP_ROLE=backend", (PROJECT_ROOT / ".env.backend.example").read_text(encoding="utf-8"))
        self.assertIn("APP_ROLE=telegram", (PROJECT_ROOT / ".env.telegram.example").read_text(encoding="utf-8"))
        self.assertIn("APP_ROLE=worker", (PROJECT_ROOT / ".env.worker.local.example").read_text(encoding="utf-8"))
        self.assertIn("FROM runtime-base AS gateway", dockerfile)
        self.assertIn("FROM runtime-base AS worker", dockerfile)
        self.assertFalse((PROJECT_ROOT / "Dockerfile.web").exists())
        self.assertTrue((PROJECT_ROOT / "deploy" / "nginx" / "tme3bot-ui.conf").is_file())

    def test_ui_nginx_template_proxies_internal_worker_callbacks(self) -> None:
        template = (PROJECT_ROOT / "deploy" / "nginx" / "tme3bot-ui.conf").read_text(
            encoding="utf-8"
        )
        self.assertIn("location /internal/v1/", template)
        internal_location = template.split("location /internal/v1/", 1)[1].split(
            "location ", 1
        )[0]
        self.assertIn("proxy_pass http://127.0.0.1:8080;", internal_location)
        self.assertIn("proxy_no_cache 1;", internal_location)

    def test_resolver_image_is_private_addon_instead_of_a_worker(self) -> None:
        dockerfile = (PROJECT_ROOT / "Dockerfile.resolver").read_text(encoding="utf-8")
        compose = yaml.safe_load(
            (PROJECT_ROOT / "docker-compose.resolver.yml").read_text(encoding="utf-8")
        )
        requirements = (PROJECT_ROOT / "requirements-resolver.txt").read_text(encoding="utf-8")
        service = compose["services"]["resolver-addon"]

        self.assertIn("FROM python:3.10-slim-bookworm AS resolver", dockerfile)
        self.assertIn("USER 10001:10001", dockerfile)
        self.assertNotIn("playwright", dockerfile.lower())
        self.assertNotIn("chromium", dockerfile.lower())
        self.assertEqual(
            set(requirements.splitlines()),
            {"fastapi==0.115.14", "pydantic==2.11.7", "uvicorn==0.34.3", "httpx==0.28.1"},
        )
        self.assertIn("Dockerfile.resolver.dockerignore", build.INCLUDE_ROOTS)
        self.assertEqual(service["build"]["dockerfile"], "Dockerfile.resolver")
        self.assertEqual(service["build"]["target"], "resolver")
        self.assertIn('CMD ["python", "-m", "tme3bot.resolver_addon"]', dockerfile)
        self.assertNotIn("command", service)
        self.assertEqual(service["expose"], ["8091"])
        self.assertNotIn("ports", service)
        self.assertNotIn("volumes", service)
        self.assertNotIn("env_file", service)

    def test_tts_helpers_are_in_gateway_and_remote_worker_stacks(self) -> None:
        for filename in ("docker-compose.gateway.yml", "docker-compose.worker.yml"):
            services = yaml.safe_load(
                (PROJECT_ROOT / filename).read_text(encoding="utf-8")
            )["services"]
            aria2 = services["aria2"]
            self.assertEqual(
                aria2["environment"]["ARIA2_TOR_PROXY_TOKEN_FILE"],
                "/aria2-proxy/token",
            )
            self.assertTrue(
                any("aria2-proxy:/aria2-proxy" in volume for volume in aria2["volumes"])
            )
            for name in ("tts-1", "tts-2", "tts-3"):
                self.assertIn(name, services)
                if filename == "docker-compose.gateway.yml":
                    self.assertEqual(
                        services[name].get("profiles"), ["full", "lite-local"]
                    )
                else:
                    self.assertNotIn("profiles", services[name])
                helper = services[name]
                self.assertEqual(helper["expose"], ["8090", "8118"])
                self.assertNotIn("ports", helper)
                self.assertEqual(
                    helper["environment"]["ARIA2_TOR_PROXY_TOKEN_FILE"],
                    "/aria2-proxy/token",
                )
                self.assertTrue(
                    any("/aria2-proxy:ro" in volume for volume in helper["volumes"])
                )
                self.assertFalse(
                    any("/aria2:/aria2-state" in volume for volume in helper["volumes"])
                )

    def test_aria2_state_mount_matches_its_validated_database_path(self) -> None:
        for filename, state_root, expected_volume in (
            (
                "docker-compose.gateway.yml",
                "/database/worker-local/aria2",
                "${DATABASE_ROOT:-/srv/tme3bot/db/gateway}/worker-local/aria2:"
                "/database/worker-local/aria2",
            ),
            (
                "docker-compose.worker.yml",
                "/database/aria2",
                "${DATABASE_ROOT:-/srv/tme3bot/db/worker}/aria2:"
                "/database/aria2",
            ),
        ):
            with self.subTest(filename=filename):
                services = yaml.safe_load(
                    (PROJECT_ROOT / filename).read_text(encoding="utf-8")
                )["services"]
                aria2 = services["aria2"]
                self.assertEqual(
                    aria2["environment"]["ARIA2_STATE_ROOT"], state_root
                )
                self.assertIn(expected_volume, aria2["volumes"])

    def test_worker_aria2_bridge_reads_the_shared_tor_proxy_token(self) -> None:
        for filename, service_name, expected_path, proxy_subpath in (
            (
                "docker-compose.gateway.yml",
                "worker-local",
                "/database/worker-local/aria2-proxy/token",
                "worker-local/aria2-proxy",
            ),
            (
                "docker-compose.worker.yml",
                "worker",
                "/database/aria2-proxy/token",
                "aria2-proxy",
            ),
        ):
            with self.subTest(filename=filename, service=service_name):
                compose = yaml.safe_load(
                    (PROJECT_ROOT / filename).read_text(encoding="utf-8")
                )
                worker = compose["services"][service_name]
                worker_database_volume = next(
                    volume for volume in worker["volumes"]
                    if volume.endswith(":/database")
                )
                worker_database_root = worker_database_volume.removesuffix(":/database")
                aria2_proxy_volume = next(
                    volume for volume in compose["services"]["aria2"]["volumes"]
                    if volume.endswith(":/aria2-proxy")
                )
                self.assertEqual(
                    worker["environment"].get("ARIA2_TOR_PROXY_TOKEN_FILE"),
                    expected_path,
                )
                self.assertTrue(
                    aria2_proxy_volume.startswith(
                        f"{worker_database_root}/{proxy_subpath}:/aria2-proxy"
                    )
                )

    def test_gateway_queue_uses_private_persistent_redis_without_worker_mounts(self) -> None:
        for filename in ("docker-compose.gateway.yml", "docker-compose.yml"):
            payload = yaml.safe_load((PROJECT_ROOT / filename).read_text(encoding="utf-8"))
            services = payload["services"]
            redis = services["redis"]
            self.assertEqual(redis["user"], "${REDIS_UID:-999}:${REDIS_GID:-1000}")
            runner = services["backend-queue"]
            self.assertNotIn("ports", redis)
            self.assertNotIn("ports", runner)
            self.assertNotIn("volumes", runner)
            self.assertEqual(len(redis["volumes"]), 1)
            self.assertIn("/redis:/database", redis["volumes"][0])
            self.assertNotIn("queue-redis-data", str(payload.get("volumes", {})))
            self.assertIn("--appendonly", redis["command"])
            self.assertEqual(redis["command"][redis["command"].index("--dir") + 1], "/database")
            self.assertIn("--appendfsync", redis["command"])
            self.assertIn("everysec", redis["command"])
            self.assertIn("--maxmemory-policy", redis["command"])
            self.assertIn("noeviction", redis["command"])
            self.assertTrue(payload["networks"]["queue-private"]["internal"])
            self.assertIn("queue-private", redis["networks"])
            self.assertIn("queue-private", runner["networks"])
            self.assertEqual(runner["environment"]["APP_ROLE"], "backend-queue")
            self.assertEqual(runner["environment"]["DATABASE_ROOT"], "/database")
            self.assertEqual(runner["environment"]["STORAGE_DB_FILE"], "/database/gateway/storage.db")
            self.assertEqual(runner["environment"]["REDIS_URL"], "redis://redis:6379/0")
            self.assertEqual(runner["environment"]["BOT_TOKEN"], "")
            self.assertNotIn("BACKEND_INTERNAL_TOKEN", runner["environment"])
            self.assertEqual(runner["env_file"], ["${BACKEND_ENV_FILE:-.env.backend}"])

            backend = services["backend"]
            self.assertIn("queue-private", backend["networks"])
            self.assertEqual(backend["environment"]["DURABLE_DISPATCH_ENABLED"], "true")
            self.assertEqual(backend["environment"]["REDIS_URL"], "redis://redis:6379/0")
            self.assertIn("/database", "\n".join(backend["volumes"]))
            self.assertEqual(backend["environment"]["DATABASE_ROOT"], "/database/gateway")
            self.assertEqual(backend["environment"]["STORAGE_DB_FILE"], "/database/gateway/storage.db")
            self.assertEqual(backend["environment"]["TDL_EXPORT_STORAGE"], "")
            self.assertEqual(backend["environment"]["TDL_DOWNLOAD_STORAGE"], "")
            local_worker = services["worker-local"]
            self.assertIn("/database", "\n".join(local_worker["volumes"]))
            self.assertEqual(local_worker["environment"]["DATABASE_ROOT"], "/database/worker-local")
            self.assertEqual(local_worker["environment"]["STORAGE_DB_FILE"], "/database/worker-local/storage.db")
            self.assertEqual(local_worker["environment"]["TDL_EXPORT_STORAGE"], "")
            self.assertEqual(local_worker["environment"]["TDL_DOWNLOAD_STORAGE"], "")

        remote = yaml.safe_load((PROJECT_ROOT / "docker-compose.worker.yml").read_text(encoding="utf-8"))
        self.assertNotIn("redis", remote["services"])
        self.assertNotIn("backend-queue", remote["services"])
        self.assertIn("/database", "\n".join(remote["services"]["worker"]["volumes"]))
        self.assertEqual(remote["services"]["worker"]["environment"]["DATABASE_ROOT"], "/database")
        self.assertEqual(remote["services"]["worker"]["environment"]["STORAGE_DB_FILE"], "/database/storage.db")
        self.assertEqual(remote["services"]["worker"]["environment"]["TDL_EXPORT_STORAGE"], "")
        self.assertEqual(remote["services"]["worker"]["environment"]["TDL_DOWNLOAD_STORAGE"], "")

    def test_application_image_installs_pinned_queue_dependencies(self) -> None:
        dockerfile = (PROJECT_ROOT / "Dockerfile").read_text(encoding="utf-8")
        basefile = (PROJECT_ROOT / "Dockerfile.base").read_text(encoding="utf-8")
        requirements = (PROJECT_ROOT / "requirements.txt").read_text(encoding="utf-8")
        self.assertIn("COPY requirements.txt /tmp/tme3bot-requirements.txt", dockerfile)
        self.assertIn("pip install --no-cache-dir -r /tmp/tme3bot-requirements.txt", dockerfile)
        self.assertIn("COPY requirements.txt /tmp/tme3bot-requirements.txt", basefile)
        self.assertIn("redis==8.1.0", requirements)
        self.assertIn("rq==2.12.0", requirements)

    def test_deployment_archive_includes_split_configs(self) -> None:
        files = build.iter_files()
        names = {path.name for path in files}
        paths = {path.relative_to(PROJECT_ROOT).as_posix() for path in files}
        self.assertIn("docker-compose.gateway.yml", names)
        self.assertIn("docker-compose.worker.yml", names)
        self.assertIn("docker-compose.resolver.yml", names)
        self.assertIn("Dockerfile.resolver", names)
        self.assertIn("Dockerfile.resolver.dockerignore", names)
        self.assertNotIn("docker-compose.resolver-gateway.yml", names)
        self.assertNotIn(".env.resolver.example", names)
        self.assertIn("requirements-resolver.txt", names)
        self.assertNotIn("requirements-browser.txt", names)
        self.assertIn(".env.backend.example", names)
        self.assertIn(".env.telegram.example", names)
        self.assertIn(".env.worker.local.example", names)
        self.assertNotIn(".env.example", names)
        self.assertNotIn(".env.worker.example", names)
        self.assertIn("package.json", names)
        self.assertIn("web/vite.config.ts", paths)
        self.assertNotIn("web/svelte.config.js", paths)
        self.assertIn("web/src/routes/+layout.svelte", paths)
        self.assertNotIn("web/vue/src/main.ts", paths)
        self.assertFalse(any(path.startswith("web/.svelte-kit/") for path in paths))
        self.assertIn("DEPLOYMENT_RUNBOOK.md", names)

    def test_migration_archive_contains_prebuilt_images(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            image_tar = Path(temp_dir) / "images.tar"
            image_tar.write_bytes(b"prebuilt image tar")
            output = Path(temp_dir) / "migrate.zip"

            count, size = build.build_migration_archive(output, image_tar)

            self.assertGreater(count, 0)
            self.assertGreater(size, 0)
            with build.ZipFile(output) as archive:
                self.assertIn("images/tme3bot-images.tar", archive.namelist())
                self.assertEqual(
                    archive.read("images/tme3bot-images.tar"), b"prebuilt image tar"
                )

    def test_base_archive_contains_prebuilt_base_image(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            image_tar = Path(temp_dir) / "base.tar"
            image_tar.write_bytes(b"prebuilt base image")
            output = Path(temp_dir) / "base-migrate.zip"

            count, size = build.build_base_archive(output, image_tar)

            self.assertGreater(count, 0)
            self.assertGreater(size, 0)
            with build.ZipFile(output) as archive:
                self.assertIn("images/tme3bot-base.tar", archive.namelist())

    def test_normal_source_archive_auto_includes_extracted_base_image(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            base_tar = Path(temp_dir) / "base.tar"
            manifest = Path(temp_dir) / "manifest.json"
            base_tar.write_bytes(b"base")
            manifest.write_text(
                json.dumps(
                    {"fingerprint": build.base_fingerprint()},
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            output = Path(temp_dir) / "output.zip"

            with (
                patch.object(build, "BASE_IMAGE_TAR", base_tar),
                patch.object(build, "BASE_IMAGE_MANIFEST", manifest),
            ):
                build.build_archive(output)

            with build.ZipFile(output) as archive:
                self.assertIn("images/tme3bot-base.tar", archive.namelist())
                self.assertIn("base-image-manifest.json", archive.namelist())


if __name__ == "__main__":
    unittest.main()
