# The roles grant only what the cycle engine and the Scheduler need.

mock_provider "aws" {
  source = "./tests/mocks"
}

# The mock gives every table the state table's ARN; the config table needs its own.
override_resource {
  target = aws_dynamodb_table.config
  values = { arn = "arn:aws:dynamodb:us-east-2:123456789012:table/alertx-config" }
}

variables {
  home_region = "us-east-2"
  alert_email = "someone@example.com"
}

run "the_lambda_may_do_only_what_the_engine_needs" {
  command = apply

  assert {
    condition = toset(flatten([for s in jsondecode(aws_iam_role_policy.cycle.policy).Statement : s.Action])) == toset([
      "ec2:CreateCapacityReservation",
      "ec2:CreateTags",
      "ec2:ModifyCapacityReservation",
      "ec2:CancelCapacityReservation",
      "ec2:DescribeCapacityReservations",
      "ec2:DescribeInstanceTypeOfferings",
      "ec2:DescribeInstanceTypes",
      "ec2:DescribeInstances",
      "ec2:DescribeAvailabilityZones",
      "servicequotas:GetServiceQuota",
      "servicequotas:ListServiceQuotas",
      "servicequotas:ListAWSDefaultServiceQuotas",
      "resource-groups:GetGroup",
      "resource-groups:GetGroupConfiguration",
      "resource-groups:ListGroupResources",
      "resource-groups:GroupResources",
      "sns:Publish",
      "dynamodb:GetItem",
      "dynamodb:PutItem",
      "dynamodb:UpdateItem",
      "dynamodb:Query",
      "logs:CreateLogStream",
      "logs:PutLogEvents",
    ])
    error_message = "The Lambda's policy must grant exactly the engine's actions."
  }
  assert {
    condition     = alltrue([for s in jsondecode(aws_iam_role_policy.cycle.policy).Statement : !contains(flatten([s.Action]), "*")])
    error_message = "No wildcard actions."
  }
  assert {
    condition = [for s in jsondecode(aws_iam_role_policy.cycle.policy).Statement : s.Sid if s.Effect != "Allow"] == [
      "RefuseReservedTagKeysOnCreate", "RequireExactManagedByKeyOnCreate", "RequireExactStackKeyOnCreate",
    ]
    error_message = "The Denies are the reserved tag keys' and each ownership key's exact spelling, on Create."
  }
}

# A Hold joins its Request's Capacity Reservation groups in this account only, and never
# leaves one: cancelling it takes it out (ADR 0011). The role can't change a group otherwise.
run "holds_join_groups_in_this_account_and_never_leave_them" {
  command = apply

  assert {
    condition = {
      for s in jsondecode(aws_iam_role_policy.cycle.policy).Statement : s.Sid => [toset(s.Action), s.Resource, try(s.Condition, null)]
      if anytrue([for a in flatten([s.Action]) : startswith(a, "resource-groups:")])
      } == {
      JoinCapacityReservationGroups = [
        toset(["resource-groups:GetGroup", "resource-groups:GetGroupConfiguration", "resource-groups:ListGroupResources", "resource-groups:GroupResources"]),
        "arn:aws:resource-groups:*:123456789012:group/*",
        null,
      ]
    }
    error_message = "The Cycle may read and join only this account's groups, with no other Resource Groups right."
  }
  assert {
    condition = alltrue([
      for policy in [aws_iam_role_policy.cycle.policy, aws_iam_role_policy.settings.policy] : !anytrue([
        for s in jsondecode(policy).Statement : anytrue([for a in flatten([s.Action]) : can(regex("^resource-groups:(Ungroup|Create|Delete|Update|Put|Tag|Untag|\\*)", a))])
      ])
    ])
    error_message = "No role may ungroup, create, delete or change a group."
  }
  assert {
    condition = !anytrue([
      for s in jsondecode(aws_iam_role_policy.settings.policy).Statement : anytrue([for a in flatten([s.Action]) : startswith(a, "resource-groups:")])
    ])
    error_message = "The settings role has no Resource Groups right: the admin's own login checks a group at add and edit."
  }
}

