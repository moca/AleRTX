# The settings Lambda: the one writer of the Requests document, invoked by the admin's CLI
# through its live alias, with a role that reaches only the config table and the alert topic.

mock_provider "aws" {
  source = "./tests/mocks"
}

# Distinguishable ARNs, so that a grant on the wrong table, topic or log group shows.
override_resource {
  target = aws_dynamodb_table.config
  values = { arn = "arn:aws:dynamodb:us-east-2:123456789012:table/alertx-config" }
}

override_resource {
  target = aws_cloudwatch_log_group.settings
  values = { arn = "arn:aws:logs:us-east-2:123456789012:log-group:/aws/lambda/alertx-settings" }
}

override_resource {
  target = aws_iam_role.settings
  values = { arn = "arn:aws:iam::123456789012:role/alertx-settings" }
}

variables {
  home_region = "us-east-2"
  alert_email = "someone@example.com"
  extra_tags  = { team = "ml", "cost center" = "a=b, c" }
}

run "the_settings_lambda_runs_alertx_settings_from_the_cycle_package" {
  command = apply

  assert {
    condition     = aws_lambda_function.settings.function_name == "alertx-settings"
    error_message = "The settings Lambda must be <name>-settings."
  }
  assert {
    condition     = aws_lambda_function.settings.handler == "alertx.settings.handler"
    error_message = "The settings Lambda must run alertx.settings.handler."
  }
  assert {
    condition = (
      aws_lambda_function.settings.runtime == aws_lambda_function.cycle.runtime &&
      aws_lambda_function.settings.filename == aws_lambda_function.cycle.filename &&
      aws_lambda_function.settings.architectures == aws_lambda_function.cycle.architectures
    )
    error_message = "The settings Lambda must run the Cycle's package on the Cycle's runtime."
  }
  assert {
    condition = alltrue([
      for f in ["alertx/settings.py", "alertx/config_store.py", "alertx/validation.py"] : contains(output.package_files, f)
    ])
    error_message = "The package must hold the settings handler and what it imports."
  }
  assert {
    condition     = aws_lambda_function.settings.role == "arn:aws:iam::123456789012:role/alertx-settings"
    error_message = "The settings Lambda must run with its own role."
  }
  assert {
    condition     = aws_lambda_function.settings.publish
    error_message = "The settings Lambda must publish versions, for its alias."
  }
  assert {
    condition = aws_lambda_function.settings.environment[0].variables == tomap({
      ALERTX_STACK        = "alertx"
      ALERTX_STATE_TABLE  = "alertx-state"
      ALERTX_CONFIG_TABLE = "alertx-config"
      ALERTX_TOPIC_ARN    = "arn:aws:sns:us-east-2:123456789012:alertx-alerts"
      # Its Leases, as long as the Cycle's (alertx.engine._lease).
      ALERTX_PROBE_FREQUENCY_MINUTES = "5"
      ALERTX_NOTIFY_COOLDOWN_MINUTES = "30"
      # The tags each reservation carries, so a save can't exceed EC2's 50 (alertx.settings).
      ALERTX_EXTRA_TAGS = jsonencode({ team = "ml", "cost center" = "a=b, c" })
    })
    error_message = "The settings Lambda must get the stack name, the tables, the alert topic, the Probe frequency and the stack's extra_tags."
  }
  assert {
    condition     = length(aws_lambda_function.settings.vpc_config) == 0
    error_message = "The settings Lambda runs in no VPC."
  }
}

run "the_cli_invokes_the_live_alias" {
  command = apply

  assert {
    condition = (
      aws_lambda_alias.settings_live.name == "live" &&
      aws_lambda_alias.settings_live.function_name == aws_lambda_function.settings.function_name &&
      aws_lambda_alias.settings_live.function_version == aws_lambda_function.settings.version
    )
    error_message = "The live alias must point at the settings Lambda's latest published version."
  }
  assert {
    condition = (
      output.settings_function_name == "alertx-settings" &&
      output.settings_alias_arn == aws_lambda_alias.settings_live.arn
    )
    error_message = "The outputs must name the settings Lambda and its alias."
  }
}

