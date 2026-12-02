mock_provider "aws" {
  source          = "./tests/mocks"
  override_during = plan
}

variables {
  home_region = "us-east-2"
  name        = "a"
  alert_email = "someone@example.com"
}

run "stack_a" {
  command = plan
}

run "two_stacks_scope_every_reservation_grant" {
  command = plan
  variables { name = "b" }
  assert {
    condition = alltrue(flatten([
      for stack, policy in { a = run.stack_a.cycle_policy_json, b = aws_iam_role_policy.cycle.policy } : [
        for action, tag in {
          "ec2:CreateCapacityReservation" = "aws:RequestTag/alertx:stack"
          "ec2:ModifyCapacityReservation" = "aws:ResourceTag/alertx:stack"
          "ec2:CancelCapacityReservation" = "aws:ResourceTag/alertx:stack"
        } : one([for s in jsondecode(policy).Statement : s.Condition.StringEquals[tag] if contains(s.Action, action) && s.Effect == "Allow"]) == stack
      ]
    ]))
    error_message = "Each stack must require its own tag value for Create, Modify and Cancel."
  }
}

run "two_stacks_settings_roles_cancel_only_their_own_holds" {
  command = plan
  variables { name = "b" }
  assert {
    condition = alltrue([
      for stack, policy in { a = run.stack_a.settings_policy_json, b = aws_iam_role_policy.settings.policy } :
      one([for s in jsondecode(policy).Statement : s.Condition.StringEquals if contains(s.Action, "ec2:CancelCapacityReservation")])
      == { "aws:ResourceTag/alertx:stack" = stack }
    ])
    error_message = "Each stack's settings role must cancel only reservations tagged with its own stack name (alertx release)."
  }
  assert {
    condition = alltrue([
      for s in jsondecode(aws_iam_role_policy.settings.policy).Statement :
      length(setintersection(s.Action, ["ec2:CreateCapacityReservation", "ec2:ModifyCapacityReservation", "ec2:CreateTags", "lambda:InvokeFunction", "dynamodb:DeleteItem"])) == 0
    ])
    error_message = "The settings role may cancel its stack's Holds, but never create, modify or tag a reservation, delete state or invoke a Lambda."
  }
}
