# AWS access for the local factory's thin client (v2/plans/FACTORY-SPEC.md, AWS
# credentials). Development only. The machine presents an X.509 certificate to IAM
# Roles Anywhere and gets one-hour credentials for this role; it holds no access key.
# Only the FinOps report's billing reader, below, exists in production too.
locals {
  factory_count = var.environment == "development" ? 1 : 0
  # The one end-entity certificate the CA issues; its key never leaves the thin client.
  factory_certificate_cn  = "factory"
  factory_token_parameter = "/nova-toll/factory/claude-code-oauth-token"
  factory_database_user   = "phoenix_factory"
  factory_sandbox_users   = ["factory_sandbox", "factory_sandbox_reader"]
  factory_tollchat_users  = ["tollchat_agent_development", "pricing_caller_development"]
}

resource "aws_rolesanywhere_trust_anchor" "factory" {
  count   = local.factory_count
  name    = "tollchat-factory"
  enabled = true
  source {
    source_type = "CERTIFICATE_BUNDLE"
    source_data {
      # Public CA certificate, inline so the release manifest's *.tf digests cover it.
      # Its key stays on Ryan's workstation.
      x509_certificate_data = <<-EOT
        -----BEGIN CERTIFICATE-----
        MIIBgjCCASmgAwIBAgIUJoyEx/P8vFa+v6nOhXK8MpZyPcYwCgYIKoZIzj0EAwIw
        HjEcMBoGA1UEAwwTVG9sbENoYXQgZmFjdG9yeSBDQTAeFw0yNjExMTQyMDIwMzla
        Fw0zMTExMTMyMDIwMzlaMB4xHDAaBgNVBAMME1RvbGxDaGF0IGZhY3RvcnkgQ0Ew
        WTATBgcqhkjOPQIBBggqhkjOPQMBBwNCAAT2IBtHqDAKqV9mWd5hFTR5sQGXx7aa
        M0FhevuT5lLMoe4/WPuVsVDilo8+Tyeyu5jAA4MZrHLtVbM/WAogGcODo0UwQzAS
        BgNVHRMBAf8ECDAGAQH/AgEAMA4GA1UdDwEB/wQEAwIBBjAdBgNVHQ4EFgQUC/CS
        A+GMIf3749qzAAbflncdk/UwCgYIKoZIzj0EAwIDRwAwRAIgaGIauLD6zv7Hg0VG
        HS18BJyXztL98+sDW7LfVlrki/8CIBL1flgNmoG08dxEuzGlakZtbZDlB+g3jJQv
        UKe4Zhrj
        -----END CERTIFICATE-----
      EOT
    }
  }
}

data "aws_iam_policy_document" "factory_assume" {
  count = local.factory_count
  statement {
    actions = ["sts:AssumeRole", "sts:TagSession", "sts:SetSourceIdentity"]
    principals {
      type        = "Service"
      identifiers = ["rolesanywhere.amazonaws.com"]
    }
    condition {
      test     = "StringEquals"
      variable = "aws:PrincipalTag/x509Subject/CN"
      values   = [local.factory_certificate_cn]
    }
    condition {
      test     = "ArnEquals"
      variable = "aws:SourceArn"
      values   = [aws_rolesanywhere_trust_anchor.factory[0].arn]
    }
  }
}

resource "aws_iam_role" "factory" {
  count                = local.factory_count
  name                 = "tollchat-factory"
  assume_role_policy   = data.aws_iam_policy_document.factory_assume[0].json
  max_session_duration = 3600
}

data "aws_iam_policy_document" "factory" {
  count = local.factory_count
  statement {
    sid     = "ReadSubscriptionToken"
    actions = ["ssm:GetParameter"]
    # Not managed here: a Terraform-managed SecureString's value lands in state.
    resources = ["arn:aws:ssm:${local.development_delivery_region}:${local.development_delivery_account_id}:parameter${local.factory_token_parameter}"]
  }
  statement {
    sid       = "ArchiveFactoryTraces"
    actions   = ["s3:PutObject", "s3:AbortMultipartUpload"]
    resources = ["${local.development_delivery_measurement_bucket_arn}/factory-traces/*"]
  }
  statement {
    # Decrypt is for multipart uploads; without s3:GetObject it reads nothing.
    sid       = "EncryptFactoryTraces"
    actions   = ["kms:GenerateDataKey", "kms:Decrypt"]
    resources = [local.development_delivery_measurement_key_arn]
    condition {
      test     = "StringEquals"
      variable = "kms:ViaService"
      values   = ["s3.${local.development_delivery_region}.amazonaws.com"]
    }
    condition {
      # The bucket uses an S3 Bucket Key, so the context is the bucket ARN.
      test     = "StringEquals"
      variable = "kms:EncryptionContext:aws:s3:arn"
      values   = [local.development_delivery_measurement_bucket_arn]
    }
  }
  statement {
    sid       = "ConnectFactoryDatabases"
    actions   = ["rds-db:connect"]
    resources = [for user in concat([local.factory_database_user], local.factory_sandbox_users, local.factory_tollchat_users) : "arn:aws:rds-db:us-east-1:${data.aws_caller_identity.current.account_id}:dbuser:${aws_db_instance.main.resource_id}/${user}"]
  }
}

resource "aws_iam_role_policy" "factory" {
  count  = local.factory_count
  name   = "tollchat-factory"
  role   = aws_iam_role.factory[0].id
  policy = data.aws_iam_policy_document.factory[0].json
}

