#!/usr/bin/env python3
"""Regression checks for the public HTTPS and isolated Argo CD backend."""

from __future__ import annotations

import base64
import sys
import unittest
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from validate_argocd import (
    ACCESS_DIR, EXPECTED_HEALTH_KEYS, PUBLIC_HOST, VALUES_PATH, WEBHOOK_SECRET_KEYS, WEBHOOK_SECRET_REFERENCE,
    validate_access_manifests, validate_access_release, validate_config_owner, validate_webhook_secret,
)


# 공개 경로를 변형해 TLS·적용 순서·NetworkPolicy 출발지 제한의 우회를 거부하는지 확인한다.
class AccessManifestsTest(unittest.TestCase):
    def setUp(self) -> None:
        self.resources = [yaml.safe_load(path.read_text(encoding="utf-8"))
                          for path in sorted(ACCESS_DIR.glob("*.yaml"))]
        self.by_kind = {item["kind"]: item for item in self.resources}

    def test_reviewed_access_is_valid(self) -> None:
        validate_access_manifests(self.resources)

    def test_unreviewed_ingress_changes_are_rejected(self) -> None:
        annotations = self.by_kind["Ingress"]["metadata"]["annotations"]
        for key, value in (
            ("external-dns.kubernetes.io/target", "1.255.226.165"),
            ("traefik.ingress.kubernetes.io/router.entrypoints", "web"),
        ):
            with self.subTest(annotation=key):
                original = annotations[key]
                annotations[key] = value
                with self.assertRaisesRegex(SystemExit, "reviewed HTTPS"):
                    validate_access_manifests(self.resources)
                annotations[key] = original

    def test_staging_certificate_is_rejected(self) -> None:
        self.by_kind["Certificate"]["spec"]["issuerRef"]["name"] = "letsencrypt-staging"
        with self.assertRaisesRegex(SystemExit, "production Argo CD certificate"):
            validate_access_manifests(self.resources)

    def test_wrong_backend_port_is_rejected(self) -> None:
        self.by_kind["Ingress"]["spec"]["rules"][0]["http"]["paths"][0][
            "backend"]["service"]["port"] = {"name": "https"}
        with self.assertRaisesRegex(SystemExit, "HTTP Service backend"):
            validate_access_manifests(self.resources)

    def test_allow_all_policy_is_rejected(self) -> None:
        self.by_kind["NetworkPolicy"]["spec"]["ingress"] = [{}]
        with self.assertRaisesRegex(SystemExit, "only Traefik"):
            validate_access_manifests(self.resources)

    def test_namespace_and_pod_selectors_cannot_be_split(self) -> None:
        peers = self.by_kind["NetworkPolicy"]["spec"]["ingress"][0]["from"]
        peers.append({"podSelector": peers[0].pop("podSelector")})
        with self.assertRaisesRegex(SystemExit, "only Traefik"):
            validate_access_manifests(self.resources)

    def test_certificate_and_isolation_must_precede_ingress(self) -> None:
        for kind in ("Certificate", "NetworkPolicy"):
            with self.subTest(kind=kind):
                annotations = self.by_kind[kind]["metadata"]["annotations"]
                annotations["argocd.argoproj.io/sync-wave"] = "2"
                with self.assertRaisesRegex(SystemExit, "precede the public Ingress"):
                    validate_access_manifests(self.resources)
                annotations["argocd.argoproj.io/sync-wave"] = "-2"


# chart 기본 정책이나 외부 Service·hostNetwork가 격리된 Argo CD backend를 열지 못하게 한다.
class AccessReleaseTest(unittest.TestCase):
    def setUp(self) -> None:
        labels = {"app.kubernetes.io/name": "argocd-server", "app.kubernetes.io/instance": "argocd"}
        self.service: dict = {"type": "ClusterIP", "selector": labels,
                        "ports": [{"name": "http", "port": 80, "targetPort": 8080}]}
        self.template: dict = {"metadata": {"labels": labels}, "spec": {"containers": [{
            "ports": [{"name": "server", "containerPort": 8080}],
        }]}}
        self.documents = [
            {"kind": "ConfigMap", "metadata": {"name": "argocd-cm"},
             "data": {"url": f"https://{PUBLIC_HOST}"}},
            {"kind": "ConfigMap", "metadata": {"name": "argocd-cmd-params-cm"},
             "data": {"server.insecure": "true"}},
            {"kind": "Service", "metadata": {"name": "argocd-server"}, "spec": self.service},
            {"kind": "Deployment", "metadata": {"name": "argocd-server"},
             "spec": {"template": self.template}},
        ] + [self.policy(name) for name in (
            "argocd-application-controller", "argocd-dex-server", "argocd-redis", "argocd-repo-server",
        )]

    @staticmethod
    def policy(name: str) -> dict:
        return {"kind": "NetworkPolicy", "metadata": {"name": name}, "spec": {
            "podSelector": {"matchLabels": {"app.kubernetes.io/name": name}},
        }}

    def test_reviewed_release_is_valid(self) -> None:
        validate_access_release(self.documents)

    def test_broad_chart_server_policy_is_rejected(self) -> None:
        self.documents.append(self.policy("argocd-server"))
        with self.assertRaisesRegex(SystemExit, "without a broad server policy"):
            validate_access_release(self.documents)

    def test_removing_other_component_policy_is_rejected(self) -> None:
        self.documents.pop()
        with self.assertRaisesRegex(SystemExit, "preserve other component policies"):
            validate_access_release(self.documents)

    def test_external_service_is_rejected(self) -> None:
        self.service["type"] = "LoadBalancer"
        with self.assertRaisesRegex(SystemExit, "private ClusterIP"):
            validate_access_release(self.documents)

    def test_service_cannot_bypass_isolated_port(self) -> None:
        self.service["ports"][0]["targetPort"] = 8083
        with self.assertRaisesRegex(SystemExit, "server Pod port 8080"):
            validate_access_release(self.documents)

    def test_host_network_is_rejected(self) -> None:
        self.template["spec"]["hostNetwork"] = True
        with self.assertRaisesRegex(SystemExit, "without host networking"):
            validate_access_release(self.documents)


