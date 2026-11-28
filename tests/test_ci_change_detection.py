"""Path-gated Azure Pipeline component builds and deploys."""
import importlib.util
import os
import subprocess
from pathlib import Path

import pytest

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


def test_openshift_runner_templates_and_coordinator_select_edge_by_default():
    yaml = pytest.importorskip("yaml")
    for name in ("grid-03-runner-deployment.yaml", "grid-03-runner-job.yaml", "grid-04-keda-scaledjob.yaml"):
        template = yaml.safe_load((ROOT / "opns" / name).read_text())
        params = {p["name"]: p["value"] for p in template["parameters"] if "value" in p}
        assert params["BROWSER"] == "edge"
        assert "playwright-runner-${BROWSER}:${IMAGE_TAG}" in (ROOT / "opns" / name).read_text()

    documents = list(yaml.safe_load_all((ROOT / "opns" / "grid-02-coordinator.yaml").read_text()))
    coordinator = next(doc for doc in documents if doc["kind"] == "Deployment")
    env = coordinator["spec"]["template"]["spec"]["containers"][0]["env"]
    assert next(item["value"] for item in env if item["name"] == "DEFAULT_BROWSER") == "edge"


def test_pipeline_auto_browser_selection_is_specific_to_openshift():
    yaml = pytest.importorskip("yaml")
    pipeline = yaml.safe_load((ROOT / "azure-pipelines.yml").read_text())
    browser_param = next(p for p in pipeline["parameters"] if p["name"] == "runnerBrowsers")
    assert browser_param["default"] == "auto"
    variables = pipeline["variables"]
    assert variables["${{ if and(eq(parameters.runnerBrowsers, 'auto'), eq(parameters.deploymentTarget, 'openshift')) }}"][
        "RUNNER_BROWSERS"
    ] == "edge,chromium,firefox,webkit"
    assert variables["${{ elseif eq(parameters.runnerBrowsers, 'auto') }}"]["RUNNER_BROWSERS"] == "chromium,firefox,webkit"
    assert variables["${{ else }}"]["RUNNER_BROWSERS"] == "${{ parameters.runnerBrowsers }}"


@pytest.mark.parametrize(("configured", "expected"), [
    (None, ["edge", "chromium", "firefox", "webkit"]),
    ("firefox,edge", ["firefox", "edge"]),
])
def test_openshift_deployment_uses_default_or_explicit_runner_browsers(tmp_path, configured, expected):
    log = tmp_path / "oc-calls"
    oc = tmp_path / "oc"
    oc.write_text("""#!/bin/sh
printf '%s\\n' "$*" >> "$OC_CALLS"
case "$1" in
  api-resources) exit 1 ;;
  process) printf 'kind: Deployment\\n' ;;
  apply) cat >/dev/null ;;
esac
""")
    oc.chmod(0o755)
    env = os.environ.copy()
    env.update(PATH=f"{tmp_path}:{env['PATH']}", OC_CALLS=str(log), DEPLOYMENT_TARGET="openshift",
               DEPLOY_NAMESPACE="test", JFROG_REGISTRY="registry.example", JFROG_REPO="images")
    env.pop("RUNNER_BROWSERS", None)
    if configured is not None:
        env["RUNNER_BROWSERS"] = configured
    result = subprocess.run(["bash", str(ROOT / "scripts/ci/deploy_component.sh"), "runners"],
                            env=env, capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr
    calls = log.read_text().splitlines()
    processes = [call for call in calls if call.startswith("process ")]
    assert len(processes) == len(expected)
    assert [next(arg.removeprefix("BROWSER=") for arg in call.split() if arg.startswith("BROWSER="))
            for call in processes] == expected


def test_kubernetes_deployment_keeps_its_existing_runner_defaults(tmp_path):
    yaml = pytest.importorskip("yaml")
    manifest = tmp_path / "applied.yaml"
    kubectl = tmp_path / "kubectl"
    kubectl.write_text("""#!/bin/sh
if [ "$1" = config ] && [ "$2" = current-context ]; then
  echo test-context
elif [ "$1" = -n ] && [ "$3" = apply ]; then
  cp "$5" "$KUBECTL_MANIFEST"
fi
""")
    kubectl.chmod(0o755)
    env = os.environ.copy()
    env.update(PATH=f"{tmp_path}:{env['PATH']}", KUBECTL_MANIFEST=str(manifest), DEPLOYMENT_TARGET="kubernetes",
               DEPLOY_NAMESPACE="test", JFROG_REGISTRY="registry.example", JFROG_REPO="images")
    env.pop("RUNNER_BROWSERS", None)
    result = subprocess.run(["bash", str(ROOT / "scripts/ci/deploy_component.sh"), "runners"],
                            env=env, capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr
    names = [doc["metadata"]["name"] for doc in yaml.safe_load_all(manifest.read_text())
             if doc["kind"] == "ScaledJob"]
    assert names == ["playwright-chromium-autoscaler", "playwright-firefox-autoscaler",
                     "playwright-webkit-autoscaler"]
