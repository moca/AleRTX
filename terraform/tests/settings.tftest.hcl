mock_provider "aws" {
  source = "./tests/mocks"
}

variables {
  home_region = "us-east-2"
  alert_email = "ops@example.org"
  cases       = jsondecode(file("tests/settings_cases.json"))
}

run "name_valid_0" {
  command = plan
  variables {
    name = var.cases.name_valid_0.value
  }
}

run "name_valid_1" {
  command = plan
  variables {
    name = var.cases.name_valid_1.value
  }
}

run "name_invalid_0" {
  command = plan
  variables {
    name = var.cases.name_invalid_0.value
  }
  expect_failures = [var.name]
}

run "name_invalid_1" {
  command = plan
  variables {
    name = var.cases.name_invalid_1.value
  }
  expect_failures = [var.name]
}

run "name_invalid_2" {
  command = plan
  variables {
    name = var.cases.name_invalid_2.value
  }
  expect_failures = [var.name]
}

run "name_invalid_3" {
  command = plan
  variables {
    name = var.cases.name_invalid_3.value
  }
  expect_failures = [var.name]
}

run "name_invalid_4" {
  command = plan
  variables {
    name = var.cases.name_invalid_4.value
  }
  expect_failures = [var.name]
}

run "home_region_valid_0" {
  command = plan
  variables {
    home_region = var.cases.home_region_valid_0.value
  }
}

run "home_region_invalid_0" {
  command = plan
  variables {
    home_region = var.cases.home_region_invalid_0.value
  }
  expect_failures = [var.home_region]
}

run "alert_email_valid_0" {
  command = plan
  variables {
    alert_email = var.cases.alert_email_valid_0.value
  }
}

run "alert_email_invalid_0" {
  command = plan
  variables {
    alert_email = var.cases.alert_email_invalid_0.value
  }
  expect_failures = [var.alert_email]
}

run "alert_email_invalid_1" {
  command = plan
  variables {
    alert_email = var.cases.alert_email_invalid_1.value
  }
  expect_failures = [var.alert_email]
}

run "probe_frequency_minutes_valid_0" {
  command = plan
  variables {
    probe_frequency_minutes = var.cases.probe_frequency_minutes_valid_0.value
  }
}

run "probe_frequency_minutes_valid_1" {
  command = plan
  variables {
    probe_frequency_minutes = var.cases.probe_frequency_minutes_valid_1.value
  }
}

run "probe_frequency_minutes_invalid_0" {
  command = plan
  variables {
    probe_frequency_minutes = var.cases.probe_frequency_minutes_invalid_0.value
  }
  expect_failures = [var.probe_frequency_minutes]
}

run "probe_frequency_minutes_invalid_1" {
  command = plan
  variables {
    probe_frequency_minutes = var.cases.probe_frequency_minutes_invalid_1.value
  }
  expect_failures = [var.probe_frequency_minutes]
}

run "probe_frequency_minutes_invalid_2" {
  command = plan
  variables {
    probe_frequency_minutes = var.cases.probe_frequency_minutes_invalid_2.value
  }
  expect_failures = [var.probe_frequency_minutes]
}

run "notify_cooldown_minutes_valid_0" {
  command = plan
  variables {
    notify_cooldown_minutes = var.cases.notify_cooldown_minutes_valid_0.value
  }
}

run "notify_cooldown_minutes_invalid_0" {
  command = plan
  variables {
    notify_cooldown_minutes = var.cases.notify_cooldown_minutes_invalid_0.value
  }
  expect_failures = [var.notify_cooldown_minutes]
}

run "notify_cooldown_minutes_invalid_1" {
  command = plan
  variables {
    notify_cooldown_minutes = var.cases.notify_cooldown_minutes_invalid_1.value
  }
  expect_failures = [var.notify_cooldown_minutes]
}

run "unused_hold_grace_minutes_valid_0" {
  command = plan
  variables {
    unused_hold_grace_minutes = var.cases.unused_hold_grace_minutes_valid_0.value
  }
}

run "unused_hold_grace_minutes_invalid_0" {
  command = plan
  variables {
    unused_hold_grace_minutes = var.cases.unused_hold_grace_minutes_invalid_0.value
  }
  expect_failures = [var.unused_hold_grace_minutes]
}

run "unused_hold_grace_minutes_invalid_1" {
  command = plan
  variables {
    unused_hold_grace_minutes = var.cases.unused_hold_grace_minutes_invalid_1.value
  }
  expect_failures = [var.unused_hold_grace_minutes]
}

run "reserved_concurrency_valid_0" {
  command = plan
  variables {
    reserved_concurrency = var.cases.reserved_concurrency_valid_0.value
  }
}

run "reserved_concurrency_valid_1" {
  command = plan
  variables {
    reserved_concurrency = var.cases.reserved_concurrency_valid_1.value
  }
}

