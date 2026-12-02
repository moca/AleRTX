# The tfvars contract: invalid stack settings are rejected at plan time.

mock_provider "aws" {
  source = "./tests/mocks"
}

variables {
  home_region = "us-east-2"
  alert_email = "someone@example.com"
}

run "every_stack_setting_is_accepted" {
  command = plan

  variables {
    probe_frequency_minutes   = 10
    notify_cooldown_minutes   = 45
    unused_hold_grace_minutes = 90
    unused_hold_repeat_hours  = 12
    extra_tags                = { Team = "ml" }
  }
}

run "frequency_below_1_minute_is_rejected" {
  command = plan
  variables {
    probe_frequency_minutes = 0
  }
  expect_failures = [var.probe_frequency_minutes]
}

run "frequency_above_60_minutes_is_rejected" {
  command = plan
  variables {
    probe_frequency_minutes = 61
  }
  expect_failures = [var.probe_frequency_minutes]
}

run "fractional_frequency_is_rejected" {
  command = plan
  variables {
    probe_frequency_minutes = 2.5
  }
  expect_failures = [var.probe_frequency_minutes]
}

run "a_bad_email_is_rejected" {
  command = plan
  variables {
    alert_email = "not-an-email"
  }
  expect_failures = [var.alert_email]
}

run "a_negative_cooldown_is_rejected" {
  command = plan
  variables {
    notify_cooldown_minutes = -1
  }
  expect_failures = [var.notify_cooldown_minutes]
}

run "an_aws_tag_prefix_is_rejected" {
  command = plan
  variables {
    extra_tags = { "AWS:team" = "ml" }
  }
  expect_failures = [var.extra_tags]
}

run "a_repeat_under_one_minute_is_rejected" {
  command = plan
  variables {
    unused_hold_repeat_hours = 0.0000000001
  }
  expect_failures = [var.unused_hold_repeat_hours]
}

run "a_repeat_of_one_minute_is_accepted" {
  command = plan
  variables {
    unused_hold_repeat_hours = 0.0167
  }
  assert {
    condition     = jsondecode(aws_scheduler_schedule.cycle.target[0].input).unused_hold_repeat_hours == 0.0167
    error_message = "A one-minute repeat (0.0167 hours) is the smallest accepted."
  }
}

run "extra_tags_refuses_the_stack_tag" {
  command = plan
  variables {
    extra_tags = { "AlertX:stack" = "b" }
  }
  expect_failures = [var.extra_tags]
}

run "extra_tags_refuses_managed_by" {
  command = plan
  variables {
    extra_tags = { ManagedBy = "another" }
  }
  expect_failures = [var.extra_tags]
}

run "extra_tags_of_47_keys_are_accepted" {
  command = plan
  variables {
    extra_tags = { for n in range(47) : "s${n}" => "x" }
  }
}

run "extra_tags_of_48_keys_are_rejected" {
  command = plan
  variables {
    extra_tags = { for n in range(48) : "s${n}" => "x" }
  }
  expect_failures = [var.extra_tags]
}

run "extra_tags_refuses_equals_in_a_key" {
  command = plan
  variables {
    extra_tags = { "a=b" = "gpu" }
  }
  expect_failures = [var.extra_tags]
}

run "extra_tags_refuses_a_padded_value" {
  command = plan
  variables {
    extra_tags = { team = " gpu " }
  }
  expect_failures = [var.extra_tags]
}

run "extra_tags_refuses_a_padded_key" {
  command = plan
  variables {
    extra_tags = { "team\t" = "gpu" }
  }
  expect_failures = [var.extra_tags]
}

run "extra_tags_keep_equals_in_a_value" {
  command = plan
  variables {
    extra_tags = { selector = "a=b", "cost center" = "a b" }
  }
}

# The settings Lambda's ALERTX_EXTRA_TAGS: at most 2048 UTF-8 bytes of jsonencode.
run "extra_tags_over_2048_ascii_bytes_are_rejected" {
  command = plan
  variables {
    extra_tags = { for n in range(8) : format("k%02d", n) => join("", [for i in range(256) : "v"]) }
  }
  expect_failures = [var.extra_tags]
}

run "extra_tags_of_2048_multibyte_bytes_are_accepted" {
  command = plan
  variables {
    extra_tags = {
      k0 = join("", [for i in range(256) : "中"])
      k1 = join("", [for i in range(256) : "中"])
      k2 = "${join("", [for i in range(162) : "中"])}a"
    }
  }
}

run "extra_tags_of_2049_multibyte_bytes_are_rejected" {
  command = plan
  variables {
    extra_tags = {
      k0 = join("", [for i in range(256) : "中"])
      k1 = join("", [for i in range(256) : "中"])
      k2 = "${join("", [for i in range(162) : "中"])}aa"
    }
  }
  expect_failures = [var.extra_tags]
}
