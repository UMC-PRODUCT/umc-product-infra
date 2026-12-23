#!/usr/bin/env python3
"""Render and validate the pinned Argo CD bootstrap Helm release."""

from __future__ import annotations

import base64
import hashlib
import os
import re
import shutil
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import IO

import yaml

from chart_downloads import download_release_asset

ROOT = Path(__file__).resolve().parent.parent
DEFAULTS_PATH = ROOT / "ansible" / "roles" / "argocd" / "defaults" / "main.yml"
VALUES_PATH = ROOT / "ansible" / "roles" / "argocd" / "files" / "argo-cd-values.yaml"
EXPECTED_WORKLOADS = {
    ("Deployment", "argocd-applicationset-controller"),
    ("Deployment", "argocd-dex-server"),
    ("Deployment", "argocd-redis"),
    ("Deployment", "argocd-repo-server"),
    ("Deployment", "argocd-server"),
    ("Job", "argocd-redis-secret-init"),
    ("StatefulSet", "argocd-application-controller"),
}
EXPECTED_CRDS = {
    "applications.argoproj.io",
    "applicationsets.argoproj.io",
    "appprojects.argoproj.io",
}
PUBLIC_HOST = "argo.university.neordinary.com"
PUBLIC_TARGET = "1.255.226.166"
ACCESS_DIR = ROOT / "manifests" / "argocd-access"
GITOPS_DIRS = ("bootstrap", "argocd", "manifests")
EXPECTED_HEALTH_KEYS = {
    f"resource.customizations.health.{group_kind}"
    for group_kind in (
        "argoproj.io_Application",
        "monitoring.coreos.com_Alertmanager",
        "external-secrets.io_SecretStore",
        "external-secrets.io_ExternalSecret",
        "cert-manager.io_Certificate",
        "cert-manager.io_ClusterIssuer",
    )
}
WEBHOOK_SECRET_REFERENCE = "$github-webhook:secret"
WEBHOOK_SECRET_KEYS = {
    "webhook.github.secret",
    "webhook.gitlab.secret",
    "webhook.gogs.secret",
    "webhook.bitbucket.uuid",
    "webhook.bitbucketserver.secret",
    "webhook.azuredevops.username",
    "webhook.azuredevops.password",
}


def gitops_documents() -> list[dict]:
    return [
        item
        for directory in GITOPS_DIRS
        for path in sorted((ROOT / directory).rglob("*.yaml"))
        for item in yaml.safe_load_all(path.read_text(encoding="utf-8"))
        if isinstance(item, dict)
    ]


# argocd-cm은 Helm release만 소유한다. GitOps가 같은 ConfigMap을 다시 선언하면 두 적용 방식이 경쟁한다.
def validate_config_owner(config_maps: dict[str, dict], gitops: list[dict]) -> None:
    require("argocd-cm" in config_maps, "Helm render must include the argocd-cm ConfigMap")
    config = config_maps["argocd-cm"]
    health = {key for key, value in config.items() if key.startswith("resource.customizations.health.") and value}
    require(
        health == EXPECTED_HEALTH_KEYS,
        f"Helm argocd-cm must carry exactly the reviewed health gates, diff {sorted(health ^ EXPECTED_HEALTH_KEYS)}",
    )
    owners = [
        item for item in gitops
        if item.get("kind") == "ConfigMap" and item.get("metadata", {}).get("name") == "argocd-cm"
    ]
    require(not owners, "argocd-cm must be owned only by the Ansible Helm release, not GitOps manifests")


# 이 release가 argocd-secret에 쓰는 key를 webhook 참조로 고정한다. 계정 비밀번호와 server.secretkey는
# Argo CD가 runtime에 쓰므로 렌더에 들어오면 upgrade가 덮어쓴다. webhook key가 빠지면 그 형식은 서명 없이 열린다.
def validate_webhook_secret(documents: list[dict]) -> None:
    secret = next(
        item for item in documents
        if item["kind"] == "Secret" and item["metadata"]["name"] == "argocd-secret"
    )
    data = {key: base64.b64decode(value).decode() for key, value in (secret.get("data") or {}).items()}
    require(
        data == dict.fromkeys(WEBHOOK_SECRET_KEYS, WEBHOOK_SECRET_REFERENCE) and not secret.get("stringData"),
        "argocd-secret must render only webhook keys, each referencing the github-webhook Secret; "
        f"unexpected or missing keys: {sorted(data.keys() ^ WEBHOOK_SECRET_KEYS)}",
    )


