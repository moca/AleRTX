terraform {
  # Variable validations that refer to other variables need 1.9.
  required_version = ">= 1.10"

  required_providers {
    aws = {
      source = "hashicorp/aws"
      # The state table's index uses global_secondary_index.key_schema (fixed in 6.37).
      version = ">= 6.37"
    }
    archive = {
      source  = "hashicorp/archive"
      version = ">= 2.4"
    }
  }
}
