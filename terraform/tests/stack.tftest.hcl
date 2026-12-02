# A valid notify-only configuration plans the whole stack.

mock_provider "aws" {
  source = "./tests/mocks"
}

# Distinguishable role ARNs, so that a swapped role shows.
override_resource {
  target = aws_iam_role.cycle
  values = { arn = "arn:aws:iam::123456789012:role/alertx-cycle" }
}

override_resource {
  target = aws_iam_role.scheduler
  values = { arn = "arn:aws:iam::123456789012:role/alertx-scheduler" }
}

variables {
  home_region = "us-east-2"
  alert_email = "someone@example.com"
}

run "lambda_runs_our_code_on_python_3_13_arm64" {
  command = plan

  assert {
    condition     = aws_lambda_function.cycle.runtime == "python3.13"
    error_message = "The Lambda must run Python 3.13."
  }
  assert {
    condition     = aws_lambda_function.cycle.architectures == tolist(["arm64"])
    error_message = "The Lambda must run on arm64."
  }
  assert {
    condition     = aws_lambda_function.cycle.handler == "alertx.handler.handler"
    error_message = "The Lambda must run alertx.handler.handler."
  }
}

run "one_cycle_at_a_time_and_no_retries" {
  command = plan

  assert {
    condition     = aws_lambda_function.cycle.reserved_concurrent_executions == 1
    error_message = "Reserved concurrency must be 1."
  }
  assert {
    condition     = aws_lambda_function_event_invoke_config.cycle.maximum_retry_attempts == 0
    error_message = "Async invocations must not be retried."
  }
  assert {
    condition     = aws_scheduler_schedule.cycle.target[0].retry_policy[0].maximum_retry_attempts == 0
    error_message = "The Scheduler must not retry."
  }
  assert {
    condition     = aws_scheduler_schedule.cycle.schedule_expression == "rate(5 minutes)"
    error_message = "The default Probe frequency is 5 minutes."
  }
}

# For accounts whose concurrency quota leaves nothing to reserve; the Lease keeps
# overlapping Cycles safe without it.
run "reserved_concurrency_null_leaves_the_lambda_unreserved" {
  command = plan

  variables {
    reserved_concurrency = null
  }

  assert {
    condition     = aws_lambda_function.cycle.reserved_concurrent_executions == -1
    error_message = "reserved_concurrency = null must leave the Lambda unreserved (-1)."
  }
}

run "zero_reserved_concurrency_is_rejected" {
  command = plan

  variables {
    reserved_concurrency = 0
  }

  # 0 would stop every Cycle.
  expect_failures = [var.reserved_concurrency]
}

run "the_lambda_times_out_inside_the_request_lease_at_a_1_minute_frequency" {
  command = plan

  variables {
    probe_frequency_minutes = 1
  }

  # The Lease is min(2 min, 60 s - 10 s) = 50 s; a Cycle's Request work, drain, diagnostics
  # and return take up to 37 s (ADR 0002).
  assert {
    condition     = aws_lambda_function.cycle.timeout == 45
    error_message = "At a 1-minute frequency the timeout must be 45 s: above the 37 s of Request work, under the 50 s Lease."
  }
  assert {
    condition     = aws_scheduler_schedule.cycle.schedule_expression == "rate(1 minute)"
    error_message = "A 1-minute frequency is rate(1 minute)."
  }
}

run "the_lambda_times_out_inside_the_2_minute_lease_at_longer_frequencies" {
  command = plan

  variables {
    probe_frequency_minutes = 60
  }

  assert {
    condition     = aws_lambda_function.cycle.timeout == 115
    error_message = "The timeout must be 115 s, under the 2-minute Lease."
  }
}

run "the_lambda_times_out_inside_the_110_s_lease_at_a_2_minute_frequency" {
  command = plan

  variables {
    probe_frequency_minutes = 2
  }

  assert {
    condition     = aws_lambda_function.cycle.timeout == 105
    error_message = "At a 2-minute frequency the timeout must be 105 s, under the 110 s Lease."
  }
}

