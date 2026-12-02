# The maintainers' sandbox deployment. The backend and the provider each assume the project
# role from the ambient credentials. The sandbox's own values stay out of the repository:
#   terraform init -backend-config=backend.hcl   # copy backend.hcl.example
#   sandbox.auto.tfvars                          # copy sandbox.auto.tfvars.example
# Both copies are gitignored. See docs/maintainers/smoke-test.md.

terraform {
  required_version = ">= 1.10"

  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = ">= 6.37"
    }
  }

  # bucket, region and assume_role come from backend.hcl (terraform init -backend-config).
  backend "s3" {
    key          = "alertx/sandbox.tfstate"
    encrypt      = true
    use_lockfile = true
  }
}

locals {
  project_tags = { Project = var.project_tag }
  # The first AZ ID in the selected region that offers g4dn.xlarge, for the sandbox's
  # Requests, which the config table holds (docs/configuration.md).
  availability_zone_id = sort(data.aws_ec2_instance_type_offerings.g4dn_xlarge.locations)[0]
}

provider "aws" {
  region = var.region

  allowed_account_ids = [var.account]

  assume_role {
    role_arn = var.project_role_arn
  }

  default_tags {
    tags = local.project_tags
  }
}

data "aws_ec2_instance_type_offerings" "g4dn_xlarge" {
  location_type = "availability-zone-id"

  filter {
    name   = "instance-type"
    values = ["g4dn.xlarge"]
  }
}

module "alertx" {
  source = "../../terraform"

  home_region = var.region
  # A smoke run (run_id set) has no email subscription and a Cycle every minute.
  alert_email             = var.run_id == null ? "alertx-test@example.com" : null
  probe_frequency_minutes = var.run_id == null ? 5 : 1
  notify_cooldown_minutes = 30
  # Also on the reservations the Lambda creates, which provider default_tags don't reach.
  extra_tags = merge(local.project_tags, var.run_id == null ? {} : { SmokeRun = var.run_id })

  iam_role_path            = var.iam_path
  permissions_boundary_arn = var.permissions_boundary_arn
}

output "availability_zone_id" {
  value = local.availability_zone_id
}

output "function_name" {
  value = module.alertx.function_name
}

output "log_group_name" {
  value = module.alertx.log_group_name
}

output "state_table_name" {
  value = module.alertx.state_table_name
}

output "config_table_name" {
  value = module.alertx.config_table_name
}

variable "region" {
  type    = string
  default = "us-east-2"
}
variable "run_id" {
  type    = string
  default = null
}

# The sandbox inputs, the same as the smoke's (smoke/local.env): sandbox.auto.tfvars.
variable "account" {
  type        = string
  description = "The sandbox account ID (SMOKE_ACCOUNT_ID); the provider refuses any other."
  validation {
    condition     = can(regex("^[0-9]{12}$", var.account))
    error_message = "account must be a 12-digit AWS account ID."
  }
}
variable "project_role_arn" {
  type        = string
  description = "The role the provider assumes (SMOKE_PROJECT_ROLE_ARN)."
}
variable "permissions_boundary_arn" {
  type        = string
  description = "The boundary on every role the stack creates (SMOKE_PERMISSIONS_BOUNDARY_ARN)."
}
variable "iam_path" {
  type        = string
  description = "The IAM path of the stack's roles and policies (SMOKE_IAM_PATH)."
}
variable "project_tag" {
  type        = string
  description = "The Project tag on everything the stack creates (SMOKE_PROJECT_TAG)."
}
output "alert_topic_arn" {
  value = module.alertx.alert_topic_arn
}
output "lambda_role_arn" {
  value = module.alertx.lambda_role_arn
}
