locals {
  corpus_contract          = jsondecode(file("${path.module}/account-contract.json"))
  corpus_replication       = one([for path in local.corpus_contract.shared_access.development_to_production_aws_write_paths : path if try(path.prefix, null) != null])
  lakehouse_replica        = one([for path in local.corpus_contract.shared_access.development_to_production_aws_write_paths : path if try(path.table_bucket, null) != null])
  lakehouse_replica_bucket = "arn:aws:s3tables:${local.corpus_contract.region}:${local.corpus_contract.accounts.production.id}:bucket/${local.lakehouse_replica.table_bucket}"
  corpus_production        = local.corpus_contract.accounts.production.id
  corpus_development       = local.corpus_contract.accounts.development.id
  corpus_region            = local.corpus_contract.region
  corpus_documents         = trimsuffix(local.corpus_replication.prefix, "/")
  corpus_key_alias         = "alias/nova-toll-corpus"
  corpus_dev_count         = var.environment == "development" ? 1 : 0
  corpus_prod_count        = var.environment == "production" ? 1 : 0
  corpus_lakehouse         = "nova-toll-lakehouse-${local.account_id}"
  corpus_bucket            = "nova-toll-corpus-${local.account_id}"
  corpus_bucket_arn        = "arn:aws:s3:::${local.corpus_bucket}"
  corpus_object_writes = [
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
  ]
}

locals {
  corpus_document_fields = [
    { name = "key", type = "string", required = true },
    { name = "version_id", type = "string", required = true },
    { name = "title", type = "string", required = false },
    { name = "publisher", type = "string", required = false },
    { name = "facilities", type = "string", required = false },
    { name = "status", type = "string", required = false },
    { name = "summary", type = "string", required = false },
    { name = "commuter", type = "boolean", required = false },
    { name = "effective_from", type = "string", required = false },
    { name = "effective_to", type = "string", required = false },
    { name = "supersedes", type = "string", required = false },
    { name = "citation", type = "string", required = false },
  ]
  corpus_key_statements = concat(
    [
      {
        Sid       = "EnableAccountIamPolicies"
        Effect    = "Allow"
        Principal = { AWS = "arn:aws:iam::${local.account_id}:root" }
        Action    = "kms:*"
        Resource  = "*"
      },
      {
        Sid       = "AllowS3TablesMaintenance"
        Effect    = "Allow"
        Principal = { Service = "maintenance.s3tables.amazonaws.com" }
        Action    = ["kms:GenerateDataKey", "kms:Decrypt"]
        Resource  = "*"
        Condition = { StringLike = { "kms:EncryptionContext:aws:s3:arn" = "arn:aws:s3tables:${local.corpus_region}:${local.account_id}:bucket/${local.corpus_lakehouse}/*" } }
      },
    ],
    [for statement in [{
      Sid       = "AllowDevelopmentReplicationToEncryptReplicas"
      Effect    = "Allow"
      Principal = { AWS = "arn:aws:iam::${local.corpus_development}:root" }
      Action    = ["kms:Encrypt", "kms:GenerateDataKey", "kms:Decrypt"]
      Resource  = "*"
      Condition = { ArnEquals = { "aws:PrincipalArn" = [local.corpus_replication.role, local.lakehouse_replica.role] } }
    }] : statement if local.corpus_prod_count == 1],
  )
}

resource "aws_kms_key" "corpus" {
  description             = "Nova Toll document corpus and lakehouse"
  enable_key_rotation     = true
  deletion_window_in_days = 30
  policy                  = jsonencode({ Version = "2012-10-17", Statement = local.corpus_key_statements })
}

resource "aws_kms_alias" "corpus" {
  name          = local.corpus_key_alias
  target_key_id = aws_kms_key.corpus.key_id
}

resource "aws_s3_bucket" "corpus" {
  bucket = local.corpus_bucket
}

resource "aws_s3_bucket_versioning" "corpus" {
  bucket = aws_s3_bucket.corpus.id
  versioning_configuration {
    status = "Enabled"
  }
}

resource "aws_s3_bucket_ownership_controls" "corpus" {
  bucket = aws_s3_bucket.corpus.id
  rule {
    object_ownership = "BucketOwnerEnforced"
  }
}

