terraform {
  required_providers {
    random = {
      source  = "hashicorp/random"
      version = "3.7.2"
    }
  }
}

# A sensitive value that the JSON plan holds in plaintext (in variables and in the keepers of random_password.secret)
# and the text plan hides. Tests check that it never reaches the comment, the logs or an error message.
variable "canary" {
  type      = string
  sensitive = true
  default   = "ih-plan-canary-3c9e7a1f"
}

resource "terraform_data" "replaced" {
  triggers_replace = "v1"
}

resource "terraform_data" "replaced_create_before_destroy" {
  triggers_replace = "v1"
  lifecycle {
    create_before_destroy = true
  }
}

resource "terraform_data" "trigger" {
  input = "v1"
}

resource "terraform_data" "replaced_by_trigger" {
  lifecycle {
    replace_triggered_by = [terraform_data.trigger]
  }
}

resource "terraform_data" "replaced_by_request" {}

resource "random_password" "secret" {
  length = 24
  keepers = {
    rotation = "1"
    canary   = var.canary
  }
}
