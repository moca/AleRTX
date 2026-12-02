# Deploy AleRTX

← [README](../README.md) · [Docs index](README.md)

This page covers what you need, how to install the `alertx` CLI, and what `alertx deploy` asks and does. The stack is the set of AWS resources that `alertx deploy` creates in your account with Terraform. Nothing runs on your machine between commands: the stack does the work in AWS.

## Requirements

- **[uv](https://docs.astral.sh/uv/).** It installs the Python that AleRTX needs (3.13) if you do not have it.
- **Terraform 1.10 or later**, on your `PATH`. `alertx deploy` and `alertx teardown` check it before they ask anything.
- **An AWS login in the account that will own the stack.** AleRTX uses the standard credential chain: `aws sso login`, `aws login`, a profile (`AWS_PROFILE`), or temporary credentials. An `aws login` profile needs the AWS CRT, which the package installs for you (`boto3[crt]`).
- **The AWS permissions to create the stack**, including IAM roles. An administrator login works. The exact policy is in [admin-permissions.md](admin-permissions.md).

The AWS CLI and jq are optional. Only some manual commands in these docs use them.

## Install

Install the CLI from the release tag:

```sh
uv tool install 'git+https://github.com/moca/AleRTX@v2.1.1'
alertx --version
```

`uv tool install` puts `alertx` on your `PATH`. If your shell does not find it, `uv tool update-shell` adds uv's tool directory to your `PATH`. The package contains the Terraform module and its root configuration, so you need no checkout of the repository.

## Upgrade to a newer release

A new CLI does not change a stack that is already deployed: its Lambdas run the old code until you deploy the stack again. For each stack:

1. Install the newer tag:

   ```sh
   uv tool install --force 'git+https://github.com/moca/AleRTX@<tag>'
   ```

2. Log in to the account that owns the stack, as for the first deploy.
3. Choose the state bucket before you run deploy. Does the stack use a bucket of your own, and this machine has no record of it? Then add `--state-bucket <bucket>` to the command below ([How other machines find the stack](#how-other-machines-find-the-stack)).
4. Run deploy with the same stack name and home region:

   ```sh
   alertx deploy --stack <name> --home-region <region>
   ```

   Your saved settings are the defaults, so they stay as they are. Review the plan, then apply it. The stack's Lambdas then run the new code.

Deploy uses `--state-bucket` if you give it. Else it uses the bucket this machine saved for the stack. Else it uses the default bucket, `<name>-tfstate-<account>` (stack name in lower case). If that bucket does not exist, deploy creates it and a new stack record in it before it shows the plan. Terraform then plans from an empty state: the plan creates the whole stack. Its apply can fail on names that already exist, such as the IAM roles. Deploy creates only a default bucket that it picked itself. A missing bucket given with `--state-bucket`, or saved by this machine, stops deploy with `State bucket <bucket> does not exist`. A `--state-bucket` that differs from the bucket this machine saved stops deploy with `The recorded stack uses a different region or state bucket`.

If the plan creates the whole stack:

1. Decline the plan. Delete nothing yet. A whole-stack plan does not prove that the bucket is a stray one. The real stack's own state can also be hidden or missing, for example behind a delete marker.
2. Find the stack's real bucket. The machine that deployed the stack saved it as `bucket` in `~/.config/alertx/stacks.json` (or `$XDG_CONFIG_HOME/alertx/stacks.json`). Or use the bucket name your team chose. Run deploy again with `--state-bucket <that bucket>`. A plan that updates the stack, instead of creating all of it, confirms the bucket.
3. Only after step 2 succeeds, you may remove the extra default bucket, if this attempt created it. First list every version and delete marker in it:

   ```sh
   aws s3api list-object-versions --bucket <name>-tfstate-<account> --output table
   ```

   Delete only if every entry is this attempt's `<name>/stack.json` or `<name>/terraform.tfstate.tflock`, written today. If you see anything else, or have any doubt, keep the bucket and stop. Else delete each version by its ID, then the bucket. `delete-bucket` fails if anything is left:

   ```sh
   aws s3api delete-object --bucket <name>-tfstate-<account> --key <key> --version-id <version-id>
   aws s3api delete-bucket --bucket <name>-tfstate-<account>
   ```

Do not remove the bucket with `alertx teardown`. It finds tables, Lambdas and reservations by the stack's name, so it would act on your real stack.

## What `alertx deploy` asks

```sh
alertx deploy
```

It asks for the stack name and the home region (where the stack runs; by default, your login's region). It shows who you are logged in as, and asks you to confirm. Then it asks for the stack settings, with their defaults. Above each question, it prints a short explanation. For example:

```text
A name for this AleRTX stack: up to 32 letters, digits and hyphens, starting with a letter. Most of the stack's AWS resource names contain it.
Stack name [alertx]:
The AWS region where the stack runs, for example us-east-1. Requests can search other regions too.
Home region [us-east-1]:
Account 123456789012
ARN arn:aws:sts::123456789012:assumed-role/Admin/you
Region us-east-1
Deploy with this identity? (y, yes, n, no) [n]: y
Where AleRTX sends Alerts, for example ops@example.com. AWS first emails you a link: open it, then click Confirm subscription.
Alert email: you@example.com
How often AleRTX checks AWS for capacity: every 1 to 60 minutes.
Probe frequency (minutes) [5]:
After a Notify Probe finds capacity, how many minutes AleRTX waits before it probes that Candidate again.
Notify cooldown (minutes) [30]:
A Hold is a reservation that you pay for. If no instance uses it, AleRTX reminds you after this many minutes.
Unused-Hold reminder delay (minutes) [60]:
Then it repeats the reminder this often, while no instance uses the Hold.
Unused-Hold reminder repeat (hours) [6.0]:
Your own tags, as JSON. AleRTX adds them to the AWS resources it tags for the stack, and to every Capacity Reservation (ODCR) it creates. On a Hold, its own tags win on the same key.
Example: {"team": "ml-platform", "cost-center": "1234"}. Use {} for none. Select workloads on Hold tags, never on these.
Extra tags (JSON) [{}]:
```

With `--yes`, for a value you give as a flag, or when its standard input is not a terminal (piped answers), it prints no explanation.

Next, it prints the settings as JSON, shows the Terraform plan, and asks `Apply this plan?`. Until you answer yes, it changes only its [state bucket](#the-state-bucket) and the stack record in it. If the plan deletes or replaces anything, you must type `yes` in full. At the end, it prints:

```text
Confirm the SNS email subscription: open the link in the email from AWS Notifications, then click Confirm subscription on the page; the page then says 'Subscription confirmed!'.
run: alertx request add
```

The alert email that this deploy applies may be not confirmed, or missing (no subscription of it on the topic). Then deploy asks with the plan confirmation: `If <address> is still not confirmed after the apply, send the confirmation email again? [Y/n]`. With `--yes`, at the end of input, or without a terminal, the answer is no. On yes, after the apply and still under the deploy lock, it reads the subscriptions of the topic once. If the address is still pending or missing, it subscribes that address once (`sns:Subscribe`), so AWS sends a new confirmation email. It never subscribes another address, such as an old one that is still pending. If that read fails, it sends nothing and says so. At the end, it prints the warning that `alertx status` shows, then what it sent. If the deploy lock cannot be released after that, deploy names the lock and fails, but says what it sent. If this apply has just subscribed the email, AWS has just sent the confirmation email: deploy says so and does not ask. AWS does not deliver Alerts to this address until you confirm.

To recover an unconfirmed or missing alert email: run `alertx deploy`, answer yes, and click Confirm subscription in the new email. The link is valid for 2 days. After 48 hours, AWS deletes an unconfirmed subscription. Then the address is missing, and deploy offers to subscribe it again.

You approve the identity and the Terraform plan. After that, hold Requests create billed Holds without asking you. The settings Lambda is the stack's function that saves Requests. Anyone whose login has permission to invoke it can add a hold Request, and so create billed Holds ([safety.md](safety.md#an-operator-policy)).

A second stack in the same account needs a different stack name.

## The home region

The home region is where the stack runs. The stack's IAM roles are global, as all IAM roles are. Requests can search for capacity in any region. The home region must be in the `aws` partition: AleRTX does not support GovCloud or China regions.

## The state bucket

The state bucket is an S3 bucket for the Terraform state, at the key `<name>/terraform.tfstate`. The stack record is a small file in it, `<name>/stack.json`, that names the stack, its bucket and its region. Terraform needs the bucket before it can make a plan. AleRTX needs the record to find the stack later. So on a first deploy, AleRTX creates both before the plan:

- the bucket is `<name>-tfstate-<account>`, with the stack name in lower case, versioned and encrypted;
- `alertx deploy` says that it creates them;
- they stay even if you then decline the plan.

To use a bucket of your own, pass `--state-bucket <bucket>` on the first deploy. Its versioning must be enabled. AleRTX writes the stack record into it before the plan, too.

On a later deploy, AleRTX can update the settings of its own bucket before the plan, such as its tags. It does not change a bucket of your own.

Right after `alertx teardown` deletes the bucket, S3 can block its name for a while ([S3: conflicting conditional operation](https://repost.aws/knowledge-center/s3-conflicting-conditional-operation)). A new deploy with the same name then tries again for up to 15 minutes, and says so. If S3 still blocks the name after that, it stops and creates nothing. `--state-bucket` avoids this wait.

## How other machines find the stack

On the machine that deployed it, later commands find the stack without help: `alertx deploy` records it under `~/.config/alertx/`. If the account has several stacks, choose one with `--stack <name>`.

Another machine with your login finds the stack only if it uses the default bucket, `<name>-tfstate-<account>` (stack name in lower case). With a bucket of your own, that machine does not know the bucket's name. Then:

- use the machine that deployed the stack;
- run `alertx deploy --stack <name> --state-bucket <bucket>` once on the other machine, and apply the plan. Then that machine has the record too;
- or, for `alertx teardown` only, pass the bucket with `--bucket <bucket>`.

## Changing a setting

To change a setting, run `alertx deploy` again. Your current values are the defaults, so you change only what you type. Every setting is in [configuration.md](configuration.md#settings).

Each setting is also a flag of `alertx deploy`:

| Flag | Setting |
|---|---|
| `--name`, `--stack` | The stack name (default `alertx`) |
| `--home-region` | Where the stack runs |
| `--alert-email` | Where every Alert goes |
| `--probe-frequency-minutes` | How often a Cycle runs, 1 to 60 (default 5) |
| `--notify-cooldown-minutes` | How long a Notify Candidate waits after a find before AleRTX probes it again (default 30) |
| `--unused-hold-grace-minutes` | Minutes with no instance in a Hold before the first unused-Hold reminder (default 60) |
| `--unused-hold-repeat-hours` | How often the reminder repeats (default 6) |
| `--extra-tags` | Tags for every resource and reservation, as a JSON object |
| `--reserved-concurrency` | The reserved Lambda concurrency of the Cycle Lambda: a positive integer, or `null` |
| `--log-retention-days` | How long the Lambda logs are kept (default 30) |
| `--iam-role-path` | The path of the IAM roles |
| `--permissions-boundary-arn` | A permissions boundary for the roles |
| `--state-bucket` | An existing bucket of yours for the state |

To deploy from your own Terraform root instead, see [Using the module directly](configuration.md#using-the-module-directly).

## Unattended deploys

```sh
alertx deploy --yes --home-region us-east-1 --alert-email you@example.com
```

- `--yes` takes the defaults for every setting you do not give, and applies the plan.
- With `--yes`, a plan that deletes or replaces anything also needs `--allow-destroy`.
- `--dry-run` only makes the plan. It needs an existing state bucket.
- `alertx deploy --help` lists every flag.

## If the deploy fails on Lambda concurrency

By default, the Cycle Lambda (the function that runs each Cycle) reserves 1 unit of Lambda concurrency. Lambda always keeps 100 units of the account's concurrency unreserved ([Lambda: reserved concurrency](https://docs.aws.amazon.com/lambda/latest/dg/configuration-concurrency.html)). On a new account, the concurrency quota can be at or near 100. Then the apply fails when it sets the reserved concurrency of the Cycle Lambda.

Deploy it without reserved concurrency:

```sh
alertx deploy --reserved-concurrency null
```

When AWS raises the quota, reserve 1 unit again:

```sh
alertx deploy --reserved-concurrency 1
```

Overlapping Cycles stay safe in both cases ([safety.md](safety.md#one-cycle-at-a-time)).
