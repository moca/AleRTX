# The AleRTX stack: EventBridge Scheduler starts a Cycle every probe_frequency_minutes by
# invoking the Lambda with the stack settings; the Lambda reads the Requests from the config
# table, keeps state in DynamoDB and publishes Alerts to an SNS topic with an email
# subscription.

data "aws_region" "current" {}
data "aws_caller_identity" "current" {}
data "aws_partition" "current" {}

locals {
  # alertx.config.MANAGED_BY_TAG: on every reservation AleRTX creates, and on this stack.
  managed_by = { key = "ManagedBy", value = "AleRTX" }
  tags       = merge(var.extra_tags, { (local.managed_by.key) = local.managed_by.value })

  # What alertx.config.Config.from_payload reads each Cycle: constant, so editing Requests
  # (the config table's document) never changes Terraform state.
  payload = {
    name                      = var.name
    home_region               = var.home_region
    probe_frequency_minutes   = var.probe_frequency_minutes
    notify_cooldown_minutes   = var.notify_cooldown_minutes
    unused_hold_grace_minutes = var.unused_hold_grace_minutes
    unused_hold_repeat_hours  = var.unused_hold_repeat_hours
    extra_tags                = var.extra_tags
    state_table               = aws_dynamodb_table.state.name
    config_table              = aws_dynamodb_table.config.name
  }

  # Keep in step with alertx.engine.REQUEST_LEASE and LEASE_SLACK (tests/test_terraform_module.py
  # checks they match). A Request's Lease lasts min(REQUEST_LEASE, frequency - LEASE_SLACK) from
  # its claim; the Lambda must time out first, so a Lease never runs out while its Cycle
  # still works on the Request. That gives 45, 105 and 115 s at 1, 2 and 3+ minutes, above the
  # 37 s of a Cycle's Request work, drain, diagnostics and return
  # (docs/adr/0002-request-worker-lifetime.md), with the rest left for startup.
  request_lease_seconds = 120
  lease_slack_seconds   = 10
  # Room for the runtime to end the invocation before the Lease runs out.
  timeout_margin_seconds = 5
  lambda_timeout_seconds = min(
    local.request_lease_seconds, var.probe_frequency_minutes * 60 - local.lease_slack_seconds
  ) - local.timeout_margin_seconds
}

resource "aws_dynamodb_table" "state" {
  name         = "${var.name}-state"
  billing_mode = "PAY_PER_REQUEST"
  hash_key     = "pk"

  attribute {
    name = "pk"
    type = "S"
  }

  # alertx.store.OUTSTANDING_INDEX: only items with pending work carry the attribute, so a
  # Cycle finds a removed or skipped Request's pending work with one small Query instead of a
  # Scan (docs/adr/0003-pending-work-index.md).
  attribute {
    name = "outstanding"
    type = "S"
  }

  global_secondary_index {
    name            = "outstanding"
    projection_type = "KEYS_ONLY"

    key_schema {
      attribute_name = "outstanding"
      key_type       = "HASH"
    }
  }

  # No TTL: a removed Request's item is kept for good once its pending work is done, as a
  # retired tombstone or, if its Request's shared item still recorded it in flight, a plain
  # item (docs/adr/0008-candidates.md), so its version sequence goes on and a stale Cycle
  # can't claim it after the Request is re-added (docs/adr/0003-pending-work-index.md).

  tags = local.tags
}

# The Requests document (alertx.config_store): the current item pk = "config" and its
# append-only history items pk = "config#v<n>". The Cycle may only read it (iam.tf).
resource "aws_dynamodb_table" "config" {
  name         = "${var.name}-config"
  billing_mode = "PAY_PER_REQUEST"
  hash_key     = "pk"

  attribute {
    name = "pk"
    type = "S"
  }

  point_in_time_recovery {
    enabled = true
  }

  # The settings Lambda's emailed#<op_id>#v<n> items (alertx.settings) expire; the documents don't
  # set expires_at.
  ttl {
    attribute_name = "expires_at"
    enabled        = true
  }

  tags = local.tags
}

resource "aws_sns_topic" "alerts" {
  name = "${var.name}-alerts"
  tags = local.tags
}

