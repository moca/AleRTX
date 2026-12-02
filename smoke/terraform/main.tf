# Provider source: Terraform Public Registry. The caller keeps local state in the run folder.
terraform {
  required_version = ">= 1.10"
  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = ">= 6.37"
    }
  }
}
variable "stack" { type = string }
variable "zone" { type = string }
variable "ends" { type = string }
variable "admin_policies" { type = object({ stack = string, admin = string }) }
# The sandbox inputs: smoke/live.py passes them from smoke/local.env (docs/maintainers/smoke-test.md).
variable "account" {
  type        = string
  description = "The sandbox account ID (SMOKE_ACCOUNT_ID)."
  validation {
    condition     = can(regex("^[0-9]{12}$", var.account))
    error_message = "account (SMOKE_ACCOUNT_ID) must be a 12-digit AWS account ID."
  }
}
variable "project_role_arn" {
  type        = string
  description = "The role the smoke runs as, which assumes the admin role (SMOKE_PROJECT_ROLE_ARN)."
}
variable "permissions_boundary_arn" {
  type        = string
  description = "The boundary on every role the smoke creates (SMOKE_PERMISSIONS_BOUNDARY_ARN)."
}
variable "iam_path" {
  type        = string
  description = "The IAM path of the smoke's roles and policies (SMOKE_IAM_PATH)."
  validation {
    condition     = can(regex("^/([^/]+/)*$", var.iam_path))
    error_message = "iam_path (SMOKE_IAM_PATH) must start and end with /."
  }
}
variable "project_tag" {
  type        = string
  description = "The Project tag on everything the smoke creates (SMOKE_PROJECT_TAG)."
}
locals {
  account  = var.account
  boundary = var.permissions_boundary_arn
}
variable "home" {
  type    = string
  default = "us-east-2"
}
variable "reference_region" {
  type    = string
  default = "us-east-2"
}
variable "group_region" {
  type    = string
  default = "us-east-2"
}
provider "aws" {
  region              = var.home
  allowed_account_ids = [local.account]
  default_tags {
    tags = { Project = var.project_tag, SmokeRun = var.stack }
  }
}
provider "aws" {
  alias               = "reference"
  region              = var.reference_region
  allowed_account_ids = [local.account]
  default_tags {
    tags = { Project = var.project_tag, SmokeRun = var.stack }
  }
}
provider "aws" {
  alias               = "group"
  region              = var.group_region
  allowed_account_ids = [local.account]
  default_tags {
    tags = { Project = var.project_tag, SmokeRun = var.stack }
  }
}
resource "aws_iam_role" "admin" {
  name                 = "smoke-admin-${var.stack}"
  path                 = var.iam_path
  permissions_boundary = local.boundary
  assume_role_policy = jsonencode({ Version = "2012-10-17", Statement = [{
    Effect = "Allow", Action = "sts:AssumeRole", Principal = { AWS = var.project_role_arn }
  }] })
}
resource "aws_iam_policy" "admin" {
  for_each = var.admin_policies
  name     = "smoke-admin-${var.stack}-${each.key}"
  path     = var.iam_path
  policy   = each.value
}
resource "aws_iam_role_policy_attachment" "admin" {
  for_each   = aws_iam_policy.admin
  role       = aws_iam_role.admin.name
  policy_arn = each.value.arn
}
resource "aws_ec2_capacity_reservation" "reference" {
  provider                = aws.reference
  availability_zone       = var.zone
  instance_type           = "g4dn.xlarge"
  instance_platform       = "Linux/UNIX"
  instance_count          = 1
  instance_match_criteria = "targeted"
  end_date_type           = "limited"
  end_date                = var.ends
  tags                    = { Sample = "reference", Winner = "reference" }
}
resource "aws_resourcegroups_group" "pool" {
  provider = aws.group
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
resource "aws_sqs_queue" "alerts" { name = var.stack }
resource "aws_sqs_queue_policy" "alerts" {
  queue_url = aws_sqs_queue.alerts.url
  policy = jsonencode({ Version = "2012-10-17", Statement = [{
    Effect    = "Allow", Principal = { Service = "sns.amazonaws.com" }, Action = "sqs:SendMessage", Resource = aws_sqs_queue.alerts.arn,
    Condition = { ArnEquals = { "aws:SourceArn" = "arn:aws:sns:${var.home}:${local.account}:${var.stack}-alerts" } }
  }] })
}
output "reference" { value = aws_ec2_capacity_reservation.reference.id }
output "queue" { value = aws_sqs_queue.alerts.url }
