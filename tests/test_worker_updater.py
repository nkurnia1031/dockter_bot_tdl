import json
import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path


UPDATER_SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "deploy"
    / "worker-updater"
    / "tme3bot-worker-updater.sh"
)


class TestWorkerUpdaterImageCleanup(unittest.TestCase):
    def test_upgrade_prunes_only_unused_tme3bot_images_and_dangling(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            profile_root = root / "profile"
            compose_dir = root / "compose"
            bin_dir = root / "bin"
            profile_root.mkdir()
            compose_dir.mkdir()
            bin_dir.mkdir()

            (compose_dir / ".env").write_text("IMAGE_TAG=aaaaaaaaaaaa\n", encoding="utf-8")
            (compose_dir / "docker-compose.yml").write_text("services: {}\n", encoding="utf-8")

            target_tag = "123456789abc"
            req_file = profile_root / ".worker-upgrade-request.json"
            req_file.write_text(json.dumps({"target_tag": target_tag}), encoding="utf-8")

            config_file = root / "updater.env"
            config_file.write_text(
                "\n".join(
                    [
                        f"PROFILE_ROOT={profile_root}",
                        f"COMPOSE_DIR={compose_dir}",
                        "COMPOSE_PROJECT=tme3bot-worker",
                        f"COMPOSE_FILE={compose_dir / 'docker-compose.yml'}",
                        "WORKER_IMAGE_NAME=ghcr.io/nkurnia1031/tme3bot-worker",
                    ]
                )
                + "\n",
                encoding="utf-8",
            )

            log_file = root / "docker.log"
            stub_docker = bin_dir / "docker"
            stub_docker.write_text(
                f"""#!/usr/bin/env bash
set -euo pipefail
echo "$*" >> "{log_file}"
cmd="${{1:-}}"
case "$cmd" in
  compose)
    exit 0
    ;;
  ps)
    echo "cid-running-worker"
    echo "cid-running-unrelated"
    ;;
  inspect)
    echo "sha256:active-worker-img"
    echo "sha256:active-other-img"
    ;;
  images)
    # Return active worker image, two stale tme3bot images, and a <none> tag
    echo "ghcr.io/nkurnia1031/tme3bot-worker:{target_tag} sha256:active-worker-img"
    echo "ghcr.io/nkurnia1031/tme3bot-worker:old000000001 sha256:stale-worker-1"
    echo "ghcr.io/nkurnia1031/tme3bot-gateway:old000000002 sha256:stale-gateway-1"
    echo "ghcr.io/nkurnia1031/tme3bot-worker:<none> sha256:dangling-id"
    ;;
  rmi)
    exit 0
    ;;
  image)
    exit 0
    ;;
esac
""",
                encoding="utf-8",
            )
            stub_docker.chmod(stub_docker.stat().st_mode | stat.S_IXUSR)

            env = os.environ.copy()
            env["PATH"] = f"{bin_dir}:{env.get('PATH', '')}"
            env["TME3BOT_UPDATER_CONFIG"] = str(config_file)

            proc = subprocess.run(
                ["bash", str(UPDATER_SCRIPT)],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, msg=proc.stderr)
            self.assertFalse(req_file.exists())

            status = json.loads(
                (profile_root / ".worker-upgrade-status.json").read_text(encoding="utf-8")
            )
            self.assertEqual(status["status"], "succeeded")
            self.assertEqual(status["target_tag"], target_tag)

            calls = log_file.read_text(encoding="utf-8").splitlines()
            self.assertIn("rmi ghcr.io/nkurnia1031/tme3bot-worker:old000000001", calls)
            self.assertIn("rmi ghcr.io/nkurnia1031/tme3bot-gateway:old000000002", calls)
            self.assertNotIn(f"rmi ghcr.io/nkurnia1031/tme3bot-worker:{target_tag}", calls)
            self.assertNotIn("rmi ghcr.io/nkurnia1031/tme3bot-worker:<none>", calls)
            self.assertIn("image prune -f", calls)


if __name__ == "__main__":
    unittest.main()
