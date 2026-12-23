locals {
  markets_count = local.is_production ? 0 : 1
  markets_name  = "tollchat-v2-markets-publisher${local.suffix}"
  markets_key   = "releases/live/markets.json"
  markets_zip   = var.markets_package_path != "" ? var.markets_package_path : data.archive_file.placeholder.output_path
  markets_hash  = var.markets_package_path != "" ? filebase64sha256(var.markets_package_path) : data.archive_file.placeholder.output_base64sha256
}

resource "aws_cloudwatch_log_group" "markets" {
  count             = local.markets_count
  name              = "/aws/lambda/${local.markets_name}"
  retention_in_days = local.log_retention_days
}

resource "aws_iam_role" "markets" {
  count              = local.markets_count
  name               = local.markets_name
  assume_role_policy = data.aws_iam_policy_document.lambda_assume.json
}

resource "aws_iam_role_policy_attachment" "markets_vpc" {
  count      = local.markets_count
  role       = aws_iam_role.markets[0].name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AWSLambdaVPCAccessExecutionRole"
}

data "aws_iam_policy_document" "markets" {
  statement {
    sid       = "ConnectAsPricingReader"
    actions   = ["rds-db:connect"]
    resources = ["arn:aws:rds-db:${data.aws_region.current.region}:${data.aws_caller_identity.current.account_id}:dbuser:${var.foundation.db_instance.resource_id}/${local.database_roles.reader}"]
  }

  statement {
    sid       = "PublishSnapshot"
    actions   = ["s3:PutObject"]
    resources = ["${aws_s3_bucket.site.arn}/${local.markets_key}"]
  }

  statement {
    sid       = "SnapshotEncryption"
    actions   = ["kms:GenerateDataKey"]
    resources = [aws_kms_key.site.arn]
    condition {
      test     = "StringEquals"
      variable = "kms:ViaService"
      values   = ["s3.${data.aws_region.current.region}.amazonaws.com"]
    }
    condition {
      test     = "StringEquals"
      variable = "kms:EncryptionContext:aws:s3:arn"
      values   = [aws_s3_bucket.site.arn]
    }
  }
}

resource "aws_iam_role_policy" "markets" {
  count  = local.markets_count
  name   = local.markets_name
  role   = aws_iam_role.markets[0].id
  policy = data.aws_iam_policy_document.markets.json
}

resource "aws_security_group" "markets" {
  count       = local.markets_count
  name        = local.markets_name
  description = "v2 markets publisher Lambda ENIs"
  vpc_id      = var.foundation.vpc_id
}

resource "aws_vpc_security_group_ingress_rule" "rds_from_markets" {
  count                        = local.markets_count
  security_group_id            = var.foundation.rds_security_group_id
  description                  = "v2 markets publisher Lambda"
  referenced_security_group_id = aws_security_group.markets[0].id
  from_port                    = 5432
  to_port                      = 5432
  ip_protocol                  = "tcp"
}

resource "aws_vpc_security_group_egress_rule" "markets_to_rds" {
  count                        = local.markets_count
  security_group_id            = aws_security_group.markets[0].id
  description                  = "RDS only"
  referenced_security_group_id = var.foundation.rds_security_group_id
  from_port                    = 5432
  to_port                      = 5432
  ip_protocol                  = "tcp"
}

resource "aws_vpc_security_group_egress_rule" "markets_to_s3" {
  count             = local.markets_count
  security_group_id = aws_security_group.markets[0].id
  description       = "S3 gateway endpoint"
  prefix_list_id    = data.aws_prefix_list.s3.id
  from_port         = 443
  to_port           = 443
  ip_protocol       = "tcp"
}

resource "aws_lambda_function" "markets" {
  count         = local.markets_count
  function_name = local.markets_name
  role          = aws_iam_role.markets[0].arn
  runtime       = "python3.13"
  handler       = "handler.handler"
  architectures = ["x86_64"]
  timeout       = 300
  memory_size   = 512

  filename         = local.markets_zip
  source_code_hash = local.markets_hash

  reserved_concurrent_executions = 1

  vpc_config {
    subnet_ids         = [var.foundation.private_subnet_ids.a, var.foundation.private_subnet_ids.c]
    security_group_ids = [aws_security_group.markets[0].id]
  }

  environment {
    variables = {
      DB_HOST        = var.foundation.db_instance.address
      DB_PORT        = tostring(var.foundation.db_instance.port)
      DB_NAME        = local.database_name
      DB_USER        = local.database_roles.reader
      MARKETS_BUCKET = aws_s3_bucket.site.id
      MARKETS_KEY    = local.markets_key
    }
  }

  depends_on = [
    aws_cloudwatch_log_group.markets,
    aws_iam_role_policy_attachment.markets_vpc,
    aws_iam_role_policy.markets,
  ]
}

resource "aws_lambda_function_event_invoke_config" "markets" {
  count                        = local.markets_count
  function_name                = aws_lambda_function.markets[0].function_name
  maximum_retry_attempts       = 0
  maximum_event_age_in_seconds = 300
}

resource "aws_cloudwatch_event_rule" "markets" {
  count               = local.markets_count
  name                = local.markets_name
  schedule_expression = "rate(5 minutes)"
  state               = "ENABLED"
}

resource "aws_lambda_permission" "markets" {
  count         = local.markets_count
  statement_id  = "ScheduledMarketsPublication"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.markets[0].function_name
  principal     = "events.amazonaws.com"
  source_arn    = aws_cloudwatch_event_rule.markets[0].arn
}

resource "aws_cloudwatch_event_target" "markets" {
  count      = local.markets_count
  rule       = aws_cloudwatch_event_rule.markets[0].name
  target_id  = "markets-publisher"
  arn        = aws_lambda_function.markets[0].arn
  input      = "{}"
  depends_on = [aws_lambda_permission.markets]
}

resource "aws_cloudwatch_metric_alarm" "markets_errors" {
  count               = local.markets_count
  alarm_name          = "${local.markets_name}-errors"
  alarm_description   = "Markets snapshot publication failed for three consecutive runs."
  namespace           = "AWS/Lambda"
  metric_name         = "Errors"
  dimensions          = { FunctionName = local.markets_name }
  statistic           = "Sum"
  period              = 300
  evaluation_periods  = 3
  datapoints_to_alarm = 3
  threshold           = 1
  comparison_operator = "GreaterThanOrEqualToThreshold"
  treat_missing_data  = "notBreaching"
  alarm_actions       = [var.foundation.alerts_topic_arn]
}
