"""The document corpus and lakehouse (#963), read from root infra/'s plans."""

import json
from typing import Any

import pytest

from tests.infrastructure_support import REPO_ROOT

CATALOG = json.loads((REPO_ROOT / "v2/corpus/catalog.schema.json").read_text())

Plan = dict[str, dict[str, Any]]
CONTRACT = json.loads((REPO_ROOT / "infra/account-contract.json").read_text())
WRITE_PATH, LAKEHOUSE_PATH = CONTRACT["shared_access"][
    "development_to_production_aws_write_paths"
]
ROLE = WRITE_PATH["role"]
LAKEHOUSE_ROLE = LAKEHOUSE_PATH["role"]
PROD_LAKEHOUSE = (
    "arn:aws:s3tables:us-east-1:920534282028:bucket/nova-toll-lakehouse-920534282028"
)
DEV_BUCKET = "arn:aws:s3:::nova-toll-corpus-903859731897"
PROD_BUCKET = f"arn:aws:s3:::{WRITE_PATH['bucket']}"
OBJECT_WRITES = {
    "s3:PutObject",
    "s3:DeleteObject",
    "s3:DeleteObjectVersion",
    "s3:PutObjectAnnotation",
    "s3:PutObjectVersionAnnotation",
    "s3:DeleteObjectAnnotation",
    "s3:DeleteObjectVersionAnnotation",
    "s3:PutObjectTagging",
    "s3:PutObjectVersionTagging",
    "s3:ReplicateObject",
    "s3:ReplicateDelete",
    "s3:ReplicateTags",
    "s3:ReplicateObjectAnnotation",
    "s3:ObjectOwnerOverrideToBucketOwner",
}


def statements(plan: Plan, address: str) -> dict[str, dict[str, Any]]:
    return {s["sid"]: s for s in plan[address]["statement"]}


def conditions(statement: dict[str, Any]) -> dict[tuple[str, str], list[str]]:
    return {(c["test"], c["variable"]): c["values"] for c in statement["condition"]}


def policy(
    plan: Plan, address: str, attribute: str = "policy"
) -> dict[str, dict[str, Any]]:
    document = json.loads(plan[address][attribute])
    return {s["Sid"]: s for s in document["Statement"]}


def bucket_policy(plan: Plan) -> dict[str, dict[str, Any]]:
    return policy(plan, "aws_s3_bucket_policy.corpus")


def key_policy(plan: Plan) -> dict[str, dict[str, Any]]:
    return policy(plan, "aws_kms_key.corpus")


def test_contract_names_the_two_write_paths_into_the_production_lake() -> None:
    assert WRITE_PATH == {
        "role": "arn:aws:iam::903859731897:role/nova-toll-corpus-replication",
        "bucket": "nova-toll-corpus-920534282028",
        "prefix": "documents/",
        "purpose": "S3 replication of the document corpus",
    }
    assert LAKEHOUSE_PATH == {
        "role": "arn:aws:iam::903859731897:role/nova-toll-lakehouse-replication",
        "table_bucket": "nova-toll-lakehouse-920534282028",
        "tables": ["silver/documents", "gold/documents"],
        "purpose": "S3 Tables replication of the audited silver and gold documents",
    }
    assert CONTRACT["shared_access"]["development_to_production_aws_read_paths"] == []


