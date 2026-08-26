# root.hcl → JSON migration

Scripts that split a Terragrunt environment `root.hcl` into:

1. **Infra stub** (`root.hcl`) — `terraform_version_constraint`, `remote_state`, `download_dir`, `terraform.extra_arguments`, plus an `inputs` re-export from JSON
2. **Env vars JSON** (`root.hcl.json`) — top-level `inputs` + `locals`

`mockoutput.hcl` is **not** converted to JSON. Its `read_terragrunt_config("root.hcl")` call is updated to `root.hcl.json`.

`include { path = find_in_parent_folders("root.hcl") }` is **left unchanged** — Terragrunt cannot `include` a `.hcl.json` file. The stub re-exports `inputs = local.root_vars.inputs` so that include still merges root-level variables (`global_tags`, `region`, …) into every child unit.

If an env is already split but the stub has no re-export, re-running `convert_root_hcl.py` (without `--force`) only appends the re-export and does not rewrite `root.hcl.json`.

## Setup

```bash
cd /Users/varun.borar/Developer/POC/json-migration
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

## Usage

```bash
REPO=/path/to/infra-terraform-environments

# 1) Split root.hcl → stub + root.hcl.json (backs up original to old.root.hcl.old)
python convert_root_hcl.py --repo "$REPO" --env qa-prod

# Re-run from backup if already split
python convert_root_hcl.py --repo "$REPO" --env qa-prod --force

# 2) Rewrite read_terragrunt_config references (preview first)
python update_root_refs.py --repo "$REPO" --env qa-prod --dry-run
python update_root_refs.py --repo "$REPO" --env qa-prod

# 3) Plan every module and report whether state changes are planned
python check_terragrunt_plans.py --repo "$REPO" --env qa-prod --dry-run
python check_terragrunt_plans.py --repo "$REPO" --env qa-prod --parallelism 4 \
  --format table --report-file /tmp/qa-prod-plan-report.txt --log-dir /tmp/qa-prod-plan-logs

# Re-run only hung/failed modules (default per-module timeout is 600s)
python check_terragrunt_plans.py --repo "$REPO" --env qa1 --timeout 600 \
  --only ap-south-1/k8s_manifests --only ap-south-1/sns/topics \
  --log-dir ./logd/qa1/plan --report-file ./logs/qa1/qa1-stuck-rerun.txt
```

## Plan drift check (`check_terragrunt_plans.py`)

Discovers units with `terragrunt find`, runs `terragrunt plan -detailed-exitcode` in each, and prints a table:

| Column | Meaning |
|--------|---------|
| `module` | Directory basename |
| `path` | Path relative to the env root |
| `state_changes` | `no` (exit 0), `yes` (exit 2), `error` (other), `skipped` (dry-run) |

Useful flags:

- `--dry-run` — list modules only
- `--limit N` — first N modules (smoke)
- `--only PATH` — only these relative module paths (repeatable)
- `--parallelism N` — concurrent plans (default 4)
- `--lock` — acquire state lock (default uses `-lock=false`)
- `--timeout SEC` — per-module timeout (default **600**; `0` disables). On timeout, kills the whole process group (terragrunt + terraform)
- `--format table|markdown|csv`
- `--report-file PATH` — also write the report to disk
- `--log-dir PATH` — save full plan stdout/stderr per module

Exit code: `0` if all modules have no changes; `2` if any module has changes or errors.

## Env path resolution

Under `$REPO/env/<env>`:

1. Prefer nested `env/<env>/<env>/root.hcl` (qa1-style)
2. Else flat `env/<env>/root.hcl` (qa-prod-style)

## What gets rewritten

| Pattern | Result |
|---------|--------|
| `read_terragrunt_config(find_in_parent_folders("root.hcl"))` | `...("root.hcl.json")` |
| `read_terragrunt_config("root.hcl")` | `read_terragrunt_config("root.hcl.json")` |

Left alone: `include` paths, existing `root.hcl.json` refs, `mockoutput.hcl` filename refs.

## Access paths after migration

Child modules keep the same attribute paths:

```hcl
locals {
  account_vars = read_terragrunt_config(find_in_parent_folders("root.hcl.json"))
}

# local.account_vars.inputs.*
# local.account_vars.locals.*
```

// in infra-terraform-folder
export REPO=$(pwd)

python3 convert_root_hcl.py --repo "$REPO" --env <env-name>
python3 update_root_refs.py --repo "$REPO" --env <env-name> --dry-run

export AWS_PROFILE=<profile-for-env>
export AWS_REGION=<region-for-env>
python3 check_terragrunt_plans.py --repo "$REPO" --env <env-name> --dry-run
python3 check_terragrunt_plans.py --repo "$REPO" --env <env-name> --parallelism 4 --report-file ./logs/<env-name>/plan-report.txt --log-dir ./logs/<env-name>/plan

python3 check_terragrunt_plans.py --repo infra-terraform-environments --env platform5 --parallelism 4 --report-file ./logs/pf5/plan-report.txt --log-dir ./logs/pf5/plan

aws eks update-kubeconfig --name platform5-dev-aws-eks-ap-south-1 --region ap-south-1 --role-arn arn:aws:iam::380555188672:role/platform5-dev_k8s-devops-assumerole_eks_full_access