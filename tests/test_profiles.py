import json
import os
import subprocess
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from unittest.mock import patch
from pathlib import Path

from tme3bot.config import AppConfig
from tme3bot.profiles import (
    DOWNLOAD_MODE_ISOLATED,
    build_profile_config,
    normalize_profile_name,
    set_profile_download_mode,
    ProfileManager,
    build_profile_runtime,
)
from tme3bot.infrastructure.source_store import (
    SqliteProfileStateStore,
    SqliteSourceRepository,
)
from tme3bot.profile_registry import ProfileRegistry
from tme3bot.state import HttpStateStore, StateStore


class ProfileTests(unittest.TestCase):
    def make_config(self, root: Path) -> AppConfig:
        return AppConfig(
            bot_token="token",
            profile_root=str(root),
            profiles_root=root / "profiles",
            default_profile="default",
            tme3_host="t.me3",
            download_root=root / "download",
            export_pending_dir=root / "exports" / "pending",
            export_processing_dir=root / "exports" / "processing",
            export_done_dir=root / "exports" / "done",
            export_failed_dir=root / "exports" / "failed",
            state_file=root / "state.json",
            legacy_max_json=root / "max.json",
            database_root=root / "database",
            tdl_export_home=root / "user1",
            tdl_download_home=root / "root",
            tdl_export_storage=root / "database/tdl/default/export/.tdl",
            tdl_download_storage=root / "database/tdl/default/download/.tdl",
            tdl_export_namespace="default",
            tdl_download_namespace="default",
            tdl_export_stall_timeout_seconds=300,
            tdl_download_stall_timeout_seconds=1800,
            tdl_upload_stall_timeout_seconds=1800,
            temp_root=root / "tmp",
            log_level="INFO",
        )

    def test_safelink_resolver_feature_switch_defaults_off_and_accepts_true(self) -> None:
        with (
            patch.dict(os.environ, {"APP_ROLE": "worker"}, clear=True),
            patch("tme3bot.config.load_dotenv"),
        ):
            disabled = AppConfig.from_env()
        self.assertFalse(disabled.safelink_resolver_enabled)

        with (
            patch.dict(
                os.environ,
                {"APP_ROLE": "worker", "SAFELINK_RESOLVER_ENABLED": "true"},
                clear=True,
            ),
            patch("tme3bot.config.load_dotenv"),
        ):
            enabled = AppConfig.from_env()
        self.assertTrue(enabled.safelink_resolver_enabled)

    def test_gateway_mode_defaults_to_full_and_rejects_unknown_values(self) -> None:
        with (
            patch.dict(os.environ, {"APP_ROLE": "worker"}, clear=True),
            patch("tme3bot.config.load_dotenv"),
        ):
            default_config = AppConfig.from_env()

        self.assertEqual(default_config.gateway_mode, "full")

        with (
            patch.dict(
                os.environ,
                {"APP_ROLE": "worker", "GATEWAY_MODE": "minimal"},
                clear=True,
            ),
            patch("tme3bot.config.load_dotenv"),
        ):
            with self.assertRaisesRegex(ValueError, "GATEWAY_MODE"):
                AppConfig.from_env()

    def test_lite_local_stack_defaults_on_and_accepts_explicit_off(self) -> None:
        with (
            patch.dict(os.environ, {"APP_ROLE": "worker"}, clear=True),
            patch("tme3bot.config.load_dotenv"),
        ):
            default_config = AppConfig.from_env()
        self.assertTrue(default_config.gateway_lite_local_stack_enabled)

        with (
            patch.dict(
                os.environ,
                {
                    "APP_ROLE": "worker",
                    "GATEWAY_LITE_LOCAL_STACK": "off",
                },
                clear=True,
            ),
            patch("tme3bot.config.load_dotenv"),
        ):
            disabled_config = AppConfig.from_env()
        self.assertFalse(disabled_config.gateway_lite_local_stack_enabled)

    def test_telegram_login_role_requires_only_backend_client_credentials(self) -> None:
        values = {
            "APP_ROLE": "telegram-login",
            "BOT_TOKEN": "fake-token",
            "BACKEND_API_URL": "http://backend:8080",
            "FRONTEND_SERVICE_TOKEN": "fake-frontend-token",
        }
        with (
            patch.dict(os.environ, values, clear=True),
            patch("tme3bot.config.load_dotenv"),
        ):
            config = AppConfig.from_env()

        config.validate_runtime()
        self.assertEqual(config.app_role, "telegram-login")

    def test_legacy_tdl_user_environment_variables_are_ignored(self) -> None:
        with (
            patch.dict(
                os.environ,
                {
                    "APP_ROLE": "worker",
                    "TDL_EXPORT_USER": "legacy-export-user",
                    "TDL_DOWNLOAD_USER": "legacy-download-user",
                },
                clear=True,
            ),
            patch("tme3bot.config.load_dotenv"),
        ):
            config = AppConfig.from_env()

        self.assertFalse(hasattr(config, "tdl_export_user"))
        self.assertFalse(hasattr(config, "tdl_download_user"))
        self.assertEqual(config.tdl_export_home, Path("/data/user1"))
        self.assertEqual(config.tdl_download_home, Path("/data/root"))

    def test_database_paths_default_under_database_root_and_tts_artifacts_stay_in_data(self) -> None:
        with (
            patch.dict(os.environ, {"APP_ROLE": "worker"}, clear=True),
            patch("tme3bot.config.load_dotenv"),
        ):
            config = AppConfig.from_env()

        self.assertEqual(config.storage_db_file, Path("/database/gateway/storage.db"))
        self.assertEqual(config.tts_data_root, Path("/data/tts"))
        self.assertEqual(config.tdl_export_storage, Path("/database/tdl/default/export/.tdl"))

    def test_database_compaction_threshold_defaults_to_64_mib_and_is_configurable(self) -> None:
        with (
            patch.dict(os.environ, {"APP_ROLE": "worker"}, clear=True),
            patch("tme3bot.config.load_dotenv"),
        ):
            default_config = AppConfig.from_env()
        self.assertEqual(default_config.database_compaction_min_free_bytes, 64 * 1024 * 1024)

        with (
            patch.dict(
                os.environ,
                {"APP_ROLE": "worker", "DATABASE_COMPACTION_MIN_FREE_BYTES": "1048576"},
                clear=True,
            ),
            patch("tme3bot.config.load_dotenv"),
        ):
            configured = AppConfig.from_env()
        self.assertEqual(configured.database_compaction_min_free_bytes, 1024 * 1024)

    def test_tts_artifacts_can_use_data_root_while_databases_use_database_root(self) -> None:
        with (
            patch.dict(
                os.environ,
                {
                    "APP_ROLE": "worker",
                    "DATABASE_ROOT": "/database",
                    "TTS_DATA_ROOT": "/data/tts",
                },
                clear=True,
            ),
            patch("tme3bot.config.load_dotenv"),
        ):
            config = AppConfig.from_env()

        self.assertEqual(config.tts_data_root, Path("/data/tts"))
        self.assertEqual(config.storage_db_file, Path("/database/gateway/storage.db"))
        self.assertEqual(config.tdl_export_storage, Path("/database/tdl/default/export/.tdl"))

    def test_database_backed_config_paths_reject_data_and_workspace_roots(self) -> None:
        for key, value in (
            ("STORAGE_DB_FILE", "/data/storage.db"),
            ("STORAGE_DB_FILE", "/workspace/storage.db"),
            ("TDL_EXPORT_STORAGE", "/data/user1/.tdl"),
        ):
            with self.subTest(key=key, value=value):
                with (
                    patch.dict(
                        os.environ,
                        {"APP_ROLE": "worker", "DATABASE_ROOT": "/database", key: value},
                        clear=True,
                    ),
                    patch("tme3bot.config.load_dotenv"),
                ):
                    with self.assertRaisesRegex(ValueError, "DATABASE_ROOT"):
                        AppConfig.from_env()

    def test_default_profile_keeps_legacy_single_profile_paths(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            config = self.make_config(root)

            profile_config = build_profile_config(config, "default")

            self.assertEqual(profile_config.download_root, root / "download")
            self.assertEqual(profile_config.state_file, root / "state.json")
        self.assertEqual(
            profile_config.tdl_export_storage,
            root / "database/tdl/default/export/.tdl",
        )

    def test_named_profile_uses_shared_default_download_root(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            config = self.make_config(root)

            profile_config = build_profile_config(config, "Bot 01")

            self.assertEqual(
                profile_config.profile_root, str(root / "profiles" / "bot-01")
            )
            self.assertEqual(profile_config.download_root, root / "download")
            self.assertEqual(
                profile_config.state_file, root / "profiles" / "bot-01" / "state.json"
            )
            self.assertEqual(
                profile_config.tdl_download_storage,
                root / "database" / "tdl" / "bot-01" / "download" / ".tdl",
            )
            self.assertEqual(
                profile_config.tdl_export_storage,
                root / "database" / "tdl" / "bot-01" / "export" / ".tdl",
            )

    def test_named_profile_can_use_isolated_download_root(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            config = self.make_config(root)
            set_profile_download_mode(config, "Bot 01", DOWNLOAD_MODE_ISOLATED)

            profile_config = build_profile_config(config, "Bot 01")

            self.assertEqual(
                profile_config.download_root, root / "profiles" / "bot-01" / "download"
            )

    def test_normalize_profile_name(self) -> None:
        self.assertEqual(normalize_profile_name(" Bot 01!! "), "bot-01")

    def test_worker_route_is_persisted_per_profile(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            config = replace(
                self.make_config(root),
                worker_local_url="http://local:8080",
                worker_remote_url="http://remote:8080",
            )
            manager = ProfileManager(config)
            self.assertEqual(manager.worker_route("default"), "local")
            self.assertEqual(manager.set_worker_route("default", "remote"), "remote")
            reloaded = ProfileManager(config)
            self.assertEqual(reloaded.worker_route("default"), "remote")

    def test_saved_worker_route_migrates_with_identity_without_alias(self):
        from tme3bot.worker_registry import WorkerRegistry

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = self.make_config(root)
            registry = WorkerRegistry(root / "workers.json")
            registry.upsert(
                "worker3-api.example",
                "https://worker3-api.example",
                "worker-token",
            )
            workers = registry.list()
            workers["worker3-api.example"]["aliases"] = ["bot.worker3.example"]
            registry._write_locked(workers)
            manager = ProfileManager(config, worker_registry=registry)
            manager.set_worker_route("default", "worker3-api.example")
            self.assertEqual(
                manager.migrate_worker_identity(
                    "worker3-api.example",
                    "bot.worker3.example",
                    "https://worker3-api.example",
                ),
                "bot.worker3.example",
            )
            manager = ProfileManager(config, worker_registry=registry)
            self.assertEqual(manager.worker_route("default"), "bot.worker3.example")
            self.assertIsNone(registry.get("worker3-api.example"))
            self.assertEqual(registry.list()["bot.worker3.example"]["aliases"], [])
            self.assertEqual(
                json.loads(manager.worker_routes_path.read_text(encoding="utf-8")),
                {"profiles": {"default": "bot.worker3.example"}},
            )

    def test_worker_identity_migration_restores_routes_when_registry_rejects_target(self):
        from tme3bot.worker_registry import WorkerRegistry

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = self.make_config(root)
            registry = WorkerRegistry(root / "workers.json")
            registry.upsert("worker-one.example", "https://worker-one.example", "one")
            registry.upsert("worker-two.example", "https://worker-two.example", "two")
            manager = ProfileManager(config, worker_registry=registry)
            manager.set_worker_route("default", "worker-one.example")

            with self.assertRaises(ValueError):
                manager.migrate_worker_identity(
                    "worker-one.example", "worker-two.example"
                )

            self.assertEqual(manager.worker_route("default"), "worker-one.example")
            self.assertIsNotNone(registry.get("worker-one.example"))

    def test_http_state_store_uses_live_gateway_origin_and_application_user_agent(self):
        origins = ["https://gateway-old.example"]
        requests = []

        class Response:
            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def read(self):
                return b'{"sources":{}}'

        def urlopen(request, timeout):
            requests.append(
                (
                    request.full_url,
                    request.get_header("Authorization"),
                    request.get_header("User-agent"),
                    timeout,
                )
            )
            return Response()

        from unittest.mock import patch

        store = HttpStateStore(lambda: origins[0], "internal-token", "default")
        with patch("tme3bot.state.urllib.request.urlopen", side_effect=urlopen):
            self.assertEqual(store.list_sources(), [])
            origins[0] = "https://gateway-new.example"
            self.assertEqual(store.list_sources(), [])

        self.assertEqual(
            requests,
            [
                (
                    "https://gateway-old.example/internal/v1/profiles/default/state/sources",
                    "Bearer internal-token",
                    "tme3bot-worker-client/1",
                    30,
                ),
                (
                    "https://gateway-new.example/internal/v1/profiles/default/state/sources",
                    "Bearer internal-token",
                    "tme3bot-worker-client/1",
                    30,
                ),
            ],
        )

    def test_backend_profile_registry_is_authoritative_after_worker_profile_disappears(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            config = self.make_config(root)
            (root / "profiles" / "remote-only").mkdir(parents=True)
            (root / "profiles" / "remote-only" / "identity.json").write_text(
                '{"telegram_user_id": 123}', encoding="utf-8"
            )
            manager = ProfileManager(config)
            manager.profile_registry.bootstrap_from_identities(
                {item["name"]: item.get("telegram_user_id") for item in manager.local_profile_identities()}
            )

            self.assertEqual(manager.profile_for_user(123), "remote-only")
            self.assertIn("remote-only", manager.list_profiles())
            self.assertTrue((root / "profiles.json").exists())

    def test_worker_runtime_always_uses_backend_state_store(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            config = replace(
                self.make_config(root),
                app_role="worker",
                backend_api_url="http://backend:8080",
                backend_internal_token="internal",
            )
            with patch.object(HttpStateStore, "load"):
                runtime = build_profile_runtime("default", config)
            self.assertIsInstance(runtime.state_store, HttpStateStore)

    def test_profile_operation_locks_are_stable_and_shared_with_runtime(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            config = self.make_config(root)
            manager = ProfileManager(config)
            locks = manager.profile_operation_locks("default")
            runtime = manager.runtime("default")
            self.assertIs(runtime.export_operation_lock, locks[0])
            self.assertIs(runtime.download_operation_lock, locks[1])
            self.assertEqual(manager.profile_operation_locks("default"), locks)

    def test_backend_runtime_never_uses_its_own_backend_api_url_for_state(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            config = replace(self.make_config(root), backend_api_url="http://backend:8080")
            runtime = build_profile_runtime("default", config)
            self.assertIsInstance(runtime.state_store, StateStore)

    def test_metadata_state_access_does_not_construct_tdl_runtime(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            config = replace(self.make_config(root), app_role="backend")
            repository = SqliteSourceRepository(root / "backend.db")
            manager = ProfileManager(
                config,
                source_repository=repository,
                source_state_store_factory=SqliteProfileStateStore,
            )

            with patch(
                "tme3bot.profiles.build_profile_runtime",
                side_effect=AssertionError("metadata access built a TDL runtime"),
            ):
                legacy_store = manager.state_store("default")
                legacy_store.upsert_source("@archive", "label", 10)
                self.assertIsInstance(legacy_store, StateStore)
                self.assertEqual(legacy_store.get_source("archive").last_id, 10)

                repository.set_enabled(True)
                backend_store = manager.state_store("default")
                self.assertIsInstance(backend_store, SqliteProfileStateStore)
                backend_store.upsert_source("@archive", None, 11)
                self.assertEqual(backend_store.get_source("archive").last_id, 11)

            self.assertIsNot(legacy_store, backend_store)
            self.assertEqual(legacy_store.get_source("archive").last_id, 10)

    def test_export_and_download_use_distinct_tdl_sessions(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            runtime = build_profile_runtime("default", self.make_config(root))

            self.assertIsNot(runtime.export_tdl_client, runtime.download_tdl_client)
            self.assertNotEqual(
                runtime.export_tdl_client.storage_root,
                runtime.download_tdl_client.storage_root,
            )
            self.assertEqual(runtime.export_tdl_client.home, root / "user1")
            self.assertEqual(runtime.download_tdl_client.home, root / "root")
            self.assertEqual(runtime.export_tdl_client.namespace, "default")
            self.assertEqual(runtime.download_tdl_client.namespace, "default")

    def test_export_and_download_run_in_parallel_with_distinct_storage_and_home(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            runtime = build_profile_runtime("default", self.make_config(root))
            export_path = root / "exports" / "parallel.json"
            commands: dict[str, tuple[list[str], dict[str, str]]] = {}
            both_commands_started = threading.Barrier(2)
            commands_lock = threading.Lock()

            class ParallelRunner:
                def __init__(self, name: str) -> None:
                    self.name = name

                def run(self, command, *, env=None, **_kwargs):
                    with commands_lock:
                        commands[self.name] = (list(command), dict(env or {}))
                    both_commands_started.wait(timeout=5)
                    if self.name == "export":
                        output_path = Path(command[command.index("-o") + 1])
                        output_path.parent.mkdir(parents=True, exist_ok=True)
                        output_path.write_text('{"messages": []}', encoding="utf-8")
                    return subprocess.CompletedProcess(command, 0, "", "")

            runtime.export_tdl_client.runner = ParallelRunner("export")
            runtime.download_tdl_client.runner = ParallelRunner("download")

            with ThreadPoolExecutor(max_workers=2) as pool:
                export = pool.submit(
                    runtime.export_tdl_client.export_messages,
                    "@source",
                    1,
                    export_path,
                )
                download = pool.submit(
                    runtime.download_tdl_client.download,
                    export_path,
                    root / "downloads",
                )
                export.result(timeout=10)
                download.result(timeout=10)

            self.assertEqual(set(commands), {"export", "download"})
            export_command, export_env = commands["export"]
            download_command, download_env = commands["download"]
            self.assertEqual(export_command[0], "tdl")
            self.assertEqual(download_command[0], "tdl")
            self.assertNotIn("runuser", export_command)
            self.assertNotIn("runuser", download_command)
            self.assertEqual(
                export_command[export_command.index("--storage") + 1],
                f"type=bolt,path={root / 'database/tdl/default/export/.tdl/data'}",
            )
            self.assertEqual(
                download_command[download_command.index("--storage") + 1],
                f"type=bolt,path={root / 'database/tdl/default/download/.tdl/data'}",
            )
            self.assertEqual(export_env["HOME"], str(root / "user1"))
            self.assertEqual(download_env["HOME"], str(root / "root"))

    def test_tdl_session_diagnostic_reports_safe_reasons_for_each_profile(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            config = replace(self.make_config(root), app_role="worker")
            manager = ProfileManager(config)
            export_db = root / "database/tdl/default/export/.tdl/data/default"
            export_db.parent.mkdir(parents=True)
            export_db.write_bytes(b"export bolt")
            ready_db = root / "database/tdl/default/upload/.tdl/data/default"
            ready_db.parent.mkdir(parents=True)
            ready_db.write_bytes(b"bolt")
            archive_db = (
                root / "database/tdl/archive/upload/.tdl/data/default"
            )
            archive_db.parent.mkdir(parents=True)
            archive_db.write_bytes(b"archive bolt")
            (root / "profiles/archive").mkdir(parents=True)
            empty_db = root / "database/tdl/empty/upload/.tdl/data"
            empty_db.mkdir(parents=True)
            (empty_db / "default").write_bytes(b"")
            (root / "profiles/empty").mkdir(parents=True)

            ready = manager.tdl_session_diagnostic("default", "storage")
            missing = manager.tdl_session_diagnostic("missing", "storage")
            empty = manager.tdl_session_diagnostic("empty", "storage")

            self.assertEqual(ready, {
                "profile": "default", "purpose": "storage", "available": True, "error_code": None,
            })
            self.assertEqual(missing["error_code"], "TDL_SESSION_DIRECTORY_MISSING")
            self.assertEqual(empty["error_code"], "TDL_SESSION_DATABASE_EMPTY")
            self.assertNotIn(str(root), str([ready, missing, empty]))
            self.assertEqual(
                manager.profiles_with_tdl_session("storage"), ["archive", "default"]
            )
            self.assertTrue(manager.tdl_session_available("default", "export"))

    def test_profile_runtime_has_an_independent_upload_client_and_lock(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            config = replace(self.make_config(root), app_role="worker")
            locks = (threading.RLock(), threading.RLock())
            upload_lock = threading.RLock()

            runtime = build_profile_runtime(
                "default",
                config,
                state_store=StateStore(config.state_file, config.legacy_max_json),
                operation_locks=locks,
                upload_operation_lock=upload_lock,
            )

            self.assertEqual(
                runtime.upload_tdl_client.storage_root,
                root / "database/tdl/default/upload/.tdl",
            )
            self.assertEqual(runtime.upload_tdl_client.home, root / "upload")
            self.assertIs(runtime.upload_operation_lock, upload_lock)
            self.assertIsNot(runtime.upload_tdl_client, runtime.export_tdl_client)
            self.assertIs(runtime.export_operation_lock, locks[0])

    def test_upload_tdl_client_uses_its_own_stall_timeout(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            config = replace(self.make_config(root), app_role="worker")

            runtime = build_profile_runtime(
                "default",
                config,
                state_store=StateStore(config.state_file, config.legacy_max_json),
            )

            self.assertEqual(runtime.export_tdl_client.stall_timeout_seconds, 300)
            self.assertEqual(runtime.upload_tdl_client.stall_timeout_seconds, 1800)
            self.assertEqual(
                runtime.upload_tdl_client.upload_progress_stall_timeout_seconds, 60
            )

    def test_upload_stall_timeout_is_configurable_independently(self) -> None:
        with (
            patch.dict(os.environ, {"APP_ROLE": "worker"}, clear=True),
            patch("tme3bot.config.load_dotenv"),
        ):
            default_config = AppConfig.from_env()

        with (
            patch.dict(
                os.environ,
                {
                    "APP_ROLE": "worker",
                    "TDL_EXPORT_STALL_TIMEOUT_SECONDS": "300",
                    "TDL_UPLOAD_STALL_TIMEOUT_SECONDS": "2400",
                    "TDL_UPLOAD_PROGRESS_STALL_TIMEOUT_SECONDS": "75",
                },
                clear=True,
            ),
            patch("tme3bot.config.load_dotenv"),
        ):
            config = AppConfig.from_env()

        self.assertEqual(default_config.tdl_upload_stall_timeout_seconds, 1800)
        self.assertEqual(
            default_config.tdl_upload_progress_stall_timeout_seconds, 60
        )
        self.assertEqual(config.tdl_export_stall_timeout_seconds, 300)
        self.assertEqual(config.tdl_upload_stall_timeout_seconds, 2400)
        self.assertEqual(config.tdl_upload_progress_stall_timeout_seconds, 75)

        with (
            patch.dict(
                os.environ,
                {
                    "APP_ROLE": "worker",
                    "TDL_UPLOAD_PROGRESS_STALL_TIMEOUT_SECONDS": "0",
                },
                clear=True,
            ),
            patch("tme3bot.config.load_dotenv"),
        ):
            disabled_config = AppConfig.from_env()
        self.assertEqual(
            disabled_config.tdl_upload_progress_stall_timeout_seconds, 0
        )

    def test_profile_registry_rejects_one_telegram_identity_on_two_profiles(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            registry = ProfileRegistry(Path(temp_dir) / "profiles.json", "default")
            registry.register("one", 99)
            with self.assertRaises(ValueError):
                registry.register("two", 99)

    def test_profile_registry_persists_local_deletion_admission_and_rechecks_identity(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "profiles.json"
            registry = ProfileRegistry(path, "default")
            registry.register("archive", 99)

            self.assertTrue(registry.begin_local_deletion("archive", "remote-1", "a" * 64))
            self.assertFalse(registry.begin_local_deletion("archive", "remote-1", "b" * 64))
            self.assertTrue(registry.local_deletion_active("archive", "remote-1"))

            reopened = ProfileRegistry(path, "default")
            self.assertTrue(reopened.local_deletion_active("archive", "remote-1"))
            self.assertFalse(reopened.finish_local_deletion("archive", "remote-1", "b" * 64))
            self.assertTrue(reopened.finish_local_deletion("archive", "remote-1", "a" * 64))
            reopened.mark_identity_cleanup_pending("archive", "remote-1")

            after_restart = ProfileRegistry(path, "default")
            self.assertEqual(after_restart.pending_identity_cleanups()[0]["profile"], "archive")
            self.assertEqual(after_restart.pending_identity_cleanups()[0]["deleted_worker"], "remote-1")
            self.assertEqual(after_restart.profile_for_user(99), "archive")
            self.assertTrue(after_restart.remove_identity("archive"))
            self.assertIsNone(after_restart.profile_for_user(99))
            self.assertIn("archive", after_restart.names())
            self.assertEqual(after_restart.pending_identity_cleanups(), [])

    def test_app_config_uses_container_profile_root_not_compose_host_path(self) -> None:
        with patch.dict(
            "os.environ",
            {
                "BOT_TOKEN": "token",
                "PROFILE_ROOT": "/host/bot01",
            },
            clear=False,
        ):
            with patch.dict("os.environ", {"PROFILE_DATA_ROOT": ""}, clear=False):
                config = AppConfig.from_env()

        self.assertEqual(config.profile_root, "/data")

    def test_app_config_accepts_custom_gateway_and_worker_ports(self) -> None:
        with patch.dict(
            "os.environ",
            {"BOT_TOKEN": "token", "GATEWAY_PORT": "9443", "WORKER_PORT": "9123"},
            clear=False,
        ):
            config = AppConfig.from_env()

        self.assertEqual(config.gateway_port, 9443)
        self.assertEqual(config.worker_port, 9123)

    def test_app_config_parses_multiple_named_worker_endpoints(self) -> None:
        with patch.dict(
            "os.environ",
            {
                "APP_ROLE": "backend",
                "BOT_TOKEN": "token",
                "WORKER_ENDPOINTS": "local=http://worker-local:8080,remote-1=https://one.example,remote-2=https://two.example",
                "WORKER_API_TOKENS": "remote-1=one-token,remote-2=two-token",
                "WORKER_ROUTES": "irang=remote-2",
            },
            clear=False,
        ):
            config = AppConfig.from_env()

        self.assertEqual(config.worker_endpoints["remote-2"], "https://two.example")
        self.assertEqual(config.worker_api_tokens["remote-1"], "one-token")
        self.assertEqual(config.worker_routes["irang"], "remote-2")

    def test_runtime_role_validation_fails_fast_for_missing_trust_tokens(self):
        config = replace(
            self.make_config(Path("/tmp/tme3bot-test")),
            app_role="worker",
            backend_api_url="",
            backend_internal_token="",
            worker_api_token="",
        )
        with self.assertRaises(ValueError) as raised:
            config.validate_runtime()
        self.assertIn("BACKEND_API_URL", str(raised.exception))
        self.assertIn("WORKER_API_TOKEN", str(raised.exception))


if __name__ == "__main__":
    unittest.main()
