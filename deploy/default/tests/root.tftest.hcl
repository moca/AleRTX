# A hand-written terraform.tfvars passes the stack settings through this root to the module.

mock_provider "aws" {
  source = "../../terraform/tests/mocks"
}

variables {
  home_region = "us-east-2"
  alert_email = "someone@example.com"
}

run "unset_settings_take_the_module_defaults" {
  command = plan

  assert {
    condition     = module.alertx.schedule_expression == "rate(5 minutes)"
    error_message = "An unset probe_frequency_minutes must default to 5."
  }
  assert {
    condition     = module.alertx.reserved_concurrency == 1
    error_message = "An unset reserved_concurrency must default to 1."
  }
}

run "reserved_concurrency_can_be_turned_off" {
  command = plan

  variables {
    reserved_concurrency = null
  }

  assert {
    condition     = module.alertx.reserved_concurrency == null
    error_message = "reserved_concurrency = null must reach the module as null (unreserved)."
  }
}

run "the_unused_hold_reminder_settings_reach_the_module" {
  command = plan

  variables {
    unused_hold_grace_minutes = 90
    unused_hold_repeat_hours  = 1.5
  }

  assert {
    condition     = module.alertx.unused_hold_reminders.grace_minutes == 90
    error_message = "unused_hold_grace_minutes must reach the module."
  }
  assert {
    condition     = module.alertx.unused_hold_reminders.repeat_hours == 1.5
    error_message = "unused_hold_repeat_hours must reach the module."
  }
}

run "the_cli_finds_the_settings_lambda_in_the_root_outputs" {
  command = apply

  assert {
    condition = (
      output.settings_function_name == module.alertx.settings_function_name &&
      output.settings_alias_arn == module.alertx.settings_alias_arn
    )
    error_message = "The root must output the settings Lambda and its alias, which alertx deploy saves in the stack record."
  }
}