# A Probe intent and a Pending release keep the region they were probed in. After their
# Request moves region or is removed, the next Cycle must still replay the saved Create there
# (tagged alertx:stack=alertx, tags only on create), cancel what it made and describe it. So
# Create, CreateTags, Cancel and Describe reach every region: the policy names none.
run "saved_work_can_be_replayed_cancelled_and_described_after_its_request_moves_region" {
  command = apply


  assert {
    condition = alltrue([
      for region in ["us-west-2", "us-east-2"] : alltrue([
        for action in ["ec2:CreateCapacityReservation", "ec2:CreateTags", "ec2:CancelCapacityReservation"] : anytrue([
          for s in jsondecode(aws_iam_role_policy.cycle.policy).Statement :
          s.Effect == "Allow" && contains(flatten([s.Action]), action) && anytrue([
            # The policy's ARN pattern, as IAM matches it: * is any run of characters.
            for r in flatten([s.Resource]) : can(regex("^${replace(r, "*", ".*")}$", "arn:aws:ec2:${region}:123456789012:capacity-reservation/cr-0123456789abcdef0"))
          ])
        ])
      ])
    ])
    error_message = "A reservation in a region the Requests moved away from must still be replayable and cancellable."
  }
  assert {
    condition = {
      for s in jsondecode(aws_iam_role_policy.cycle.policy).Statement : one(flatten([s.Action])) => [s.Resource, s.Condition.StringEquals]
      if s.Effect == "Allow" && anytrue([for a in flatten([s.Action]) : contains(["ec2:CreateCapacityReservation", "ec2:CreateTags", "ec2:CancelCapacityReservation"], a)])
      } == {
      "ec2:CreateCapacityReservation" = ["arn:aws:ec2:*:123456789012:capacity-reservation/*", { "aws:RequestTag/alertx:stack" = "alertx", "aws:RequestTag/ManagedBy" = "AleRTX" }]
      "ec2:CreateTags"                = ["arn:aws:ec2:*:123456789012:capacity-reservation/*", { "ec2:CreateAction" = "CreateCapacityReservation", "aws:RequestTag/alertx:stack" = "alertx", "aws:RequestTag/ManagedBy" = "AleRTX" }]
      "ec2:CancelCapacityReservation" = ["arn:aws:ec2:*:123456789012:capacity-reservation/*", { "aws:ResourceTag/alertx:stack" = "alertx" }]
    }
    error_message = "Create (alertx:stack=alertx), CreateTags (on create only) and Cancel (alertx:stack=alertx) reach only AleRTX's reservations, in this account."
  }
  assert {
    condition = [
      for s in jsondecode(aws_iam_role_policy.cycle.policy).Statement : s.Resource
      if contains(flatten([s.Action]), "ec2:DescribeCapacityReservations")
    ] == ["*"]
    error_message = "Describe must reach reservations in every region."
  }
}

run "reservations_are_created_tagged_and_only_alertx_ones_cancelled" {
  command = apply

  assert {
    condition = one([
      for s in jsondecode(aws_iam_role_policy.cycle.policy).Statement : s.Condition.StringEquals
      if contains(flatten([s.Action]), "ec2:CreateCapacityReservation") && s.Effect == "Allow"
    ]) == { "aws:RequestTag/alertx:stack" = "alertx", "aws:RequestTag/ManagedBy" = "AleRTX" }
    error_message = "Creating a reservation must require the alertx:stack=alertx and ManagedBy=AleRTX tags."
  }
  assert {
    condition = one([
      for s in jsondecode(aws_iam_role_policy.cycle.policy).Statement : s.Condition.StringEquals
      if contains(flatten([s.Action]), "ec2:CreateTags") && s.Effect == "Allow"
    ]) == { "ec2:CreateAction" = "CreateCapacityReservation", "aws:RequestTag/alertx:stack" = "alertx", "aws:RequestTag/ManagedBy" = "AleRTX" }
    error_message = "Tags may only be set while creating a reservation, with its alertx:stack and ManagedBy."
  }
  assert {
    condition = one([
      for s in jsondecode(aws_iam_role_policy.cycle.policy).Statement : s.Condition
      if contains(flatten([s.Action]), "ec2:CancelCapacityReservation")
    ]) == { StringEquals = { "aws:ResourceTag/alertx:stack" = "alertx" } }
    error_message = "Only reservations tagged alertx:stack=alertx may be cancelled."
  }
}