# 인증서와 격리 정책이 Ingress보다 먼저 적용되고, 허용한 출발지·포트만 열리는지 검사한다.
def validate_access_manifests(resources: list[dict]) -> None:
    by_kind = {item["kind"]: item for item in resources}
    require(
        len(resources) == 3 and set(by_kind) == {"Certificate", "Ingress", "NetworkPolicy"}
        and all(item["metadata"].get("namespace") == "argocd" for item in resources),
        "public access must contain only its three namespaced resources in argocd",
    )
    certificate, ingress, policy = (by_kind[kind] for kind in ("Certificate", "Ingress", "NetworkPolicy"))
    require(
        certificate["spec"]["dnsNames"] == [PUBLIC_HOST]
        and certificate["spec"]["secretName"] == "argo-university-neordinary-com-tls"
        and certificate["spec"]["issuerRef"] == {
            "group": "cert-manager.io", "kind": "ClusterIssuer", "name": "letsencrypt-production",
        },
        "public access requires the production Argo CD certificate",
    )
    require(
        ingress["spec"] == {
            "ingressClassName": "traefik",
            "rules": [{"host": PUBLIC_HOST, "http": {"paths": [{
                "path": "/", "pathType": "Prefix", "backend": {"service": {
                    "name": "argocd-server", "port": {"name": "http"},
                }},
            }]}}],
            "tls": [{"hosts": [PUBLIC_HOST], "secretName": certificate["spec"]["secretName"]}],
        }
        and ingress["metadata"].get("annotations") == {
            "argocd.argoproj.io/sync-wave": "1",
            "external-dns.kubernetes.io/managed-by": "umc-infra",
            "external-dns.kubernetes.io/target": PUBLIC_TARGET,
            "traefik.ingress.kubernetes.io/router.entrypoints": "websecure",
        },
        "public Ingress must use only reviewed HTTPS, DNS target, and HTTP Service backend",
    )
    require(
        all(item["metadata"].get("annotations", {}).get("argocd.argoproj.io/sync-wave") == "-2"
            for item in (certificate, policy)),
        "certificate and isolation must precede the public Ingress",
    )
    require(
        policy["spec"] == {
            "podSelector": {"matchLabels": {
                "app.kubernetes.io/name": "argocd-server", "app.kubernetes.io/instance": "argocd",
            }},
            "policyTypes": ["Ingress"],
            "ingress": [{"from": [
                {"namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "kube-system"}},
                 "podSelector": {"matchLabels": {"app.kubernetes.io/name": "traefik"}}},
                {"podSelector": {"matchLabels": {
                    "app.kubernetes.io/part-of": "argocd", "app.kubernetes.io/instance": "argocd",
                }}},
            ], "ports": [{"protocol": "TCP", "port": 8080}]}],
        },
        "server ingress must allow only Traefik and same-namespace Argo CD components",
    )


# 외부 TLS는 Traefik이 맡는다. 내부 HTTP Service나 hostNetwork가 격리 정책을 우회하면 거부한다.
def validate_access_release(documents: list[dict]) -> None:
    by_identity = {(item["kind"], item["metadata"]["name"]): item for item in documents}
    require(
        by_identity[("ConfigMap", "argocd-cm")]["data"].get("url") == f"https://{PUBLIC_HOST}"
        and by_identity[("ConfigMap", "argocd-cmd-params-cm")]["data"].get("server.insecure") == "true",
        "server must use canonical HTTPS URL and HTTP behind Traefik",
    )
    service = by_identity[("Service", "argocd-server")]["spec"]
    template = by_identity[("Deployment", "argocd-server")]["spec"]["template"]
    labels = template["metadata"]["labels"]
    require(
        service.get("type") == "ClusterIP" and not service.get("externalIPs")
        and not any(port.get("nodePort") for port in service["ports"])
        and not template["spec"].get("hostNetwork"),
        "Argo CD Service must remain private ClusterIP without host networking",
    )
    require(
        service["selector"].items() <= labels.items()
        and {"app.kubernetes.io/name": "argocd-server", "app.kubernetes.io/instance": "argocd"}.items()
        <= labels.items(),
        "Service and isolation policy must select the Argo CD server Pod",
    )
    http_port = next(port for port in service["ports"] if port["name"] == "http")
    require(
        http_port["port"] == 80 and http_port["targetPort"] == 8080
        and any(port["containerPort"] == 8080
                for container in template["spec"]["containers"] for port in container.get("ports", [])),
        "HTTP Service must resolve to server Pod port 8080",
    )
    require(
        not any(item["kind"] in {"Ingress", "IngressRoute"} for item in documents),
        "bootstrap chart must leave Ingress ownership to argocd-access",
    )
    policies = [item for item in documents if item["kind"] == "NetworkPolicy"]
    expected_components = {
        "argocd-application-controller", "argocd-dex-server",
        "argocd-redis", "argocd-repo-server",
    }
    require(
        len(policies) == len(expected_components)
        and {item["spec"]["podSelector"].get("matchLabels", {}).get("app.kubernetes.io/name")
             for item in policies} == expected_components,
        "chart must preserve other component policies without a broad server policy",
    )