def test_both_accounts_get_a_hardened_corpus_and_lakehouse(
    foundation_plans: dict[str, Plan],
) -> None:
    for account, plan in zip(
        ("903859731897", "920534282028"),
        (foundation_plans["development"], foundation_plans["production"]),
        strict=True,
    ):
        assert plan["aws_s3_bucket.corpus"]["bucket"] == f"nova-toll-corpus-{account}"
        assert plan["aws_s3_bucket_versioning.corpus"]["versioning_configuration"] == [
            {"status": "Enabled"}
        ]
        assert plan["aws_s3_bucket_ownership_controls.corpus"]["rule"] == [
            {"object_ownership": "BucketOwnerEnforced"}
        ]
        assert all(
            plan["aws_s3_bucket_public_access_block.corpus"][setting]
            for setting in (
                "block_public_acls",
                "block_public_policy",
                "ignore_public_acls",
                "restrict_public_buckets",
            )
        )
        (rule,) = plan["aws_s3_bucket_server_side_encryption_configuration.corpus"][
            "rule"
        ]
        assert rule["bucket_key_enabled"] is True
        assert (
            rule["apply_server_side_encryption_by_default"][0]["sse_algorithm"]
            == "aws:kms"
        )
        assert plan["aws_s3_bucket_notification.corpus"]["eventbridge"] is True
        (metadata,) = plan["aws_s3_bucket_metadata_configuration.corpus"][
            "metadata_configuration"
        ]
        assert (
            metadata["inventory_table_configuration"][0]["configuration_state"]
            == "ENABLED"
        )
        assert metadata["journal_table_configuration"]
        assert plan["aws_kms_alias.corpus"]["name"] == "alias/nova-toll-corpus"
        lakehouse = plan["aws_s3tables_table_bucket.lakehouse"]
        assert lakehouse["name"] == f"nova-toll-lakehouse-{account}"
        assert lakehouse["encryption_configuration"]["sse_algorithm"] == "aws:kms"
        assert {
            plan[f'aws_s3tables_namespace.lakehouse["{name}"]']["namespace"]
            for name in ("silver", "gold")
        } == {"silver", "gold"}
        assert sorted(a for a in plan if "s3tables_table." in a) == (
            [
                "aws_s3tables_table.gold_documents[0]",
                'aws_s3tables_table.silver_audit["documents_audit"]',
                'aws_s3tables_table.silver_audit["quarantine_audit"]',
                "aws_s3tables_table.silver_documents[0]",
                "aws_s3tables_table.silver_quarantine[0]",
            ]
            if account == "903859731897"
            else []
        )
        denied = bucket_policy(plan)["DenyInsecureTransport"]
        assert denied["Effect"] == "Deny" and denied["Action"] == "s3:*"
        assert denied["Condition"] == {"Bool": {"aws:SecureTransport": "false"}}


def test_replication_copies_only_documents_with_deletes_to_the_production_key(
    foundation_development_plan: Plan,
) -> None:
    replication = foundation_development_plan[
        "aws_s3_bucket_replication_configuration.corpus[0]"
    ]
    (rule,) = replication["rule"]
    assert rule["status"] == "Enabled"
    assert rule["filter"] == [{"and": [], "prefix": "documents/", "tag": []}]
    assert rule["delete_marker_replication"] == [{"status": "Enabled"}]
    assert rule["source_selection_criteria"][0]["sse_kms_encrypted_objects"] == [
        {"status": "Enabled"}
    ]
    (destination,) = rule["destination"]
    assert destination["bucket"] == PROD_BUCKET
    assert destination["account"] == "920534282028"
    assert destination["access_control_translation"] == [{"owner": "Destination"}]
    assert destination["encryption_configuration"] == [
        {
            "replica_kms_key_id": "arn:aws:kms:us-east-1:920534282028:alias/nova-toll-corpus"
        }
    ]
    assert destination["metrics"][0]["status"] == "Enabled"
    assert (
        foundation_development_plan["aws_iam_role.corpus_replication[0]"]["name"]
        == (ROLE.split("/")[-1])
    )

    policy = statements(
        foundation_development_plan,
        "data.aws_iam_policy_document.corpus_replication[0]",
    )
    assert (
        "s3:GetObjectVersionAnnotationForReplication"
        in policy["ReadDocumentsForReplication"]["actions"]
    )
    assert policy["ReadDocumentsForReplication"]["resources"] == [
        f"{DEV_BUCKET}/documents/*"
    ]
    replicate = policy["ReplicateDocumentsToProduction"]
    assert "s3:ReplicateObjectAnnotation" in replicate["actions"]
    assert replicate["resources"] == [f"{PROD_BUCKET}/documents/*"]
    assert set(policy["EncryptProductionReplicas"]["actions"]) == {
        "kms:Encrypt",
        "kms:GenerateDataKey",
        "kms:Decrypt",
    }