resource "aws_rolesanywhere_profile" "factory" {
  count            = local.factory_count
  name             = "tollchat-factory"
  enabled          = true
  role_arns        = [aws_iam_role.factory[0].arn, aws_iam_role.corpus_agent[0].arn]
  duration_seconds = 3600
}

data "aws_iam_policy_document" "factory_log_scan_assume" {
  count = local.factory_count

  statement {
    sid     = "GitHubFactoryLogScanWorkflow"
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
      values   = ["repo:rhprasad0@91573985/nova-toll-budget-agent@1306930324:environment:factory"]
    }

    condition {
      test     = "StringEquals"
      variable = "token.actions.githubusercontent.com:job_workflow_ref"
      values   = ["rhprasad0/nova-toll-budget-agent/.github/workflows/factory-log-scan.yml@refs/heads/main"]
    }
  }
}

resource "aws_iam_role" "factory_log_scan" {
  count                = local.factory_count
  name                 = "nova-toll-factory-log-scan"
  assume_role_policy   = data.aws_iam_policy_document.factory_log_scan_assume[0].json
  max_session_duration = 3600
}

resource "aws_iam_role_policy" "factory_log_scan" {
  count = local.factory_count
  name  = "read-development-errors"
  role  = aws_iam_role.factory_log_scan[0].id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid    = "QueryTollChatLogs"
        Effect = "Allow"
        Action = "logs:StartQuery"
        Resource = [for prefix in [
          "/aws/bedrock-agentcore/runtimes/nova_toll_v2_development",
          "/aws/lambda/tollchat-v2-",
          "/aws/lambda/toll-v2-pricing-loader-dev",
          "/aws/lambda/toll-fetcher",
          "/aws/lambda/road-feed-fetcher",
        ] : "arn:aws:logs:us-east-1:${data.aws_caller_identity.current.account_id}:log-group:${prefix}*"]
      },
      {
        Sid      = "FindLogGroupsAndReadResults"
        Effect   = "Allow"
        Action   = ["logs:DescribeLogGroups", "logs:GetQueryResults"]
        Resource = "*"
      },
    ]
  })
}

data "aws_iam_policy_document" "factory_finops_assume" {
  statement {
    sid     = "GitHubFactoryFinopsWorkflow"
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
      values   = ["repo:rhprasad0@91573985/nova-toll-budget-agent@1306930324:environment:factory"]
    }

    condition {
      test     = "StringEquals"
      variable = "token.actions.githubusercontent.com:job_workflow_ref"
      values   = ["rhprasad0/nova-toll-budget-agent/.github/workflows/factory-finops.yml@refs/heads/main"]
    }
  }
}

resource "aws_iam_role" "factory_finops" {
  name                 = "nova-toll-factory-finops"
  assume_role_policy   = data.aws_iam_policy_document.factory_finops_assume.json
  max_session_duration = 3600
}

resource "aws_iam_role_policy" "factory_finops" {
  name = "read-account-billing"
  role = aws_iam_role.factory_finops.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid      = "ReadAccountBilling"
      Effect   = "Allow"
      Action   = "ce:GetCostAndUsage"
      Resource = "*"
    }]
  })
}

data "aws_iam_policy_document" "factory_remediate_assume" {
  count = local.factory_count

  statement {
    sid     = "GitHubFactoryRemediateWorkflow"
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
      values   = ["repo:rhprasad0@91573985/nova-toll-budget-agent@1306930324:environment:factory"]
    }

    condition {
      test     = "StringEquals"
      variable = "token.actions.githubusercontent.com:job_workflow_ref"
      values   = ["rhprasad0/nova-toll-budget-agent/.github/workflows/factory-remediate.yml@refs/heads/main"]
    }
  }
}

resource "aws_iam_role" "factory_remediate" {
  count                = local.factory_count
  name                 = "nova-toll-factory-remediate"
  assume_role_policy   = data.aws_iam_policy_document.factory_remediate_assume[0].json
  max_session_duration = 3600
}

resource "aws_iam_role_policy" "factory_remediate" {
  count = local.factory_count
  name  = "assess-and-backfill-toll-fetcher"
  role  = aws_iam_role.factory_remediate[0].id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid    = "ReadFetcherAndLoaderLogs"
        Effect = "Allow"
        Action = "logs:FilterLogEvents"
        Resource = [for name in ["toll-fetcher", "road-feed-fetcher", "toll-v2-pricing-loader-dev"] :
          "arn:aws:logs:us-east-1:${data.aws_caller_identity.current.account_id}:log-group:/aws/lambda/${name}:*"
        ]
      },
      {
        Sid      = "ReadMetricsAndAlarms"
        Effect   = "Allow"
        Action   = ["cloudwatch:GetMetricStatistics", "cloudwatch:DescribeAlarms"]
        Resource = "*"
      },
      {
        Sid    = "InspectAndBackfillFetcher"
        Effect = "Allow"
        Action = ["lambda:GetFunctionConfiguration", "lambda:GetFunctionConcurrency", "lambda:InvokeFunction"]
        Resource = [for name in concat([aws_lambda_function.fetcher.function_name], aws_lambda_function.road_feed_fetcher[*].function_name) :
          "arn:aws:lambda:us-east-1:${data.aws_caller_identity.current.account_id}:function:${name}"
        ]
      },
    ]
  })
}

output "factory" {
  description = "What the thin client's aws_signing_helper configuration needs; null outside development."
  value = local.factory_count == 1 ? {
    trust_anchor_arn = aws_rolesanywhere_trust_anchor.factory[0].arn
    profile_arn      = aws_rolesanywhere_profile.factory[0].arn
    role_arn         = aws_iam_role.factory[0].arn
    token_parameter  = local.factory_token_parameter
  } : null
}