run "cycle_create_and_its_tagging_reject_reserved_tag_misuse" {
  command = apply

  assert {
    condition = alltrue([
      for s in jsondecode(aws_iam_role_policy.cycle.policy).Statement :
      try(s.Condition.StringEquals["aws:RequestTag/ManagedBy"] == "AleRTX", false)
      if s.Effect == "Allow" && anytrue([for a in s.Action : contains(["ec2:createcapacityreservation", "ec2:createtags"], lower(a))])
    ])
    error_message = "Create and on-create tagging must require ManagedBy=AleRTX."
  }
  assert {
    condition = alltrue([
      for s in jsondecode(aws_iam_role_policy.cycle.policy).Statement :
      try(s.Condition.Null["aws:RequestTag/alertx:probe"] == "true", false)
      if s.Effect == "Allow" && anytrue([for a in s.Action : contains(["ec2:createcapacityreservation", "ec2:createtags"], lower(a))])
    ])
    error_message = "Create and on-create tagging must require the v1 pre-deploy Probe tag (alertx:probe) to be absent."
  }
}

# A Request's Hold tags ride on the Create. The Deny is a prefix and length filter:
# StringLike has case and no negated glob, so aws: is listed in every case, and lower-case
# alertx: keys are denied by suffix length, all but 5 (stack) and 12 (client-token).
# Other alertx: keys of those lengths, and alertx: in another case, pass it; the validator
# is the gate (docs/safety.md).
run "create_refuses_reserved_tag_keys" {
  command = apply

  assert {
    condition = [
      for s in jsondecode(aws_iam_role_policy.cycle.policy).Statement : s if s.Effect == "Deny"
      ][0] == {
      Sid      = "RefuseReservedTagKeysOnCreate"
      Effect   = "Deny"
      Action   = ["ec2:CreateCapacityReservation", "ec2:CreateTags"]
      Resource = "*"
      Condition = { "ForAnyValue:StringLike" = { "aws:TagKeys" = [
        "aws:*", "awS:*", "aWs:*", "aWS:*", "Aws:*", "AwS:*", "AWs:*", "AWS:*",
        "alertx:", "alertx:?", "alertx:??", "alertx:???", "alertx:????",
        "alertx:??????", "alertx:???????", "alertx:????????", "alertx:?????????", "alertx:??????????",
        "alertx:???????????",
        "alertx:?????????????*",
      ] } }
    }
    error_message = "Create and its tagging must deny aws:* and every alertx:* key but alertx:stack and alertx:client-token."
  }
  # What the Deny's patterns match, as StringLike matches them: with case, * any run, ? one character.
  assert {
    condition = alltrue([
      for key, denied in {
        "aws:cloudformation:stack-name" = true
        "AWS:x"                         = true
        "alertx:grown-by"               = true
        "alertx:growable"               = true
        "alertx:"                       = true
        "alertx:client-token-2"         = true
        "aWs:x"                         = true
        "alertx:stack"                  = false
        # The gaps: a lower-case alertx: key with a 5- or 12-character suffix, or alertx: in
        # another case, passes this Deny. alertx:probe, in any case, fails the Allows' Null
        # condition (its key name compared without case); the validator refuses the rest.
        "ALERTX:owners"       = false
        "alertx:probe"        = false
        "alertx:owner"        = false
        "alertx:client-token" = false
        "ManagedBy"           = false
        "team"                = false
        "karpenter.sh/pool"   = false
        } : anytrue([
          for p in one([for s in jsondecode(aws_iam_role_policy.cycle.policy).Statement : s if s.Sid == "RefuseReservedTagKeysOnCreate"]).Condition["ForAnyValue:StringLike"]["aws:TagKeys"] :
          can(regex("^${replace(replace(replace(p, "/[\\\\.+^$()|{}\\[\\]]/", "\\$0"), "*", ".*"), "?", ".")}$", key))
      ]) == denied
    ])
    error_message = "The Deny's patterns must match aws:* in every case and lower-case alertx:* keys whose suffix is not 5 or 12 characters, and no other key: the listed gaps pass it (docs/safety.md)."
  }
}

