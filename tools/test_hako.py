from __future__ import annotations

import importlib.util
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


MODULE_PATH = Path(__file__).with_name("hako.py")
SPEC = importlib.util.spec_from_file_location("hako_bridge_tool", MODULE_PATH)
assert SPEC is not None and SPEC.loader is not None
HAKO = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = HAKO
SPEC.loader.exec_module(HAKO)


class FoundationInstallTests(unittest.TestCase):
    def test_dependency_receipt_reads_contract_fields(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            prefix = Path(temp_dir)
            receipt = (
                prefix
                / "share"
                / "hakoniwa"
                / "receipts"
                / "hakoniwa-pdu-endpoint.yaml"
            )
            receipt.parent.mkdir(parents=True)
            receipt.write_text(
                """schema_version: 1
component:
  id: hakoniwa-pdu-endpoint
  version: 1.0.0
  source_revision: "def456"
build_limits:
  asset_num: 16
artifacts:
  - path: "lib/libhakoniwa_pdu_endpoint.so"
    kind: library
""",
                encoding="utf-8",
            )

            dependency = HAKO._read_dependency_receipt(
                prefix,
                "hakoniwa-pdu-endpoint",
            )

            self.assertEqual(dependency["version"], "1.0.0")
            self.assertEqual(dependency["source_revision"], "def456")
            self.assertEqual(dependency["build_limits"]["asset_num"], 16)

    def test_bridge_artifacts_include_runtime_and_package_surfaces(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            prefix = Path(temp_dir)
            cmake_dir = prefix / "lib" / "cmake" / "hakoniwa_pdu_bridge"
            cmake_dir.mkdir(parents=True)
            config_dir = (
                prefix
                / "share"
                / "hakoniwa-pdu-bridge"
                / "config"
                / "web_bridge_fleets"
            )
            config_dir.mkdir(parents=True)
            (prefix / "bin").mkdir()
            (prefix / "bin" / "hakoniwa-pdu-web-bridge").write_text(
                "",
                encoding="utf-8",
            )

            artifacts = HAKO._bridge_artifacts(prefix)

            self.assertIn(
                (Path("bin/hakoniwa-pdu-web-bridge"), "executable"),
                artifacts,
            )
            self.assertIn(
                (Path("lib/cmake/hakoniwa_pdu_bridge"), "cmake-package"),
                artifacts,
            )


class ZigToolchainTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.prefix = self.root / "install"
        for name in (
            "include/hakoniwa/pdu/endpoint.hpp",
            "include/hakoniwa/hako_asset.h",
            "bin/hakoniwa_pdu_endpoint.dll",
            HAKO.ZIG_TOOLCHAIN,
            "../boost/boost/asio.hpp",
        ):
            path = self.prefix / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch()
        self.toolchain = self.prefix / HAKO.ZIG_TOOLCHAIN
        self.boost = self.root / "boost"

    def context(self, platform_name="windows"):
        manifest = self.root / "build.yaml"
        manifest.write_text(
            "version: 1\n"
            "build:\n  toolchain: zig\n"
            "components:\n  hakoniwa_app: true\n"
            f"paths:\n  pdu_endpoint_root: '{self.prefix}'\n"
            f"  hakoniwa_core_root: '{self.prefix}'\n"
            f"  boost_include_dir: '{self.boost}'\n",
            encoding="utf-8",
        )
        with patch.object(HAKO, "_host_platform", return_value=(platform_name, "x64")):
            return HAKO.create_context(manifest, self.root)

    def test_invalid_selection_is_rejected(self):
        for value in ("clang", True, 1):
            with self.subTest(value=value), self.assertRaisesRegex(
                HAKO.ConfigError, "auto or zig"
            ):
                HAKO.resolve_config({"version": 1, "build": {"toolchain": value}})
        with self.assertRaisesRegex(HAKO.ConfigError, "boost_include_dir"):
            HAKO.resolve_config({"version": 1, "build": {"toolchain": "zig"}})
        with self.assertRaisesRegex(HAKO.ConfigError, "for Windows"):
            self.context("linux")

    def test_cmake_uses_zig_instead_of_visual_studio(self):
        vcpkg = self.root / "vcpkg/scripts/buildsystems/vcpkg.cmake"
        vcpkg.parent.mkdir(parents=True)
        vcpkg.touch()
        with patch.dict(HAKO.os.environ, {"VCPKG_ROOT": str(self.root / "vcpkg")}):
            args = self.context().cmake_args
        self.assertEqual(args[args.index("-G") + 1], "Ninja")
        self.assertIn(f"-DCMAKE_TOOLCHAIN_FILE={self.toolchain.as_posix()}", args)
        self.assertIn(f"-DHAKO_BOOST_INCLUDE_DIR={self.boost.as_posix()}", args)
        self.assertFalse(any("VCPKG" in item or "vcpkg" in item for item in args))

    def test_doctor_names_what_is_missing(self):
        with patch.object(HAKO.shutil, "which", side_effect=lambda tool: tool):
            self.assertEqual(HAKO.doctor(self.context()), ([], []))
        self.toolchain.unlink()
        (self.boost / "boost/asio.hpp").unlink()
        with patch.object(
            HAKO.shutil, "which", side_effect=lambda tool: None if tool == "ninja" else tool
        ):
            errors, warnings = HAKO.doctor(self.context())
        for text in ("ninja", "zig-windows.cmake", "boost/asio.hpp"):
            self.assertIn(text, "\n".join(errors))
        self.assertEqual(len(errors), 3)
        self.assertEqual(warnings, [])

    def test_tests_find_the_dlls_of_the_prefix(self):
        path = self.context().test_env["PATH"].split(HAKO.os.pathsep)
        self.assertEqual(path[0], str(self.prefix / "bin"))

    def test_receipt_records_zig(self):
        ctx = self.context()
        HAKO.write_resolved(ctx)
        (self.prefix / "lib/cmake/hakoniwa_pdu_bridge").mkdir(parents=True)
        with patch.object(HAKO, "_command_output", return_value="revision"):
            text = HAKO.write_receipt(ctx, self.prefix).read_text(encoding="utf-8")
        self.assertIn('  toolchain: "zig"\n', text)


class StateDirectoryTests(unittest.TestCase):
    def context(self, root, state=None):
        manifest = root / "hakoniwa-build.yaml"
        manifest.write_text("version: 1\n", encoding="utf-8")
        return HAKO.create_context(manifest, root, state)

    def write(self, ctx):
        return HAKO.write_resolved(ctx)

    def receipt(self, ctx, root):
        from unittest.mock import patch
        install = root / "install"
        (install / "lib/cmake/hakoniwa_pdu_bridge").mkdir(parents=True, exist_ok=True)
        ctx.endpoint_root = None
        ctx.core_root = None
        with patch.object(HAKO, "_command_output", return_value="test-revision"):
            receipt = HAKO.write_receipt(ctx, install)
        return receipt.parent / "resolved" / "hakoniwa-pdu-bridge-core.yaml"

    def test_default_state_remains_repository_local(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            ctx = self.context(root)
            self.assertEqual(self.write(ctx), root / ".hako/resolved-build.yaml")

    def test_two_states_and_receipts_do_not_use_legacy_state(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            legacy = root / ".hako/resolved-build.yaml"
            legacy.parent.mkdir()
            legacy.write_text("legacy sentinel", encoding="utf-8")
            contexts = [self.context(root, root / name) for name in ("state-a", "state-b")]
            contexts[0].build_dir = root / "build-a"
            contexts[1].build_dir = root / "build-b"
            first = self.write(contexts[0])
            before = first.read_bytes()
            second = self.write(contexts[1])
            self.assertEqual(first.read_bytes(), before)
            self.assertNotEqual(first.read_bytes(), second.read_bytes())
            for ctx in (contexts[0], contexts[1], contexts[0]):
                self.assertEqual(self.receipt(ctx, root).read_bytes(),
                                 (ctx.hako_state_dir / "resolved-build.yaml").read_bytes())
            self.assertEqual(legacy.read_text(), "legacy sentinel")

    def test_relative_state_is_resolved_from_invocation_directory(self):
        import os
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            repo = root / "repo"
            repo.mkdir()
            previous = Path.cwd()
            try:
                os.chdir(root)
                ctx = self.context(repo, Path("relative-state"))
            finally:
                os.chdir(previous)
            self.assertEqual(ctx.hako_state_dir, root / "relative-state")
            self.assertEqual(self.write(ctx), root / "relative-state/resolved-build.yaml")


if __name__ == "__main__":
    unittest.main()