def test_production_corpus_admits_only_the_development_replication_role(
    foundation_production_plan: Plan,
) -> None:
    assert not any(
        "corpus_replication" in address
        or "corpus_agent" in address
        or "corpus_silver" in address
        for address in foundation_production_plan
    )
    assert (
        "aws_s3_bucket_replication_configuration.corpus[0]"
        not in foundation_production_plan
    )
    policy = bucket_policy(foundation_production_plan)
    assert set(policy) == {
        "DenyInsecureTransport",
        "DenyWritersOtherThanDevelopmentReplication",
        "AllowDevelopmentReplication",
        "AllowDevelopmentReplicationToReadVersioning",
    }

    deny = policy["DenyWritersOtherThanDevelopmentReplication"]
    assert deny["Effect"] == "Deny" and deny["Principal"] == "*"
    assert set(deny["Action"]) == OBJECT_WRITES
    assert deny["Resource"] == f"{PROD_BUCKET}/*"
    assert deny["Condition"] == {"ArnNotEquals": {"aws:PrincipalArn": ROLE}}

    for sid in (
        "AllowDevelopmentReplication",
        "AllowDevelopmentReplicationToReadVersioning",
    ):
        allow = policy[sid]
        assert allow["Effect"] == "Allow"
        assert allow["Principal"] == {"AWS": "arn:aws:iam::903859731897:root"}
        assert allow["Condition"] == {"ArnEquals": {"aws:PrincipalArn": ROLE}}
    assert (
        policy["AllowDevelopmentReplication"]["Resource"]
        == f"{PROD_BUCKET}/documents/*"
    )
    assert set(policy["AllowDevelopmentReplication"]["Action"]) < OBJECT_WRITES


def test_only_the_production_key_lets_development_replication_encrypt(
    foundation_plans: dict[str, Plan],
) -> None:
    production = key_policy(foundation_plans["production"])
    grant = production["AllowDevelopmentReplicationToEncryptReplicas"]
    assert grant["Principal"] == {"AWS": "arn:aws:iam::903859731897:root"}
    assert grant["Condition"] == {
        "ArnEquals": {"aws:PrincipalArn": [ROLE, LAKEHOUSE_ROLE]}
    }
    assert set(grant["Action"]) == {"kms:Encrypt", "kms:GenerateDataKey", "kms:Decrypt"}
    assert "AllowDevelopmentReplicationToEncryptReplicas" not in key_policy(
        foundation_plans["development"]
    )
    for account, run in (
        ("903859731897", "development"),
        ("920534282028", "production"),
    ):
        maintenance = key_policy(foundation_plans[run])["AllowS3TablesMaintenance"]
        assert maintenance["Principal"] == {
            "Service": "maintenance.s3tables.amazonaws.com"
        }
        assert maintenance["Condition"] == {
            "StringLike": {
                "kms:EncryptionContext:aws:s3:arn": (
                    f"arn:aws:s3tables:us-east-1:{account}:bucket/nova-toll-lakehouse-{account}/*"
                )
            }
        }


def test_development_silver_tables_hold_every_catalog_field_and_keep_a_year_of_snapshots(
    foundation_development_plan: Plan,
) -> None:
    tables = {
        name: foundation_development_plan[f"aws_s3tables_table.silver_{name}[0]"]
        for name in ("documents", "quarantine")
    }
    fields = {
        name: table["metadata"][0]["iceberg"][0]["schema"][0]["field"]
        for name, table in tables.items()
    }
    assert [f["name"] for f in fields["documents"] if f["required"]] == [
        "key",
        "version_id",
    ]
    assert {f["name"] for f in fields["documents"]} == {
        "key",
        "version_id",
        *CATALOG["properties"],
    }
    assert {f["name"]: f["type"] for f in fields["documents"]}["commuter"] == "boolean"
    assert [(f["name"], f["type"], f["required"]) for f in fields["quarantine"]] == [
        ("key", "string", True),
        ("version_id", "string", True),
        ("problems", "string", True),
    ]
    for name, table in tables.items():
        assert (table["namespace"], table["name"]) == ("silver", name)
        assert table["maintenance_configuration"] == {
            "iceberg_compaction": {
                "settings": {"target_file_size_mb": 512},
                "status": "enabled",
            },
            "iceberg_snapshot_management": {
                "settings": {
                    "max_snapshot_age_hours": 8760,
                    "min_snapshots_to_keep": 1,
                },
                "status": "enabled",
            },
        }


def test_each_corpus_role_trusts_only_its_own_workflow_on_main(
    foundation_plans: dict[str, Plan],
) -> None:
    for account, name, environment, workflow in (
        ("development", "silver", "factory", "factory-corpus-silver"),
        ("development", "refresh", "factory", "factory-corpus-refresh"),
        ("development", "chunks", "development", "v2-development-corpus-chunks"),
        ("production", "chunks", "production", "v2-production-corpus-chunks"),
    ):
        trust = foundation_plans[account][
            f'data.aws_iam_policy_document.corpus_workflow_assume["{name}"]'
        ]
        (statement,) = trust["statement"]
        assert conditions(statement) == {
            ("StringEquals", "token.actions.githubusercontent.com:aud"): [
                "sts.amazonaws.com"
            ],
            ("StringEquals", "token.actions.githubusercontent.com:sub"): [
                "repo:rhprasad0@91573985/nova-toll-budget-agent@1306930324"
                f":environment:{environment}"
            ],
            ("StringEquals", "token.actions.githubusercontent.com:job_workflow_ref"): [
                f"rhprasad0/nova-toll-budget-agent/.github/workflows/{workflow}.yml@refs/heads/main"
            ],
        }