# health gate가 Helm values에서 빠지거나 GitOps manifest가 argocd-cm을 다시 소유하면 거부한다.
class ConfigOwnerTest(unittest.TestCase):
    def setUp(self) -> None:
        values = yaml.safe_load(VALUES_PATH.read_text(encoding="utf-8"))
        self.config_maps = {"argocd-cm": {key: str(value) for key, value in values["configs"]["cm"].items()}}

    def test_reviewed_values_are_valid(self) -> None:
        validate_config_owner(self.config_maps, [])

    def test_missing_argocd_cm_is_rejected(self) -> None:
        with self.assertRaisesRegex(SystemExit, "must include the argocd-cm ConfigMap"):
            validate_config_owner({}, [])

    def test_missing_health_gate_is_rejected(self) -> None:
        for key in sorted(EXPECTED_HEALTH_KEYS):
            with self.subTest(key=key):
                original = self.config_maps["argocd-cm"].pop(key)
                with self.assertRaisesRegex(SystemExit, "reviewed health gates"):
                    validate_config_owner(self.config_maps, [])
                self.config_maps["argocd-cm"][key] = original

    def test_gitops_argocd_cm_is_rejected(self) -> None:
        gitops = [{"kind": "ConfigMap", "metadata": {"name": "argocd-cm", "namespace": "argocd"}}]
        with self.assertRaisesRegex(SystemExit, "owned only by the Ansible Helm release"):
            validate_config_owner(self.config_maps, gitops)


# Helm이 runtime 비밀번호를 덮어쓰거나, 서명 없는 webhook 형식이 열리거나, 실제 값이 Git에 들어오면 거부한다.
class WebhookSecretTest(unittest.TestCase):
    def setUp(self) -> None:
        self.secret: dict = {
            "kind": "Secret", "metadata": {"name": "argocd-secret"},
            "data": dict.fromkeys(WEBHOOK_SECRET_KEYS, self.encode(WEBHOOK_SECRET_REFERENCE)),
        }

    @staticmethod
    def encode(value: str) -> str:
        return base64.b64encode(value.encode()).decode()

    def test_references_for_every_provider_are_valid(self) -> None:
        validate_webhook_secret([self.secret])

    def test_unsigned_provider_is_rejected(self) -> None:
        for key in sorted(WEBHOOK_SECRET_KEYS):
            with self.subTest(key=key):
                original = self.secret["data"].pop(key)
                with self.assertRaisesRegex(SystemExit, key):
                    validate_webhook_secret([self.secret])
                self.secret["data"][key] = original

    def test_render_without_data_is_rejected(self) -> None:
        del self.secret["data"]
        with self.assertRaisesRegex(SystemExit, "webhook.github.secret"):
            validate_webhook_secret([self.secret])

    def test_runtime_keys_are_rejected(self) -> None:
        for key in ("admin.password", "server.secretkey", "accounts.umc-viewer.password"):
            with self.subTest(key=key):
                self.secret["data"][key] = self.encode("value")
                with self.assertRaisesRegex(SystemExit, key):
                    validate_webhook_secret([self.secret])
                del self.secret["data"][key]

    def test_literal_value_is_rejected_without_printing_it(self) -> None:
        self.secret["data"]["webhook.github.secret"] = self.encode("LITERAL_SENTINEL")
        with self.assertRaisesRegex(SystemExit, "each referencing") as raised:
            validate_webhook_secret([self.secret])
        self.assertNotIn("LITERAL_SENTINEL", str(raised.exception))


if __name__ == "__main__":
    unittest.main()
