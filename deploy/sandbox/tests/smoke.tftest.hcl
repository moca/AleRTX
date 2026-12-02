# The placeholders of sandbox.auto.tfvars.example (and smoke/local.env.example).
variables {
  account                  = "111122223333"
  project_role_arn         = "arn:aws:iam::111122223333:role/ExampleProjectRole"
  permissions_boundary_arn = "arn:aws:iam::111122223333:policy/ExampleBoundary"
  iam_path                 = "/example/"
  project_tag              = "example-alertx"
}
mock_provider "aws" {
  source = "../../terraform/tests/mocks"
  mock_data "aws_ec2_instance_type_offerings" { defaults = { locations = ["use2-az1"] } }
}
run "default_configuration" {
  command = plan
  assert {
    condition     = module.alertx.schedule_expression == "rate(5 minutes)" && output.availability_zone_id == "use2-az1"
    error_message = "The sandbox must keep its frequency and report the first offering AZ ID."
  }
}
run "smoke_configuration" {
  override_data {
    target = module.alertx.data.aws_region.current
    values = { region = "us-west-2" }
  }
  command = plan
  variables {
    region = "us-west-2"
    run_id = "test"
  }
  assert {
    condition     = module.alertx.schedule_expression == "rate(1 minute)"
    error_message = "A smoke run must receive one scheduled Cycle per minute."
  }
}