# IAM compares a condition key's name, aws:RequestTag/ManagedBy, without case, but a value
# with it: managedby=AleRTX satisfies the Allows' value pins. aws:TagKeys keeps each key's
# spelling, so one Deny per ownership key refuses a Create whose keys lack its exact
# spelling. Residual gap: a case variant beside the exact key (ManagedBy and managedby)
# escapes these Denies, subject to the value pins; the Request validator and the settings
# Lambda refuse it (docs/safety.md).
run "create_requires_the_exact_spelling_of_each_ownership_key" {
  command = apply

  assert {
    condition = [
      for s in jsondecode(aws_iam_role_policy.cycle.policy).Statement : s
      if contains(["RequireExactManagedByKeyOnCreate", "RequireExactStackKeyOnCreate"], s.Sid)
      ] == [for key in ["ManagedBy", "alertx:stack"] : {
        Sid       = key == "ManagedBy" ? "RequireExactManagedByKeyOnCreate" : "RequireExactStackKeyOnCreate"
        Effect    = "Deny"
        Action    = ["ec2:CreateCapacityReservation", "ec2:CreateTags"]
        Resource  = "*"
        Condition = { "ForAllValues:StringNotEquals" = { "aws:TagKeys" = [key] } }
    }]
    error_message = "Create and its tagging must be denied unless their keys spell ManagedBy and alertx:stack exactly."
  }
  # The policy's Create, as IAM decides it for each Create's tags: an Allow's value pins with
  # case-insensitive key names, and the Denies' set conditions on the keys as spelled.
  assert {
    condition = alltrue([
      for tags, allowed in {
        # Canonical keys and values: the Cycle's own Create.
        (jsonencode({ ManagedBy = "AleRTX", "alertx:stack" = "alertx", team = "ml" })) = true
        # A missing canonical spelling, its value pinned through a case variant.
        (jsonencode({ managedby = "AleRTX", "alertx:stack" = "alertx" })) = false
        (jsonencode({ ManagedBy = "AleRTX", "ALERTX:stack" = "alertx" })) = false
        # A missing value: the exact keys, another value.
        (jsonencode({ ManagedBy = "Someone", "alertx:stack" = "alertx" })) = false
        (jsonencode({ ManagedBy = "AleRTX", "alertx:stack" = "other" })) = false
        # A missing key.
        (jsonencode({ "alertx:stack" = "alertx" })) = false
        } : (
        anytrue([
          for s in jsondecode(aws_iam_role_policy.cycle.policy).Statement : alltrue([
            for k, v in s.Condition.StringEquals :
            anytrue([for tk, tv in jsondecode(tags) : lower("aws:RequestTag/${tk}") == lower(k) && tv == v])
            if startswith(k, "aws:RequestTag/")
          ]) if s.Effect == "Allow" && contains(flatten([s.Action]), "ec2:CreateCapacityReservation")
        ])
        && !anytrue([
          for s in jsondecode(aws_iam_role_policy.cycle.policy).Statement :
          alltrue([for tk in keys(jsondecode(tags)) : !contains(s.Condition["ForAllValues:StringNotEquals"]["aws:TagKeys"], tk)])
          if s.Effect == "Deny" && can(s.Condition["ForAllValues:StringNotEquals"])
        ])
      ) == allowed
    ])
    error_message = "A Create missing the exact spelling of ManagedBy or alertx:stack, or their values, must be refused."
  }
}