# 접속 리소스의 Git 경로·AppProject 권한과 DNS 대상을 bootstrap 설정에 맞춘다.
def validate_access_source() -> None:
    resources = [yaml.safe_load(path.read_text(encoding="utf-8")) for path in sorted(ACCESS_DIR.glob("*.yaml"))]
    validate_access_manifests(resources)
    application = yaml.safe_load((ROOT / "argocd/applications/platform/argocd-access.yaml").read_text(encoding="utf-8"))
    spec = application["spec"]
    require(
        application["metadata"].get("annotations", {}).get("argocd.argoproj.io/sync-wave") == "1"
        and spec["project"] == "argocd-access"
        and spec["source"] == {
            "repoURL": "https://github.com/UMC-PRODUCT/umc-product-infra.git",
            "targetRevision": "main", "path": "manifests/argocd-access",
        }
        and spec["destination"] == {"server": "https://kubernetes.default.svc", "namespace": "argocd"},
        "public access Application must use its dedicated project, source, destination, and wave",
    )
    projects = yaml.safe_load_all((ROOT / "argocd/projects.yaml").read_text(encoding="utf-8"))
    project = next(item for item in projects if item["metadata"]["name"] == "argocd-access")["spec"]
    require(
        project["sourceRepos"] == [spec["source"]["repoURL"]]
        and project["destinations"] == [spec["destination"]]
        and project["clusterResourceWhitelist"] == []
        and {(item["group"], item["kind"]) for item in project["namespaceResourceWhitelist"]}
        == {("cert-manager.io", "Certificate"), ("networking.k8s.io", "Ingress"), ("networking.k8s.io", "NetworkPolicy")},
        "public access project must permit only its three namespaced resource kinds",
    )
    dns = yaml.safe_load((ROOT / "argocd/applications/platform/external-dns.yaml").read_text(encoding="utf-8"))
    dns_values = dns["spec"]["source"]["helm"]["valuesObject"]
    require(
        [arg for arg in dns_values["extraArgs"] if arg.startswith("--target-net-filter=")]
        == [f"--target-net-filter={PUBLIC_TARGET}/32"]
        and dns_values["domainFilters"] == ["university.neordinary.com"],
        "public Argo CD target must match the exact ExternalDNS target and domain filters",
    )


def require(condition: bool, message: str) -> None:
    if not condition:
        raise SystemExit(f"Argo CD validation failed: {message}")


def run(
    command: list[str], *, stdout: int | IO[str] = subprocess.PIPE
) -> subprocess.CompletedProcess:
    completed = subprocess.run(
        command,
        text=True,
        stdout=stdout,
        stderr=subprocess.PIPE,
        check=False,
    )
    require(completed.returncode == 0, f"{' '.join(command)}\n{completed.stderr}")
    return completed


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