resource "aws_s3_bucket_public_access_block" "corpus" {
  bucket                  = aws_s3_bucket.corpus.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_server_side_encryption_configuration" "corpus" {
  bucket = aws_s3_bucket.corpus.id
  rule {
    bucket_key_enabled = true
    apply_server_side_encryption_by_default {
      sse_algorithm     = "aws:kms"
      kms_master_key_id = aws_kms_key.corpus.arn
    }
  }
}

locals {
  corpus_from_replication = {
    Principal = { AWS = "arn:aws:iam::${local.corpus_development}:root" }
    Condition = { ArnEquals = { "aws:PrincipalArn" = local.corpus_replication.role } }
  }
  corpus_bucket_statements = concat(
    [{
      Sid       = "DenyInsecureTransport"
      Effect    = "Deny"
      Principal = "*"
      Action    = "s3:*"
      Resource  = [local.corpus_bucket_arn, "${local.corpus_bucket_arn}/*"]
      Condition = { Bool = { "aws:SecureTransport" = "false" } }
    }],
    [for statement in [
      {
        Sid       = "DenyWritersOtherThanDevelopmentReplication"
        Effect    = "Deny"
        Principal = "*"
        Action    = local.corpus_object_writes
        Resource  = "${local.corpus_bucket_arn}/*"
        Condition = { ArnNotEquals = { "aws:PrincipalArn" = local.corpus_replication.role } }
      },
      merge(local.corpus_from_replication, {
        Sid    = "AllowDevelopmentReplication"
        Effect = "Allow"
        Action = [
          "s3:ReplicateObject",
          "s3:ReplicateDelete",
          "s3:ReplicateTags",
          "s3:ReplicateObjectAnnotation",
          "s3:ObjectOwnerOverrideToBucketOwner",
        ]
        Resource = "${local.corpus_bucket_arn}/${local.corpus_documents}/*"
      }),
      merge(local.corpus_from_replication, {
        Sid      = "AllowDevelopmentReplicationToReadVersioning"
        Effect   = "Allow"
        Action   = "s3:GetBucketVersioning"
        Resource = local.corpus_bucket_arn
      }),
    ] : statement if local.corpus_prod_count == 1],
  )
}

resource "aws_s3_bucket_policy" "corpus" {
  bucket = aws_s3_bucket.corpus.id
  policy = jsonencode({ Version = "2012-10-17", Statement = local.corpus_bucket_statements })
}

resource "aws_s3_bucket_notification" "corpus" {
  bucket      = aws_s3_bucket.corpus.id
  eventbridge = true
}

resource "aws_s3_bucket_metadata_configuration" "corpus" {
  bucket = aws_s3_bucket.corpus.id
  metadata_configuration {
    journal_table_configuration {
      record_expiration {
        expiration = "DISABLED"
      }
    }
    inventory_table_configuration {
      configuration_state = "ENABLED"
    }
  }
}

resource "aws_s3tables_table_bucket" "lakehouse" {
  name = local.corpus_lakehouse
  encryption_configuration = {
    sse_algorithm = "aws:kms"
    kms_key_arn   = aws_kms_key.corpus.arn
  }
}

resource "aws_s3tables_namespace" "lakehouse" {
  for_each         = toset(["silver", "gold"])
  namespace        = each.key
  table_bucket_arn = aws_s3tables_table_bucket.lakehouse.arn
}

moved {
  from = aws_s3tables_table.silver_documents
  to   = aws_s3tables_table.silver_documents[0]
}

resource "aws_s3tables_table" "silver_documents" {
  count            = local.corpus_dev_count
  name             = "documents"
  namespace        = aws_s3tables_namespace.lakehouse["silver"].namespace
  table_bucket_arn = aws_s3tables_table_bucket.lakehouse.arn
  format           = "ICEBERG"
  metadata {
    iceberg {
      schema {
        dynamic "field" {
          for_each = local.corpus_document_fields
          content {
            name     = field.value.name
            type     = field.value.type
            required = field.value.required
          }
        }
      }
    }
  }
  maintenance_configuration = {
    iceberg_compaction = {
      status   = "enabled"
      settings = { target_file_size_mb = 512 }
    }
    iceberg_snapshot_management = {
      status   = "enabled"
      settings = { max_snapshot_age_hours = 8760, min_snapshots_to_keep = 1 }
    }
  }
}

