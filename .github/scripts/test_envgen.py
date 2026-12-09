"""Unit tests for envgen.py (run: python -m unittest test_envgen)."""
import unittest

from envgen import _filtered, build_constraints, build_pyproject, dbconnect_pin, req


class FilterTest(unittest.TestCase):
    def test_keeps_local_version_packages(self):
        # A PEP 440 local version segment (+cu129 / +cpu / +db1) is NOT a reason to
        # drop: the base release is on PyPI, so the pin is kept and the segment is
        # stripped later by req(). Only GPU-only and system packages are dropped.
        pkgs = {"torch": "2.9.0+cu129", "flask": "1.1.2+db1", "numpy": "2.1.3"}
        self.assertEqual(_filtered(pkgs), pkgs)

    def test_drops_gpu_only_by_name(self):
        # Every nvidia-* distribution is a CUDA runtime component; triton /
        # flash-attn / deepspeed are GPU-only as well. _filtered receives keys already
        # PEP 503-normalized by parse_requirements/norm, so it compares lowercased.
        pkgs = {
            "nvidia-cublas-cu12": "12.6.4.1",
            "nvidia-cudnn-cu12": "9.5.1.17",
            "triton": "3.3.0",
            "flash-attn": "2.7.4.post1",
            "deepspeed": "0.16.5",
            "horovod": "0.28.1",
            "pynvml": "11.5.0",
            "cuda-toolkit": "13.0.2",
            "cuda-bindings": "13.2.0",
            "numpy": "2.1.3",
        }
        self.assertEqual(_filtered(pkgs), {"numpy": "2.1.3"})

    def test_drops_system_packages(self):
        # Ubuntu system packages carried in the image but not pip-installable. They
        # must be dropped by name so stripping local segments does not resurrect them.
        pkgs = {"python-apt": "2.7.7+ubuntu5.2", "distro-info": "1.7+build1", "numpy": "2.1.3"}
        self.assertEqual(_filtered(pkgs), {"numpy": "2.1.3"})

    def test_keeps_installable_pins(self):
        pkgs = {"ray": "2.37.0", "databricks-sdk": "0.67.0", "numpy": "2.1.3", "pyarrow": "21.0.0"}
        self.assertEqual(_filtered(pkgs), pkgs)


class EnvScopedDropTest(unittest.TestCase):
    def test_pandas_dropped_on_py312_1_5_runtimes(self):
        # DBR 16.1, 16.4 + serverless-v3 are the only Python-3.12 runtimes still on
        # pandas 1.5.x, which has no cp312 wheel — dropped for just these envs. DBR 16.4
        # ships both Scala images off one page (same Python packages), so the scala2.13
        # variants carry the identical pandas problem and are dropped the same way. DBR
        # 16.1 is an EoS line published from the telemetry allowlist and is Python 3.12 on
        # pandas 1.5.3 too, so it needs the same drop.
        pkgs = {"pandas": "1.5.3", "numpy": "2.1.3"}
        for env in (
            "16.1.x-scala2.12",
            "16.4.x-scala2.12",
            "16.4.x-cpu-ml-scala2.12",
            "16.4.x-gpu-ml-scala2.12",
            "16.4.x-scala2.13",
            "16.4.x-cpu-ml-scala2.13",
            "16.4.x-gpu-ml-scala2.13",
            "serverless-v3",
        ):
            self.assertEqual(_filtered(pkgs, env), {"numpy": "2.1.3"}, env)

    def test_pandas_kept_elsewhere(self):
        # Other runtimes keep pandas: pre-3.12 envs have wheels for 1.5.x, and
        # 17.3+/serverless-v4+ already ship pandas 2.x. No env_name = no scoped drop.
        pkgs = {"pandas": "1.5.3", "numpy": "2.1.3"}
        for env in ("15.4.x-scala2.12", "17.3.x-scala2.13", "serverless-v4", None):
            self.assertEqual(_filtered(pkgs, env), pkgs, env)

    def test_pandas_kept_if_repinned_to_cp312_version(self):
        # The drop is version-gated so it self-expires: if a maintenance update ever
        # re-pins pandas to a cp312-wheel release (2.x) on these envs, the pin is kept,
        # not silently dropped.
        pkgs = {"pandas": "2.2.3", "numpy": "2.1.3"}
        self.assertEqual(_filtered(pkgs, "16.4.x-scala2.12"), pkgs)


class ReqTest(unittest.TestCase):
    def test_strips_local_version_segment(self):
        # ~= is invalid with a local segment (PEP 440), and the segment names a build
        # that only exists off-index; strip it so the base release is pinned instead.
        self.assertEqual(req("torch", "2.9.0+cu129"), "torch~=2.9.0")
        self.assertEqual(req("torch", "2.7.0+cpu"), "torch~=2.7.0")
        self.assertEqual(req("flask", "1.1.2+db1"), "flask~=1.1.2")

    def test_compatible_release_default(self):
        self.assertEqual(req("numpy", "2.1.3"), "numpy~=2.1.3")

    def test_databricks_sdk_widened_to_major_minor(self):
        self.assertEqual(req("databricks-sdk", "0.67.0"), "databricks-sdk~=0.67")

    def test_grpc_family_widened_to_major_minor(self):
        # grpcio / grpcio-status move with databricks-connect (installed from the dev
        # group), which can require a version outside the runtime's patch line — so
        # widen them to MAJOR.MINOR like databricks-sdk, keeping the runtime as floor.
        # (grpcio below its security floor is covered by SecurityFloorTest.)
        self.assertEqual(req("grpcio", "1.85.0"), "grpcio~=1.85")
        self.assertEqual(req("grpcio-status", "1.48.1"), "grpcio-status~=1.48")
        self.assertEqual(req("grpcio-status", "1.67.0"), "grpcio-status~=1.67")


