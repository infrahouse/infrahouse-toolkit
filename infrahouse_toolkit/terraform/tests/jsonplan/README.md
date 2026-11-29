# Plan fixtures

Real Terraform plans for the tests of `ih-plan publish`: what `terraform plan -out=tf.plan` printed (`plan.stdout`)
and what `terraform show -json tf.plan` printed (`plan.json`), for the same plan. No file here is written by hand,
except the configurations.

They were generated with the Terraform version in `TERRAFORM_VERSION` (1.16.4, darwin_arm64). The providers, which
need no cloud credentials, are pinned in each configuration: `terraform_data` (built in), `hashicorp/random` 3.7.2
and `hashicorp/local` 2.5.3.

To regenerate them with the `terraform` on your `PATH`, from the repository's root:

```
make plan-fixtures
make plan-fixtures SCENARIOS="issue-250 replace"   # only these
```

`regenerate.sh` works in a temporary directory with a local state. For each scenario it applies the `stage-N/`
configurations in order, then plans `plan/`. See the script for the details.

| Scenario            | What it covers                                                                                  |
|---------------------|-------------------------------------------------------------------------------------------------|
| `issue-250`         | infrahouse/infrahouse-toolkit#250: `Plan: 1 to import, 2 to add, 3 to change, 4 to destroy.`     |
| `replace`           | Every kind of replacement, a resource imported and updated, sensitive values                    |
| `moved-forget-read` | Moves, forgets (`removed` and `destroy = false`), data sources, an ephemeral resource, no-ops    |
| `tainted-deposed`   | A tainted resource and a deposed object                                                         |
| `no-changes`        | `No changes.`: every resource change is a no-op                                                 |
| `outputs-only`      | No resources at all, so `resource_changes` is absent and Terraform prints no `Plan:` line       |
| `errored`           | A plan that failed partway: Terraform saved it with `"errored": true`                           |
| `sentence-in-value` | Values that read like Terraform's "No changes." and output-only messages, and its Plan line     |
| `heading-in-value`  | Outputs that read like Terraform's list of actions, in a plan that only changes outputs         |

The `replace` scenario holds the sensitive value `ih-plan-canary-3c9e7a1f`. It's in plaintext in `plan.json`, and
the tests check that it never reaches a comment, a log line or an error message. The text plan doesn't show it.
