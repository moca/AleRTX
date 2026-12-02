mock_provider "aws" {
  mock_resource "aws_sqs_queue" { defaults = { arn = "arn:aws:sqs:us-east-2:111122223333:observer" } }
}
override_resource {
  target = aws_iam_policy.admin["stack"]
  values = { arn = "arn:aws:iam::111122223333:policy/example/stack" }
}
override_resource {
  target = aws_iam_policy.admin["admin"]
  values = { arn = "arn:aws:iam::111122223333:policy/example/admin" }
}
# The placeholders of smoke/local.env.example.
variables {
  account                  = "111122223333"
  project_role_arn         = "arn:aws:iam::111122223333:role/ExampleProjectRole"
  permissions_boundary_arn = "arn:aws:iam::111122223333:policy/ExampleBoundary"
  iam_path                 = "/example/"
  project_tag              = "example-alertx"
  stack                    = "alertx-smoke-12345678"
  zone                     = "us-east-2a"
  ends                     = "2027-01-01T02:00:00Z"
  admin_policies = {
    stack = jsonencode({ Version = "2012-10-17", Statement = [{ Effect = "Allow", Action = "lambda:GetFunction", Resource = "*" }] })
    admin = jsonencode({ Version = "2012-10-17", Statement = [{ Effect = "Allow", Action = "iam:GetRole", Resource = "*" }] })
  }
}
run "fixture" {
  assert {
    condition     = aws_ec2_capacity_reservation.reference.end_date_type == "limited" && aws_ec2_capacity_reservation.reference.end_date == var.ends && aws_ec2_capacity_reservation.reference.instance_count == 1 && aws_ec2_capacity_reservation.reference.tags.Winner == "reference"
    error_message = "Reference must expire and carry run ownership."
  }
  assert {
    condition     = aws_iam_role.admin.permissions_boundary == local.boundary && aws_iam_role.admin.path == "/example/" && contains(aws_resourcegroups_group.pool.configuration[*].type, "AWS::EC2::CapacityReservationPool") && aws_sqs_queue.alerts.name == var.stack
    error_message = "Admin, observer and pool must be scoped to the fixture."
  }
  assert {
    condition     = jsondecode(aws_iam_role.admin.assume_role_policy).Statement[0].Principal.AWS == var.project_role_arn
    error_message = "Only the project role from the inputs may assume the admin."
  }
  assert {
    condition = alltrue([for key, document in var.admin_policies :
      aws_iam_policy.admin[key].path == "/example/" && jsondecode(aws_iam_policy.admin[key].policy) == jsondecode(document) &&
      aws_iam_role_policy_attachment.admin[key].role == aws_iam_role.admin.name &&
      aws_iam_role_policy_attachment.admin[key].policy_arn == aws_iam_policy.admin[key].arn
    ])
    error_message = "Attach both documented managed policies to the admin role."
  }
}

mock_provider "aws" { alias = "reference" }
mock_provider "aws" { alias = "group" }
mock_provider "aws" { alias = "east" }

run "regional_injection" {
  command = plan
  variables {
    home             = "eu-west-1"
    group_region     = "us-west-2"
    reference_region = "ap-northeast-1"
    injection_zone   = "use1-az2"
  }
  assert {
    condition     = jsondecode(aws_iam_role_policy.injection[0].policy).Statement[0].Condition.StringEquals == { "ec2:FisActionId" = "aws:ec2:api-insufficient-instance-capacity-error" }
    error_message = "FIS injection grant must use the action ID condition."
  }
  assert {
    condition = (
      one(aws_fis_experiment_template.fallback[0].target).resource_arns == toset(["arn:aws:iam::111122223333:role/example/alertx-smoke-12345678-cycle"]) &&
      one(aws_fis_experiment_template.fallback[0].stop_condition).source == "none" &&
      { for p in one(aws_fis_experiment_template.fallback[0].action).parameter : p.key => p.value } == { duration = "PT10M", percentage = "100", availabilityZoneIdentifiers = "use1-az2" }
    )
    error_message = "Inject only into the Cycle role in the chosen eastern AZ for ten minutes."
  }
}