@pytest.mark.parametrize(
    ("environment", "account", "bucket"),
    [
        ("development", "903859731897", DEV_BUCKET),
        ("production", "920534282028", PROD_BUCKET),
    ],
)
def test_corpus_chunks_role_only_reads_gold_embeds_with_titan_and_connects_as_its_writer(
    foundation_plans: dict[str, Plan], environment: str, account: str, bucket: str
) -> None:
    planned = foundation_plans[environment]
    role = planned["aws_iam_role.corpus_chunks[0]"]
    assert role["name"] == "nova-toll-corpus-chunks"
    assert "aws_iam_role_policy.corpus_chunks[0]" in planned
    granted = statements(planned, "data.aws_iam_policy_document.corpus_chunks[0]")
    assert {sid: s["actions"] for sid, s in granted.items()} == {
        "ReadDocuments": ["s3:GetObjectVersion"],
        "FindGoldDocuments": ["s3tables:GetNamespace", "s3tables:GetTableBucket"],
        "ReadGoldDocuments": [
            "s3tables:GetTable",
            "s3tables:GetTableData",
            "s3tables:GetTableMetadataLocation",
        ],
        "DecryptWithCorpusKey": ["kms:Decrypt"],
        "EmbedWithTitan": ["bedrock:InvokeModel"],
        "ConnectAsChunksWriter": ["rds-db:connect"],
    }
    assert granted["ReadDocuments"]["resources"] == [f"{bucket}/documents/*"]
    assert len(granted["ReadGoldDocuments"]["resources"]) == 1
    assert len(granted["FindGoldDocuments"]["resources"]) == 1
    (decrypts,) = granted["DecryptWithCorpusKey"]["condition"]
    assert (decrypts["test"], decrypts["variable"]) == (
        "StringLike",
        "kms:EncryptionContext:aws:s3:arn",
    )
    assert bucket in decrypts["values"] and len(decrypts["values"]) == 2
    assert granted["EmbedWithTitan"]["resources"] == [
        "arn:aws:bedrock:us-east-1::foundation-model/amazon.titan-embed-text-v2:0"
    ]
    assert granted["ConnectAsChunksWriter"]["resources"] == [
        f"arn:aws:rds-db:us-east-1:{account}:dbuser:db-RESOURCE/corpus_chunks_writer"
    ]


@pytest.mark.parametrize(
    ("plan_name", "account"),
    [("development_plan", "903859731897"), ("production_plan", "920534282028")],
)
def test_the_runtime_may_only_embed_queries_and_read_the_chunks(
    request: pytest.FixtureRequest, plan_name: str, account: str
) -> None:
    granted = policy(
        request.getfixturevalue(plan_name),
        'aws_iam_role_policy.runtime_documents["search-toll-documents"]',
    )
    assert {sid: (s["Action"], s["Resource"]) for sid, s in granted.items()} == {
        "EmbedQueriesWithTitan": (
            "bedrock:InvokeModel",
            "arn:aws:bedrock:us-east-1::foundation-model/amazon.titan-embed-text-v2:0",
        ),
        "ConnectAsChunksReader": (
            "rds-db:connect",
            f"arn:aws:rds-db:us-east-1:{account}:dbuser:db-0/corpus_chunks_reader",
        ),
    }


def test_corpus_silver_role_reads_documents_and_writes_only_silver_tables(
    foundation_development_plan: Plan,
) -> None:
    policy = statements(
        foundation_development_plan, "data.aws_iam_policy_document.corpus_silver[0]"
    )
    actions = {action for s in policy.values() for action in s["actions"]}
    assert {a for a in actions if a.startswith("s3:")} == {
        "s3:ListBucketVersions",
        "s3:GetObject",
        "s3:GetObjectVersion",
        "s3:GetObjectAnnotation",
        "s3:GetObjectVersionAnnotation",
    }
    for sid in ("ReadProvenance", "ReadCatalogs"):
        assert policy[sid]["resources"] == [f"{DEV_BUCKET}/documents/*"]
    assert "s3tables:PutTableData" in policy["WriteLakehouseTables"]["actions"]
    assert len(policy["WriteLakehouseTables"]["resources"]) == 5


