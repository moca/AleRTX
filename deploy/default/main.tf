# The root configuration a user deploys: put the stack settings in terraform.tfvars next to
# this file (see terraform.tfvars.example), then terraform init && terraform apply. Requests
# are not here: the alertx CLI writes them to the stack's config table
# (docs/configuration.md). Every variable is passed through to the module in ../../terraform,
# which declares and validates the contract (terraform/variables.tf); null means the
# module's default.

terraform {
  required_version = ">= 1.10"

  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = ">= 6.37"
    }
  }
}

variable "allowed_account_ids" {
  type    = list(string)
  default = null
}

provider "aws" {
  allowed_account_ids = var.allowed_account_ids
  region              = coalesce(var.home_region, "us-east-1")
}

module "alertx" {
  source = "../../terraform"

  name                      = var.name
  home_region               = coalesce(var.home_region, "us-east-1")
  alert_email               = var.alert_email
  probe_frequency_minutes   = var.probe_frequency_minutes
  notify_cooldown_minutes   = var.notify_cooldown_minutes
  unused_hold_grace_minutes = var.unused_hold_grace_minutes
  unused_hold_repeat_hours  = var.unused_hold_repeat_hours
  extra_tags                = var.extra_tags
  reserved_concurrency      = var.reserved_concurrency
  log_retention_days        = var.log_retention_days
  iam_role_path             = var.iam_role_path
  permissions_boundary_arn  = var.permissions_boundary_arn
}

variable "name" {
  description = "Prefix of stack resources and ownership tag on reservations."
  type        = string
  default     = "alertx"
}

variable "home_region" {
  description = "See terraform/variables.tf. Default \"us-east-1\"."
  type        = string
  default     = null
}

variable "alert_email" {
  description = "See terraform/variables.tf."
  type        = string
}

variable "probe_frequency_minutes" {
  description = "See terraform/variables.tf. Default 5."
  type        = number
  default     = null
}

variable "notify_cooldown_minutes" {
  description = "See terraform/variables.tf. Default 30."
  type        = number
  default     = null
}

variable "unused_hold_grace_minutes" {
  description = "See terraform/variables.tf."
  type        = number
  default     = null
}

variable "unused_hold_repeat_hours" {
  description = "See terraform/variables.tf."
  type        = number
  default     = null
}

variable "extra_tags" {
  description = "See terraform/variables.tf."
  type        = map(string)
  default     = null
}

variable "reserved_concurrency" {
  description = "See terraform/variables.tf. Default 1; null for unreserved, on accounts with a low Lambda concurrency quota."
  type        = number
  default     = 1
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

output "alert_topic_arn" {
  value = module.alertx.alert_topic_arn
}

variable "log_retention_days" {
  type    = number
  default = null
}

variable "iam_role_path" {
  type    = string
  default = null
}

variable "permissions_boundary_arn" {
  type    = string
  default = null
}

output "function_name" {
  value = module.alertx.function_name
}

output "settings_function_name" {
  value = module.alertx.settings_function_name
}

output "settings_alias_arn" {
  value = module.alertx.settings_alias_arn
}
