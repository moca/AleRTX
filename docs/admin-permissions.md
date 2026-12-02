# The admin's AWS permissions

← [README](../README.md) · [Docs index](README.md)

The `alertx` CLI runs with your own AWS login. The login can come from `aws sso login`, `aws login`, or any other credentials that the standard AWS credential chain finds. AleRTX creates no role for you. This page lists what that login needs. The list comes from the calls that each command makes:

- `alertx deploy`: the state bucket (`src/alertx/cli/bucket.py`), then `terraform apply` of the module in `terraform/`.
- `alertx request add`, `edit`, `rm`, `ls`, `status`, `release`, `export` and `restore`: they invoke the `live` alias of the settings Lambda (`src/alertx/cli/requests.py`). The settings Lambda does the rest with its own role, including a `--like` lookup.
- `alertx request add` and `edit` also make calls of their own. They file a quota increase that you confirm (`src/alertx/cli/questions.py`). They also check each Capacity Reservation group (`src/alertx/cli/groups.py`).
- `alertx teardown`: the calls in [teardown.md](teardown.md#permissions) (`src/alertx/cli/teardown.py` and `resources.py`), then `terraform destroy`.

`sts:GetCallerIdentity` needs no permission. Every command calls it first, to refuse a login in another account.

## What each command needs

| Command | Service | Actions | On |
|---|---|---|---|
| `deploy` | S3 | `ListBucket` (HeadBucket), `GetBucketLocation`, `CreateBucket`, `PutBucketPublicAccessBlock`, `PutBucketOwnershipControls`, `PutBucketVersioning`, `GetBucketVersioning`, `PutEncryptionConfiguration`, `PutBucketTagging` | the state bucket |
| `deploy` | S3 | `GetObject`, `PutObject`, `DeleteObject` | `<name>/*` in the state bucket: the stack record, the settings, the Terraform state and the locks |
| `deploy` | IAM, Lambda, DynamoDB, SNS, CloudWatch Logs, CloudWatch, EventBridge Scheduler | The calls Terraform's AWS provider makes to create, read, update, tag and delete each resource ([below](#how-the-policy-was-built)) | the stack's own resources ([safety.md](safety.md#what-the-stack-creates)) |
| `deploy` | IAM | `PassRole` | the Cycle and settings roles to Lambda, the scheduler role to EventBridge Scheduler |
| `request …`, `status`, `release`, `export`, `restore` | Lambda | `InvokeFunction` | the settings Lambda's `live` alias |
| `request …`, `status`, `release`, `export`, `restore` | S3 | `GetObject` | `<name>/stack.json`; plus `GetBucketLocation` on a machine with no record of the stack |
| `status` | S3 | `GetObject` | `<name>/terraform.tfvars.json`, the saved settings: which address is the alert email. Without it, `status` uses the address in the stack record only if the last deploy wrote it, else says `Alert email: unknown` |
| `status`, `deploy` | SNS | `ListSubscriptionsByTopic` | the stack's `<name>-alerts` topic: whether the alert email is confirmed. Without it, `status` says `Alert email: unknown` |
| `deploy` | SNS | `Subscribe` | the stack's `<name>-alerts` topic: only if you answer yes at "Send the confirmation email again?" or "Subscribe <address> to the alert topic?" |
| `request add`, `edit` | Service Quotas | `RequestServiceQuotaIncrease` | only if you type `yes` at "File this quota increase?" |
| `request add`, `edit` | IAM | `CreateServiceLinkedRole` for `servicequotas.amazonaws.com` | the first increase in an account ([below](#why-each-statement)) |
| `request add`, `edit` | Resource Groups | `GetGroup`, `GetGroupConfiguration` | each group a hold Request names, in each Candidate's region |
| `teardown` | the table in [teardown.md](teardown.md#permissions) | | |
| `teardown` | everything `deploy` needs to delete the stack's resources | | |

A login that can only manage Requests needs much less: see [An operator policy](safety.md#an-operator-policy).

## The policy

The two policies below are for the default stack name `alertx`, the home region `us-east-1`, the bucket that `alertx deploy` makes (`alertx-tfstate-<account>`) and the account `123456789012`. Replace them with yours ([Adapting it](#adapting-it)).

Create two customer-managed policies, one from each JSON block. Attach both to the role, user or group of the admin. IAM allows 6,144 characters per managed policy, not counting whitespace. You can also attach both as inline policies to a role. This works only if all inline policies of the role together fit in 10,240 characters. These grants are larger than the inline limits for a user (2,048) and a group (5,120). [IAM quotas](https://docs.aws.amazon.com/IAM/latest/UserGuide/reference_iam-quotas.html)

### AleRTX admin 1 of 2 — Stack services

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Sid": "StackLambdas",
      "Effect": "Allow",
      "Action": [
        "lambda:CreateFunction",
        "lambda:GetFunction",
        "lambda:GetFunctionConfiguration",
        "lambda:GetFunctionCodeSigningConfig",
        "lambda:ListVersionsByFunction",
        "lambda:UpdateFunctionCode",
        "lambda:UpdateFunctionConfiguration",
        "lambda:PublishVersion",
        "lambda:DeleteFunction",
        "lambda:GetFunctionConcurrency",
        "lambda:PutFunctionConcurrency",
        "lambda:DeleteFunctionConcurrency",
        "lambda:PutFunctionEventInvokeConfig",
        "lambda:GetFunctionEventInvokeConfig",
        "lambda:DeleteFunctionEventInvokeConfig",
        "lambda:CreateAlias",
        "lambda:GetAlias",
        "lambda:UpdateAlias",
        "lambda:DeleteAlias",
        "lambda:ListTags",
        "lambda:TagResource",
        "lambda:UntagResource"
      ],
      "Resource": [
        "arn:aws:lambda:us-east-1:123456789012:function:alertx-cycle",
        "arn:aws:lambda:us-east-1:123456789012:function:alertx-cycle:*",
        "arn:aws:lambda:us-east-1:123456789012:function:alertx-settings",
        "arn:aws:lambda:us-east-1:123456789012:function:alertx-settings:*"
      ]
    },
    {
      "Sid": "InvokeSettings",
      "Effect": "Allow",
      "Action": "lambda:InvokeFunction",
      "Resource": "arn:aws:lambda:us-east-1:123456789012:function:alertx-settings:live"
    },
    {
      "Sid": "StackTables",
      "Effect": "Allow",
      "Action": [
        "dynamodb:CreateTable",
        "dynamodb:DescribeTable",
        "dynamodb:UpdateTable",
        "dynamodb:DeleteTable",
        "dynamodb:DescribeContinuousBackups",
        "dynamodb:UpdateContinuousBackups",
        "dynamodb:DescribeTimeToLive",
        "dynamodb:UpdateTimeToLive",
        "dynamodb:ListTagsOfResource",
        "dynamodb:TagResource",
        "dynamodb:UntagResource",
        "dynamodb:Scan"
      ],
      "Resource": [
        "arn:aws:dynamodb:us-east-1:123456789012:table/alertx-state",
        "arn:aws:dynamodb:us-east-1:123456789012:table/alertx-config"
      ]
    },
    {
      "Sid": "TeardownReadsRequests",
      "Effect": "Allow",
      "Action": "dynamodb:GetItem",
      "Resource": "arn:aws:dynamodb:us-east-1:123456789012:table/alertx-config"
    },
    {
      "Sid": "StackTopic",
      "Effect": "Allow",
      "Action": [
        "sns:CreateTopic",
        "sns:GetTopicAttributes",
        "sns:SetTopicAttributes",
        "sns:DeleteTopic",
        "sns:ListTagsForResource",
        "sns:TagResource",
        "sns:UntagResource",
        "sns:Subscribe",
        "sns:ListSubscriptionsByTopic",
        "sns:GetSubscriptionAttributes",
        "sns:SetSubscriptionAttributes",
        "sns:Unsubscribe"
      ],
      "Resource": [
        "arn:aws:sns:us-east-1:123456789012:alertx-alerts",
        "arn:aws:sns:us-east-1:123456789012:alertx-alerts:*"
      ]
    },
    {
      "Sid": "StackLogs",
      "Effect": "Allow",
      "Action": [
        "logs:CreateLogGroup",
        "logs:PutRetentionPolicy",
        "logs:DeleteRetentionPolicy",
        "logs:DeleteLogGroup",
        "logs:ListTagsForResource",
        "logs:TagResource",
        "logs:TagLogGroup",
        "logs:UntagResource"
      ],
      "Resource": [
        "arn:aws:logs:us-east-1:123456789012:log-group:/aws/lambda/alertx-cycle",
        "arn:aws:logs:us-east-1:123456789012:log-group:/aws/lambda/alertx-cycle:*",
        "arn:aws:logs:us-east-1:123456789012:log-group:/aws/lambda/alertx-settings",
        "arn:aws:logs:us-east-1:123456789012:log-group:/aws/lambda/alertx-settings:*"
      ]
    },
    {
      "Sid": "StackAlarm",
      "Effect": "Allow",
      "Action": [
        "cloudwatch:PutMetricAlarm",
        "cloudwatch:DeleteAlarms",
        "cloudwatch:ListTagsForResource",
        "cloudwatch:TagResource",
        "cloudwatch:UntagResource"
      ],
      "Resource": "arn:aws:cloudwatch:us-east-1:123456789012:alarm:alertx-cycle-errors"
    },
    {
      "Sid": "StackSchedule",
      "Effect": "Allow",
      "Action": [
        "scheduler:CreateScheduleGroup",
        "scheduler:GetScheduleGroup",
        "scheduler:DeleteScheduleGroup",
        "scheduler:ListTagsForResource",
        "scheduler:TagResource",
        "scheduler:UntagResource",
        "scheduler:CreateSchedule",
        "scheduler:GetSchedule",
        "scheduler:UpdateSchedule",
        "scheduler:DeleteSchedule"
      ],
      "Resource": [
        "arn:aws:scheduler:us-east-1:123456789012:schedule-group/alertx",
        "arn:aws:scheduler:us-east-1:123456789012:schedule/alertx/alertx-cycle"
      ]
    },
    {
      "Sid": "DeleteScheduleGroup",
      "Effect": "Allow",
      "Action": "scheduler:DeleteSchedule",
      "Resource": "arn:aws:scheduler:us-east-1:123456789012:schedule/alertx/*"
    },
    {
      "Sid": "ListsWithoutResourceScope",
      "Effect": "Allow",
      "Action": ["logs:DescribeLogGroups", "cloudwatch:DescribeAlarms"],
      "Resource": "*"
    }
  ]
}
```

### AleRTX admin 2 of 2 — State bucket, IAM, quotas and reservations

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Sid": "StateBucket",
      "Effect": "Allow",
      "Action": [
        "s3:CreateBucket",
        "s3:ListBucket",
        "s3:ListBucketVersions",
        "s3:GetBucketLocation",
        "s3:GetBucketVersioning",
        "s3:PutBucketVersioning",
        "s3:PutBucketPublicAccessBlock",
        "s3:PutBucketOwnershipControls",
        "s3:PutEncryptionConfiguration",
        "s3:PutBucketTagging",
        "s3:DeleteBucket"
      ],
      "Resource": "arn:aws:s3:::alertx-tfstate-123456789012"
    },
    {
      "Sid": "StateObjects",
      "Effect": "Allow",
      "Action": ["s3:GetObject", "s3:PutObject", "s3:DeleteObject", "s3:DeleteObjectVersion"],
      "Resource": "arn:aws:s3:::alertx-tfstate-123456789012/alertx/*"
    },
    {
      "Sid": "BucketCreationDate",
      "Effect": "Allow",
      "Action": "s3:ListAllMyBuckets",
      "Resource": "*"
    },
    {
      "Sid": "StackRoles",
      "Effect": "Allow",
      "Action": [
        "iam:CreateRole",
        "iam:GetRole",
        "iam:UpdateRole",
        "iam:UpdateRoleDescription",
        "iam:UpdateAssumeRolePolicy",
        "iam:DeleteRole",
        "iam:TagRole",
        "iam:UntagRole",
        "iam:ListRoleTags",
        "iam:PutRolePolicy",
        "iam:GetRolePolicy",
        "iam:DeleteRolePolicy",
        "iam:ListRolePolicies",
        "iam:ListAttachedRolePolicies",
        "iam:ListInstanceProfilesForRole",
        "iam:PutRolePermissionsBoundary",
        "iam:DeleteRolePermissionsBoundary"
      ],
      "Resource": [
        "arn:aws:iam::123456789012:role/alertx-cycle",
        "arn:aws:iam::123456789012:role/alertx-scheduler",
        "arn:aws:iam::123456789012:role/alertx-settings"
      ]
    },
    {
      "Sid": "PassRolesToLambda",
      "Effect": "Allow",
      "Action": "iam:PassRole",
      "Resource": [
        "arn:aws:iam::123456789012:role/alertx-cycle",
        "arn:aws:iam::123456789012:role/alertx-settings"
      ],
      "Condition": { "StringEquals": { "iam:PassedToService": "lambda.amazonaws.com" } }
    },
    {
      "Sid": "PassRoleToScheduler",
      "Effect": "Allow",
      "Action": "iam:PassRole",
      "Resource": "arn:aws:iam::123456789012:role/alertx-scheduler",
      "Condition": { "StringEquals": { "iam:PassedToService": "scheduler.amazonaws.com" } }
    },
    {
      "Sid": "FileQuotaIncreases",
      "Effect": "Allow",
      "Action": "servicequotas:RequestServiceQuotaIncrease",
      "Resource": "arn:aws:servicequotas:*:123456789012:ec2/*"
    },
    {
      "Sid": "FirstQuotaIncrease",
      "Effect": "Allow",
      "Action": "iam:CreateServiceLinkedRole",
      "Resource": "arn:aws:iam::123456789012:role/aws-service-role/servicequotas.amazonaws.com/AWSServiceRoleForServiceQuotas",
      "Condition": { "StringEquals": { "iam:AWSServiceName": "servicequotas.amazonaws.com" } }
    },
    {
      "Sid": "CheckGroups",
      "Effect": "Allow",
      "Action": ["resource-groups:GetGroup", "resource-groups:GetGroupConfiguration"],
      "Resource": "arn:aws:resource-groups:*:123456789012:group/*"
    },
    {
      "Sid": "TeardownReads",
      "Effect": "Allow",
      "Action": ["ec2:DescribeRegions", "ec2:DescribeCapacityReservations"],
      "Resource": "*"
    },
    {
      "Sid": "TeardownReadsGroupsOfReservations",
      "Effect": "Allow",
      "Action": "ec2:GetGroupsForCapacityReservation",
      "Resource": "arn:aws:ec2:*:123456789012:capacity-reservation/*"
    },
    {
      "Sid": "TeardownOwnReservations",
      "Effect": "Allow",
      "Action": ["ec2:CancelCapacityReservation", "ec2:DeleteTags"],
      "Resource": "arn:aws:ec2:*:123456789012:capacity-reservation/*",
      "Condition": { "StringEquals": { "aws:ResourceTag/alertx:stack": "alertx" } }
    }
  ]
}
```

## Adapting it

- **Another stack name.** Replace `alertx` in every resource name. These are the roles `<name>-cycle`, `<name>-scheduler` and `<name>-settings`, and the functions, tables, topic, log groups and alarm. They are also the schedule group `<name>`, the schedule `<name>-cycle` and the state objects `<name>/*`. The state bucket is `<name>-tfstate-<account>`, in lower case. In `TeardownOwnReservations`, the condition key stays `aws:ResourceTag/alertx:stack`. Change only its value, to your stack name.

  The policy names each resource exactly, on purpose. A wildcard such as `role/alertx-*` would also cover the roles, functions and log groups of a second stack. That is a stack whose name starts with the name of this one, such as `alertx-dev`.
- **A bucket you chose** (`alertx deploy --state-bucket <bucket>`): put its name in `StateBucket` and `StateObjects`. AleRTX then never uses `CreateBucket`, `PutBucket*`, `PutEncryptionConfiguration` and `DeleteBucket`. Deploy never changes the settings of your bucket, and teardown keeps it.
- **A bucket you chose, encrypted with a customer managed KMS key** (default SSE-KMS). The CLI writes and reads its own objects (the stack record and the locks) under that key. Terraform writes and reads its state under that key too. S3 needs `kms:GenerateDataKey` on the key to put an object, and `kms:Decrypt` to get one ([S3: SSE-KMS permissions](https://docs.aws.amazon.com/AmazonS3/latest/userguide/UsingKMSEncryption.html)). Add this statement, with the ARN of your key:

  ```json
  {
    "Sid": "StateBucketKey",
    "Effect": "Allow",
    "Action": ["kms:GenerateDataKey", "kms:Decrypt"],
    "Resource": "arn:aws:kms:us-east-1:123456789012:key/<key-id>"
  }
  ```

  The key policy must allow this too. It must do one of these: let the IAM policies of the account grant use of the key, or name your login. The default key policy does the first. For a key in another account, both the key policy and this statement must allow it ([KMS: default key policy](https://docs.aws.amazon.com/kms/latest/developerguide/key-policy-default.html)). A bucket with SSE-S3 (`AES256`) needs no KMS statement. `alertx deploy` sets SSE-S3 on the bucket that it makes.
- **`iam_role_path`.** With a path such as `/team/`, the roles are `role/team/alertx-cycle` and so on. Use these ARNs in `StackRoles`, `PassRolesToLambda` and `PassRoleToScheduler`. Then add this statement to the second policy. It keeps the ARNs without the path, but only for the reads that check that a role is gone:

  ```json
  {
    "Sid": "ReadStackRolesByName",
    "Effect": "Allow",
    "Action": [
      "iam:GetRole",
      "iam:GetRolePolicy",
      "iam:ListRolePolicies",
      "iam:ListAttachedRolePolicies",
      "iam:ListRoleTags",
      "iam:ListInstanceProfilesForRole"
    ],
    "Resource": [
      "arn:aws:iam::123456789012:role/alertx-cycle",
      "arn:aws:iam::123456789012:role/alertx-scheduler",
      "arn:aws:iam::123456789012:role/alertx-settings"
    ]
  }
  ```

  Teardown reads each role by name after `terraform destroy`. After the role is gone, IAM no longer knows its path. So IAM checks the read on `role/alertx-cycle`. Without this statement, the login gets `AccessDenied` instead of `NoSuchEntity`. Teardown then cannot tell that the role is gone, and it keeps the state bucket. The statement has no write action.

  A role name is unique in the account, whatever its path ([IAM identifiers](https://docs.aws.amazon.com/IAM/latest/UserGuide/reference_identifiers.html), [IAM paths](https://aws.amazon.com/blogs/security/optimize-aws-administration-with-iam-paths/)). But only one role can have the name at a time. If the stack is gone and someone else creates a role with that name, these reads would apply to that role.

  A long path makes every ARN with a path longer. The second policy can then go over the 6,144-character limit. For example, a path of 242 characters with a 32-character stack name does. Check the final size of both policies, without whitespace. If the second policy is over the limit, move `ReadStackRolesByName` into the first policy.
- **`permissions_boundary_arn`.** You can let this login make roles only inside your boundary. To do that, remove `iam:CreateRole` and `iam:PutRolePermissionsBoundary` from `StackRoles`. Also remove `iam:DeleteRolePermissionsBoundary` from it. With that action, the login could remove the boundary from a role. Then add the first two actions back in a statement of their own, which requires your boundary:

  ```json
  {
    "Sid": "StackRolesInsideTheBoundary",
    "Effect": "Allow",
    "Action": ["iam:CreateRole", "iam:PutRolePermissionsBoundary"],
    "Resource": [
      "arn:aws:iam::123456789012:role/alertx-cycle",
      "arn:aws:iam::123456789012:role/alertx-scheduler",
      "arn:aws:iam::123456789012:role/alertx-settings"
    ],
    "Condition": { "StringEquals": { "iam:PermissionsBoundary": "arn:aws:iam::123456789012:policy/<your-boundary>" } }
  }
  ```

  The module then cannot remove the boundary later. If you set `permissions_boundary_arn` back to `null`, the delete fails, as it should.

## Why each statement

- **`BucketCreationDate`**: teardown reads the creation date of the state bucket with `ListBuckets` before it deletes the bucket. It reads the date again just before `DeleteBucket`. If the date differs, or teardown cannot read it, teardown keeps the bucket. It may be a new bucket with the same name ([teardown.md](teardown.md#teardown), step 11). Teardown cannot detect a bucket made again after that second read. `ListBuckets` has no resource scope.
- **IAM is listed call by call**, because a role is the one resource that can grant more permissions. A login that is allowed to write the inline policy of a role can give that role any permission. That is the cost of letting `terraform apply` make the roles of the stack. In a strict account, require a permissions boundary (above).
- **`InvokeSettings`** is the only call that the CLI makes to a Lambda, on the `live` alias. The admin never invokes the Cycle Lambda. The schedule invokes it, with its own role.
- **The admin login never writes a table item.** Only the settings Lambda changes the Requests. Only the Cycle and the settings Lambda change the state. Teardown reads the tables (`DescribeTable`, `Scan`, and `GetItem` on the config table) and writes nothing to them. The policy grants no `PutItem`, `UpdateItem`, `DeleteItem` or `BatchWriteItem`.
- **`StackTopic` names the topic and `alertx-alerts:*`.** The email subscription is a resource of its own, `arn:aws:sns:…:alertx-alerts:<id>`. The [SNS authorization reference](https://docs.aws.amazon.com/service-authorization/latest/reference/list_sns.html) lists the topic as an optional resource of `GetSubscriptionAttributes`, `SetSubscriptionAttributes` and `Unsubscribe`. So the policy covers both forms of ARN.
- **`DeleteScheduleGroup`**: when AWS deletes a schedule group, it also deletes the schedules of the group. So `DeleteScheduleGroup` needs `scheduler:DeleteSchedule` as well as `scheduler:DeleteScheduleGroup` ([EventBridge Scheduler authorization reference](https://docs.aws.amazon.com/service-authorization/latest/reference/list_scheduler.html)). AWS checks it on `schedule/<name>/*`, every schedule of the group, not on the ARN of the schedule itself. Without this statement, `terraform destroy` fails with AccessDenied on the group.

  Only `DeleteSchedule` gets the wildcard. The wildcard covers no other stack. The group has the name of the stack, and `schedule/alertx/*` does not match `schedule/alertx-dev/…`.
- **`logs:DescribeLogGroups` and `cloudwatch:DescribeAlarms`** have the resource `*`. CloudWatch Logs lists the log groups of the whole account ([API reference](https://docs.aws.amazon.com/AmazonCloudWatchLogs/latest/APIReference/API_DescribeLogGroups.html)). Terraform reads the log groups and the alarm with these actions. Teardown uses both actions to check that each resource is gone.
- **`FileQuotaIncreases`** applies only to the EC2 quotas: `arn:aws:servicequotas:<region>:<account>:ec2/<quota code>`. That is the quota resource of `RequestServiceQuotaIncrease` ([Service Quotas authorization reference](https://docs.aws.amazon.com/service-authorization/latest/reference/list_servicequotas.html)). The stack's own roles use the same scope.
- **`FirstQuotaIncrease`**: Service Quotas opens the support case for an increase with its service-linked role, `AWSServiceRoleForServiceQuotas`. In a new account, that role does not exist yet. The first increase creates it, so the caller must have the permission to create it. The AWS policy `ServiceQuotasFullAccess` makes the same grant. This statement makes it for this one role only ([Service Quotas managed policies](https://docs.aws.amazon.com/servicequotas/latest/userguide/security-iam-awsmanpol.html), [AWS Support App: the Service Quotas role](https://docs.aws.amazon.com/awssupport/latest/user/support-app-permissions.html)). After the role exists, the login never uses the statement again.
- **`TeardownReads`** have the resource `*`, because `DescribeRegions` and `DescribeCapacityReservations` have no resource type. `GetGroupsForCapacityReservation` requires the ARN of a reservation ([EC2 authorization reference](https://docs.aws.amazon.com/service-authorization/latest/reference/list_amazonec2.html)). It has no tag condition. Teardown reads the groups of a reservation before it gives the reservation to you. It reads them again after the tags of AleRTX are gone.
- **Teardown's EC2 writes** (`CancelCapacityReservation` and `DeleteTags`) have the same tag condition as the Cancel of the Cycle. They apply only to reservations tagged `alertx:stack=<name>`. Teardown also checks the tag itself before each write.

## How the policy was built

- **The CLI's calls**: each boto3 call in `src/alertx/cli/`, with the IAM action and resource it needs. `tests/test_admin_permissions.py` checks that the policy grants each one, and that it grants no item write on the tables.
- **Terraform's calls**: for each resource of the module, the calls that the AWS provider makes to create, read, update and delete it. They come from the source of the provider version locked in `deploy/default/.terraform.lock.hcl` (6.73.0). The list leaves out calls that the provider makes only for options that the module does not set. Examples are layers, code signing, durable functions, KMS keys on log groups, managed policies on roles and global-table replicas. For each API operation, the [Service Authorization Reference](https://docs.aws.amazon.com/service-authorization/latest/reference/reference_policies_actions-resources-contextkeys.html) also lists the other actions that it can need. The policy includes those for tags on create (`lambda:TagResource`, `logs:TagLogGroup` and so on).
- **The Terraform state**: the S3 backend reads and writes `<name>/terraform.tfstate` and its lock file `<name>/terraform.tfstate.tflock` (`use_lockfile`). It also lists the bucket. `StateBucket` and `StateObjects` grant all of these.

A newer provider version can make a call that this policy does not include. The error names the missing action and resource. Add it on the same resource.

## Not verified

- This policy has not been run against a new account. It comes from the CLI's calls, the provider's source, the module's resources and teardown's table.

Why it works this way: [ADR 0014](adr/0014-teardown-in-the-cli.md).

Next: [Quota](quota.md)
