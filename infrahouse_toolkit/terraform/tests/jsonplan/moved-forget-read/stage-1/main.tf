terraform {
  required_providers {
    local = {
      source  = "hashicorp/local"
      version = "2.5.3"
    }
  }
}

resource "terraform_data" "old_name" {
  input = "unchanged"
}

resource "terraform_data" "old_name_changed" {
  input = "before"
}

resource "terraform_data" "forgotten" {
  input = "unchanged"
}

resource "terraform_data" "replaced_and_forgotten" {
  triggers_replace = "v1"
}

resource "terraform_data" "unchanged" {
  input = "unchanged"
}

resource "local_file" "existing" {
  filename = "${path.module}/existing.txt"
  content  = "unchanged"
}
