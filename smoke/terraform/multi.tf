variable "injection_zone" {
  type    = string
  default = null
}
locals {
  injection = var.injection_zone != null ? 1 : 0
  cycle_arn = "arn:aws:iam::${local.account}:role${var.iam_path}${var.stack}-cycle"
  action_id = "aws:ec2:api-insufficient-instance-capacity-error"
}
provider "aws" {
  alias               = "east"
  region              = "us-east-1"
  allowed_account_ids = [local.account]
  default_tags { tags = { Project = var.project_tag, SmokeRun = var.stack } }
}
resource "aws_resourcegroups_group" "east" {
  count    = local.injection
  provider = aws.east
  name     = var.stack
  configuration { type = "AWS::EC2::CapacityReservationPool" }
  configuration {
    type = "AWS::ResourceGroups::Generic"
    parameters {
      name   = "allowed-resource-types"
      values = ["AWS::EC2::CapacityReservation"]
    }
  }
}
resource "aws_iam_role" "fis" {
  count                = local.injection
  name                 = "${var.stack}-fis"
  path                 = var.iam_path
  permissions_boundary = local.boundary
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Action    = "sts:AssumeRole"
      Principal = { Service = "fis.amazonaws.com" }
      Condition = {
        StringEquals = { "aws:SourceAccount" = local.account }
        ArnLike      = { "aws:SourceArn" = "arn:aws:fis:us-east-1:${local.account}:experiment/*" }
      }
    }]
  })
}
resource "aws_iam_role_policy" "injection" {
  count = local.injection
  name  = "inject"
  role  = aws_iam_role.fis[0].id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect   = "Allow"
      Action   = "ec2:InjectApiError"
      Resource = "*"
      Condition = {
        StringEquals = {
          "ec2:FisActionId" = local.action_id
        }
        "ForAllValues:ArnEquals" = { "ec2:FisTargetArns" = local.cycle_arn }
        Null                     = { "ec2:FisTargetArns" = "false" }
      }
    }]
  })
}
resource "aws_fis_experiment_template" "fallback" {
  count       = local.injection
  provider    = aws.east
  description = "Exercise ${var.stack} regional Capacity Reservation fallback"
  role_arn    = aws_iam_role.fis[0].arn
  stop_condition {
    source = "none"
  }
  target {
    name           = "cycle"
    resource_type  = "aws:iam:role"
    selection_mode = "ALL"
    resource_arns  = [local.cycle_arn]
  }
  action {
    name      = "inject"
    action_id = local.action_id
    target {
      key   = "Roles"
      value = "cycle"
    }
    dynamic "parameter" {
      for_each = { duration = "PT10M", percentage = "100", availabilityZoneIdentifiers = var.injection_zone }
      content {
        key   = parameter.key
        value = parameter.value
      }
    }
  }
}
output "template" { value = one(aws_fis_experiment_template.fallback[*].id) }