resource "aws_s3tables_table" "silver_quarantine" {
  count            = local.corpus_dev_count
  name             = "quarantine"
  namespace        = aws_s3tables_namespace.lakehouse["silver"].namespace
  table_bucket_arn = aws_s3tables_table_bucket.lakehouse.arn
  format           = "ICEBERG"
  metadata {
    iceberg {
      schema {
        dynamic "field" {
          for_each = ["key", "version_id", "problems"]
          content {
            name     = field.value
            type     = "string"
            required = true
          }
        }
      }
    }
  }
  maintenance_configuration = {
    iceberg_compaction = {
      status   = "enabled"
      settings = { target_file_size_mb = 512 }
    }
    iceberg_snapshot_management = {
      status   = "enabled"
      settings = { max_snapshot_age_hours = 8760, min_snapshots_to_keep = 1 }
    }
  }
}

resource "aws_s3tables_table" "silver_audit" {
  for_each = local.corpus_dev_count == 1 ? {
    documents_audit  = local.corpus_document_fields
    quarantine_audit = [for name in ["key", "version_id", "problems"] : { name = name, type = "string", required = true }]
  } : {}
  name             = each.key
  namespace        = aws_s3tables_namespace.lakehouse["silver"].namespace
  table_bucket_arn = aws_s3tables_table_bucket.lakehouse.arn
  format           = "ICEBERG"
  metadata {
    iceberg {
      schema {
        dynamic "field" {
          for_each = each.value
          content {
            name     = field.value.name
            type     = field.value.type
            required = field.value.required
          }
        }
      }
    }
  }
  maintenance_configuration = {
    iceberg_compaction = {
      status   = "enabled"
      settings = { target_file_size_mb = 512 }
    }
    iceberg_snapshot_management = {
      status   = "enabled"
      settings = { max_snapshot_age_hours = 168, min_snapshots_to_keep = 1 }
    }
  }
}

resource "aws_s3tables_table" "gold_documents" {
  count            = local.corpus_dev_count
  name             = "documents"
  namespace        = aws_s3tables_namespace.lakehouse["gold"].namespace
  table_bucket_arn = aws_s3tables_table_bucket.lakehouse.arn
  format           = "ICEBERG"
  metadata {
    iceberg {
      schema {
        dynamic "field" {
          for_each = concat(local.corpus_document_fields, [{ name = "silver_snapshot_id", type = "long", required = true }])
          content {
            name     = field.value.name
            type     = field.value.type
            required = field.value.required
          }
        }
      }
    }
  }
  maintenance_configuration = {
    iceberg_compaction = {
      status   = "enabled"
      settings = { target_file_size_mb = 512 }
    }
    iceberg_snapshot_management = {
      status   = "enabled"
      settings = { max_snapshot_age_hours = 8760, min_snapshots_to_keep = 1 }
    }
  }
}

data "aws_iam_policy_document" "lakehouse_replication_assume" {
  count = local.corpus_dev_count
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["replication.s3tables.amazonaws.com"]
    }
  }
}

resource "aws_iam_role" "lakehouse_replication" {
  count              = local.corpus_dev_count
  name               = element(split("/", local.lakehouse_replica.role), 1)
  assume_role_policy = data.aws_iam_policy_document.lakehouse_replication_assume[0].json
}