run "state_table_and_topic_are_wired_into_the_lambda" {
  command = apply

  assert {
    condition     = aws_dynamodb_table.state.billing_mode == "PAY_PER_REQUEST" && aws_dynamodb_table.state.hash_key == "pk"
    error_message = "The state table must be on-demand with partition key pk."
  }
  assert {
    condition     = { for a in aws_dynamodb_table.state.attribute : a.name => a.type } == { pk = "S", outstanding = "S" }
    error_message = "pk and the index key outstanding must be strings."
  }
  assert {
    condition = [
      for i in aws_dynamodb_table.state.global_secondary_index :
      [i.name, i.projection_type, [for k in i.key_schema : [k.attribute_name, k.key_type]]]
    ] == [["outstanding", "KEYS_ONLY", [["outstanding", "HASH"]]]]
    error_message = "The state table needs the sparse, keys-only outstanding index the engine queries for pending work."
  }
  assert {
    condition     = !anytrue([for t in aws_dynamodb_table.state.ttl : t.enabled])
    error_message = "No TTL on the state table: a deleted tombstone would restart its Request's version sequence and admit a stale claimant."
  }
  assert {
    condition = aws_lambda_function.cycle.environment[0].variables == tomap({
      ALERTX_TOPIC_ARN = aws_sns_topic.alerts.arn
    })
    error_message = "The Lambda must get ALERTX_TOPIC_ARN; the table names come with each Cycle's input."
  }
  assert {
    condition     = aws_sns_topic_subscription.alert_email[0].protocol == "email" && aws_sns_topic_subscription.alert_email[0].endpoint == "someone@example.com"
    error_message = "Alerts must be emailed to alert_email."
  }
  assert {
    condition     = aws_cloudwatch_log_group.cycle.retention_in_days == 30
    error_message = "Logs are kept 30 days by default."
  }
}

run "the_config_table_holds_the_requests_document_recoverably" {
  command = apply

  assert {
    condition     = aws_dynamodb_table.config.name == "alertx-config" && aws_dynamodb_table.config.billing_mode == "PAY_PER_REQUEST" && aws_dynamodb_table.config.hash_key == "pk"
    error_message = "The config table must be <name>-config, on-demand with partition key pk."
  }
  assert {
    condition     = { for a in aws_dynamodb_table.config.attribute : a.name => a.type } == { pk = "S" }
    error_message = "The config table is keyed by pk alone, with no index."
  }
  assert {
    condition     = aws_dynamodb_table.config.point_in_time_recovery[0].enabled
    error_message = "Point-in-time recovery must be on for the Requests document."
  }
  assert {
    condition     = length(aws_dynamodb_table.config.server_side_encryption) == 0
    error_message = "The config table uses DynamoDB's default encryption."
  }
  assert {
    condition     = aws_dynamodb_table.config.tags == tomap({ ManagedBy = "AleRTX" })
    error_message = "The config table is tagged like the rest of the stack."
  }
}

run "the_schedule_invokes_the_lambda_which_runs_as_its_own_role" {
  command = apply

  assert {
    condition     = aws_scheduler_schedule.cycle.target[0].arn == "arn:aws:lambda:us-east-2:123456789012:function:alertx-cycle"
    error_message = "The schedule must invoke the cycle Lambda."
  }
  assert {
    condition     = aws_scheduler_schedule.cycle.target[0].role_arn == "arn:aws:iam::123456789012:role/alertx-scheduler"
    error_message = "The schedule must invoke as the Scheduler role."
  }
  assert {
    condition     = aws_lambda_function.cycle.role == "arn:aws:iam::123456789012:role/alertx-cycle"
    error_message = "The Lambda must run as the cycle role."
  }
  assert {
    condition     = aws_sns_topic_subscription.alert_email[0].topic_arn == "arn:aws:sns:us-east-2:123456789012:alertx-alerts"
    error_message = "The email subscription must be to the alerts topic."
  }
}