# Ansible이 서버에 설치하는 Helm과 major.minor가 같으면 로컬 patch 차이는 경고로 허용한다.
# VALIDATE_STRICT=1(CI)에서는 고정 버전과 정확히 같아야 한다.
def check_helm_version(actual: str, pinned: str, *, strict: bool) -> str | None:
    pinned_parts = re.fullmatch(r"v(\d+)\.(\d+)\.(\d+)", pinned)
    if pinned_parts is None:
        raise SystemExit(f"Argo CD validation failed: argocd_helm_version must be vX.Y.Z, got {pinned}")
    major, minor, _ = pinned_parts.groups()
    required = f"install Helm {pinned} (argocd_helm_version in {DEFAULTS_PATH.relative_to(ROOT)})"
    actual_parts = re.fullmatch(r"v(\d+)\.(\d+)\.(\d+)(?:\+\S+)?", actual)
    if actual_parts is None or actual_parts.groups()[:2] != (major, minor):
        raise SystemExit(
            f"Argo CD validation failed: Helm v{major}.{minor}.x is required, got {actual}; {required}"
        )
    if actual_parts.groups() == pinned_parts.groups():
        return None
    require(not strict, f"VALIDATE_STRICT=1 requires Helm {pinned}, got {actual}; {required}")
    return f"warning: Helm {actual} differs from pinned {pinned} in patch version; {required} to match CI"


def verify_helm_version(defaults: dict) -> None:
    warning = check_helm_version(
        run(["helm", "version", "--short"]).stdout.strip(),
        str(defaults["argocd_helm_version"]),
        strict=os.environ.get("VALIDATE_STRICT") == "1",
    )
    if warning:
        print(warning, file=sys.stderr)


def load_defaults() -> dict:
    return yaml.safe_load(DEFAULTS_PATH.read_text(encoding="utf-8"))


