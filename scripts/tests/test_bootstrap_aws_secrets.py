from __future__ import annotations

import json
import subprocess
import sys
import unittest
from pathlib import Path
from typing import Any
from unittest import mock


SCRIPTS_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(SCRIPTS_DIR))

import bootstrap_aws_secrets as uploader


def valid_worksheets() -> dict[str, dict[str, str]]:
    values = {
        env_file: {
            key: f"value:{env_file}:{key}"
            for key in uploader.expected_env_keys(env_file)
        }
        for env_file in uploader.ENV_FILES
    }
    for env_file in uploader.ENV_FILES:
        values[env_file]["APPLE_WEB_CLIENT_ID"] = ""
        values[env_file]["APPLE_PRIVATE_KEY"] = (
            "-----BEGIN PRIVATE KEY-----\\nexample\\n-----END PRIVATE KEY-----"
        )
    values[".env.prod"]["DOCS_BASIC_AUTH_USERS"] = (
        "umc-docs:$2y$05$" + "a" * 53
    )
    values[".env.dev"]["DOCS_BASIC_AUTH_USERS"] = (
        "umc-docs:$2y$05$" + "b" * 53
    )
    values[".env.preview"]["DOCS_BASIC_AUTH_USERS"] = (
        "umc-docs:$2y$05$" + "c" * 53
    )
    shared_ses = ("shared-nonprod-id", "shared-nonprod-secret")
    for env_file in (".env.dev", ".env.preview"):
        values[env_file]["SES_ACCESS_KEY_ID"] = shared_ses[0]
        values[env_file]["SES_SECRET_ACCESS_KEY"] = shared_ses[1]
    for env_file in (".env.prod", ".env.dev"):
        values[env_file]["FIREBASE_CONFIGURATION"] = json.dumps(
            {"type": "service_account", "private_key": f"{env_file}:line1\nline2"},
            separators=(",", ":"),
        )
    values[".env.preview"]["DEV_DB_PREVIEW_DUMP_PASSWORD"] = values[".env.dev"][
        "DEV_DB_PREVIEW_DUMP_PASSWORD"
    ]
    values[".env.prod"]["ARGOCD_GITHUB_WEBHOOK_SECRET"] = "0123456789abcdef" * 4
    values[".env.prod"]["BACKUP_AWS_REGION"] = uploader.SEOUL_REGION
    values[".env.prod"]["BACKUP_S3_EXPECTED_BUCKET_OWNER"] = "351284652562"
    values[".env.prod"]["BACKUP_S3_BUCKET"] = (
        "umc-product-prod-postgres-backup-351284652562-ap-northeast-2"
    )
    return values


def serialize_env(env_file: str, values: dict[str, str]) -> str:
    return "# test worksheet\n" + "\n".join(
        f"{key}={values[key]}" for key in sorted(uploader.expected_env_keys(env_file))
    ) + "\n"


