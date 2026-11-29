# edit-state.py gives this resource a deposed object, as a create_before_destroy replacement whose destroy failed
# leaves behind. No provider that runs without cloud credentials can fail a destroy, and Terraform doesn't run
# destroy-time provisioners for a deposed object, so the state edit is the way to get one.
resource "terraform_data" "deposed" {
  input = "current"
}

# The create succeeds and the provisioner fails, so Terraform keeps the object, tainted. The apply of this stage
# fails (see apply-fails).
resource "terraform_data" "tainted" {
  provisioner "local-exec" {
    command = "exit 1"
  }
}
