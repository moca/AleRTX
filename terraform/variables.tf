# The terraform.tfvars contract: the stack settings. Requests are not here: each Cycle reads
# them from the config table's document, which the alertx CLI manages (docs/configuration.md).
#
# Variables with a default are not nullable, so a root module may pass null for "use the
# default".

variable "home_region" {
  description = "The region the stack (Lambda, table, topic) runs in. It must be the region of the AWS provider passed to this module. Requests may be in other regions."
  type        = string
  default     = "us-east-1"
  nullable    = false

  validation {
    condition     = can(regex("^[a-z]{2}(-[a-z]+)+-[0-9]+$", var.home_region))
    error_message = "home_region must be an AWS region name such as \"us-east-1\"."
  }
}

variable "alert_email" {
  description = "The address every Alert is sent to. AWS emails it a subscription confirmation, which must be accepted before Alerts arrive."
  type        = string

  validation {
    condition     = var.alert_email == null || can(regex("^[^@[:space:]]+@[^@[:space:]]+\\.[^@[:space:]]+$", var.alert_email))
    error_message = "alert_email must be an email address."
  }
}

variable "probe_frequency_minutes" {
  description = "How often a Cycle runs, probing every Request that is due: 1-60 minutes."
  type        = number
  default     = 5
  nullable    = false

  validation {
    condition     = floor(var.probe_frequency_minutes) == var.probe_frequency_minutes && var.probe_frequency_minutes >= 1 && var.probe_frequency_minutes <= 60
    error_message = "probe_frequency_minutes must be a whole number from 1 to 60."
  }
}

variable "notify_cooldown_minutes" {
  description = "How long a notify Request is not probed after a successful Probe."
  type        = number
  default     = 30
  nullable    = false

  validation {
    condition     = floor(var.notify_cooldown_minutes) == var.notify_cooldown_minutes && var.notify_cooldown_minutes >= 0
    error_message = "notify_cooldown_minutes must be a whole number of minutes, 0 or more."
  }
}

variable "unused_hold_grace_minutes" {
  description = "How long a Hold may sit unused (no instance in it) before the first unused-Hold Alert, counted from its creation, or from when it became unused again."
  type        = number
  default     = 60
  nullable    = false

  validation {
    condition     = floor(var.unused_hold_grace_minutes) == var.unused_hold_grace_minutes && var.unused_hold_grace_minutes >= 1
    error_message = "unused_hold_grace_minutes must be a whole number of minutes, 1 or more."
  }
}

variable "unused_hold_repeat_hours" {
  description = "How often the unused-Hold Alert repeats while a Hold stays unused; it stops once an instance uses the Hold. At least 0.0167 (one minute)."
  type        = number
  default     = 6
  nullable    = false

  validation {
    condition     = var.unused_hold_repeat_hours >= 0.0167
    error_message = "unused_hold_repeat_hours must be at least 0.0167 (one minute)."
  }
}

variable "extra_tags" {
  description = "Tags for everything AleRTX creates: this stack's resources and every capacity reservation. ManagedBy = \"AleRTX\" is always added. ManagedBy, aws:* and alertx:* keys are reserved, in any case; at most 47 keys, Hold tags' entry rules, and at most 2048 bytes as JSON. Notify Probes carry them too: never select workloads on them."
  type        = map(string)
  default     = {}
  nullable    = false

  validation {
    condition = alltrue([
      for k, v in var.extra_tags :
      length(k) >= 1 && length(k) <= 128 && length(v) <= 256 && !startswith(lower(k), "aws:") && !startswith(lower(k), "alertx:") && lower(k) != "managedby"
    ])
    error_message = "extra_tags keys must be 1-128 characters and exclude ManagedBy, aws:* and alertx:*, in any case; values at most 256 characters."
  }

  # The same entry rules as Hold tags (alertx.validation.tag_entry_errors).
  validation {
    condition = alltrue([
      for k, v in var.extra_tags : !strcontains(k, "=") && trimspace(k) == k && trimspace(v) == v
    ])
    error_message = "extra_tags keys may not contain =, and keys and values may not start or end with whitespace (= is fine in a value)."
  }

  # The settings Lambda gets jsonencode(var.extra_tags) in its environment (terraform/settings.tf),
  # within Lambda's 4 KB for all its variables. base64encode encodes the UTF-8 bytes.
  validation {
    condition     = length(base64encode(jsonencode(var.extra_tags))) / 4 * 3 - length(regexall("=", base64encode(jsonencode(var.extra_tags)))) <= 2048
    error_message = "extra_tags is too large for the settings Lambda environment (${length(base64encode(jsonencode(var.extra_tags))) / 4 * 3 - length(regexall("=", base64encode(jsonencode(var.extra_tags))))} bytes; at most 2048)."
  }

  validation {
    condition     = length(var.extra_tags) <= 47
    error_message = "extra_tags may hold at most 47 keys: EC2 allows 50 tags per reservation and AleRTX adds its own 3 (ManagedBy, alertx:stack, alertx:client-token)."
  }
}

# Deployment settings: not part of the tfvars contract, for callers of this module.

variable "name" {
  description = "Prefix of every resource name, so several stacks can share an account and region."
  type        = string
  default     = "alertx"
  nullable    = false

  validation {
    condition     = can(regex("^[a-zA-Z][a-zA-Z0-9-]{0,31}$", var.name)) && !can(regex("^(xn--|sthree-|amzn-s3-demo-)", lower(var.name)))
    error_message = "name must be 1-32 letters, digits or '-', starting with a letter."
  }
}

variable "reserved_concurrency" {
  description = "Reserved concurrency of the Lambda: 1 (the default) runs one Cycle at a time. null leaves it unreserved, for accounts whose concurrency quota leaves none to reserve (Lambda keeps 100 unreserved); the Request Lease keeps overlapping Cycles safe either way."
  type        = number
  default     = 1

  validation {
    condition     = var.reserved_concurrency == null ? true : floor(var.reserved_concurrency) == var.reserved_concurrency && var.reserved_concurrency >= 1
    error_message = "reserved_concurrency must be a whole number, 1 or more (0 would stop every Cycle), or null for unreserved."
  }
}

variable "log_retention_days" {
  description = "How long the Lambda's CloudWatch logs are kept."
  type        = number
  default     = 30
  nullable    = false

  validation {
    condition     = contains([1, 3, 5, 7, 14, 30, 60, 90, 120, 150, 180, 365, 400, 545, 731, 1096, 1827, 2192, 2557, 2922, 3288, 3653], var.log_retention_days)
    error_message = "log_retention_days must be a CloudWatch Logs retention value, e.g. 7, 14, 30, 90 or 365."
  }
}

variable "iam_role_path" {
  description = "Path for the IAM roles this module creates, for accounts that only allow roles under a given path."
  type        = string
  default     = "/"
  nullable    = false

  validation {
    condition     = can(regex("^/([!-~]+/)?$", var.iam_role_path)) && length(var.iam_role_path) <= 512
    error_message = "iam_role_path must start and end with '/', e.g. \"/\" or \"/alertx/\"."
  }
}

variable "permissions_boundary_arn" {
  description = "ARN of a managed policy to set as the permissions boundary of the IAM roles this module creates; null for none."
  type        = string
  default     = null

  validation {
    condition     = var.permissions_boundary_arn == null ? true : can(regex("^arn:[a-z-]+:iam::([0-9]{12}|aws):policy/", var.permissions_boundary_arn))
    error_message = "permissions_boundary_arn must be an IAM policy ARN."
  }
}
