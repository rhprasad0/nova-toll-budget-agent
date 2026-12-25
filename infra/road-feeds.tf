locals {
  road_feeds = var.environment == "development" ? {
    travel-times = {
      token_parameter    = "/nova-toll/travel-times"
      schedule           = "cron(* * * * ? *)"
      min_polls_in_15min = 8
    }
  } : {}
  road_feed_dev_count = var.environment == "development" ? 1 : 0
  road_feed_fetcher   = "road-feed-fetcher"
}

resource "aws_cloudwatch_log_group" "road_feed_fetcher" {
  count             = local.road_feed_dev_count
  name              = "/aws/lambda/${local.road_feed_fetcher}"
  retention_in_days = 30
}

resource "aws_iam_role" "road_feed_fetcher" {
  count              = local.road_feed_dev_count
  name               = local.road_feed_fetcher
  assume_role_policy = data.aws_iam_policy_document.lambda_assume.json
}

resource "aws_iam_role_policy_attachment" "road_feed_fetcher_basic" {
  count      = local.road_feed_dev_count
  role       = aws_iam_role.road_feed_fetcher[0].name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole"
}

data "aws_iam_policy_document" "road_feed_fetcher" {
  count = local.road_feed_dev_count

  statement {
    sid       = "PutRawObjects"
    actions   = ["s3:PutObject"]
    resources = [for feed in keys(local.road_feeds) : "arn:aws:s3:::nova-toll-raw-${local.account_id}/raw/feed=${feed}/*"]
  }

  statement {
    sid       = "FindMissingPolls"
    actions   = ["s3:ListBucket"]
    resources = ["arn:aws:s3:::nova-toll-raw-${local.account_id}"]
    condition {
      test     = "StringLike"
      variable = "s3:prefix"
      values   = [for feed in keys(local.road_feeds) : "raw/feed=${feed}/*"]
    }
  }

  statement {
    sid       = "EncryptRawObjects"
    actions   = ["kms:Encrypt", "kms:GenerateDataKey"]
    resources = [aws_kms_key.raw.arn]
  }

  statement {
    sid       = "ReadTokens"
    actions   = ["ssm:GetParameter"]
    resources = [for feed in local.road_feeds : "arn:aws:ssm:${data.aws_region.current.region}:${local.account_id}:parameter${feed.token_parameter}"]
  }

  statement {
    sid       = "PutPollMetric"
    actions   = ["cloudwatch:PutMetricData"]
    resources = ["*"]
    condition {
      test     = "StringEquals"
      variable = "cloudwatch:namespace"
      values   = ["NovaToll"]
    }
  }
}

resource "aws_iam_role_policy" "road_feed_fetcher" {
  count  = local.road_feed_dev_count
  name   = local.road_feed_fetcher
  role   = aws_iam_role.road_feed_fetcher[0].id
  policy = data.aws_iam_policy_document.road_feed_fetcher[0].json
}

resource "aws_lambda_function" "road_feed_fetcher" {
  count         = local.road_feed_dev_count
  function_name = local.road_feed_fetcher
  role          = aws_iam_role.road_feed_fetcher[0].arn
  runtime       = "python3.13"
  handler       = "handler.handler"
  timeout       = 110
  memory_size   = 512

  filename         = local.fetcher_zip_path
  source_code_hash = local.fetcher_zip_hash

  environment {
    variables = merge(
      {
        RAW_BUCKET      = aws_s3_bucket.raw.bucket
        RAW_KMS_KEY_ARN = aws_kms_key.raw.arn
      },
      { for feed, config in local.road_feeds : "${upper(replace(feed, "-", "_"))}_TOKEN_PARAM" => config.token_parameter },
    )
  }

  depends_on = [aws_cloudwatch_log_group.road_feed_fetcher]
}

resource "aws_lambda_function_event_invoke_config" "road_feed_fetcher" {
  count                        = local.road_feed_dev_count
  function_name                = aws_lambda_function.road_feed_fetcher[0].function_name
  maximum_retry_attempts       = 1
  maximum_event_age_in_seconds = 240
}

resource "aws_cloudwatch_event_rule" "road_feed" {
  for_each            = local.road_feeds
  name                = "road-feed-poll-${each.key}"
  schedule_expression = each.value.schedule
}

resource "aws_cloudwatch_event_target" "road_feed" {
  for_each = local.road_feeds
  rule     = aws_cloudwatch_event_rule.road_feed[each.key].name
  arn      = aws_lambda_function.road_feed_fetcher[0].arn

  input_transformer {
    input_paths    = { time = "$.time" }
    input_template = "{\"feeds\":[\"${each.key}\"],\"time\":<time>}"
  }

  depends_on = [
    aws_iam_role_policy.road_feed_fetcher,
    aws_iam_role_policy_attachment.road_feed_fetcher_basic,
    aws_lambda_function_event_invoke_config.road_feed_fetcher,
  ]
}

resource "aws_lambda_permission" "road_feed" {
  for_each      = local.road_feeds
  statement_id  = "AllowEventBridgeInvoke-${each.key}"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.road_feed_fetcher[0].function_name
  principal     = "events.amazonaws.com"
  source_arn    = aws_cloudwatch_event_rule.road_feed[each.key].arn
}

resource "aws_cloudwatch_metric_alarm" "road_feed_fetcher_errors" {
  count               = local.road_feed_dev_count
  alarm_name          = "road-feed-fetcher-errors"
  alarm_description   = "road-feed-fetcher (v2/lambdas/fetcher/handler.py) lost a scheduled poll of a VDOT road feed: its retry failed too, or Lambda could not run it. Logs: /aws/lambda/road-feed-fetcher."
  namespace           = "AWS/Lambda"
  metric_name         = "AsyncEventsDropped"
  dimensions          = { FunctionName = aws_lambda_function.road_feed_fetcher[0].function_name }
  period              = 300
  evaluation_periods  = 1
  statistic           = "Sum"
  threshold           = 1
  comparison_operator = "GreaterThanOrEqualToThreshold"
  treat_missing_data  = "notBreaching"
  alarm_actions       = aws_sns_topic.factory_dashboard_alarms[*].arn
  ok_actions          = aws_sns_topic.factory_dashboard_alarms[*].arn
}

resource "aws_cloudwatch_metric_alarm" "road_feed_stale" {
  for_each            = local.road_feeds
  alarm_name          = "road-feed-stale-${each.key}"
  alarm_description   = "Fewer than ${each.value.min_polls_in_15min} polls of the VDOT ${each.key} feed were stored in 15 minutes. Logs: /aws/lambda/${local.road_feed_fetcher}."
  namespace           = "NovaToll"
  metric_name         = "PollSuccess"
  dimensions          = { feed = each.key }
  period              = 900
  evaluation_periods  = 1
  statistic           = "Sum"
  threshold           = each.value.min_polls_in_15min
  comparison_operator = "LessThanThreshold"
  treat_missing_data  = "breaching"
  alarm_actions       = [aws_sns_topic.alerts.arn]
  ok_actions          = [aws_sns_topic.alerts.arn]
}
