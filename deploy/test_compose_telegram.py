"""Offline checks for the optional patched Telegram bridge overlay."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import unittest


ROOT = Path(__file__).resolve().parent.parent
FILES = ["-f", "deploy/compose.yaml", "-f", "deploy/compose.telegram.yaml"]
DOCKER = shutil.which("docker") or "docker"
NETWORK = "matrix-relay-hub-offline-test"
DATA_DIR = "/tmp/matrix-relay-hub-offline-test/telegram"
IMAGE = "matrix-relay-hub/telegram-bridge:offline-test"
DOCKERFILE = ROOT / "deploy/telegram/Dockerfile"
PATCH = ROOT / "deploy/telegram/animated-stickers.patch"


def compose_env():
    return {
        "PATH": os.defpath,
        "HOME": "/nonexistent",
        "DOCKER_CONFIG": "/nonexistent",
        "COMPOSE_DISABLE_ENV_FILE": "1",
        "MATRIX_NETWORK": NETWORK,
        "TELEGRAM_DATA_DIR": DATA_DIR,
    }


def compose(*args, env=None):
    return subprocess.run(
        [DOCKER, "compose", *FILES, *args],
        cwd=ROOT,
        env=env or compose_env(),
        text=True,
        capture_output=True,
        check=False,
    )


class TelegramOverlayTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            result = subprocess.run(
                [DOCKER, "compose", "version"],
                cwd=ROOT,
                env=compose_env(),
                text=True,
                capture_output=True,
                check=False,
            )
        except FileNotFoundError:
            raise unittest.SkipTest("docker compose is unavailable") from None
        if result.returncode:
            raise unittest.SkipTest("docker compose is unavailable")

    def config(self, env=None):
        result = compose("--profile", "telegram", "config", "--format", "json", env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def test_overlay_builds_the_patched_image(self):
        config = self.config()
        self.assertEqual(set(config["services"]), {"telegram"})
        service = config["services"]["telegram"]
        self.assertEqual(service["image"], "matrix-relay-hub/telegram-bridge:local")
        self.assertEqual(Path(service["build"]["context"]).resolve(), ROOT)
        self.assertEqual(service["build"]["dockerfile"], "deploy/telegram/Dockerfile")
        self.assertEqual(service["networks"]["matrix"]["aliases"], ["matrix-relay-telegram"])
        self.assertNotIn("ports", service)
        self.assertEqual(len(service["volumes"]), 1)
        volume = service["volumes"][0]
        self.assertEqual(volume["source"], DATA_DIR)
        self.assertEqual(volume["target"], "/data")
        self.assertIs(volume["bind"]["create_host_path"], False)

    def test_custom_image_name(self):
        env = dict(compose_env(), TELEGRAM_BRIDGE_IMAGE=IMAGE)
        self.assertEqual(self.config(env=env)["services"]["telegram"]["image"], IMAGE)

    def test_patched_build_matches_the_pinned_upstream_image(self):
        base = (ROOT / "deploy/compose.yaml").read_text()
        dockerfile = DOCKERFILE.read_text()
        pinned = next(
            line.split("image:", 1)[1].split("#", 1)[0].strip()
            for line in base.splitlines()
            if "dock.mau.dev/mautrix/telegram@" in line
        )
        self.assertIn(f"FROM {pinned}\n", dockerfile)
        commit = next(
            line.split("=", 1)[1] for line in dockerfile.splitlines() if line.startswith("ARG MAUTRIX_TELEGRAM_COMMIT=")
        )
        self.assertEqual(len(commit), 40)

    def test_patch_adds_animated_media_handling(self):
        patch = PATCH.read_text()
        for needle in (
            "+++ b/pkg/connector/animated_media.go",
            "+++ b/pkg/connector/animated_media_test.go",
            "image/apng",
            "application/json",
            "prepareAnimatedMedia",
        ):
            self.assertIn(needle, patch)


if __name__ == "__main__":
    unittest.main()
