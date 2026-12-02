# The settings Lambda (alertx.settings): the one writer of the Requests document. The admin's
# alertx CLI invokes its live alias directly with the admin's own login: no function URL, no
# API Gateway, no VPC (docs/safety.md#who-can-change-the-requests). Its role reaches the config
# table, the alert topic (the "Requests changed" email, and a released Hold's Alert) and its own
# logs; on the state table, reads and the Candidate item writes of a release under its Lease;
# EC2 and Service Quotas reads for `alertx status`; and the Cancel of this stack's own Holds
# (`alertx release`, docs/adr/0013-release-cancels-through-the-settings-lambda.md).

locals {
  settings_policy = {
    Version = "2012-10-17"
    Statement = [
      {
        # TransactWriteItems needs PutItem for its Puts and ConditionCheckItem for any check.
        Sid      = "WriteRequestsDocument"
        Effect   = "Allow"
        Action   = ["dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:ConditionCheckItem"]
        Resource = aws_dynamodb_table.config.arn
      },
      {
        Sid      = "ReadRequestState"
        Effect   = "Allow"
        Action   = ["dynamodb:GetItem", "dynamodb:BatchGetItem"]
        Resource = aws_dynamodb_table.state.arn
      },
      {
        # Every Hold and pending work, even of a removed Request: one Query, never a Scan.
        Sid      = "PendingWork"
        Effect   = "Allow"
        Action   = ["dynamodb:Query"]
        Resource = "${aws_dynamodb_table.state.arn}/index/outstanding"
      },
      {
        # A release claims the Candidate's Lease (UpdateItem) and saves its Hold's end, or
        # retires a removed one (PutItem), as a Cycle does; only Candidate items, never a
        # Request's shared candidates# item. Nothing is deleted.
        Sid      = "ReleaseUnderTheLease"
        Effect   = "Allow"
        Action   = ["dynamodb:PutItem", "dynamodb:UpdateItem"]
        Resource = aws_dynamodb_table.state.arn
        Condition = {
          "ForAllValues:StringLike" = { "dynamodb:LeadingKeys" = ["request#*"] }
          Null                      = { "dynamodb:LeadingKeys" = "false" }
        }
      },
      {
        Sid      = "CancelOnlyThisStacksHolds"
        Effect   = "Allow"
        Action   = ["ec2:CancelCapacityReservation"]
        Resource = local.any_region_reservation_arn
        Condition = {
          StringEquals = { "aws:ResourceTag/alertx:stack" = var.name }
        }
      },
      {
        # These actions support no resource-level permissions: a Hold's state and use, the
        # quota's usage (reservations, running instances, vCPUs per type), and the AZ names
        # a released Hold's Alert gives.
        Sid    = "DescribeCapacity"
        Effect = "Allow"
        Action = [
          "ec2:DescribeCapacityReservations",
          "ec2:DescribeInstances",
          "ec2:DescribeInstanceTypes",
          "ec2:DescribeInstanceTypeOfferings",
          "ec2:DescribeAvailabilityZones",
        ]
        Resource = "*"
      },
      {
        Sid      = "ReadEc2Quotas"
        Effect   = "Allow"
        Action   = ["servicequotas:GetServiceQuota"]
        Resource = "arn:${local.partition}:servicequotas:*:${local.account_id}:ec2/*"
      },
      {
        # ListServiceQuotas supports no resource-level permissions.
        Sid      = "ListQuotas"
        Effect   = "Allow"
        Action   = ["servicequotas:ListServiceQuotas", "servicequotas:ListAWSDefaultServiceQuotas"]
        Resource = "*"
      },
      {
        Sid      = "EmailChanges"
        Effect   = "Allow"
        Action   = ["sns:Publish"]
        Resource = aws_sns_topic.alerts.arn
      },
      {
        Sid      = "WriteLogs"
        Effect   = "Allow"
        Action   = ["logs:CreateLogStream", "logs:PutLogEvents"]
        Resource = "${aws_cloudwatch_log_group.settings.arn}:*"
      },
    ]
  }
}

resource "aws_iam_role" "settings" {
  name                 = "${var.name}-settings"
  path                 = var.iam_role_path
  permissions_boundary = var.permissions_boundary_arn
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "lambda.amazonaws.com" }
      Action    = "sts:AssumeRole"
    }]
  })
  tags = local.tags
}

resource "aws_iam_role_policy" "settings" {
  name   = "settings"
  role   = aws_iam_role.settings.id
  policy = jsonencode(local.settings_policy)
}

resource "aws_cloudwatch_log_group" "settings" {
  name              = "/aws/lambda/${var.name}-settings"
  retention_in_days = var.log_retention_days
  tags              = local.tags
}

resource "aws_lambda_function" "settings" {
  function_name    = "${var.name}-settings"
  role             = aws_iam_role.settings.arn
  runtime          = aws_lambda_function.cycle.runtime
  architectures    = aws_lambda_function.cycle.architectures
  handler          = "alertx.settings.handler"
  filename         = data.archive_file.package.output_path
  source_code_hash = data.archive_file.package.output_base64sha256
  memory_size      = 256
  timeout          = 30
  # Each code or setting change publishes a version; the live alias follows it.
  publish = true

  environment {
    variables = {
      ALERTX_STACK                   = var.name
      ALERTX_STATE_TABLE             = aws_dynamodb_table.state.name
      ALERTX_CONFIG_TABLE            = aws_dynamodb_table.config.name
      ALERTX_TOPIC_ARN               = aws_sns_topic.alerts.arn
      ALERTX_PROBE_FREQUENCY_MINUTES = tostring(var.probe_frequency_minutes)
      ALERTX_NOTIFY_COOLDOWN_MINUTES = tostring(var.notify_cooldown_minutes)
      ALERTX_EXTRA_TAGS              = jsonencode(var.extra_tags)
    }
  }

  tags = local.tags

  depends_on = [aws_cloudwatch_log_group.settings, aws_iam_role_policy.settings]
}

# What the CLI invokes, and what an operator policy grants lambda:InvokeFunction on.
resource "aws_lambda_alias" "settings_live" {
  name             = "live"
  function_name    = aws_lambda_function.settings.function_name
  function_version = aws_lambda_function.settings.version
}
