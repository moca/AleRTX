# Quota

← [README](../README.md) · [Docs index](README.md)

New accounts often start with 0 G-family vCPUs ("Running On-Demand G and VT instances", quota code `L-DB2E81BA`). Check your free regional vCPU quota before you add Requests.

<details>
<summary>How EC2 counts used quota</summary>

EC2 counts running On-Demand instances outside ODCRs. It also counts the full size of reservations that your account owns in the active, pending, assessing, scheduled or delayed state. EC2 counts a scheduled reservation at its committed size until its total becomes available. EC2 does not count pending instances, Spot, Capacity Blocks, Dedicated Host instances or reservations shared with you.

</details>

- AWS can take hours or days to approve an increase.
- Your Holds together can need more vCPUs than the quota. In that sum, a Request with multiple Candidates counts as its largest Candidate.
- The stack reports those Probes as quota-blocked, never as "no capacity", until the free quota fits a count that they can try. The free quota grows when the quota rises or your usage drops.
- The stack checks the free quota itself before each Probe. Service Quotas gives the limit. EC2 gives the running instances and reservations that use the quota, and the vCPUs of each type. A partial Request without the quota for its full count can still probe a smaller count.
- If AleRTX cannot map a type to a quota, it logs that and probes without the check.

You can check or raise the quota yourself. The quota is in vCPUs, in the region of the Request. A `g4dn.xlarge` needs 4 vCPUs, so 4 × g4dn.xlarge need 16:

```sh
aws service-quotas get-service-quota --service-code ec2 --quota-code L-DB2E81BA \
  --region us-east-1 --query 'Quota.Value'
aws service-quotas request-service-quota-increase --service-code ec2 --quota-code L-DB2E81BA \
  --desired-value 16 --region us-east-1
```

`alertx request add` and `edit` check the quota of each Candidate. In the guided form, they also offer to file the increase with your login. The first increase in an account also creates the service-linked role of Service Quotas. So your login needs the permission for that too ([admin-permissions.md](admin-permissions.md#why-each-statement)).

Next: [Configuration](configuration.md)