# AleRTX never changes a reservation it did not create (docs/adr/0011-holds-reach-workloads-through-tags-and-groups.md).
# A write to an existing reservation (Modify, CreateTags, DeleteTags, Cancel) must require
# AleRTX's tag on the reservation itself: a request tag only says what the caller writes, so
# a grant on it could label a user's ODCR as AleRTX's. The one exception is CreateTags alone,
# as part of the Create, which must carry the request tag. Action patterns are matched as IAM
# matches them, so a wildcard can't hide a write.
run "no_grant_changes_a_reservation_without_alertxs_tag" {
  command = apply


  assert {
    condition = alltrue([
      for s in jsondecode(aws_iam_role_policy.cycle.policy).Statement :
      try(s.Condition.StringEquals["aws:ResourceTag/alertx:stack"] == "alertx", false) || (
        [for a in flatten([s.Action]) : lower(a)] == ["ec2:createtags"]
        && try(s.Condition.StringEquals["ec2:CreateAction"] == "CreateCapacityReservation", false)
      )
      if s.Effect == "Allow" && anytrue([
        # IAM action names are case-insensitive; * is any run of characters and ? exactly one.
        # Every other regex character in the pattern is escaped.
        for pair in setproduct(flatten([s.Action]), ["ec2:ModifyCapacityReservation", "ec2:CreateTags", "ec2:DeleteTags", "ec2:CancelCapacityReservation"]) :
        can(regex("^${replace(replace(replace(lower(pair[0]), "/[\\\\.+^$()|{}\\[\\]]/", "\\$0"), "*", ".*"), "?", ".")}$", lower(pair[1])))
      ])
    ])
    error_message = "Modify, CreateTags, DeleteTags and Cancel must require alertx:stack=alertx on the reservation (CreateTags alone: only on its Create)."
  }
}

# Modify can change a reservation's count, end and matching, so it reaches only AleRTX's own
# Holds, which a partial hold Request grows. The grant never depends on the Requests, so an
# edit to all-or-nothing never withdraws it while a Hold's grow is still being settled.
run "holds_may_modify_only_alertx_reservations" {
  command = apply


  assert {
    condition = [
      for s in jsondecode(aws_iam_role_policy.cycle.policy).Statement : [s.Resource, s.Condition]
      if contains(flatten([s.Action]), "ec2:ModifyCapacityReservation")
      ] == [[
        "arn:aws:ec2:*:123456789012:capacity-reservation/*",
        { StringEquals = { "aws:ResourceTag/alertx:stack" = "alertx" } },
    ]]
    error_message = "A Hold may modify only reservations tagged alertx:stack=alertx, in any region its Hold may stay in."
  }
}

# The Cycle reads its Requests and can never rewrite them: GetItem on the config table is
# all any statement grants there (no table wildcard reaches it either).
run "the_cycle_may_only_read_its_requests_document" {
  command = apply

  assert {
    condition = [
      for s in jsondecode(aws_iam_role_policy.cycle.policy).Statement : s.Action
      if anytrue([for a in flatten([s.Action]) : startswith(lower(a), "dynamodb:") || a == "*"]) && anytrue([
        for r in flatten([s.Resource]) : can(regex("^${replace(r, "*", ".*")}$", "arn:aws:dynamodb:us-east-2:123456789012:table/alertx-config"))
      ])
    ] == [["dynamodb:GetItem"]]
    error_message = "The Cycle role may only GetItem on the config table."
  }
}

