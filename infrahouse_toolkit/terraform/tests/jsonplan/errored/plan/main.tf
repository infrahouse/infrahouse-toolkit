terraform {
  required_providers {
    local = {
      source  = "hashicorp/local"
      version = "2.5.3"
    }
  }
}

# Planning fails reading the data source, after Terraform has planned terraform_data.planned. terraform plan exits
# with 1 and still saves the plan file, marked "errored": true, with an incomplete resource_changes.
resource "terraform_data" "planned" {
  input = "planned before the error"
}

data "local_file" "missing" {
  filename = "${path.module}/does-not-exist.txt"
}