run "a_failing_cycle_raises_an_alarm_on_the_alerts_topic" {
  command = apply

  assert {
    condition = [
      aws_cloudwatch_metric_alarm.cycle_errors.namespace,
      aws_cloudwatch_metric_alarm.cycle_errors.metric_name,
      aws_cloudwatch_metric_alarm.cycle_errors.statistic,
      aws_cloudwatch_metric_alarm.cycle_errors.comparison_operator,
      aws_cloudwatch_metric_alarm.cycle_errors.threshold,
      aws_cloudwatch_metric_alarm.cycle_errors.treat_missing_data,
    ] == ["AWS/Lambda", "Errors", "Sum", "GreaterThanOrEqualToThreshold", 1, "notBreaching"]
    error_message = "One failed Cycle (an error or a timeout) must raise the alarm."
  }
  assert {
    condition     = aws_cloudwatch_metric_alarm.cycle_errors.dimensions == tomap({ FunctionName = "alertx-cycle" })
    error_message = "The alarm must monitor the cycle Lambda."
  }
  assert {
    condition     = aws_cloudwatch_metric_alarm.cycle_errors.alarm_actions == toset(["arn:aws:sns:us-east-2:123456789012:alertx-alerts"])
    error_message = "The alarm must notify the alerts topic, so a failing stack isn't silent."
  }
}

run "the_package_holds_our_code_without_the_fault_layer" {
  command = plan

  assert {
    condition     = contains(output.package_files, "alertx/handler.py") && contains(output.package_files, "alertx/engine.py")
    error_message = "The package must hold the alertx code."
  }
  assert {
    condition     = !contains(output.package_files, "alertx/aws_faults.py")
    error_message = "The test-only fault layer must stay out of the package."
  }
}

run "the_schedule_passes_only_the_stack_settings" {
  command = apply

  assert {
    condition = toset(keys(jsondecode(aws_scheduler_schedule.cycle.target[0].input))) == toset([
      "name", "home_region", "probe_frequency_minutes", "notify_cooldown_minutes", "unused_hold_grace_minutes",
      "unused_hold_repeat_hours", "extra_tags", "state_table", "config_table",
    ])
    error_message = "The schedule input carries the stack settings and table names only, never Requests."
  }
  assert {
    condition = [for k in ["name", "home_region", "state_table", "config_table"] : jsondecode(aws_scheduler_schedule.cycle.target[0].input)[k]] == [
      "alertx", "us-east-2", "alertx-state", "alertx-config",
    ]
    error_message = "The stack name, home region and both table names must reach the Lambda."
  }
  assert {
    condition     = jsondecode(aws_scheduler_schedule.cycle.target[0].input).probe_frequency_minutes == 5
    error_message = "The Probe frequency must reach the Lambda."
  }
  assert {
    condition     = jsondecode(aws_scheduler_schedule.cycle.target[0].input).unused_hold_grace_minutes == 60
    error_message = "The unused-Hold grace must reach the Lambda, 60 minutes by default."
  }
  assert {
    condition     = jsondecode(aws_scheduler_schedule.cycle.target[0].input).unused_hold_repeat_hours == 6
    error_message = "The unused-Hold repeat must reach the Lambda, 6 hours by default."
  }
}

run "the_unused_hold_timings_reach_the_lambda_from_the_tfvars" {
  command = plan

  variables {
    unused_hold_grace_minutes = 90
    unused_hold_repeat_hours  = 1.5
  }

  assert {
    condition     = jsondecode(aws_scheduler_schedule.cycle.target[0].input).unused_hold_grace_minutes == 90
    error_message = "unused_hold_grace_minutes must reach the Lambda."
  }
  assert {
    condition     = jsondecode(aws_scheduler_schedule.cycle.target[0].input).unused_hold_repeat_hours == 1.5
    error_message = "unused_hold_repeat_hours must reach the Lambda."
  }
}

run "the_stack_must_run_in_the_home_region" {
  command = plan

  variables {
    home_region = "eu-west-1"
  }

  expect_failures = [aws_lambda_function.cycle]
}
