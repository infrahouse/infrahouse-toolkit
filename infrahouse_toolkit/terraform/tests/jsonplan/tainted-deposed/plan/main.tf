# The current object is unchanged; the deposed one is to destroy: ["delete"] with a "deposed" key, at the address of
# the current object.
resource "terraform_data" "deposed" {
  input = "current"
}

# Tainted: "is tainted, so must be replaced", ["delete", "create"].
resource "terraform_data" "tainted" {}
