# Least privilege: the Lambda may do exactly what the cycle engine needs, and the Scheduler
# may only invoke the Lambda.

locals {
  account_id = data.aws_caller_identity.current.account_id
  partition  = data.aws_partition.current.partition

  any_region_reservation_arn = "arn:${local.partition}:ec2:*:${local.account_id}:capacity-reservation/*"

  # Tag keys the Deny below refuses on a Create: a prefix and length filter, not every
  # reserved key. StringLike is case-sensitive and its globs have no negation or character
  # class, so aws: is listed in every case, and lower-case alertx: keys go by suffix length:
  # every length but 5 (stack) and 12 (client-token). Another lower-case alertx: key of those
  # lengths, or alertx: in another case, passes it; alertx:probe, in any case, fails the
  # Allows' Null condition, whose key name IAM compares without case. The Request validator
  # is the gate (docs/safety.md).
  reserved_tag_key_patterns = concat(
    [for c in setproduct(["a", "A"], ["w", "W"], ["s", "S"]) : "${join("", c)}:*"],
    [for n in [0, 1, 2, 3, 4, 6, 7, 8, 9, 10, 11] : "alertx:${join("", [for _ in range(n) : "?"])}"],
    ["alertx:?????????????*"],
  )

  cycle_policy = {
    Version = "2012-10-17"
    Statement = [
      {
        Sid      = "GrowAleRTXHolds"
        Effect   = "Allow"
        Action   = ["ec2:ModifyCapacityReservation"]
        Resource = local.any_region_reservation_arn
        Condition = {
          StringEquals = { "aws:ResourceTag/alertx:stack" = var.name }
        }
      },
      {
        Sid      = "CreateReservationsTaggedAsAleRTX"
        Effect   = "Allow"
        Action   = ["ec2:CreateCapacityReservation"]
        Resource = local.any_region_reservation_arn
        Condition = {
          StringEquals = {
            "aws:RequestTag/alertx:stack"            = var.name
            "aws:RequestTag/${local.managed_by.key}" = local.managed_by.value
          }
          Null = { "aws:RequestTag/alertx:probe" = "true" }
        }
      },
      {
        Sid      = "TagReservationsOnCreate"
        Effect   = "Allow"
        Action   = ["ec2:CreateTags"]
        Resource = local.any_region_reservation_arn
        Condition = {
          StringEquals = {
            "ec2:CreateAction"                       = "CreateCapacityReservation"
            "aws:RequestTag/alertx:stack"            = var.name
            "aws:RequestTag/${local.managed_by.key}" = local.managed_by.value
          }
          Null = { "aws:RequestTag/alertx:probe" = "true" }
        }
      },
      {
        # A Request's Hold tags ride on the Create; none may pass as AWS's or AleRTX's own.
        Sid       = "RefuseReservedTagKeysOnCreate"
        Effect    = "Deny"
        Action    = ["ec2:CreateCapacityReservation", "ec2:CreateTags"]
        Resource  = "*"
        Condition = { "ForAnyValue:StringLike" = { "aws:TagKeys" = local.reserved_tag_key_patterns } }
      },
      # IAM compares aws:RequestTag/<key> names without case, so managedby=AleRTX would meet
      # the Allows' value pins. aws:TagKeys keeps each key's spelling: one Deny per ownership
      # key refuses a Create whose keys lack that exact spelling (docs/safety.md).
      {
        Sid       = "RequireExactManagedByKeyOnCreate"
        Effect    = "Deny"
        Action    = ["ec2:CreateCapacityReservation", "ec2:CreateTags"]
        Resource  = "*"
        Condition = { "ForAllValues:StringNotEquals" = { "aws:TagKeys" = [local.managed_by.key] } }
      },
      {
        Sid       = "RequireExactStackKeyOnCreate"
        Effect    = "Deny"
        Action    = ["ec2:CreateCapacityReservation", "ec2:CreateTags"]
        Resource  = "*"
        Condition = { "ForAllValues:StringNotEquals" = { "aws:TagKeys" = ["alertx:stack"] } }
      },
      {
        Sid      = "CancelOnlyAleRTXReservations"
        Effect   = "Allow"
        Action   = ["ec2:CancelCapacityReservation"]
        Resource = local.any_region_reservation_arn
        Condition = {
          StringEquals = { "aws:ResourceTag/alertx:stack" = var.name }
        }
      },
      {
        # These actions support no resource-level permissions.
        Sid    = "DescribeCapacity"
        Effect = "Allow"
        Action = [
          "ec2:DescribeCapacityReservations",
          "ec2:DescribeInstanceTypeOfferings",
          "ec2:DescribeInstanceTypes",
          "ec2:DescribeInstances",
          # The AZ names Alerts give with each AZ ID.
          "ec2:DescribeAvailabilityZones",
        ]
        Resource = "*"
      },
      {
        Sid      = "ReadEc2Quotas"
        Effect   = "Allow"
        Action   = ["servicequotas:GetServiceQuota"]
        Resource = "arn:${local.partition}:servicequotas:*:${local.account_id}:ec2/*"
      },
      {
        # ListServiceQuotas supports no resource-level permissions.
        Sid      = "ListQuotas"
        Effect   = "Allow"
        Action   = ["servicequotas:ListServiceQuotas", "servicequotas:ListAWSDefaultServiceQuotas"]
        Resource = "*"
      },
      {
        # An active Hold joins its Request's Capacity Reservation groups: GetGroup turns a
        # name into the ARN GroupResources takes. No UngroupResources: a cancelled Hold leaves
        # its groups at once (ADR 0011).
        Sid    = "JoinCapacityReservationGroups"
        Effect = "Allow"
        Action = [
          "resource-groups:GetGroup",
          "resource-groups:GetGroupConfiguration",
          "resource-groups:ListGroupResources",
          "resource-groups:GroupResources",
        ]
        Resource = "arn:${local.partition}:resource-groups:*:${local.account_id}:group/*"
      },
      {
        Sid      = "PublishAlerts"
        Effect   = "Allow"
        Action   = ["sns:Publish"]
        Resource = aws_sns_topic.alerts.arn
      },
      {
        Sid    = "RequestState"
        Effect = "Allow"
        # A retired Request's item is overwritten with a tombstone (PutItem), never deleted.
        Action   = ["dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:UpdateItem"]
        Resource = aws_dynamodb_table.state.arn
      },
      {
        # Read only: the Cycle can never rewrite its own Requests.
        Sid      = "ReadRequestsDocument"
        Effect   = "Allow"
        Action   = ["dynamodb:GetItem"]
        Resource = aws_dynamodb_table.config.arn
      },
      {
        Sid      = "PendingWork"
        Effect   = "Allow"
        Action   = ["dynamodb:Query"]
        Resource = "${aws_dynamodb_table.state.arn}/index/outstanding"
      },
      {
        Sid      = "WriteLogs"
        Effect   = "Allow"
        Action   = ["logs:CreateLogStream", "logs:PutLogEvents"]
        Resource = "${aws_cloudwatch_log_group.cycle.arn}:*"
      },
    ]
  }
}

resource "aws_iam_role" "cycle" {
  name                 = "${var.name}-cycle"
  path                 = var.iam_role_path
  permissions_boundary = var.permissions_boundary_arn
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "lambda.amazonaws.com" }
      Action    = "sts:AssumeRole"
    }]
  })
  tags = local.tags
}

resource "aws_iam_role_policy" "cycle" {
  name   = "cycle"
  role   = aws_iam_role.cycle.id
  policy = jsonencode(local.cycle_policy)
}

resource "aws_iam_role" "scheduler" {
  name                 = "${var.name}-scheduler"
  path                 = var.iam_role_path
  permissions_boundary = var.permissions_boundary_arn
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "scheduler.amazonaws.com" }
      Action    = "sts:AssumeRole"
      Condition = {
        StringEquals = { "aws:SourceAccount" = local.account_id }
      }
    }]
  })
  tags = local.tags
}

resource "aws_iam_role_policy" "scheduler" {
  name = "invoke-cycle"
  role = aws_iam_role.scheduler.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect   = "Allow"
      Action   = ["lambda:InvokeFunction"]
      Resource = aws_lambda_function.cycle.arn
    }]
  })
}
