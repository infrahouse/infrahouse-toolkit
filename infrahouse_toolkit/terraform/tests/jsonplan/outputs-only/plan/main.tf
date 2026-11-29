# No resources at all. Terraform leaves resource_changes out of the JSON plan (it's omitempty) and prints no Plan
# line, only "Changes to Outputs".
output "greeting" {
  value = "hello"
}