# 원장의 특수문자를 그대로 보존하되 중복·미등록 키와 허용하지 않은 빈 값은 거부한다.
class WorksheetParserTests(unittest.TestCase):
    def test_preview_requires_its_own_docs_basic_auth_entry(self) -> None:
        values = valid_worksheets()[".env.preview"]
        document = serialize_env(".env.preview", values)
        missing_docs = "\n".join(
            line for line in document.splitlines()
            if not line.startswith("DOCS_BASIC_AUTH_USERS=")
        )

        with self.assertRaisesRegex(uploader.BootstrapError, "DOCS_BASIC_AUTH_USERS"):
            uploader.parse_env_text(missing_docs, ".env.preview")

    def test_preserves_value_characters_and_allowed_empty_property(self) -> None:
        values = valid_worksheets()[".env.prod"]
        special = "contains=padding#hash$dollar\\nliteral"
        values["KAKAO_CLIENT_SECRET"] = special

        parsed = uploader.parse_env_text(
            serialize_env(".env.prod", values), ".env.prod"
        )

        self.assertEqual(parsed["KAKAO_CLIENT_SECRET"], special)
        self.assertEqual(parsed["APPLE_WEB_CLIENT_ID"], "")

    def test_rejects_duplicate_unknown_and_nonallowed_empty_values(self) -> None:
        values = valid_worksheets()[".env.dev"]
        document = serialize_env(".env.dev", values)
        with self.assertRaises(uploader.BootstrapError):
            uploader.parse_env_text(document + "DATABASE_PASSWORD=again\n", ".env.dev")
        with self.assertRaises(uploader.BootstrapError):
            uploader.parse_env_text(document + "UNKNOWN_KEY=value\n", ".env.dev")
        values["DATABASE_PASSWORD"] = ""
        with self.assertRaises(uploader.BootstrapError):
            uploader.parse_env_text(serialize_env(".env.dev", values), ".env.dev")

    def test_report_discord_may_be_empty_only_in_dev_and_only_all_together(self) -> None:
        report_keys = [key for key, _ in uploader.REPORT_DISCORD_PROPERTIES]
        dev = valid_worksheets()[".env.dev"]
        for key in report_keys:
            dev[key] = ""
        parsed = uploader.parse_env_text(serialize_env(".env.dev", dev), ".env.dev")
        self.assertEqual({parsed[key] for key in report_keys}, {""})

        prod = valid_worksheets()[".env.prod"]
        prod[report_keys[0]] = ""
        with self.assertRaises(uploader.BootstrapError):
            uploader.parse_env_text(serialize_env(".env.prod", prod), ".env.prod")

        values = valid_worksheets()
        values[".env.dev"][report_keys[1]] = ""
        with self.assertRaisesRegex(uploader.BootstrapError, "all empty or all set"):
            uploader.validate_worksheet_values(values, "351284652562")

    def test_seed_password_is_dev_only_and_not_the_public_default(self) -> None:
        self.assertIn("APP_SEED_DEFAULT_PASSWORD", uploader.expected_env_keys(".env.dev"))
        self.assertNotIn("APP_SEED_DEFAULT_PASSWORD", uploader.expected_env_keys(".env.prod"))
        self.assertNotIn("APP_SEED_DEFAULT_PASSWORD", uploader.expected_env_keys(".env.preview"))

        dev = valid_worksheets()[".env.dev"]
        dev["APP_SEED_DEFAULT_PASSWORD"] = ""
        with self.assertRaisesRegex(uploader.BootstrapError, "APP_SEED_DEFAULT_PASSWORD must not be empty"):
            uploader.parse_env_text(serialize_env(".env.dev", dev), ".env.dev")

        values = valid_worksheets()
        values[".env.dev"]["APP_SEED_DEFAULT_PASSWORD"] = uploader.PUBLIC_SEED_DEFAULT_PASSWORD
        with self.assertRaisesRegex(uploader.BootstrapError, "public server default"):
            uploader.validate_worksheet_values(values, "351284652562")

    def test_webhook_secret_that_would_disable_or_break_signatures_is_rejected(self) -> None:
        generated = valid_worksheets()[".env.prod"]["ARGOCD_GITHUB_WEBHOOK_SECRET"]
        for value in (" ", "$github-webhook:secret", generated[:-1], generated + " "):
            with self.subTest(value=value):
                values = valid_worksheets()
                values[".env.prod"]["ARGOCD_GITHUB_WEBHOOK_SECRET"] = value
                with self.assertRaisesRegex(uploader.BootstrapError, "openssl rand -hex 32") as raised:
                    uploader.validate_worksheet_values(values, "351284652562")
                self.assertNotIn(generated[:-1], str(raised.exception))


