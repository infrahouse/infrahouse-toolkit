# The configuration of stage-1, unchanged: every resource change is ["no-op"], and Terraform prints "No changes."
resource "terraform_data" "unchanged" {
  for_each = toset(["first", "second"])
  input    = each.key
}
