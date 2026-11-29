#!/usr/bin/env bash
# Regenerates the plan fixtures in this directory with the terraform on PATH.
#
# For each scenario (a directory with a plan/ subdirectory), in a temporary directory with a local state:
#   1. applies each stage-N/ configuration in order (a stage with an apply-fails file must fail its apply), and
#      passes the state through the stage's edit-state.py if it has one;
#   2. plans plan/, with the extra arguments in plan/plan-args if there are any, the way `make plan` does in CI
#      (a plan/ with a plan-fails file must fail its plan);
#   3. saves what `terraform plan` printed as plan.stdout, and what `terraform show -json` printed as plan.json.
# It writes the Terraform version to TERRAFORM_VERSION.
#
# With scenario names as arguments, it regenerates only those.
#
# It needs network access to registry.terraform.io for the providers, and no cloud credentials.
# Run it with `make plan-fixtures`, or `make plan-fixtures SCENARIOS="issue-250 replace"`.
set -euo pipefail

here=$(cd "$(dirname "$0")" && pwd)
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT

terraform version -json | python3 -c 'import json, sys; print(json.load(sys.stdin)["terraform_version"])' \
    > "$here/TERRAFORM_VERSION"
echo "Terraform $(cat "$here/TERRAFORM_VERSION")"

use_configuration() {
    local source=$1 target=$2
    rm -f "$target"/*.tf
    cp "$source"/*.tf "$target"/
    terraform -chdir="$target" init -input=false -no-color > "$target/init.log" 2>&1 \
        || { cat "$target/init.log"; exit 1; }
}

if [[ $# -gt 0 ]]; then
    plan_dirs=()
    for scenario in "$@"; do
        [[ -d "$here/$scenario/plan" ]] || { echo "No scenario $scenario: $here/$scenario/plan doesn't exist."; exit 1; }
        plan_dirs+=("$here/$scenario/plan")
    done
else
    plan_dirs=("$here"/*/plan)
fi

for plan_dir in "${plan_dirs[@]}"; do
    scenario_dir=$(dirname "$plan_dir")
    scenario=$(basename "$scenario_dir")
    target="$work/$scenario"
    mkdir -p "$target"
    echo "== $scenario"

    for stage_dir in "$scenario_dir"/stage-*; do
        [[ -d "$stage_dir" ]] || continue
        echo "   apply $(basename "$stage_dir")"
        use_configuration "$stage_dir" "$target"
        if [[ -f "$stage_dir/apply-fails" ]]; then
            if terraform -chdir="$target" apply -auto-approve -input=false -no-color > "$target/apply.log" 2>&1; then
                echo "The apply of $scenario/$(basename "$stage_dir") was expected to fail, and it succeeded."
                exit 1
            fi
        else
            terraform -chdir="$target" apply -auto-approve -input=false -no-color > "$target/apply.log" 2>&1 \
                || { cat "$target/apply.log"; exit 1; }
        fi
        if [[ -f "$stage_dir/edit-state.py" ]]; then
            echo "   edit the state with $(basename "$stage_dir")/edit-state.py"
            terraform -chdir="$target" state pull | python3 "$stage_dir/edit-state.py" > "$target/edited.tfstate"
            terraform -chdir="$target" state push "$target/edited.tfstate"
        fi
    done

    echo "   plan"
    use_configuration "$plan_dir" "$target"
    plan_args=()
    if [[ -f "$plan_dir/plan-args" ]]; then
        read -ra plan_args < "$plan_dir/plan-args"
    fi
    plan_exit_code=0
    terraform -chdir="$target" plan -input=false -no-color -out=tf.plan ${plan_args[@]+"${plan_args[@]}"} \
        > "$scenario_dir/plan.stdout" 2> "$target/plan.stderr" || plan_exit_code=$?
    if [[ -f "$plan_dir/plan-fails" ]]; then
        if [[ $plan_exit_code -eq 0 ]]; then
            echo "The plan of $scenario was expected to fail, and it succeeded."
            exit 1
        fi
    elif [[ $plan_exit_code -ne 0 ]]; then
        cat "$target/plan.stderr"
        exit 1
    fi
    terraform -chdir="$target" show -json tf.plan > "$scenario_dir/plan.json"
done