# 원본 키의 목적지 매핑과 환경별 자격증명 분리를 검증해 다른 용도의 Secret 재사용을 막는다.
class PayloadTests(unittest.TestCase):
    def test_every_email_source_has_its_own_smtp_password(self) -> None:
        payloads = uploader.build_payloads(valid_worksheets())
        for environment in ("prod", "dev", "preview"):
            properties = payloads[f"/umc-product/{environment}/app-email"]
            self.assertIn("SES_ACCESS_KEY_ID", properties)
            self.assertIn("SES_SECRET_ACCESS_KEY", properties)
            self.assertIn("SMTP_PASSWORD", properties)

    def test_all_sources_and_special_remaps(self) -> None:
        values = valid_worksheets()
        uploader.validate_worksheet_values(values, "351284652562")

        payloads = uploader.build_payloads(values)

        self.assertEqual(len(payloads), 39)
        self.assertIn("APPLE_WEB_CLIENT_ID", payloads["/umc-product/prod/app-oauth"])
        self.assertEqual(
            payloads["/umc-product/prod/app-oauth"]["APPLE_WEB_CLIENT_ID"], ""
        )
        self.assertIsInstance(
            payloads["/umc-product/prod/app-fcm"]["FIREBASE_CONFIGURATION"], str
        )
        self.assertEqual(
            payloads["/umc-product/dev/app-fcm"]["FIREBASE_CONFIGURATION"],
            values[".env.dev"]["FIREBASE_CONFIGURATION"],
        )
        for environment in ("prod", "dev", "preview"):
            self.assertEqual(
                payloads[f"/umc-product/{environment}/docs-basic-auth"],
                {"users": values[f".env.{environment}"]["DOCS_BASIC_AUTH_USERS"]},
            )
        self.assertEqual(
            payloads["/umc-product/prod/backup-s3"]["AWS_ACCESS_KEY_ID"],
            values[".env.prod"]["BACKUP_AWS_ACCESS_KEY_ID"],
        )
        for environment in ("prod", "preview"):
            self.assertEqual(
                payloads[f"/umc-product/{environment}/postgres-exporter"],
                {
                    "POSTGRES_EXPORTER_PASSWORD": values[f".env.{environment}"][
                        "POSTGRES_EXPORTER_PASSWORD"
                    ]
                },
            )
        self.assertEqual(
            payloads["/umc-product/prod/postgres-backup"],
            {
                "POSTGRES_BACKUP_PASSWORD": values[".env.prod"][
                    "POSTGRES_BACKUP_PASSWORD"
                ]
            },
        )
        dump_password = {
            "DEV_DB_PREVIEW_DUMP_PASSWORD": values[".env.dev"]["DEV_DB_PREVIEW_DUMP_PASSWORD"]
        }
        self.assertEqual(payloads["/umc-product/dev/postgres-preview-dump"], dump_password)
        self.assertEqual(payloads["/umc-product/preview/dev-db-dump"], dump_password)
        self.assertEqual(
            payloads["/umc-product/platform/monitoring/grafana-admin"]["admin-user"],
            values[".env.prod"]["GRAFANA_ADMIN_USER"],
        )
        self.assertEqual(
            payloads[
                "/umc-product/platform/cert-manager/route53-credentials"
            ],
            {
                "access-key-id": values[".env.prod"][
                    "CERT_MANAGER_ROUTE53_ACCESS_KEY_ID"
                ],
                "secret-access-key": values[".env.prod"][
                    "CERT_MANAGER_ROUTE53_SECRET_ACCESS_KEY"
                ],
            },
        )
        self.assertEqual(
            payloads[
                "/umc-product/platform/external-dns/route53-credentials"
            ],
            {
                "access-key-id": values[".env.prod"][
                    "EXTERNAL_DNS_ROUTE53_ACCESS_KEY_ID"
                ],
                "secret-access-key": values[".env.prod"][
                    "EXTERNAL_DNS_ROUTE53_SECRET_ACCESS_KEY"
                ],
            },
        )


    def test_dev_dump_password_must_match_between_dev_and_preview(self) -> None:
        values = valid_worksheets()
        values[".env.preview"]["DEV_DB_PREVIEW_DUMP_PASSWORD"] = "different"
        with self.assertRaisesRegex(uploader.BootstrapError, "DEV_DB_PREVIEW_DUMP_PASSWORD"):
            uploader.validate_worksheet_values(values, "351284652562")

    def test_rejects_invalid_preview_docs_htpasswd_without_exposing_it(self) -> None:
        values = valid_worksheets()
        sentinel = "PLAINTEXT_PREVIEW_DOCS_PASSWORD"
        values[".env.preview"]["DOCS_BASIC_AUTH_USERS"] = sentinel

        with self.assertRaises(uploader.BootstrapError) as raised:
            uploader.validate_worksheet_values(values, "351284652562")

        self.assertNotIn(sentinel, str(raised.exception))

    def test_rejects_preview_docs_credentials_copied_from_prod_or_dev(self) -> None:
        for source in (".env.prod", ".env.dev"):
            with self.subTest(source=source):
                values = valid_worksheets()
                values[".env.preview"]["DOCS_BASIC_AUTH_USERS"] = values[source][
                    "DOCS_BASIC_AUTH_USERS"
                ]

                with self.assertRaisesRegex(uploader.BootstrapError, "differ by environment"):
                    uploader.validate_worksheet_values(values, "351284652562")

    def test_allows_shared_prod_and_dev_firebase_credentials(self) -> None:
        values = valid_worksheets()
        values[".env.dev"]["FIREBASE_CONFIGURATION"] = values[".env.prod"][
            "FIREBASE_CONFIGURATION"
        ]

        uploader.validate_worksheet_values(values, "351284652562")

        payloads = uploader.build_payloads(values)
        self.assertEqual(
            payloads["/umc-product/dev/app-fcm"],
            payloads["/umc-product/prod/app-fcm"],
        )

    def test_rejects_invalid_firebase_configuration_for_prod_and_dev(self) -> None:
        for env_file in (".env.prod", ".env.dev"):
            for configuration, message in (
                ("invalid-json", "must be valid JSON"),
                ('{"type":"authorized_user"}', "must be a service account"),
                ("[]", "must be a service account"),
            ):
                with self.subTest(env_file=env_file, configuration=configuration):
                    values = valid_worksheets()
                    values[env_file]["FIREBASE_CONFIGURATION"] = configuration

                    with self.assertRaisesRegex(uploader.BootstrapError, message):
                        uploader.validate_worksheet_values(values, "351284652562")

    def test_preview_has_no_firebase_source_or_worksheet_key(self) -> None:
        payloads = uploader.build_payloads(valid_worksheets())

        self.assertNotIn("/umc-product/preview/app-fcm", payloads)
        self.assertNotIn("FIREBASE_CONFIGURATION", uploader.expected_env_keys(".env.preview"))

    def test_rejects_shared_route53_credentials(self) -> None:
        for cert_manager_key, external_dns_key in (
            (
                "CERT_MANAGER_ROUTE53_ACCESS_KEY_ID",
                "EXTERNAL_DNS_ROUTE53_ACCESS_KEY_ID",
            ),
            (
                "CERT_MANAGER_ROUTE53_SECRET_ACCESS_KEY",
                "EXTERNAL_DNS_ROUTE53_SECRET_ACCESS_KEY",
            ),
        ):
            with self.subTest(external_dns_key=external_dns_key):
                values = valid_worksheets()
                values[".env.prod"][external_dns_key] = values[".env.prod"][
                    cert_manager_key
                ]
                with self.assertRaises(uploader.BootstrapError):
                    uploader.validate_worksheet_values(values, "351284652562")

    def test_rejects_reused_postgres_exporter_password(self) -> None:
        values = valid_worksheets()
        values[".env.prod"]["POSTGRES_EXPORTER_PASSWORD"] = values[".env.prod"][
            "POSTGRES_PASSWORD"
        ]

        with self.assertRaises(uploader.BootstrapError):
            uploader.validate_worksheet_values(values, "351284652562")

    def test_rejects_preview_exporter_password_reused_from_prod_or_preview_admin(self) -> None:
        for env_file, other_key in (
            (".env.prod", "POSTGRES_EXPORTER_PASSWORD"),
            (".env.preview", "POSTGRES_PASSWORD"),
        ):
            with self.subTest(env_file=env_file, other_key=other_key):
                values = valid_worksheets()
                values[".env.preview"]["POSTGRES_EXPORTER_PASSWORD"] = values[env_file][other_key]
                with self.assertRaisesRegex(
                    uploader.BootstrapError, "database passwords must differ"
                ):
                    uploader.validate_worksheet_values(values, "351284652562")

    def test_rejects_postgres_backup_password_reused_from_another_role(self) -> None:
        for other_key in ("POSTGRES_PASSWORD", "RO_PASSWORD", "POSTGRES_EXPORTER_PASSWORD"):
            with self.subTest(other_key=other_key):
                values = valid_worksheets()
                values[".env.prod"]["POSTGRES_BACKUP_PASSWORD"] = values[".env.prod"][
                    other_key
                ]
                with self.assertRaisesRegex(
                    uploader.BootstrapError, "database passwords must differ"
                ):
                    uploader.validate_worksheet_values(values, "351284652562")