moved {
  from = aws_sns_topic_subscription.alert_email
  to   = aws_sns_topic_subscription.alert_email[0]
}

resource "aws_sns_topic_subscription" "alert_email" {
  count     = var.alert_email == null ? 0 : 1
  topic_arn = aws_sns_topic.alerts.arn
  protocol  = "email"
  endpoint  = var.alert_email
}

resource "aws_cloudwatch_log_group" "cycle" {
  name              = "/aws/lambda/${var.name}-cycle"
  retention_in_days = var.log_retention_days
  tags              = local.tags
}

resource "aws_lambda_function" "cycle" {
  function_name    = "${var.name}-cycle"
  role             = aws_iam_role.cycle.arn
  runtime          = "python3.13"
  architectures    = ["arm64"]
  handler          = "alertx.handler.handler"
  filename         = data.archive_file.package.output_path
  source_code_hash = data.archive_file.package.output_base64sha256
  memory_size      = 256
  timeout          = local.lambda_timeout_seconds
  # One Cycle at a time by default, as defence in depth: the engine's Lease already keeps
  # overlapping Cycles from probing the same Request. -1 is the provider's "unreserved".
  reserved_concurrent_executions = var.reserved_concurrency == null ? -1 : var.reserved_concurrency

  environment {
    variables = {
      ALERTX_TOPIC_ARN = aws_sns_topic.alerts.arn
    }
  }

  tags = local.tags

  # The handler uses the Lambda's own region (AWS_REGION) for the table and topic.
  lifecycle {
    precondition {
      condition     = data.aws_region.current.region == var.home_region
      error_message = "The AWS provider's region (${data.aws_region.current.region}) must be home_region (${var.home_region})."
    }
  }

  # The table's pending-work index and the policy's Query grant are in place before
  # the code that uses them (docs/adr/0003-pending-work-index.md).
  depends_on = [
    aws_cloudwatch_log_group.cycle, aws_dynamodb_table.state, aws_dynamodb_table.config, aws_iam_role_policy.cycle,
  ]
}

# A failed Cycle is not retried: the next scheduled one starts soon enough, and a retry could
# overlap it.
resource "aws_lambda_function_event_invoke_config" "cycle" {
  function_name                = aws_lambda_function.cycle.function_name
  maximum_retry_attempts       = 0
  maximum_event_age_in_seconds = 60
}

# A Cycle that fails (an error or a timeout) emails the alerts topic, so a broken stack
# isn't silent. One period per Probe frequency: while Cycles keep failing, the alarm stays
# in ALARM and sends one email.
resource "aws_cloudwatch_metric_alarm" "cycle_errors" {
  alarm_name          = "${var.name}-cycle-errors"
  alarm_description   = "An AleRTX Cycle failed; see the log group ${aws_cloudwatch_log_group.cycle.name}."
  namespace           = "AWS/Lambda"
  metric_name         = "Errors"
  dimensions          = { FunctionName = aws_lambda_function.cycle.function_name }
  statistic           = "Sum"
  period              = var.probe_frequency_minutes * 60
  evaluation_periods  = 1
  comparison_operator = "GreaterThanOrEqualToThreshold"
  threshold           = 1
  treat_missing_data  = "notBreaching"
  alarm_actions       = [aws_sns_topic.alerts.arn]
  tags                = local.tags
}

resource "aws_scheduler_schedule_group" "this" {
  name = var.name
  tags = local.tags
}

resource "aws_scheduler_schedule" "cycle" {
  name                = "${var.name}-cycle"
  group_name          = aws_scheduler_schedule_group.this.name
  schedule_expression = "rate(${var.probe_frequency_minutes} ${var.probe_frequency_minutes == 1 ? "minute" : "minutes"})"

  flexible_time_window {
    mode = "OFF"
  }

  target {
    arn      = aws_lambda_function.cycle.arn
    role_arn = aws_iam_role.scheduler.arn
    input    = jsonencode(local.payload)

    retry_policy {
      maximum_retry_attempts       = 0
      maximum_event_age_in_seconds = 60
    }
  }
}
