#!/usr/bin/env python3

import subprocess
import unittest
from pathlib import Path


ROOT = Path(__file__).parents[1]
MAKEFILE = ROOT / "Makefile"
BUILDER_CONFIG = ROOT / "electron-builder.yml"
GITHUB_RELEASE = ROOT / "scripts" / "github-release.sh"


class ElectronReleaseMakeTargetTests(unittest.TestCase):
    def test_release_target_runs_existing_packaging_script(self):
        result = subprocess.run(
            ["make", "-n", "electron-release"],
            cwd=ROOT,
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("cd frontend && pnpm electron:package", result.stdout)
        self.assertNotIn("--linux", result.stdout)
        self.assertNotIn("--mac", result.stdout)
        self.assertNotIn("--win", result.stdout)

    def test_release_target_is_phony_and_legacy_alias_is_preserved(self):
        makefile = MAKEFILE.read_text()
        self.assertIn("electron-release", makefile.splitlines()[0])
        self.assertIn("electron-package: electron-release", makefile)

    def test_builder_config_declares_host_platform_outputs(self):
        config = BUILDER_CONFIG.read_text()
        self.assertIn("directories:\n  output: release", config)
        self.assertIn("mac:\n", config)
        self.assertIn("win:\n", config)
        self.assertIn("linux:\n", config)

    def test_builder_config_pins_toolsets_that_run_without_rosetta(self):
        # The default (legacy) toolsets ship Intel-only macOS binaries.
        config = BUILDER_CONFIG.read_text()
        self.assertRegex(config, r'(?m)^toolsets:\n(  .*\n)*  appimage: "1\.')
        self.assertRegex(config, r'(?m)^toolsets:\n(  .*\n)*  nsis: "1\.')

    def test_github_release_does_not_sign_with_a_local_certificate(self):
        script = GITHUB_RELEASE.read_text()
        self.assertIn("export CSC_IDENTITY_AUTO_DISCOVERY=false", script)
        self.assertLess(
            script.index("export CSC_IDENTITY_AUTO_DISCOVERY=false"),
            script.index('"${builder[@]}" --mac'),
        )


if __name__ == "__main__":
    unittest.main()
