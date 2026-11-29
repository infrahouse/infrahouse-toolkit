# The Plan line of infrahouse/infrahouse-toolkit#250, an import next to add, change and destroy. Each action has a
# different count, so a count read from the wrong position can't pass:
# "Plan: 1 to import, 2 to add, 3 to change, 4 to destroy."
import {
  to = terraform_data.imported
  id = "made-outside-terraform"
}

resource "terraform_data" "imported" {}

resource "terraform_data" "added" {
  for_each = toset(["first", "second"])
  input    = each.key
}

resource "terraform_data" "changed" {
  count = 3
  input = "after"
}
