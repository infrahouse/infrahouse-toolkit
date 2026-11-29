terraform {
  required_providers {
    local = {
      source  = "hashicorp/local"
      version = "2.5.3"
    }
    random = {
      source  = "hashicorp/random"
      version = "3.7.2"
    }
  }
}

# Moved only: ["no-op"] with a previous_address. Terraform doesn't count it.
moved {
  from = terraform_data.old_name
  to   = terraform_data.new_name
}

resource "terraform_data" "new_name" {
  input = "unchanged"
}

# Moved and updated: counted as a change, under the new address.
moved {
  from = terraform_data.old_name_changed
  to   = terraform_data.new_name_changed
}

resource "terraform_data" "new_name_changed" {
  input = "after"
}

# Forget: ["forget"]. Terraform doesn't count it in the Plan line; OpenTofu adds "N to forget".
removed {
  from = terraform_data.forgotten
  lifecycle {
    destroy = false
  }
}

# Replaced, but the old object is forgotten rather than destroyed: ["forget", "create"], one to add.
resource "terraform_data" "replaced_and_forgotten" {
  triggers_replace = "v2"
  lifecycle {
    destroy = false
  }
}

resource "terraform_data" "unchanged" {
  input = "unchanged"
}

resource "local_file" "existing" {
  filename = "${path.module}/existing.txt"
  content  = "unchanged"
}

resource "local_file" "added" {
  filename = "${path.module}/added.txt"
  content  = "added"
}

# Read at plan time: no entry in resource_changes.
data "local_file" "existing" {
  filename = local_file.existing.filename
}

# Read during apply, because it depends on a resource to create: ["read"]. Terraform doesn't count reads.
data "local_file" "added" {
  filename = local_file.added.filename
}

# Ephemeral resources have no entry in Terraform's resource_changes.
ephemeral "random_password" "ephemeral" {
  length = 8
}
