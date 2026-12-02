# How workloads use Holds

← [README](../README.md) · [Docs index](README.md)

A Hold is an On-Demand Capacity Reservation (ODCR) that AleRTX creates for a hold Request. A workload uses it only if its instances launch into it. AWS services find a reservation in three ways. They are open matching, a tag selector (Karpenter and EKS Auto Mode only), and a Capacity Reservation group. AleRTX never changes a reservation that it did not create. So each workload makes a one-time change, shown below. After that, the workload uses every later Hold with no further change.

| Consumer | One-time change | Request setting |
|---|---|---|
| Plain EC2 launches, Auto Scaling, EMR, ParallelCluster, Batch, and anything else that launches with the default open preference | None, if its launches inherit the `open` preference ([below](#open-matching)) | `--matching open` (the default) |
| EC2 Fleet | Type `instant`, with the `use-capacity-reservations-first` strategy ([below](#capacity-reservation-groups)) | `--matching open`, or `--group NAME\|ARN` |
| Karpenter 1.3+ | `capacityReservationSelectorTerms` on the EC2NodeClass, and `reserved` on the NodePool | `--tag key=value` |
| EKS Auto Mode | `capacityReservationSelectorTerms` on the NodeClass | `--tag key=value` |
| Auto Scaling, EC2 Fleet, EKS managed node groups, ECS, Batch, ParallelCluster, PCS, EMR, `run-instances`, targeting a group | Target the group's ARN instead of a reservation ID | `--group NAME\|ARN` |
| A launch pinned to one reservation ID | Switch it once to a group ([below](#switching-a-launch-from-one-reservation-id-to-a-group)) | `--group NAME\|ARN` |
| SageMaker training jobs and HyperPod | Not served ([below](#sagemaker-isnt-served)) | |
| Reservations shared with other accounts through AWS RAM | Out of scope ([below](#ram-shared-reservations-are-out-of-scope)) | |

A Request can use more than one of these together, for example `--matching open --tag gpu-pool=training --group gpu-training`. Hold tags and groups apply to hold Requests only. A Notify Probe carries no Hold tags and joins no group, so no workload selects it ([configuration.md](configuration.md#hold-tags)).

Every Hold is in one Availability Zone. A workload can use a Hold only if the workload can launch in that zone. Set `availability_zone_ids` to the AZ IDs where the subnets of the workload are ([Choosing AZ IDs](configuration.md#choosing-az-ids)).

## Open matching

**What it serves.** An `open` reservation serves any instance that matches its instance type, platform, Availability Zone and tenancy. The instance must also launch with the default Capacity Reservation preference (`open`). A Candidate can have a placement group, set with `--placement-group-arn` or copied with `--like`. The Hold of such a Candidate is in that cluster placement group. It serves only launches into that placement group, and the other four attributes must also match. An open reservation needs no ID and no group. Matching instances that are already running move into it too. AWS: [Capacity Reservation concepts](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/cr-concepts.html), [Launch instances into an existing Capacity Reservation](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/capacity-reservations-launch.html), [Capacity Reservations in cluster placement groups](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/cr-cpg.html).

**One-time change.** None. `open` is the Request's default: `alertx request add --name training --mode hold --candidate g6e.xlarge:1:us-east-1` makes open Holds.

**What it does not serve:**

- a launch that names a reservation ID or a group: it uses only that reservation or group;
- a launch whose Capacity Reservation preference is `none`. An Auto Scaling group set to `none` launches On-Demand, whatever its launch template says ([Auto Scaling groups](#auto-scaling-groups));
- a launch outside the Hold's placement group, when it has one;
- an EC2 Fleet of type `maintain` or `request`: only an `instant` fleet with `use-capacity-reservations-first` uses reservations ([EC2 Fleet](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/ec2-fleet-on-demand-capacity-reservations.html));
- Karpenter with its `ReservedCapacity` feature gate on: it uses only reservations that a term selects ([Karpenter](#karpenter));
- EKS Auto Mode, once any NodeClass in the cluster has `capacityReservationSelectorTerms` ([EKS Auto Mode](#eks-auto-mode)).

An open Hold serves your other workloads too. Any matching launch in that zone can use a free slot. Use `--matching targeted` with a group or Hold tags when only one workload should use the Hold.

With `--matching targeted`, a Hold serves only launches that target it, by ID or through a group. A targeted Hold with no group and no Hold tags can serve only a launch that names its new ID.

## Karpenter

**What it serves.** Karpenter 1.3 or later selects reservations by tag. The `ReservedCapacity` feature gate controls this feature. The gate is off by default in 1.3 to 1.5, and on by default from 1.6. **On 1.3 to 1.5, enable it**: `--feature-gates ReservedCapacity=true` on the controller, or `FEATURE_GATES=ReservedCapacity=true` in its environment ([feature gates](https://karpenter.sh/docs/reference/settings/#feature-gates)).

A tag term selects every reservation in the account with matching tags. Karpenter looks for them every minute ([`capacityReservationPollPeriod`](https://github.com/aws/karpenter-provider-aws/blob/v1.6.0/pkg/controllers/nodeclass/capacityreservation.go)). So Karpenter uses a Hold made later, with no change to the Karpenter configuration. With the gate on, it uses a reservation only if a term selects it, never through open matching. With the gate off, Karpenter selects no reservation. But an On-Demand launch that Karpenter makes can still use an open Hold, by open matching ([migrating](https://karpenter.sh/docs/tasks/odcrs/#migrating-from-previous-versions)). AWS: [Karpenter: on-demand capacity reservations](https://karpenter.sh/docs/tasks/odcrs/), [upgrade guide (1.3, 1.6)](https://karpenter.sh/docs/upgrading/upgrade-guide/).

**One-time change.** Add Hold tags to the Request, then select them:

```sh
alertx request add --name training --mode hold --tag gpu-pool=training \
  --candidate g6e.12xlarge:1:us-east-1 --yes
```

```yaml
apiVersion: karpenter.k8s.aws/v1
kind: EC2NodeClass
metadata:
  name: gpu
spec:
  # ... amiSelectorTerms, role, subnet and security group terms as usual
  capacityReservationSelectorTerms:
    - tags:
        gpu-pool: training
---
apiVersion: karpenter.sh/v1
kind: NodePool
metadata:
  name: gpu
spec:
  template:
    spec:
      nodeClassRef:
        group: karpenter.k8s.aws
        kind: EC2NodeClass
        name: gpu
      requirements:
        - key: karpenter.sh/capacity-type
          operator: In
          values: ["reserved", "on-demand"]
```

Karpenter gives reserved capacity its own capacity type, `reserved`. A NodePool must allow this type. Remove `"on-demand"` to launch only into Holds. A Pod that selects `karpenter.sh/capacity-type: on-demand` with a `nodeSelector` does not run on a Hold. Use a node affinity that allows both.

Select on Hold tags, never on the `extra_tags` of the stack. Notify Probes also carry those tags ([configuration.md](configuration.md#hold-tags)). If Karpenter uses open reservations and has no `capacityReservationSelectorTerms`, an upgrade to 1.6 stops their use. Add the terms before the upgrade (upgrade guide above).

## EKS Auto Mode

**What it serves.** EKS Auto Mode uses the same `capacityReservationSelectorTerms`, on its `NodeClass`. Without any terms, it launches into open reservations through open matching. It labels these launches `on-demand`, and it does not prefer the reservations. If any NodeClass in the cluster has terms, **every** NodeClass in the cluster uses an open reservation only if a term selects it. AWS: [Control deployment of workloads into Capacity Reservations with EKS Auto Mode](https://docs.aws.amazon.com/eks/latest/userguide/auto-odcr.html).

**One-time change.** Add Hold tags to the Request (as above), and select them:

```yaml
apiVersion: eks.amazonaws.com/v1
kind: NodeClass
metadata:
  name: gpu
spec:
  # ... role, subnet and security group terms as usual
  capacityReservationSelectorTerms:
    - tags:
        gpu-pool: training
---
apiVersion: karpenter.sh/v1
kind: NodePool
metadata:
  name: gpu
spec:
  template:
    spec:
      nodeClassRef:
        group: eks.amazonaws.com
        kind: NodeClass
        name: gpu
      requirements:
        - key: karpenter.sh/capacity-type
          operator: In
          values: ["reserved", "on-demand"]
```

Not measured live: the tests of AleRTX do not run Karpenter or EKS Auto Mode ([spike](research/v2-spike-cr-groups.md#not-covered)).

## Capacity Reservation groups

**What they serve.** A Capacity Reservation group is an AWS resource group of reservations. A launch that targets the ARN of the group uses any reservation in the group with matching attributes and free capacity. When no reservation has room, the launch runs On-Demand, unless its preference is `capacity-reservations-only`. An instance already running against the group moves into a reservation added later. Every Hold of a Request with `--group` joins the group after the Hold is active. So the setting of the workload stays the same while Holds start and end. AWS: [Capacity Reservation Resource Groups](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/cr-groups.html), [Instance lifecycle in a group](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/cr-groups-lifecycle.html), [Launch instances into Capacity Reservations in a group](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/cr-groups-launch.html).

**One-time change, on the AleRTX side.** AleRTX never creates, changes or deletes a group. Make one yourself with the AWS CLI, once in each region that your Candidates use:

```sh
aws resource-groups create-group --region us-east-1 --name gpu-training \
  --configuration '{"Type":"AWS::EC2::CapacityReservationPool"}' \
    '{"Type":"AWS::ResourceGroups::Generic","Parameters":[{"Name":"allowed-resource-types","Values":["AWS::EC2::CapacityReservation"]}]}'
alertx request add --name training --mode hold --group gpu-training \
  --candidate g6e.12xlarge:1:us-east-1 --yes
```

Use this command, not the console. The console makes only tag-based or stack-based groups. AWS does not support those groups for launches into reservations ([ParallelCluster: Launch instances with ODCR](https://docs.aws.amazon.com/parallelcluster/latest/ug/launch-instances-odcr-v3.html)). `request add` checks that the group exists in the region of each Candidate and has this configuration ([configuration.md](configuration.md#groups)). `alertx status` shows the groups of each Hold as joined or not. The ARN of the group is `arn:aws:resource-groups:<region>:<account>:group/<name>`.

**One-time change, on the workload side.** Each service below targets the group's ARN where it would name a reservation ID.

- **`run-instances` and launch templates.** `CapacityReservationSpecification.CapacityReservationTarget.CapacityReservationResourceGroupArn`. On the CLI: `--capacity-reservation-specification CapacityReservationTarget={CapacityReservationResourceGroupArn=<group ARN>}`. A target is either one ID or one group, never both. AWS: [Launch instances into Capacity Reservations in a group](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/cr-groups-launch.html), [CloudFormation `CapacityReservationTarget`](https://docs.aws.amazon.com/AWSCloudFormation/latest/TemplateReference/aws-properties-ec2-launchtemplate-capacityreservationtarget.html).
- **EC2 Auto Scaling.** Set the target in the launch template (above), or on the Auto Scaling group itself. The settings of the Auto Scaling group decide which target it uses. Check them first ([Auto Scaling groups](#auto-scaling-groups)).
- **EC2 Fleet.** Only a fleet of type `instant`. Set `OnDemandOptions.CapacityReservationOptions.UsageStrategy` to `use-capacity-reservations-first`, and target the group in the launch template. AWS recommends a group instead of single targeted reservations. With a group, the fleet uses On-Demand for what the group cannot fill, instead of failing. AWS: [Use Capacity Reservations in EC2 Fleet](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/ec2-fleet-on-demand-capacity-reservations.html), [`OnDemandOptionsRequest`](https://docs.aws.amazon.com/AWSEC2/latest/APIReference/API_OnDemandOptionsRequest.html).
- **EKS managed node groups.** A managed node group runs on an Auto Scaling group, and supports On-Demand Capacity Reservations through its launch template. Give it a custom launch template whose `CapacityReservationSpecification` targets the group (above). Then move the node group to that template version ([Auto Scaling groups](#auto-scaling-groups)). A node group made without a custom launch template cannot get one later. In that case, make a new node group. AWS: [Manage compute for AI/ML workloads on Amazon EKS with node groups](https://docs.aws.amazon.com/eks/latest/userguide/ml-node-groups.html), [Customize managed nodes with launch templates](https://docs.aws.amazon.com/eks/latest/userguide/launch-templates.html).
- **Amazon ECS.**
  - On an Auto Scaling group capacity provider: ECS launches through that Auto Scaling group. So all of [Auto Scaling groups](#auto-scaling-groups) applies to it.
  - On ECS Managed Instances: in the capacity provider's `instanceLaunchTemplate`, set `capacityOptionType` to `RESERVED`, and `capacityReservations` to `{"reservationGroupArn": "<group ARN>", "reservationPreference": "RESERVATIONS_FIRST"}` (or `RESERVATIONS_ONLY`).

  AWS: [`InstanceLaunchTemplate`](https://docs.aws.amazon.com/AmazonECS/latest/APIReference/API_InstanceLaunchTemplate.html), [`CapacityReservationRequest` (CloudFormation)](https://docs.aws.amazon.com/AWSCloudFormation/latest/TemplateReference/aws-properties-ecs-capacityprovider-capacityreservationrequest.html).
- **AWS Batch.**
  - On an EC2 compute environment: its launch template targets the group, as above. A new Hold then needs no new compute environment. Batch copies your template into a launch template of its own, for the Auto Scaling group that Batch manages. A new version of your template gets to that copy only when you update the compute environment ([Launch templates with AWS Batch](https://docs.aws.amazon.com/batch/latest/userguide/launch-templates.html), [Updating compute environments](https://docs.aws.amazon.com/batch/latest/userguide/updating-compute-environments.html)).
  - On an ECS Managed Instances compute environment: `managedInstancesProvider.instanceLaunchTemplate.capacityReservations` with `reservationGroupArn` and `reservationPreference`.

  AWS: [Create a managed compute environment using Amazon ECS Managed Instances](https://docs.aws.amazon.com/batch/latest/userguide/create-compute-environment-ecs-managed-instances.html), [AWS HPC Blog: Capacity Blocks and ODCRs with AWS Batch](https://aws.amazon.com/blogs/hpc/how-to-use-capacity-blocks-for-ml-with-aws-batch/).
- **AWS ParallelCluster 3.3.0 or later.** `Scheduling.SlurmQueues[].CapacityReservationTarget.CapacityReservationResourceGroupArn`, or the same under `ComputeResources[]`. A compute resource with several instance types can use only a group. The group must have at least one reservation for each instance type that the compute resource lists. A hold Request finishes at its first Hold. So add one hold Request for each type, each with the same `--group`. Use the group only after each type has a Hold in it. ParallelCluster accepts only a group made with the AWS CLI, like the command above. It does not accept a tag-based or stack-based group. AWS: [Launch instances with ODCR](https://docs.aws.amazon.com/parallelcluster/latest/ug/launch-instances-odcr-v3.html), [`Scheduling` section](https://docs.aws.amazon.com/parallelcluster/latest/ug/Scheduling-v3.html).
- **AWS PCS.** Set the compute node group's `purchaseOption` to `ONDEMAND`, and give it a custom launch template that targets the group. With a group, PCS launches On-Demand when the reservations are full. With a single ID, it launches no more instances then. AWS: [Using ODCRs with AWS PCS](https://docs.aws.amazon.com/pcs/latest/userguide/capacity-reservations-odcr.html).
- **Amazon EMR, instance fleets.** In the fleet's `LaunchSpecifications.OnDemandSpecification`, set `AllocationStrategy` to `lowest-price`, and `CapacityReservationOptions` to `{"UsageStrategy": "use-capacity-reservations-first", "CapacityReservationResourceGroupArn": "<group ARN>"}`. The EMR service role needs extra permissions for this. AWS: [Use capacity reservations with instance fleets in Amazon EMR](https://docs.aws.amazon.com/emr/latest/ManagementGuide/on-demand-capacity-reservations.html).

**Checking that a launch used a Hold.** After a launch that targets a group, `describe-instances` can show no `CapacityReservationId` for a minute or two. In that time, the instance already counts against a Hold. Check the `AvailableInstanceCount` of the Hold instead, or `alertx status` ("in use"). The [Capacity Reservation groups spike](research/v2-spike-cr-groups.md) measured this live.

<a id="auto-scaling-groups"></a>
## Auto Scaling groups: what the Auto Scaling group uses

An Auto Scaling group launches with its own Capacity Reservation preference. It follows the reservation settings of its launch template only when that preference is `default`. It also follows them only when it has no distribution segments. EKS managed node groups and ECS capacity providers on Auto Scaling groups launch through such an Auto Scaling group. So this applies to them too. AWS: [Target Capacity Reservations from your Auto Scaling group](https://docs.aws.amazon.com/autoscaling/ec2/userguide/target-capacity-reservations.html).

Check the settings of your Auto Scaling group:

```sh
aws autoscaling describe-auto-scaling-groups --region us-east-1 --auto-scaling-group-names my-asg \
  --query 'AutoScalingGroups[].{reservations:CapacityReservationSpecification,template:LaunchTemplate,mixed:MixedInstancesPolicy.LaunchTemplate,segments:MixedInstancesPolicy.InstancesDistribution.DistributionSegments}'
```

- **Preference `none`**: the Auto Scaling group launches On-Demand, outside every reservation, including open Holds. It does this whatever its launch template says. Change the preference.
- **Preference `default`**: the Auto Scaling group uses the Capacity Reservation settings of the launch template: open matching, or the target of the template. The Auto Scaling group can have distribution segments, in its mixed instances policy. If it has them, they take precedence over the reservation settings of the template. Then set the reservation priority in the segments.
- **A target on the Auto Scaling group itself** replaces the target of the template. Set the preference and the target together:

  ```sh
  aws autoscaling update-auto-scaling-group --region us-east-1 --auto-scaling-group-name my-asg \
    --capacity-reservation-specification '{"CapacityReservationPreference": "capacity-reservations-first",
      "CapacityReservationTarget": {"CapacityReservationResourceGroupArns": ["arn:aws:resource-groups:us-east-1:123456789012:group/gpu-training"]}}'
  ```

  With `capacity-reservations-first`, the Auto Scaling group launches On-Demand when its reservations have no room. With `capacity-reservations-only`, it launches nothing then. The target takes one reservation ID or one Capacity Reservation group ARN. An Auto Scaling group with distribution segments supports only `default`. AWS: [Configure your Auto Scaling group to launch instances with Capacity Reservations](https://docs.aws.amazon.com/autoscaling/ec2/userguide/capacity-reservation-create-asg-procedure.html).

**A changed launch template is a new version.** An Auto Scaling group pinned to a version number, or to `$Default`, keeps launching the old version. Move it to the new version, or set the default version of the template:

```sh
aws autoscaling update-auto-scaling-group --region us-east-1 --auto-scaling-group-name my-asg \
  --launch-template LaunchTemplateId=lt-0123456789abcdef0,Version=3
```

An EKS managed node group owns its Auto Scaling group. So update the node group instead. This update replaces its nodes ([Update a managed node group](https://docs.aws.amazon.com/eks/latest/userguide/update-managed-node-group.html)):

```sh
aws eks update-nodegroup-version --region us-east-1 --cluster-name my-cluster --nodegroup-name gpu \
  --launch-template name=gpu-nodes,version=3
```

Instances already running keep the settings they launched with, until they are replaced.

## Switching a launch from one reservation ID to a group

A launch that names `CapacityReservationId` uses only that reservation. An open Hold does not change that, because open matching serves launches that name no reservation. AleRTX never grows or changes your reservation. So switch the launch once to a group. Editing a Request does not move a Hold that the Request already made into the group. So switch in this order ([configuration.md](configuration.md#groups)):

1. Make the group ([above](#capacity-reservation-groups)) and add it to the Request: `alertx request edit training --group gpu-training`. A hold Request ends at its first Hold, so this helps only a Request that is still searching. If the Request already has its Hold, put that Hold in the group by hand in step 2. Do not remove and add the Request while that Hold lives. The new Request searches again, and its first find makes a second billed Hold.
2. Wait until `alertx status` shows that the Hold of the Request joined the group. Or put the reservation that the launch uses now in the group by hand:
   ```sh
   aws resource-groups group-resources --group=gpu-training --region us-east-1 \
     --resource-arns arn:aws:ec2:us-east-1:123456789012:capacity-reservation/cr-0123456789abcdef0
   ```
3. Check that the group has it: `aws resource-groups list-group-resources --group=gpu-training --region us-east-1`.
4. Only then change the launch to the ARN of the group. In a launch template, use `CapacityReservationSpecification.CapacityReservationTarget.CapacityReservationResourceGroupArn` in place of `CapacityReservationId`. In the other services, use the setting [above](#capacity-reservation-groups). If you switch before the group has a reservation, the launch goes to an empty group.

After switching the launch, decide whether you still need the existing Hold. To release it, see [Stop a Request](operating.md#stop-a-request).

Every Hold of a Request that names the group joins it. So the launch needs no further change when you add and remove Requests. A Karpenter term `id: cr-…` is the same case. Add a `tags:` term for the Hold tags of the Request next to it.

If you need the capacity in exactly one reservation, give the Request that reservation as its reference. Then the Hold Alert prints an `aws ec2 move-capacity-reservation-instances` command for you to run. AleRTX never runs it. AWS requires that both reservations are active and in your account. They must also match on instance type, platform, AZ, tenancy, placement group and end time ([Move capacity between Capacity Reservations](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/capacity-reservations-move.html)).

<a id="sagemaker-isnt-served"></a>
## SageMaker is not served

SageMaker training jobs and HyperPod clusters do not launch into the EC2 reservations of your account. They reserve capacity through SageMaker training plans instead. A Hold cannot serve them, so `alertx request add` refuses an `ml.` instance type. It prints: `SageMaker doesn't use EC2 reservations. Choose an EC2 instance type.` AWS: [Reserve Flexible Training Plans for ML workloads](https://docs.aws.amazon.com/sagemaker/latest/dg/reserve-capacity-with-training-plans.html).

## RAM-shared reservations are out of scope

AWS can share a reservation with other accounts through AWS Resource Access Manager (RAM), so that their launches use it. AleRTX never adds a Hold to a share. AleRTX makes it only in the account of the stack, and its permissions have no RAM action. A workload in another account that uses a shared reservation does not see the Holds. If you must share a Hold, share it yourself after AleRTX makes it. Also, the guided `request add` does not offer a reservation that another account shares with you as a reference (`--like`) ([configuration.md](configuration.md#copy-a-reference-reservation)). AWS: [Share a Capacity Reservation](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/sharing-cr.html).

Why it works this way: [ADR 0011](adr/0011-holds-reach-workloads-through-tags-and-groups.md).

Next: [Teardown](teardown.md)