# 고정된 chart를 실제 bootstrap values로 렌더해 접속 경계·계정 권한·workload 설정을 검사한다.
def main(output_dir: Path) -> None:
    output_dir.mkdir(parents=True, exist_ok=True)
    defaults = load_defaults()
    values = yaml.safe_load(VALUES_PATH.read_text(encoding="utf-8"))

    chart_version = str(defaults["argocd_helm_chart_version"])
    app_version = str(defaults["argocd_version"])
    verify_helm_version(defaults)
    expected_checksum = str(defaults["argocd_helm_chart_checksum"]).removeprefix(
        "sha256:"
    )
    require(
        values["global"]["image"]["tag"] == app_version,
        "values image tag must match argocd_version",
    )
    require(
        values["global"]["domain"] == PUBLIC_HOST,
        "Argo CD domain must match its public HTTPS hostname",
    )
    require(
        values["global"]["networkPolicy"]["create"] is False
        and all(values[component]["networkPolicy"]["create"] is True
                for component in ("controller", "applicationSet", "dex", "redis", "repoServer")),
        "only the broad default server policy may be disabled",
    )
    secret_values = values.get("configs", {}).get("secret", {})
    require(
        not secret_values.get("argocdServerAdminPassword")
        and not any(
            key.endswith((".password", ".passwordMtime"))
            for key in secret_values.get("extra", {})
        ),
        "account passwords must remain runtime-managed, not chart values",
    )
    # 다운로드한 chart의 checksum과 메타데이터를 확인한 뒤에만 Helm 입력으로 사용한다.
    archive = output_dir / f"argo-cd-{chart_version}.tgz"
    request = urllib.request.Request(
        str(defaults["argocd_helm_chart_url"]),
        headers={"User-Agent": "umc-infra-validator"},
    )
    try:
        with urllib.request.urlopen(request, timeout=60) as response, archive.open(
            "wb"
        ) as stream:
            shutil.copyfileobj(response, stream)
    except (urllib.error.URLError, TimeoutError):
        download_release_asset(str(defaults["argocd_helm_chart_url"]), archive)
    require(sha256(archive) == expected_checksum, "chart archive checksum")

    metadata_output = run(["helm", "show", "chart", str(archive)]).stdout
    metadata = yaml.safe_load(metadata_output)
    require(str(metadata.get("version")) == chart_version, "chart version")
    require(str(metadata.get("appVersion")) == app_version, "chart appVersion")

    run(["helm", "lint", str(archive), "--strict", "-f", str(VALUES_PATH)])
    rendered_path = output_dir / "argocd.yaml"
    with rendered_path.open("w", encoding="utf-8") as stream:
        run(
            [
                "helm",
                "template",
                "argocd",
                str(archive),
                "--namespace",
                "argocd",
                "--kube-version",
                "1.36.0",
                "--include-crds",
                # 운영 클러스터에는 Prometheus Operator CRD가 있어 chart의 monitor 템플릿이 열린다.
                "--api-versions",
                "monitoring.coreos.com/v1",
                "-f",
                str(VALUES_PATH),
            ],
            stdout=stream,
        )

    with rendered_path.open(encoding="utf-8") as stream:
        documents = [
            item for item in yaml.safe_load_all(stream) if isinstance(item, dict)
        ]
    validate_access_release(documents)
    validate_webhook_secret(documents)
    validate_access_source()
    require(
        "argocd.example.com" not in rendered_path.read_text(encoding="utf-8"),
        "chart example domain leaked into rendered resources",
    )
    config_maps = {
        item.get("metadata", {}).get("name"): item.get("data", {})
        for item in documents
        if item.get("kind") == "ConfigMap"
    }
    validate_config_owner(config_maps, gitops_documents())
    config = config_maps["argocd-cm"]
    require(
        config.get("admin.enabled") == "true"
        and config.get("users.anonymous.enabled") == "false",
        "admin login must remain enabled and anonymous access disabled",
    )
    require(
        {key: value for key, value in config.items() if key.startswith("accounts.")}
        == {"accounts.umc-viewer": "login", "accounts.umc-viewer.enabled": "true"},
        "the shared viewer must have login only, without apiKey capability",
    )
    rbac = config_maps.get("argocd-rbac-cm", {})
    require(
        rbac.get("policy.default") == ""
        and rbac.get("policy.csv", "").strip() == "g, umc-viewer, role:readonly"
        and {key for key in rbac if key.startswith("policy.") and key.endswith(".csv")}
        == {"policy.csv"},
        "only the shared viewer may receive readonly, with no default permissions",
    )
    workloads = {
        (item.get("kind"), item.get("metadata", {}).get("name")): item
        for item in documents
        if item.get("kind") in {"Deployment", "Job", "StatefulSet"}
    }
    require(set(workloads) == EXPECTED_WORKLOADS, "workload set drifted")

    for (kind, name), workload in workloads.items():
        pod_spec = workload["spec"]["template"]["spec"]
        containers = pod_spec.get("initContainers", []) + pod_spec.get("containers", [])
        require(containers, f"{kind}/{name}: no containers")
        for container in containers:
            resources = container.get("resources", {})
            for boundary in ("requests", "limits"):
                require(
                    {"cpu", "memory"} <= set(resources.get(boundary, {})),
                    f"{kind}/{name}/{container.get('name')}: incomplete {boundary}",
                )

    repo_server = workloads[("Deployment", "argocd-repo-server")]
    require(
        repo_server["spec"]["template"]["spec"].get("automountServiceAccountToken")
        is False,
        "repo-server Pod must not receive Kubernetes API credentials",
    )
    repo_service_accounts = [
        item
        for item in documents
        if item.get("kind") == "ServiceAccount"
        and item.get("metadata", {}).get("name") == "argocd-repo-server"
    ]
    require(len(repo_service_accounts) == 1, "repo-server ServiceAccount")
    require(
        repo_service_accounts[0].get("automountServiceAccountToken") is False,
        "repo-server ServiceAccount must disable token automount",
    )
    redis = workloads[("Deployment", "argocd-redis")]
    require(
        redis["spec"]["template"]["spec"].get("automountServiceAccountToken") is False,
        "Redis Pod must not receive Kubernetes API credentials",
    )
    require(
        not any(
            item.get("kind") in {"ClusterRole", "ClusterRoleBinding"}
            and item.get("metadata", {}).get("name")
            == "argocd-notifications-controller"
            for item in documents
        ),
        "disabled notifications must not receive cluster-wide Secret access",
    )

    actual_crds = {
        item.get("metadata", {}).get("name")
        for item in documents
        if item.get("kind") == "CustomResourceDefinition"
    }
    require(actual_crds == EXPECTED_CRDS, "CRD set drifted")
    require(
        not any(item.get("kind") in {"ServiceMonitor", "PrometheusRule"} for item in documents),
        "Argo CD scrape and rule definitions belong to monitoring-integrations, not the bootstrap chart",
    )
    print("Argo CD Helm release validation passed")


if __name__ == "__main__":
    require(len(sys.argv) == 2, "usage: validate_argocd.py --helm-version-only | OUTPUT_DIR")
    if sys.argv[1] == "--helm-version-only":
        verify_helm_version(load_defaults())
    else:
        main(Path(sys.argv[1]))