run "reserved_concurrency_invalid_0" {
  command = plan
  variables {
    reserved_concurrency = var.cases.reserved_concurrency_invalid_0.value
  }
  expect_failures = [var.reserved_concurrency]
}

run "reserved_concurrency_invalid_1" {
  command = plan
  variables {
    reserved_concurrency = var.cases.reserved_concurrency_invalid_1.value
  }
  expect_failures = [var.reserved_concurrency]
}

run "unused_hold_repeat_hours_valid_0" {
  command = plan
  variables {
    unused_hold_repeat_hours = var.cases.unused_hold_repeat_hours_valid_0.value
  }
}

run "unused_hold_repeat_hours_invalid_0" {
  command = plan
  variables {
    unused_hold_repeat_hours = var.cases.unused_hold_repeat_hours_invalid_0.value
  }
  expect_failures = [var.unused_hold_repeat_hours]
}

run "log_retention_days_valid_0" {
  command = plan
  variables {
    log_retention_days = var.cases.log_retention_days_valid_0.value
  }
}

run "log_retention_days_valid_1" {
  command = plan
  variables {
    log_retention_days = var.cases.log_retention_days_valid_1.value
  }
}

run "log_retention_days_invalid_0" {
  command = plan
  variables {
    log_retention_days = var.cases.log_retention_days_invalid_0.value
  }
  expect_failures = [var.log_retention_days]
}

run "log_retention_days_invalid_1" {
  command = plan
  variables {
    log_retention_days = var.cases.log_retention_days_invalid_1.value
  }
  expect_failures = [var.log_retention_days]
}

run "log_retention_days_invalid_2" {
  command = plan
  variables {
    log_retention_days = var.cases.log_retention_days_invalid_2.value
  }
  expect_failures = [var.log_retention_days]
}

run "iam_role_path_valid_0" {
  command = plan
  variables {
    iam_role_path = var.cases.iam_role_path_valid_0.value
  }
}

run "iam_role_path_valid_1" {
  command = plan
  variables {
    iam_role_path = var.cases.iam_role_path_valid_1.value
  }
}

run "iam_role_path_invalid_0" {
  command = plan
  variables {
    iam_role_path = var.cases.iam_role_path_invalid_0.value
  }
  expect_failures = [var.iam_role_path]
}

run "iam_role_path_invalid_1" {
  command = plan
  variables {
    iam_role_path = var.cases.iam_role_path_invalid_1.value
  }
  expect_failures = [var.iam_role_path]
}

run "iam_role_path_invalid_2" {
  command = plan
  variables {
    iam_role_path = var.cases.iam_role_path_invalid_2.value
  }
  expect_failures = [var.iam_role_path]
}

run "permissions_boundary_arn_valid_0" {
  command = plan
  variables {
    permissions_boundary_arn = var.cases.permissions_boundary_arn_valid_0.value
  }
}

run "permissions_boundary_arn_valid_1" {
  command = plan
  variables {
    permissions_boundary_arn = var.cases.permissions_boundary_arn_valid_1.value
  }
}

run "permissions_boundary_arn_valid_2" {
  command = plan
  variables {
    permissions_boundary_arn = var.cases.permissions_boundary_arn_valid_2.value
  }
}

run "permissions_boundary_arn_invalid_0" {
  command = plan
  variables {
    permissions_boundary_arn = var.cases.permissions_boundary_arn_invalid_0.value
  }
  expect_failures = [var.permissions_boundary_arn]
}

run "extra_tags_valid_0" {
  command = plan
  variables {
    extra_tags = var.cases.extra_tags_valid_0.value
  }
}

run "extra_tags_valid_1" {
  command = plan
  variables {
    extra_tags = var.cases.extra_tags_valid_1.value
  }
}

run "extra_tags_invalid_0" {
  command = plan
  variables {
    extra_tags = var.cases.extra_tags_invalid_0.value
  }
  expect_failures = [var.extra_tags]
}

run "extra_tags_invalid_1" {
  command = plan
  variables {
    extra_tags = var.cases.extra_tags_invalid_1.value
  }
  expect_failures = [var.extra_tags]
}

run "extra_tags_invalid_2" {
  command = plan
  variables {
    extra_tags = var.cases.extra_tags_invalid_2.value
  }
  expect_failures = [var.extra_tags]
}

run "extra_tags_invalid_3" {
  command = plan
  variables {
    extra_tags = var.cases.extra_tags_invalid_3.value
  }
  expect_failures = [var.extra_tags]
}

run "extra_tags_invalid_4" {
  command = plan
  variables {
    extra_tags = var.cases.extra_tags_invalid_4.value
  }
  expect_failures = [var.extra_tags]
}

run "extra_tags_invalid_5" {
  command = plan
  variables {
    extra_tags = var.cases.extra_tags_invalid_5.value
  }
  expect_failures = [var.extra_tags]
}