run "the_settings_role_reaches_only_what_requests_status_and_release_need" {
  command = apply

  assert {
    # As JSON: the policy's lists and these tuples are different types.
    condition = jsonencode({
      for s in jsondecode(aws_iam_role_policy.settings.policy).Statement : s.Sid => [s.Effect, sort(s.Action), s.Resource, try(s.Condition, null)]
      }) == jsonencode({
      WriteRequestsDocument = [
        "Allow",
        ["dynamodb:ConditionCheckItem", "dynamodb:GetItem", "dynamodb:PutItem"],
        "arn:aws:dynamodb:us-east-2:123456789012:table/alertx-config",
        null,
      ]
      ReadRequestState = ["Allow", ["dynamodb:BatchGetItem", "dynamodb:GetItem"], "arn:aws:dynamodb:us-east-2:123456789012:table/alertx-state", null]
      PendingWork      = ["Allow", ["dynamodb:Query"], "arn:aws:dynamodb:us-east-2:123456789012:table/alertx-state/index/outstanding", null]
      ReleaseUnderTheLease = [
        "Allow",
        ["dynamodb:PutItem", "dynamodb:UpdateItem"],
        "arn:aws:dynamodb:us-east-2:123456789012:table/alertx-state",
        {
          "ForAllValues:StringLike" = { "dynamodb:LeadingKeys" = ["request#*"] }
          Null                      = { "dynamodb:LeadingKeys" = "false" }
        },
      ]
      CancelOnlyThisStacksHolds = [
        "Allow",
        ["ec2:CancelCapacityReservation"],
        "arn:aws:ec2:*:123456789012:capacity-reservation/*",
        { StringEquals = { "aws:ResourceTag/alertx:stack" = "alertx" } },
      ]
      DescribeCapacity = [
        "Allow",
        ["ec2:DescribeAvailabilityZones", "ec2:DescribeCapacityReservations", "ec2:DescribeInstanceTypeOfferings", "ec2:DescribeInstanceTypes", "ec2:DescribeInstances"],
        "*",
        null,
      ]
      ReadEc2Quotas = ["Allow", ["servicequotas:GetServiceQuota"], "arn:aws:servicequotas:*:123456789012:ec2/*", null]
      ListQuotas    = ["Allow", ["servicequotas:ListAWSDefaultServiceQuotas", "servicequotas:ListServiceQuotas"], "*", null]
      EmailChanges  = ["Allow", ["sns:Publish"], "arn:aws:sns:us-east-2:123456789012:alertx-alerts", null]
      WriteLogs = [
        "Allow",
        ["logs:CreateLogStream", "logs:PutLogEvents"],
        "arn:aws:logs:us-east-2:123456789012:log-group:/aws/lambda/alertx-settings:*",
        null,
      ]
    })
    error_message = "The settings role may only read and write the config table, read the state and write Candidate items under a release's Lease, cancel this stack's tagged reservations, read EC2 and quotas, email the alert topic and write its own logs: no other EC2 write, no Invoke."
  }
  assert {
    condition     = jsondecode(aws_iam_role.settings.assume_role_policy).Statement[0].Principal == { Service = "lambda.amazonaws.com" }
    error_message = "Only Lambda may assume the settings role."
  }
  assert {
    condition = (
      aws_iam_role.settings.path == "/" && aws_iam_role.settings.permissions_boundary == null
    )
    error_message = "The settings role takes the stack's role path and permissions boundary."
  }
}

run "the_settings_role_takes_the_role_path_and_boundary" {
  command = plan

  variables {
    iam_role_path            = "/ops/"
    permissions_boundary_arn = "arn:aws:iam::aws:policy/ReadOnlyAccess"
  }

  assert {
    condition = (
      aws_iam_role.settings.path == "/ops/" &&
      aws_iam_role.settings.permissions_boundary == "arn:aws:iam::aws:policy/ReadOnlyAccess"
    )
    error_message = "The settings role takes the stack's role path and permissions boundary."
  }
}

run "the_config_table_expires_the_settings_lambdas_emailed_items" {
  command = apply

  assert {
    condition = (
      length(aws_dynamodb_table.config.ttl) == 1 &&
      one(aws_dynamodb_table.config.ttl).enabled &&
      one(aws_dynamodb_table.config.ttl).attribute_name == "expires_at"
    )
    error_message = "The config table must expire items by expires_at (alertx.settings EMAILED_DAYS)."
  }
}
