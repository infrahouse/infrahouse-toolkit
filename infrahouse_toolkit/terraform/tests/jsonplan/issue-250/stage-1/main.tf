resource "terraform_data" "changed" {
  count = 3
  input = "before"
}

resource "terraform_data" "destroyed" {
  count = 4
  input = "no longer in the configuration"
}