data "aws_iam_policy_document" "lakehouse_replication" {
  count = local.corpus_dev_count
  statement {
    sid = "ReadSourceTables"
    actions = [
      "s3tables:GetTable",
      "s3tables:GetTableMetadataLocation",
      "s3tables:GetTableMaintenanceConfiguration",
      "s3tables:GetTableData",
    ]
    resources = [aws_s3tables_table.silver_documents[0].arn, aws_s3tables_table.gold_documents[0].arn]
  }
  statement {
    sid       = "ListSourceTables"
    actions   = ["s3tables:ListTables"]
    resources = [aws_s3tables_table_bucket.lakehouse.arn]
  }
  statement {
    sid       = "CreateProductionReplicas"
    actions   = ["s3tables:CreateTable", "s3tables:CreateNamespace"]
    resources = [local.lakehouse_replica_bucket]
  }
  statement {
    sid = "WriteProductionReplicas"
    actions = [
      "s3tables:PutTableData",
      "s3tables:GetTableData",
      "s3tables:UpdateTableMetadataLocation",
      "s3tables:PutTableMaintenanceConfiguration",
    ]
    resources = ["${local.lakehouse_replica_bucket}/table/*"]
  }
  statement {
    sid       = "DecryptSourceTables"
    actions   = ["kms:Decrypt", "kms:GenerateDataKey"]
    resources = [aws_kms_key.corpus.arn]
    condition {
      test     = "StringLike"
      variable = "kms:EncryptionContext:aws:s3:arn"
      values   = ["${aws_s3tables_table_bucket.lakehouse.arn}/*"]
    }
  }
  statement {
    sid       = "EncryptProductionReplicas"
    actions   = ["kms:Encrypt", "kms:Decrypt", "kms:GenerateDataKey"]
    resources = ["arn:aws:kms:${local.corpus_region}:${local.corpus_production}:key/*"]
    condition {
      test     = "StringLike"
      variable = "kms:EncryptionContext:aws:s3:arn"
      values   = ["${local.lakehouse_replica_bucket}/*"]
    }
  }
}

resource "aws_iam_role_policy" "lakehouse_replication" {
  count  = local.corpus_dev_count
  name   = "replicate-silver-and-gold"
  role   = aws_iam_role.lakehouse_replication[0].id
  policy = data.aws_iam_policy_document.lakehouse_replication[0].json
}

resource "aws_s3tables_table_replication" "lakehouse" {
  for_each = local.corpus_dev_count == 1 ? {
    silver = aws_s3tables_table.silver_documents[0].arn
    gold   = aws_s3tables_table.gold_documents[0].arn
  } : {}
  table_arn = each.value
  role      = aws_iam_role.lakehouse_replication[0].arn
  rule {
    destination {
      destination_table_bucket_arn = local.lakehouse_replica_bucket
    }
  }
}

data "aws_iam_policy_document" "lakehouse_replicas" {
  count = local.corpus_prod_count
  statement {
    sid       = "DevelopmentCreatesReplicas"
    actions   = ["s3tables:CreateTable", "s3tables:CreateNamespace"]
    resources = [aws_s3tables_table_bucket.lakehouse.arn]
    principals {
      type        = "AWS"
      identifiers = ["arn:aws:iam::${local.corpus_development}:root"]
    }
    condition {
      test     = "ArnEquals"
      variable = "aws:PrincipalArn"
      values   = [local.lakehouse_replica.role]
    }
  }
  statement {
    sid = "DevelopmentWritesReplicas"
    actions = [
      "s3tables:PutTableData",
      "s3tables:GetTableData",
      "s3tables:UpdateTableMetadataLocation",
      "s3tables:PutTableMaintenanceConfiguration",
    ]
    resources = ["${aws_s3tables_table_bucket.lakehouse.arn}/table/*"]
    principals {
      type        = "AWS"
      identifiers = ["arn:aws:iam::${local.corpus_development}:root"]
    }
    condition {
      test     = "ArnEquals"
      variable = "aws:PrincipalArn"
      values   = [local.lakehouse_replica.role]
    }
  }
}

resource "aws_s3tables_table_bucket_policy" "lakehouse" {
  count            = local.corpus_prod_count
  table_bucket_arn = aws_s3tables_table_bucket.lakehouse.arn
  resource_policy  = data.aws_iam_policy_document.lakehouse_replicas[0].json
}

data "aws_iam_policy_document" "corpus_replication_assume" {
  count = local.corpus_dev_count
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["s3.amazonaws.com"]
    }
    condition {
      test     = "StringEquals"
      variable = "aws:SourceAccount"
      values   = [local.account_id]
    }
  }
}

resource "aws_iam_role" "corpus_replication" {
  count              = local.corpus_dev_count
  name               = element(split("/", local.corpus_replication.role), 1)
  assume_role_policy = data.aws_iam_policy_document.corpus_replication_assume[0].json
}

