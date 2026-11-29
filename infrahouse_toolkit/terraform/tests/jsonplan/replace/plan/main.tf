terraform {
  required_providers {
    random = {
      source  = "hashicorp/random"
      version = "3.7.2"
    }
  }
}

variable "canary" {
  type      = string
  sensitive = true
  default   = "ih-plan-canary-3c9e7a1f"
}

# Imported and updated in the same plan: Terraform counts it once in "to import" and once in "to change".
import {
  to = terraform_data.imported_and_updated
  id = "made-outside-terraform"
}

resource "terraform_data" "imported_and_updated" {
  input = "set by terraform after the import"
}

# Destroy, then create: ["delete", "create"].
resource "terraform_data" "replaced" {
  triggers_replace = "v2"
}

# Create, then destroy: ["create", "delete"].
resource "terraform_data" "replaced_create_before_destroy" {
  triggers_replace = "v2"
  lifecycle {
    create_before_destroy = true
  }
}

resource "terraform_data" "trigger" {
  input = "v2"
}

resource "terraform_data" "replaced_by_trigger" {
  lifecycle {
    replace_triggered_by = [terraform_data.trigger]
  }
}

# plan-args replaces it with -replace.
resource "terraform_data" "replaced_by_request" {}

# Replaced, because its keepers change. Its old result is in the JSON plan in plaintext.
resource "random_password" "secret" {
  length = 24
  keepers = {
    rotation = "2"
    canary   = var.canary
  }
}
