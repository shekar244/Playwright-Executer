"""Path-gated Azure Pipeline component builds and deploys."""
import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "ci" / "detect_changed_components.py"
SPEC = importlib.util.spec_from_file_location("detect_changed_components", SCRIPT)
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)


def state(paths, **kwargs):
    return MODULE.classify(paths, force_build=kwargs.get("force_build", False),
                           force_deploy=kwargs.get("force_deploy", False))


def test_qea_source_changes_only_qea_and_its_jira_hub_dependency():
    result = state(["src/amplify_server/routes/grid.py"])

    assert result["build"] == {
        "Qea": True, "Insights": True, "Coordinator": False, "Runners": False,
    }
    assert result["deploy"] == {
        "Qea": True, "Insights": True, "Coordinator": False,
        "Runners": False, "Infrastructure": False,
    }


def test_coordinator_and_runner_source_changes_are_independent():
    coordinator = state(["src/coordinator/coordinator.py"])
    runners = state(["src/runner/runner_client.py", "src/gridtest/allure_labels.py"])

    assert coordinator["build"]["Coordinator"] and not coordinator["build"]["Runners"]
    assert runners["build"]["Runners"] and not runners["build"]["Coordinator"]
    assert coordinator["deploy"]["Coordinator"] and not coordinator["deploy"]["Infrastructure"]
    assert runners["deploy"]["Runners"] and not runners["deploy"]["Infrastructure"]


def test_manifest_only_changes_deploy_without_rebuilding_an_image():
    result = state(["opns/grid-02-coordinator.yaml"])

    assert result["build"]["Coordinator"] is False
    assert result["deploy"]["Coordinator"] is True
    assert not any(result["build"].values())

    runner_manifest = state(["opns/grid-03-runner-deployment.yaml"])
    assert runner_manifest["build"]["Runners"] is False
    assert runner_manifest["deploy"]["Runners"] is True
    assert not any(runner_manifest["build"].values())


def test_infrastructure_changes_do_not_rebuild_application_images():
    result = state(["k8s/grid-postgres/postgres.yaml"])

    assert not any(result["build"].values())
    assert result["deploy"]["Infrastructure"] is True
    assert not any(result["deploy"][name] for name in ("Qea", "Insights", "Coordinator", "Runners"))


def test_unrelated_docs_or_tests_do_not_build_or_deploy_components():
    result = state(["docs/ARCHITECTURE.md", "tests/coordinator/test_logic.py"])

    assert not any(result["build"].values())
    assert not any(result["deploy"].values())


def test_force_options_are_explicit_and_independent():
    build = state([], force_build=True)
    deploy = state([], force_deploy=True)

    assert all(build["build"].values()) and all(
        build["deploy"][name] for name in ("Qea", "Insights", "Coordinator", "Runners")
    )
    assert not all(deploy["build"].values())
    assert all(deploy["deploy"].values())


def test_pipeline_contains_one_build_and_one_deploy_job_per_component():
    pipeline = (ROOT / "azure-pipelines.yml").read_text()

    for component in ("QEA", "Insights", "Coordinator", "Runners"):
        assert f"job: Build{component}" in pipeline
        assert f"job: Deploy{component}" in pipeline
    assert "deploymentTarget" in pipeline
    assert "forceBuildAll" in pipeline and "forceDeployAll" in pipeline
    assert "ne(variables['Build.Reason'], 'PullRequest')" in pipeline
