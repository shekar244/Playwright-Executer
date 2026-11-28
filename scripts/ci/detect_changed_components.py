#!/usr/bin/env python3
"""Detect which independently deployable components changed in an Azure Pipelines revision.

Writes Azure output variables from one job:

    buildQea, buildInsights, buildCoordinator, buildRunners
    deployQea, deployInsights, deployCoordinator, deployRunners, deployInfrastructure
    tagQea, tagInsights, tagCoordinator, tagRunners

Build paths model the actual Dockerfile contexts and their cross-module dependencies.
Manifest-only changes deploy the fallback tag without rebuilding an unchanged image.
"""
from __future__ import annotations

import argparse
import fnmatch
import subprocess
from pathlib import PurePosixPath


BUILD_PATHS = {
    "Qea": (
        "src/amplify_server/**",
        "amplify-requirements.txt",
        "Dockerfile",
        ".dockerignore",
    ),
    # Jira Hub imports Amplify authentication, storage and Jira/TLS helpers.
    "Insights": (
        "src/jira_insights/**",
        "src/amplify_server/**",
        "amplify-requirements.txt",
        "Dockerfile.insights",
        ".dockerignore",
    ),
    "Coordinator": (
        "src/coordinator/**",
        "coordinator-requirements.txt",
        "Dockerfile.coordinator",
        "Dockerfile.coordinator.dockerignore",
    ),
    "Runners": (
        "src/runner/**",
        "src/gridtest/**",
        "tests/sample/**",
        "runner-requirements.txt",
        "pytest.ini",
        "Dockerfile.grid-runner",
        "Dockerfile.grid-runner.dockerignore",
    ),
}

DEPLOY_PATHS = {
    "Qea": (
        "k8s/amplify-deployment.yaml",
        "k8s/amplify-service.yaml",
        "k8s/amplify-ingress.yaml",
        "k8s/kustomization.yaml",
        "opns/amplify-deployment.yaml",
        "opns/amplify-service.yaml",
        "opns/amplify-route.yaml",
    ),
    "Insights": (
        "k8s/amplify-deployment-insights.yaml",
        "k8s/amplify-service.yaml",
        "k8s/amplify-ingress.yaml",
        "k8s/kustomization.yaml",
        "opns/amplify-deployment-insights.yaml",
        "opns/amplify-service.yaml",
        "opns/amplify-route-insights.yaml",
    ),
    "Coordinator": (
        "k8s/grid-coordinator/**",
        "opns/grid-02-coordinator.yaml",
    ),
    "Runners": (
        "k8s/grid-runners/**",
        "opns/grid-03-runner-deployment.yaml",
        "opns/grid-03-runner-job.yaml",
        "opns/grid-04-keda-scaledjob.yaml",
    ),
    "Infrastructure": (
        "k8s/amplify-namespace.yaml",
        "k8s/amplify-pvc.yaml",
        "k8s/grid-postgres/**",
        "opns/amplify-pvc.yaml",
        "opns/grid-01-postgres.yaml",
    ),
}


def matches(path: str, patterns: tuple[str, ...]) -> bool:
    clean = path.replace("\\", "/").lstrip("./")
    if any(item in clean.split("/") for item in ("node_modules", ".git")):
        return False
    normalized = PurePosixPath(clean).as_posix()
    return any(fnmatch.fnmatch(normalized, pattern) for pattern in patterns)


def changed_paths(base: str, head: str) -> list[str]:
    command = ["git", "diff", "--name-only", "--diff-filter=ACMRD", base, head]
    output = subprocess.run(command, check=True, capture_output=True, text=True).stdout
    return [line.strip() for line in output.splitlines() if line.strip()]


def azure_bool(value: bool) -> str:
    return "true" if value else "false"


def classify(paths: list[str], *, force_build: bool, force_deploy: bool) -> dict[str, dict[str, bool]]:
    build = {
        component: force_build or any(matches(path, patterns) for path in paths)
        for component, patterns in BUILD_PATHS.items()
    }
    deploy = {
        component: (
            force_deploy
            or (component in build and build[component])
            or any(matches(path, patterns) for path in paths)
        )
        for component, patterns in DEPLOY_PATHS.items()
    }
    return {"build": build, "deploy": deploy}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base", help="Git revision to compare from")
    parser.add_argument("--head", default="HEAD")
    parser.add_argument("--force-build", action="store_true")
    parser.add_argument("--force-deploy", action="store_true")
    parser.add_argument("--build-tag", required=True)
    parser.add_argument("--fallback-tag", default="latest")
    args = parser.parse_args()

    full_tree = not args.base
    paths = changed_paths(args.base, args.head) if args.base else []
    if full_tree:
        paths = ["__FULL_BUILD__"]
    state = classify(
        paths,
        force_build=args.force_build or full_tree,
        force_deploy=args.force_deploy or full_tree,
    )

    print("Changed paths:")
    for path in paths:
        print(f"  {path}")

    for component in ("Qea", "Insights", "Coordinator", "Runners"):
        build = state["build"][component]
        deploy = state["deploy"][component]
        tag = args.build_tag if build else args.fallback_tag
        short = component.lower()
        print(f"##vso[task.setvariable variable=build{component};isOutput=true]{azure_bool(build)}")
        print(f"##vso[task.setvariable variable=deploy{component};isOutput=true]{azure_bool(deploy)}")
        print(f"##vso[task.setvariable variable=tag{component};isOutput=true]{tag}")
        print(f"{short}: build={azure_bool(build)} deploy={azure_bool(deploy)} image_tag={tag}")
    deploy_infrastructure = state["deploy"]["Infrastructure"]
    print(
        "##vso[task.setvariable variable=deployInfrastructure;isOutput=true]"
        f"{azure_bool(deploy_infrastructure)}"
    )
    print(f"infrastructure: deploy={azure_bool(deploy_infrastructure)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