data "aws_iam_policy_document" "corpus_replication" {
  count = local.corpus_dev_count
  statement {
    sid       = "ReadReplicationConfiguration"
    actions   = ["s3:GetReplicationConfiguration", "s3:ListBucket"]
    resources = [local.corpus_bucket_arn]
  }
  statement {
    sid = "ReadDocumentsForReplication"
    actions = [
      "s3:GetObjectVersionForReplication",
      "s3:GetObjectVersionAcl",
      "s3:GetObjectVersionTagging",
      "s3:GetObjectVersionAnnotationForReplication",
    ]
    resources = ["${local.corpus_bucket_arn}/${local.corpus_documents}/*"]
  }
  statement {
    sid = "ReplicateDocumentsToProduction"
    actions = [
      "s3:ReplicateObject",
      "s3:ReplicateDelete",
      "s3:ReplicateTags",
      "s3:ReplicateObjectAnnotation",
      "s3:ObjectOwnerOverrideToBucketOwner",
    ]
    resources = ["arn:aws:s3:::${local.corpus_replication.bucket}/${local.corpus_documents}/*"]
  }
  statement {
    sid       = "DecryptDevelopmentDocuments"
    actions   = ["kms:Decrypt"]
    resources = [aws_kms_key.corpus.arn]
    condition {
      test     = "StringEquals"
      variable = "kms:ViaService"
      values   = ["s3.${local.corpus_region}.amazonaws.com"]
    }
  }
  statement {
    sid       = "EncryptProductionReplicas"
    actions   = ["kms:Encrypt", "kms:GenerateDataKey", "kms:Decrypt"]
    resources = ["arn:aws:kms:${local.corpus_region}:${local.corpus_production}:key/*"]
  }
}

resource "aws_iam_role_policy" "corpus_replication" {
  count  = local.corpus_dev_count
  name   = "replicate-documents"
  role   = aws_iam_role.corpus_replication[0].id
  policy = data.aws_iam_policy_document.corpus_replication[0].json
}

resource "aws_s3_bucket_replication_configuration" "corpus" {
  count      = local.corpus_dev_count
  depends_on = [aws_s3_bucket_versioning.corpus]
  bucket     = aws_s3_bucket.corpus.id
  role       = aws_iam_role.corpus_replication[0].arn

  rule {
    id       = local.corpus_documents
    priority = 1
    status   = "Enabled"
    filter {
      prefix = local.corpus_replication.prefix
    }
    delete_marker_replication {
      status = "Enabled"
    }
    source_selection_criteria {
      sse_kms_encrypted_objects {
        status = "Enabled"
      }
    }
    destination {
      bucket  = "arn:aws:s3:::${local.corpus_replication.bucket}"
      account = local.corpus_production
      access_control_translation {
        owner = "Destination"
      }
      encryption_configuration {
        replica_kms_key_id = "arn:aws:kms:${local.corpus_region}:${local.corpus_production}:${local.corpus_key_alias}"
      }
      metrics {
        status = "Enabled"
      }
    }
  }
}

data "aws_iam_policy_document" "corpus_workflow_assume" {
  for_each = local.corpus_dev_count == 1 ? {
    silver  = { environment = "factory", workflow = "factory-corpus-silver" }
    refresh = { environment = "factory", workflow = "factory-corpus-refresh" }
    chunks  = { environment = "development", workflow = "v2-development-corpus-chunks" }
  } : {}
  statement {
    sid     = "GitHubCorpus${title(each.key)}Workflow"
    actions = ["sts:AssumeRoleWithWebIdentity"]
    principals {
      type        = "Federated"
      identifiers = [aws_iam_openid_connect_provider.github.arn]
    }
    condition {
      test     = "StringEquals"
      variable = "token.actions.githubusercontent.com:aud"
      values   = ["sts.amazonaws.com"]
    }
    condition {
      test     = "StringEquals"
      variable = "token.actions.githubusercontent.com:sub"
      values   = ["repo:rhprasad0@91573985/nova-toll-budget-agent@1306930324:environment:${each.value.environment}"]
    }
    condition {
      test     = "StringEquals"
      variable = "token.actions.githubusercontent.com:job_workflow_ref"
      values   = ["rhprasad0/nova-toll-budget-agent/.github/workflows/${each.value.workflow}.yml@refs/heads/main"]
    }
  }
}

resource "aws_iam_role" "corpus_silver" {
  count                = local.corpus_dev_count
  name                 = "nova-toll-corpus-silver"
  assume_role_policy   = data.aws_iam_policy_document.corpus_workflow_assume["silver"].json
  max_session_duration = 3600
}