run "quota_reads_are_limited_to_ec2_quotas_in_every_region" {
  command = apply

  assert {
    condition = [
      for s in jsondecode(aws_iam_role_policy.cycle.policy).Statement : s.Resource
      if contains(flatten([s.Action]), "servicequotas:GetServiceQuota")
    ] == ["arn:aws:servicequotas:*:123456789012:ec2/*"]
    error_message = "GetServiceQuota must reach only EC2 quotas in every region."
  }
  assert {
    # ListServiceQuotas supports no resource-level permissions.
    condition = [
      for s in jsondecode(aws_iam_role_policy.cycle.policy).Statement : [s.Action, s.Resource]
      if contains(flatten([s.Action]), "servicequotas:ListServiceQuotas")
    ] == [[["servicequotas:ListServiceQuotas", "servicequotas:ListAWSDefaultServiceQuotas"], "*"]]
    error_message = "Both quota list actions must share the wildcard resource grant."
  }
}

run "state_alerts_and_logs_are_limited_to_this_stack" {
  command = apply

  assert {
    condition = { for s in jsondecode(aws_iam_role_policy.cycle.policy).Statement : s.Sid => s.Resource if contains(["PublishAlerts", "RequestState", "ReadRequestsDocument", "PendingWork", "WriteLogs"], s.Sid) } == {
      PublishAlerts        = "arn:aws:sns:us-east-2:123456789012:alertx-alerts"
      RequestState         = "arn:aws:dynamodb:us-east-2:123456789012:table/alertx-state"
      ReadRequestsDocument = "arn:aws:dynamodb:us-east-2:123456789012:table/alertx-config"
      PendingWork          = "arn:aws:dynamodb:us-east-2:123456789012:table/alertx-state/index/outstanding"
      WriteLogs            = "arn:aws:logs:us-east-2:123456789012:log-group:/aws/lambda/alertx-cycle:*"
    }
    error_message = "SNS, DynamoDB and logs access must be limited to this stack's topic, table and log group."
  }
}

run "the_scheduler_may_only_invoke_the_lambda" {
  command = apply

  assert {
    condition = jsondecode(aws_iam_role_policy.scheduler.policy).Statement == [{
      Effect   = "Allow"
      Action   = ["lambda:InvokeFunction"]
      Resource = "arn:aws:lambda:us-east-2:123456789012:function:alertx-cycle"
    }]
    error_message = "The Scheduler role may only invoke the cycle Lambda."
  }
}

run "roles_default_to_the_root_path_without_a_boundary" {
  command = plan

  assert {
    condition     = aws_iam_role.cycle.path == "/" && aws_iam_role.cycle.permissions_boundary == null
    error_message = "By default roles are at / with no permissions boundary."
  }
}

run "strict_iam_accounts_can_set_a_path_a_boundary_and_tags" {
  command = plan

  variables {
    iam_role_path            = "/team/"
    permissions_boundary_arn = "arn:aws:iam::123456789012:policy/Boundary"
    extra_tags               = { CostCenter = "gpu" }
  }

  assert {
    condition = alltrue([
      for r in [aws_iam_role.cycle, aws_iam_role.scheduler] :
      r.path == "/team/" && r.permissions_boundary == "arn:aws:iam::123456789012:policy/Boundary"
    ])
    error_message = "Both roles must take iam_role_path and permissions_boundary_arn."
  }
  assert {
    condition = alltrue([
      for tags in [
        aws_iam_role.cycle.tags, aws_iam_role.scheduler.tags, aws_lambda_function.cycle.tags,
        aws_dynamodb_table.state.tags, aws_sns_topic.alerts.tags, aws_cloudwatch_log_group.cycle.tags,
        aws_scheduler_schedule_group.this.tags, aws_cloudwatch_metric_alarm.cycle_errors.tags,
      ] : tags == tomap({ CostCenter = "gpu", ManagedBy = "AleRTX" })
    ])
    error_message = "Every taggable resource must carry extra_tags, with ManagedBy=AleRTX."
  }
  assert {
    condition     = jsondecode(aws_scheduler_schedule.cycle.target[0].input).extra_tags == { CostCenter = "gpu" }
    error_message = "extra_tags reach the engine, which adds the reserved tags to reservations itself."
  }
}
