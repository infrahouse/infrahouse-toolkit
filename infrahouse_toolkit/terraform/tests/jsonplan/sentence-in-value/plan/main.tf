# Resources whose values are what Terraform says when a plan has no changes, or only output changes. Terraform prints
# the values in the plan, then "Plan: 5 to add, 0 to change, 0 to destroy." A value must not pass for the message.
resource "terraform_data" "sentence" {
  for_each = toset([
    "No changes. Infrastructure is up-to-date.",
    "No changes. Your infrastructure matches the configuration.",
    "No changes. Your infrastructure still matches the configuration.",
    "No changes. No objects need to be destroyed.",
  ])
  input = each.key
}

# The same, on lines of their own in a multi-line value, with what Terraform prints for a list of actions: they must
# not pass for the real ones either.
resource "terraform_data" "paragraph" {
  input = <<-EOT
    No changes. Your infrastructure matches the configuration.

    You can apply this plan to save these new output values to the Terraform
    state, without changing any real infrastructure.

    Terraform will perform the following actions:

      # terraform_data.fake will be destroyed

    Plan: 9 to add, 9 to change, 9 to destroy.
  EOT
}