data "aws_iam_policy_document" "corpus_silver" {
  count = local.corpus_dev_count
  statement {
    sid       = "ListDocumentVersions"
    actions   = ["s3:ListBucketVersions"]
    resources = [local.corpus_bucket_arn]
    condition {
      test     = "StringLike"
      variable = "s3:prefix"
      values   = ["${local.corpus_documents}/*"]
    }
  }
  statement {
    sid       = "ReadProvenance"
    actions   = ["s3:GetObject", "s3:GetObjectVersion"]
    resources = ["${local.corpus_bucket_arn}/${local.corpus_documents}/*"]
  }
  statement {
    sid       = "ReadCatalogs"
    actions   = ["s3:GetObjectAnnotation", "s3:GetObjectVersionAnnotation"]
    resources = ["${local.corpus_bucket_arn}/${local.corpus_documents}/*"]
  }
  statement {
    sid       = "FindSilverDocuments"
    actions   = ["s3tables:GetTableBucket", "s3tables:GetNamespace"]
    resources = [aws_s3tables_table_bucket.lakehouse.arn]
  }
  statement {
    sid = "WriteLakehouseTables"
    actions = [
      "s3tables:GetTable",
      "s3tables:GetTableMetadataLocation",
      "s3tables:UpdateTableMetadataLocation",
      "s3tables:GetTableData",
      "s3tables:PutTableData",
    ]
    resources = concat(
      [aws_s3tables_table.silver_documents[0].arn, aws_s3tables_table.silver_quarantine[0].arn, aws_s3tables_table.gold_documents[0].arn],
      [for table in aws_s3tables_table.silver_audit : table.arn],
    )
  }
  statement {
    sid       = "ReadCatalogsWithCorpusKey"
    actions   = ["kms:Decrypt"]
    resources = [aws_kms_key.corpus.arn]
    condition {
      test     = "StringEquals"
      variable = "kms:EncryptionContext:aws:s3:arn"
      values   = [local.corpus_bucket_arn]
    }
  }
  statement {
    sid       = "WriteTablesWithCorpusKey"
    actions   = ["kms:Decrypt", "kms:GenerateDataKey"]
    resources = [aws_kms_key.corpus.arn]
    condition {
      test     = "StringLike"
      variable = "kms:EncryptionContext:aws:s3:arn"
      values   = ["${aws_s3tables_table_bucket.lakehouse.arn}/*"]
    }
  }
}

resource "aws_iam_role_policy" "corpus_silver" {
  count  = local.corpus_dev_count
  name   = "audit-silver-and-promote-gold"
  role   = aws_iam_role.corpus_silver[0].id
  policy = data.aws_iam_policy_document.corpus_silver[0].json
}

resource "aws_iam_role" "corpus_agent" {
  count                = local.corpus_dev_count
  name                 = "nova-toll-corpus-agent"
  assume_role_policy   = data.aws_iam_policy_document.factory_assume[0].json
  max_session_duration = 3600
}

data "aws_iam_policy_document" "corpus_agent" {
  count = local.corpus_dev_count
  statement {
    sid       = "ListDocuments"
    actions   = ["s3:ListBucket", "s3:ListBucketVersions"]
    resources = [local.corpus_bucket_arn]
    condition {
      test     = "StringLike"
      variable = "s3:prefix"
      values   = ["${local.corpus_documents}/*"]
    }
  }
  statement {
    sid = "WriteDocumentsAndCatalogs"
    actions = [
      "s3:GetObject",
      "s3:GetObjectVersion",
      "s3:PutObject",
      "s3:GetObjectAnnotation",
      "s3:GetObjectVersionAnnotation",
      "s3:ListObjectAnnotations",
      "s3:ListObjectVersionAnnotations",
      "s3:PutObjectAnnotation",
      "s3:PutObjectVersionAnnotation",
    ]
    resources = ["${local.corpus_bucket_arn}/${local.corpus_documents}/*"]
  }
  statement {
    sid       = "UseCorpusKey"
    actions   = ["kms:GenerateDataKey", "kms:Decrypt"]
    resources = [aws_kms_key.corpus.arn]
    condition {
      test     = "StringEquals"
      variable = "kms:ViaService"
      values   = ["s3.${local.corpus_region}.amazonaws.com"]
    }
    condition {
      test     = "StringEquals"
      variable = "kms:EncryptionContext:aws:s3:arn"
      values   = [local.corpus_bucket_arn]
    }
  }
}

