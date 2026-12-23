locals {
  markets_delivery_name     = "tollchat-v2-markets-publisher-dev"
  markets_delivery_role     = "arn:aws:iam::${local.development_delivery_account_id}:role/${local.markets_delivery_name}"
  markets_delivery_function = "arn:aws:lambda:us-east-1:${local.development_delivery_account_id}:function:${local.markets_delivery_name}"
  markets_delivery_rule     = "arn:aws:events:us-east-1:${local.development_delivery_account_id}:rule/${local.markets_delivery_name}"
  markets_delivery_log      = "arn:aws:logs:us-east-1:${local.development_delivery_account_id}:log-group:/aws/lambda/${local.markets_delivery_name}"
  markets_delivery_alarm    = "arn:aws:cloudwatch:us-east-1:${local.development_delivery_account_id}:alarm:${local.markets_delivery_name}-errors"

  markets_plan_statements = [
    { Sid = "ReadMarketsRole", Effect = "Allow", Action = ["iam:GetRole", "iam:GetRolePolicy", "iam:ListAttachedRolePolicies", "iam:ListRolePolicies", "iam:ListRoleTags"], Resource = local.markets_delivery_role },
    { Sid = "ReadMarketsFunction", Effect = "Allow", Action = ["lambda:GetFunction", "lambda:GetFunctionCodeSigningConfig", "lambda:GetFunctionConcurrency", "lambda:GetFunctionConfiguration", "lambda:GetFunctionEventInvokeConfig", "lambda:GetPolicy", "lambda:ListTags", "lambda:ListVersionsByFunction"], Resource = [local.markets_delivery_function, "${local.markets_delivery_function}:*"] },
    { Sid = "ReadMarketsSchedule", Effect = "Allow", Action = ["events:DescribeRule", "events:ListTagsForResource", "events:ListTargetsByRule"], Resource = local.markets_delivery_rule },
    { Sid = "ReadMarketsLogs", Effect = "Allow", Action = ["logs:ListTagsForResource"], Resource = [local.markets_delivery_log, "${local.markets_delivery_log}:*"] },
    { Sid = "ReadMarketsAlarm", Effect = "Allow", Action = ["cloudwatch:DescribeAlarms", "cloudwatch:ListTagsForResource"], Resource = local.markets_delivery_alarm },
  ]
  markets_delivery_statements = concat(local.markets_plan_statements, [
    { Sid = "ManageMarketsRole", Effect = "Allow", Action = ["iam:CreateRole", "iam:PutRolePolicy", "iam:TagRole", "iam:UntagRole", "iam:UpdateAssumeRolePolicy"], Resource = local.markets_delivery_role },
    { Sid = "AttachMarketsVpcPolicy", Effect = "Allow", Action = ["iam:AttachRolePolicy"], Resource = local.markets_delivery_role, Condition = { ArnEquals = { "iam:PolicyARN" = "arn:aws:iam::aws:policy/service-role/AWSLambdaVPCAccessExecutionRole" } } },
    { Sid = "PassMarketsRole", Effect = "Allow", Action = ["iam:PassRole"], Resource = local.markets_delivery_role, Condition = { StringEquals = { "iam:PassedToService" = "lambda.amazonaws.com" } } },
    { Sid = "ManageMarketsFunction", Effect = "Allow", Action = ["lambda:AddPermission", "lambda:CreateFunction", "lambda:PutFunctionConcurrency", "lambda:PutFunctionEventInvokeConfig", "lambda:RemovePermission", "lambda:TagResource", "lambda:UntagResource", "lambda:UpdateFunctionCode", "lambda:UpdateFunctionConfiguration", "lambda:UpdateFunctionEventInvokeConfig"], Resource = [local.markets_delivery_function, "${local.markets_delivery_function}:*"] },
    { Sid = "ManageMarketsSchedule", Effect = "Allow", Action = ["events:PutRule", "events:PutTargets", "events:TagResource", "events:UntagResource"], Resource = local.markets_delivery_rule },
    { Sid = "ManageMarketsLogs", Effect = "Allow", Action = ["logs:CreateLogGroup", "logs:PutRetentionPolicy", "logs:TagResource", "logs:UntagResource"], Resource = [local.markets_delivery_log, "${local.markets_delivery_log}:*"] },
    { Sid = "ManageMarketsAlarm", Effect = "Allow", Action = ["cloudwatch:PutMetricAlarm", "cloudwatch:TagResource", "cloudwatch:UntagResource"], Resource = local.markets_delivery_alarm },
  ])
  markets_plan_policy     = jsonencode({ Version = "2012-10-17", Statement = local.markets_plan_statements })
  markets_delivery_policy = jsonencode({ Version = "2012-10-17", Statement = local.markets_delivery_statements })
}