class SecurityFloorTest(unittest.TestCase):
    def test_grpcio_below_floor_raised(self):
        # Every runtime listing grpcio below 1.84.1 gets the floor, with the <2 bound
        # that ~= would give.
        for v in ("1.48.2", "1.60.0", "1.67.0", "1.76.0", "1.84.0", "1.84.0+db1"):
            self.assertEqual(req("grpcio", v), "grpcio>=1.84.1,<2", v)

    def test_grpcio_at_or_above_floor_unchanged(self):
        self.assertEqual(req("grpcio", "1.84.1"), "grpcio~=1.84")
        self.assertEqual(req("grpcio", "1.85.0"), "grpcio~=1.85")

    def test_grpcio_status_not_floored(self):
        # grpcio-status has no floor. Raising it would pull a newer protobuf than the
        # runtime pins, and grpcio-status 1.x already accepts a newer grpcio.
        self.assertEqual(req("grpcio-status", "1.60.0"), "grpcio-status~=1.60")

    def test_typing_extensions_raised_for_grpcio(self):
        # grpcio 1.84.1 requires typing-extensions~=4.12, so older runtime pins would
        # make the floored grpcio unresolvable.
        self.assertEqual(req("typing-extensions", "4.4.0"), "typing-extensions>=4.12,<5")
        self.assertEqual(req("typing-extensions", "4.11.0"), "typing-extensions>=4.12,<5")
        self.assertEqual(req("typing-extensions", "4.12.2"), "typing-extensions~=4.12.2")

    def test_certifi_below_floor_raised(self):
        # certifi releases before 2026.10.23 still bundle emSign roots that the eMudhra
        # CA compromise made untrusted, so every runtime's certifi pin is raised.
        for v in ("2021.10.8", "2025.4.26", "2026.10.19"):
            self.assertEqual(req("certifi", v), "certifi>=2026.10.23", v)

    def test_certifi_at_or_above_floor_has_no_upper_bound(self):
        # The runtime's version stays the minimum. ~= would cap it at the runtime's
        # month (~=2026.11.20 -> <2026.12) and shut out later CA bundle updates.
        self.assertEqual(req("certifi", "2026.10.23"), "certifi>=2026.10.23")
        self.assertEqual(req("certifi", "2026.11.20"), "certifi>=2026.11.20")

    def test_floor_reaches_both_artifacts(self):
        pkgs = {"grpcio": "1.67.0", "grpcio-status": "1.67.0"}
        for out in (build_pyproject(pkgs, "serverless-v4", "3.12.3"),
                    build_constraints(pkgs, "serverless-v4")):
            self.assertIn("grpcio>=1.84.1,<2", out)
            self.assertIn("grpcio-status~=1.67", out)
            self.assertNotIn("grpcio~=", out)


class BuildArtifactsTest(unittest.TestCase):
    # torchmetrics is a real ML package that must survive; it also guards against a
    # bare-substring assertion mistaking "torch~=..." for "torchmetrics".
    pkgs = {
        "numpy": "2.1.3",
        "torch": "2.9.0+cu129",
        "torchmetrics": "1.6.0",
        "nvidia-cublas-cu12": "12.6.4.1",
        "triton": "3.3.0",
        "python-apt": "2.7.7+ubuntu5.2",
        "pyarrow": "21.0.0",
    }

    def _check(self, out):
        # +local stripped and pinned; ordinary pins kept.
        self.assertIn("torch~=2.9.0", out)
        self.assertIn("torchmetrics~=1.6.0", out)
        self.assertIn("numpy~=2.1.3", out)
        self.assertIn("pyarrow~=21.0.0", out)
        self.assertNotIn("+cu129", out)
        # Dropped by name — assert on the rendered pin, not a bare substring.
        self.assertNotIn("nvidia-cublas-cu12~=", out)
        self.assertNotIn("triton~=", out)
        self.assertNotIn("python-apt~=", out)

    def test_pyproject(self):
        self._check(build_pyproject(self.pkgs, "serverless-v4", "3.12.3"))

    def test_constraints(self):
        self._check(build_constraints(self.pkgs, "serverless-v4"))


class DbconnectPinTest(unittest.TestCase):
    def test_strips_local_version_segment(self):
        # databricks-connect is installed from the dev group as a plain PyPI release;
        # the pin is normalized to ~=MAJOR.MINOR.0, so a local segment in the release-notes
        # version is discarded and never lands in an artifact. dbconnect_pin reads raw
        # pkgs (not _filtered), so this guards that the normalization does the stripping.
        self.assertEqual(
            dbconnect_pin({"databricks-connect": "17.3.1+db1"}),
            "databricks-connect~=17.3.0",
        )

    def test_none_when_absent(self):
        self.assertIsNone(dbconnect_pin({"numpy": "2.1.3"}))


if __name__ == "__main__":
    unittest.main()
