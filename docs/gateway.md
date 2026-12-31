# Persistent MCP gateway

Use one standard E2 micro in Iowa for terminal access. Its dedicated VPC
uses private IPv4 and external IPv6. The gateway opens SSH
through IAP to each enrolled worker. Workers access Google APIs on their own
subnets. No VPC peering, IP forwarding or gateway data proxy is involved.
Keep datasets and checkpoints on the worker and regional storage.

## Prepare a project

Select the same human account and project in VP and gcloud. Set PROJECT to
the project ID and TUNNEL to an unused two-line OpenAI tunnel secret name in
that project. Reserve the matching ChatGPT connection for this gateway.
Never place the secret value in the command, a repository or worker metadata.
Review the following one-time setup and the subnet range before running it.

Export both variables. Run `bash tools/gateway_setup.sh gateway` once to
create the identity, roles, network, firewall rule, router and bootstrap NAT.
Set IPV4_ONLY=1 for networks without external IPv6. A new gateway follows the
subnet. An existing gateway keeps its current address families. Use the
installer’s IPv6 option to require dual stack explicitly. No public IPv4
is assigned. Keep inbound IPv6 blocked and restrict SSH to IAP.


The project role lets the gateway read VM inventory including metadata. IAP
allows transport to port 22 project-wide. The attached account can read only
the specified tunnel secret under these grants. It needs no VM creation,
metadata writes, service account keys or project administration. The operator
must already be able to create the VM and attach this service account.

Ensure the default VPC has the usual VP IAP ingress rule. Review every default
subnet before opting into this persistent, project-wide change. Save the
previous settings for rollback. Future regions need the same check.

Run `bash tools/gateway_setup.sh subnets` once to enable Private Google
Access on every regional default subnet and record prior values in before.csv.
Keep that file outside Git.


Private Google Access supplies Google services. Any separate Cloud NAT that
covers a worker subnet can still provide internet access. For strict isolation,
inspect the subnet's routes and NAT coverage. Prep builds, direct tunnels and
public dataset uploads can still require internet.

## Install and enroll

Use the same OS login on the launcher, gateway and workers. From a trusted VP
checkout, run the following with Python 3.11 or newer. Inspect the gateway
public key before enabling new worker access.

```bash
python3 tools/gateway.py --project "$PROJECT" --tunnel "$TUNNEL" > gateway.pub
ssh-keygen -lf gateway.pub
```

Put the three fields below in `~/.config/vp/gateway.json` on the launcher.
Use mode 0600, a regular file outside any repository, and the complete public
key from gateway.pub. Keep the private key on the gateway.

```json
{
  "project": "my-project",
  "account": "operator@example.org",
  "public_key": "ssh-ed25519 REPLACE_WITH_GATEWAY_PUBLIC_KEY"
}
```

Interactive project launches over SSH enroll the gateway for this profile.
For example, run `vp cpu my-project --ssh --nat private` after the regional
profile has been configured.
Submitted jobs (`--run`) use IAP directly and skip automatic gateway
enrollment. For live access through MCP, launch an interactive project
and run the workload from that session. Direct tunnels require a bare
worker and internet access. They skip gateway enrollment. VP does not
retrofit running workers.

In the gateway terminal run `~/.local/bin/vp-worker cpu 'hostname -s'` or
substitute gpu or the full VP identifier. An ambiguous role fails. First SSH
use trusts the host key on the IAP path and records it by instance ID.
Connections can be reused for two minutes. Check the actual worker identity
before starting work. A failed enrollment leaves the normal VP SSH route
available.

**Trust boundary.** Anyone controlling this terminal can execute commands
as the worker login, including sudo where available, and use that worker's
attached identity. The OpenSSH restrict option disables forwarding and PTYs.
It does not sandbox command execution. Remove the local file to stop future
enrollment. To revoke existing access, release enrolled workers or remove
the marked authorized_keys entries and terminate existing sessions.

## Removing bootstrap NAT

The first install downloads tools from GitHub, which may require IPv4.
For a dual-stack gateway, test the MCP connection and a fresh IAP command
with IPv4 internet egress blocked. Check the active connections with
`ss -ntp6`. When both work over IPv6, delete only the dedicated gateway NAT
in us-central1. Verify a fresh login after reboot. The empty router can stay.
IPv4-only sites will be unavailable. Recreate bootstrap NAT for a reinstall
if needed. A dedicated worker tunnel has its own network requirements.

## Recovery and costs

The tunnel runs under systemd. Rerun the identical provisioning command to
recover a stopped VM or interrupted installation. The standard VM is eligible
for the monthly Free Tier subject to billing-account usage. Public NAT, its
address, processed bytes, excess disk and network transfer can incur charges.
Use `--spot` from first creation only if downtime is acceptable. Preemption
stops the VM. Restart it externally when capacity returns. The disk retains
its SSH identity. Changing model or tunnel in place is rejected.

For retirement revoke enrolled access first, stop the service and delete the
VM. Its boot disk is retained deliberately. Delete that disk separately once
the identity is retired. Remove the dedicated NAT, router, firewall, subnet,
VPC, secret binding, project grants, role and service account. Restore only
subnets you originally changed if other workloads no longer depend on them.
