from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parents[1]
PATCHER = ROOT / "ops" / "Patch-V3-WinPS51ReleaseArtifact.ps1"
WORKFLOW = ROOT / ".github" / "workflows" / "build-production-safe-deployment-v3.yml"


class V3ReleaseArtifactWinPS51Tests(unittest.TestCase):
    def test_artifact_patcher_replaces_unsafe_native_commands(self) -> None:
        text = PATCHER.read_text(encoding="utf-8")
        for marker in (
            'Invoke-Git -WorkingDirectory $ProjectRoot -Arguments @("bundle", "verify", $bundlePath) | Out-Null',
            'Invoke-Git -WorkingDirectory $ProjectRoot -Arguments @("clone", "--no-checkout", $bundlePath, $candidateRepository) | Out-Null',
            "function Invoke-NativeProcess {",
            'Invoke-NativeProcess -FilePath $candidatePython -Arguments @(',
            '"-m", "unittest", "discover"',
            "Unsafe native bundle verify command remains after patch.",
            "Unsafe native clone command remains after patch.",
            "Unsafe direct native invocation remains after patch",
            "winps51_native_git_stderr_safe",
            "winps51_native_process_stderr_safe",
            "package_content_sha256",
            "--allow-missing-node",
            "*S-1-5-32-544:(OI)(CI)RX",
        ):
            self.assertIn(marker, text)

    def test_builder_embeds_generated_build_info_from_immutable_target(self) -> None:
        builder = (ROOT / "ops" / "Build-FullBugRepairPackageV3.ps1").read_text(
            encoding="utf-8"
        )
        for marker in (
            "[string]$TargetSourceRoot",
            "scripts\\Generate-BuildInfo.ps1",
            "Generated build-info does not attest the clean target commit.",
            "Generated build-info must contain 121 clean runtime source entries.",
            "services/lolban_service.py",
            "services/api_parser_center.py",
            "services/storage_governance.py",
            "core/storage_paths.py",
            "Deployment storage root patch anchor was not unique.",
            'Generated build-info has an incorrect api_parser_center.py hash.',
            'Join-Path $payloadRoot "build-info.json"',
        ):
            self.assertIn(marker, builder)

    def test_workflow_builds_and_verifies_target_build_info(self) -> None:
        text = WORKFLOW.read_text(encoding="utf-8")
        self.assertIn('-TargetSourceRoot "$pwd\\candidate-v3"', text)
        for marker in (
            'payload\\build-info.json',
            "V3 payload build-info must contain exactly 121 runtime source entries.",
            "V3 payload build-info does not attest a clean 40-character target commit.",
            "V3 build-info lolban_service.py hash does not match the immutable target source.",
            "services/api_parser_center.py",
            "V3 build-info api_parser_center.py hash does not match the immutable target source.",
            "V3 build-info storage_governance.py hash does not match the immutable target source.",
            "V3 build-info storage_paths.py hash does not match the immutable target source.",
        ):
            self.assertIn(marker, text)

    def test_workflow_patches_before_verifying_and_publishing(self) -> None:
        text = WORKFLOW.read_text(encoding="utf-8")
        patch_step = text.index("Patch V3 WinPS5.1 native process stderr handling")
        verify_step = text.index("Verify V3 package hashes and safety flags")
        self.assertLess(patch_step, verify_step)
        self.assertIn("Patch-V3-WinPS51ReleaseArtifact.ps1", text)
        self.assertIn("winps51_native_git_stderr_safe", text)
        self.assertIn("winps51_native_process_stderr_safe", text)
        self.assertIn("V3 deployment still contains unsafe native bundle verify", text)
        self.assertIn("V3 deployment still contains unsafe native clone", text)
        self.assertIn("V3 deployment still contains unsafe direct native invocation", text)
        self.assertIn("function Invoke-NativeProcess {", text)


if __name__ == "__main__":
    unittest.main()