resource "aws_iam_role_policy" "corpus_agent" {
  count  = local.corpus_dev_count
  name   = "write-corpus-documents"
  role   = aws_iam_role.corpus_agent[0].id
  policy = data.aws_iam_policy_document.corpus_agent[0].json
}

resource "aws_iam_role" "corpus_refresh" {
  count                = local.corpus_dev_count
  name                 = "nova-toll-corpus-refresh"
  assume_role_policy   = data.aws_iam_policy_document.corpus_workflow_assume["refresh"].json
  max_session_duration = 7200
}

resource "aws_iam_role_policy" "corpus_refresh" {
  count  = local.corpus_dev_count
  name   = "write-corpus-documents"
  role   = aws_iam_role.corpus_refresh[0].id
  policy = data.aws_iam_policy_document.corpus_agent[0].json
}

resource "aws_iam_role" "corpus_chunks" {
  count                = local.corpus_dev_count
  name                 = "nova-toll-corpus-chunks"
  assume_role_policy   = data.aws_iam_policy_document.corpus_workflow_assume["chunks"].json
  max_session_duration = 3600
}

data "aws_iam_policy_document" "corpus_chunks" {
  count = local.corpus_dev_count
  statement {
    sid       = "ReadDocuments"
    actions   = ["s3:GetObjectVersion"]
    resources = ["${local.corpus_bucket_arn}/${local.corpus_documents}/*"]
  }
  statement {
    sid       = "FindGoldDocuments"
    actions   = ["s3tables:GetTableBucket", "s3tables:GetNamespace"]
    resources = [aws_s3tables_table_bucket.lakehouse.arn]
  }
  statement {
    sid       = "ReadGoldDocuments"
    actions   = ["s3tables:GetTable", "s3tables:GetTableMetadataLocation", "s3tables:GetTableData"]
    resources = [aws_s3tables_table.gold_documents[0].arn]
  }
  statement {
    sid       = "DecryptWithCorpusKey"
    actions   = ["kms:Decrypt"]
    resources = [aws_kms_key.corpus.arn]
    condition {
      test     = "StringLike"
      variable = "kms:EncryptionContext:aws:s3:arn"
      values   = [local.corpus_bucket_arn, "${aws_s3tables_table_bucket.lakehouse.arn}/*"]
    }
  }
  statement {
    sid       = "EmbedWithTitan"
    actions   = ["bedrock:InvokeModel"]
    resources = ["arn:aws:bedrock:${local.corpus_region}::foundation-model/amazon.titan-embed-text-v2:0"]
  }
  statement {
    sid       = "ConnectAsChunksWriter"
    actions   = ["rds-db:connect"]
    resources = ["arn:aws:rds-db:${local.corpus_region}:${local.account_id}:dbuser:${aws_db_instance.main.resource_id}/corpus_chunks_writer"]
  }
}

resource "aws_iam_role_policy" "corpus_chunks" {
  count  = local.corpus_dev_count
  name   = "load-gold-into-pgvector"
  role   = aws_iam_role.corpus_chunks[0].id
  policy = data.aws_iam_policy_document.corpus_chunks[0].json
}

data "aws_iam_policy_document" "runtime_documents" {
  count = local.corpus_dev_count
  statement {
    sid       = "EmbedQueriesWithTitan"
    actions   = ["bedrock:InvokeModel"]
    resources = ["arn:aws:bedrock:${local.corpus_region}::foundation-model/amazon.titan-embed-text-v2:0"]
  }
  statement {
    sid       = "ConnectAsChunksReader"
    actions   = ["rds-db:connect"]
    resources = ["arn:aws:rds-db:${local.corpus_region}:${local.account_id}:dbuser:${aws_db_instance.main.resource_id}/corpus_chunks_reader"]
  }
}

resource "aws_iam_role_policy" "runtime_documents" {
  count  = local.corpus_dev_count
  name   = "search-toll-documents"
  role   = "nova-toll-v2-agentcore-runtime-dev"
  policy = data.aws_iam_policy_document.runtime_documents[0].json
}