def test_development_replicates_only_silver_and_gold_documents_to_production(
    foundation_plans: dict[str, Plan],
) -> None:
    development = foundation_plans["development"]
    replications = {
        address: change
        for address, change in development.items()
        if address.startswith("aws_s3tables_table_replication.")
    }
    assert set(replications) == {
        'aws_s3tables_table_replication.lakehouse["silver"]',
        'aws_s3tables_table_replication.lakehouse["gold"]',
    }
    for change in replications.values():
        assert change["rule"] == [
            {"destination": [{"destination_table_bucket_arn": PROD_LAKEHOUSE}]}
        ]
    gold = development["aws_s3tables_table.gold_documents[0]"]
    assert (gold["namespace"], gold["name"]) == ("gold", "documents")
    fields = gold["metadata"][0]["iceberg"][0]["schema"][0]["field"]
    assert fields[-1] == {
        "name": "silver_snapshot_id",
        "type": "long",
        "required": True,
    }
    assert [f["name"] for f in fields[:-1]] == [
        f["name"]
        for f in development["aws_s3tables_table.silver_documents[0]"]["metadata"][0][
            "iceberg"
        ][0]["schema"][0]["field"]
    ]

    role = development["aws_iam_role.lakehouse_replication[0]"]
    assert role["name"] == "nova-toll-lakehouse-replication"
    granted = statements(
        development, "data.aws_iam_policy_document.lakehouse_replication[0]"
    )
    assert granted["CreateProductionReplicas"]["resources"] == [PROD_LAKEHOUSE]
    assert granted["WriteProductionReplicas"]["resources"] == [
        f"{PROD_LAKEHOUSE}/table/*"
    ]
    assert not any(
        action.startswith("s3tables:Delete")
        for statement in granted.values()
        for action in statement["actions"]
    )

    production = foundation_plans["production"]
    assert not any(a.startswith("aws_s3tables_table_replication.") for a in production)
    replicas = statements(
        production, "data.aws_iam_policy_document.lakehouse_replicas[0]"
    )
    for statement in replicas.values():
        assert statement["principals"] == [
            {"type": "AWS", "identifiers": ["arn:aws:iam::903859731897:root"]}
        ]
        assert statement["condition"] == [
            {
                "test": "ArnEquals",
                "variable": "aws:PrincipalArn",
                "values": [LAKEHOUSE_ROLE],
            }
        ]
    assert set(replicas["DevelopmentCreatesReplicas"]["actions"]) == {
        "s3tables:CreateTable",
        "s3tables:CreateNamespace",
    }
    assert "aws_s3tables_table_bucket_policy.lakehouse[0]" in production
    assert "aws_s3tables_table_bucket_policy.lakehouse[0]" not in development


def test_corpus_agent_and_refresh_roles_write_documents_and_catalogs_but_deletes_nothing(
    foundation_plans: dict[str, Plan],
) -> None:
    development = foundation_plans["development"]
    role = development["aws_iam_role.corpus_agent[0]"]
    assert (role["name"], role["max_session_duration"]) == (
        "nova-toll-corpus-agent",
        3600,
    )
    refresh = development["aws_iam_role.corpus_refresh[0]"]
    assert (refresh["name"], refresh["max_session_duration"]) == (
        "nova-toll-corpus-refresh",
        7200,
    )
    assert "aws_iam_role_policy.corpus_refresh[0]" in development
    granted = statements(development, "data.aws_iam_policy_document.corpus_agent[0]")
    assert set(granted) == {
        "ListDocuments",
        "WriteDocumentsAndCatalogs",
        "UseCorpusKey",
    }
    documents = f"arn:aws:s3:::nova-toll-corpus-903859731897/{WRITE_PATH['prefix']}*"
    assert granted["WriteDocumentsAndCatalogs"]["resources"] == [documents]
    assert {"s3:PutObject", "s3:PutObjectAnnotation"} <= set(
        granted["WriteDocumentsAndCatalogs"]["actions"]
    )
    actions = [a for statement in granted.values() for a in statement["actions"]]
    assert not [a for a in actions if "Delete" in a or a.startswith("s3:Replicate")]
    assert not any(
        a.startswith(("aws_iam_role.corpus_agent", "aws_iam_role.corpus_refresh"))
        for a in foundation_plans["production"]
    )