# 비밀 payload는 stdin으로만 보내고 AWS 오류를 전달할 때도 원문에 든 값을 노출하지 않는다.
class AwsTransportTests(unittest.TestCase):
    def test_secret_payload_is_sent_only_through_stdin(self) -> None:
        sentinel = "SECRET_SENTINEL_MUST_NOT_ENTER_ARGV"
        spec = uploader.SecretSpec(
            "/umc-product/test/source",
            ".env.prod",
            (("token", "PREVIEW_GITHUB_TOKEN"),),
            "platform",
        )
        observed: dict[str, Any] = {}

        def fake_run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            observed["command"] = command
            observed["input"] = kwargs.get("input")
            return subprocess.CompletedProcess(
                command,
                0,
                stdout=json.dumps({"Name": spec.path}),
                stderr="",
            )

        with mock.patch.object(subprocess, "run", side_effect=fake_run):
            uploader.AwsCli("default", uploader.SEOUL_REGION).create_secret(
                spec, json.dumps({"token": sentinel})
            )

        command = observed["command"]
        self.assertIsInstance(command, list)
        self.assertNotIn(sentinel, " ".join(command))
        self.assertIn(sentinel, str(observed["input"]))
        self.assertIn("file:///dev/stdin", command)

    def test_aws_error_does_not_repeat_stderr(self) -> None:
        sentinel = "SECRET_SENTINEL_IN_AWS_ERROR"
        spec = uploader.SecretSpec(
            "/umc-product/test/source",
            ".env.prod",
            (("token", "PREVIEW_GITHUB_TOKEN"),),
            "platform",
        )
        failed = subprocess.CompletedProcess([], 1, stdout="", stderr=sentinel)
        aws = uploader.AwsCli("default", uploader.SEOUL_REGION)
        with mock.patch.object(aws, "run", return_value=failed):
            with self.assertRaises(uploader.BootstrapError) as raised:
                aws.create_secret(spec, json.dumps({"token": sentinel}))
        self.assertNotIn(sentinel, str(raised.exception))


if __name__ == "__main__":
    unittest.main()
