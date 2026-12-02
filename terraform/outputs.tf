output "function_name" {
  description = "The Lambda that runs each Cycle; its logs are in log_group_name."
  value       = aws_lambda_function.cycle.function_name
}

output "log_group_name" {
  description = "The CloudWatch log group of the Lambda."
  value       = aws_cloudwatch_log_group.cycle.name
}

output "state_table_name" {
  description = "The DynamoDB table with one item per Candidate (pk = \"request#<request>/<instance_type>@<region>\") and one per Request (pk = \"candidates#<request>\")."
  value       = aws_dynamodb_table.state.name
}

output "config_table_name" {
  description = "The DynamoDB table with the Requests document (pk = \"config\") and its history (pk = \"config#v<n>\")."
  value       = aws_dynamodb_table.config.name
}

output "alert_topic_arn" {
  description = "The SNS topic Alerts are published to."
  value       = aws_sns_topic.alerts.arn
}

output "package_files" {
  description = "The files in the Lambda package."
  value       = local.package_files
}

output "schedule_expression" {
  description = "How often a Cycle runs."
  value       = aws_scheduler_schedule.cycle.schedule_expression
}

output "reserved_concurrency" {
  description = "The Lambda's reserved concurrency; null when unreserved."
  value       = var.reserved_concurrency
}

output "unused_hold_reminders" {
  description = "The unused-Hold grace and repeat the Lambda receives each Cycle."
  value = {
    grace_minutes = local.payload.unused_hold_grace_minutes
    repeat_hours  = local.payload.unused_hold_repeat_hours
  }
}

output "lambda_role_arn" {
  value = aws_iam_role.cycle.arn
}

output "cycle_policy_json" {
  description = "The Cycle role's inline policy."
  value       = aws_iam_role_policy.cycle.policy
}

output "settings_function_name" {
  description = "The settings Lambda, the one writer of the Requests document; its logs are in /aws/lambda/<name>."
  value       = aws_lambda_function.settings.function_name
}

output "settings_alias_arn" {
  description = "The settings Lambda's live alias: what the alertx CLI invokes, and the only resource an operator needs lambda:InvokeFunction on."
  value       = aws_lambda_alias.settings_live.arn
}

output "settings_policy_json" {
  description = "The settings role's inline policy."
  value       = aws_iam_role_policy.settings.policy
}
