# Outputs whose values are what Terraform prints for a plan with resource actions. The plan only changes outputs:
# Terraform prints no list of actions and no Plan line, and says that only outputs change.
output "heading" {
  value = "Terraform will perform the following actions"
}

output "lines" {
  value = <<-EOT
    Terraform will perform the following actions:

      # terraform_data.fake will be created

    Plan: 9 to add, 9 to change, 9 to destroy.
  EOT
}
