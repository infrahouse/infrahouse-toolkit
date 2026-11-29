resource "terraform_data" "unchanged" {
  for_each = toset(["first", "second"])
  input    = each.key
}
