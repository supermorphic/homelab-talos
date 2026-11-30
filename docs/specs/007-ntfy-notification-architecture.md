# ntfy Notification Architecture

## Purpose

Provide one private mobile-notification layer for platform alerts and selected media
events. Producers remain responsible for domain signals, Alertmanager remains
responsible for alert lifecycle, and ntfy handles authenticated message storage and
delivery.

## Stateful service design

ntfy runs as one `Recreate` Deployment in its own namespace. The pinned
`docker.io/binwiederhier/ntfy:v2.26.3` image runs as non-root UID/GID `1000`, cannot
elevate privileges, drops all capabilities, and stores its cache and authentication
databases on a retained 2 Gi Longhorn `ReadWriteOnce` claim at `/var/lib/ntfy`.

Non-secret behavior is checked in as `server.yml`. The server requires login, denies
anonymous access by default, disables signup, serves application traffic on port `80`,
and exposes metrics only on the separate cluster-internal port `9090`. HTTP probes and
Gatus use `/v1/health`, which remains unauthenticated and must return both HTTP `200` and
`healthy: true`.

## Identity and authorization model

The identity registry is the declarative source for users, topic ACLs, consumer types,
and retirement tombstones. A SOPS-encrypted Secret supplies the resulting users, ACLs,
tokens, and the alert bridge authentication fragment.

The active roles are deliberately separate:

| Identity | Authority |
| --- | --- |
| `subscriber` | Read `critical`, `homelab`, and `media` |
| `alertmanager` | Write `critical` and `homelab` |
| `seerr` | Write `media` |
| `homepage` | Read `critical` |
| `flux-alert-test` | Read `homelab` for the guarded Flux alert delivery test |
| `n8n` | Write `homelab` for shared workflow failure notifications |

Topics describe notification semantics rather than applications: `critical` is for
rare infrastructure failures that require prompt attention, `homelab` is for warnings
and degraded platform state, and `media` is for selected household media events. This
keeps severity routing meaningful, lets Seerr publish the few selected media events
directly, and avoids creating a separate notification path for Plex, qBittorrent, each
`*arr` application, or Tautulli. A new topic should represent a new notification class,
not merely mirror another application name.

The n8n publisher uses the shared handler described in
[specification 023](023-n8n-workflow-automation-platform.md#shared-workflow-failure-notifications).
It publishes bounded operational metadata directly to `homelab`; consumer workflows
select that handler without new topics or platform configuration. Its n8n credential
is API-managed, with staged token rotation and delivery acceptance before finalization.

Credentials can rotate or retire independently without widening another consumer. ntfy
receives only its explicit authentication environment keys. The alert bridge mounts
only `auth.yml`, and Homepage receives only its own read token.

Git plus the operator-held age identity is the recovery authority for access control.
The ntfy database retains cache and runtime state, but the authorization model does not
depend on manually recreating users after loss.

The seven-day cache and authentication database normally survive Pod recreation on the
retained claim. They do not make the service highly available. Loss of the claim can
discard cached messages, while the declarative users, ACLs, and tokens reconstruct the
authorization model on a replacement database. Recovery of access control is therefore
stronger than recovery of message history.

## Private exposure and wake-up path

LAN clients use the internal Envoy Gateway at `ntfy.lab.supermorphic.com`. Off-site
clients use a Tailscale Ingress backed by the shared ingress ProxyGroup. The tailnet
hostname is the canonical `base-url` used by the iOS client. No public Gateway,
LoadBalancer, or Internet-facing ntfy listener is part of this design.

The platform already had only an internal Gateway and internal DNS path. Publishing
ntfy directly would therefore have required a new public Gateway, public DNS, and
Internet trust boundary rather than simply exposing one more application. Tailscale
met the actual off-site retrieval requirement while keeping ntfy outside the public
Internet exposure model.

The official iOS client needs ntfy's upstream wake-up service. The self-hosted server
sends the upstream service the message identifier and hashed topic needed for APNs to
wake the client; message bodies remain on the self-hosted instance. Network policy
therefore allows world HTTPS egress for this wake-up path. On inbound port `80`, it
permits the internal Gateway, Tailscale proxies, Gatus, every endpoint in the `media`
namespace, Homepage, the alert bridge, the `automation/n8n` workload, and node probes.
This grants network reachability, not topic-write authority. Required authentication
and the token ACLs make Seerr the only media workload authorized to write `media`, and
limit the n8n publisher to write-only access on `homelab`.

The `world:443` rule is a known policy limit. The cluster has no established
FQDN-egress baseline that can prove a stable ntfy.sh-only rule, so the design prefers a
clear broad HTTPS allowance to a brittle DNS-proxy policy. It must not be described as
destination-specific containment.

## Alertmanager delivery path

Prometheus alerts flow through one notification spine:

```text
Prometheus -> Alertmanager -> alertmanager-ntfy -> ntfy -> client
```

The stateless `alertmanager-ntfy` bridge converts Alertmanager webhook documents into
ntfy messages. It publishes synchronously to the in-cluster ntfy Service, so an ntfy
failure returns an error to Alertmanager and remains visible in notification metrics.
Network policy permits webhook ingress only from the monitoring namespace.

The platform alerting design had already made Prometheus Alertmanager authoritative and
left Grafana unified alerting unused. That eliminated the earlier conditional option of
sending a custom Grafana webhook directly to ntfy. Alertmanager's generic webhook body
is not itself a useful ntfy message, so a transformer became the necessary formatting
boundary.

Alertmanager owns grouping, deduplication, inhibition, repeat intervals, and resolved
notifications. The bridge maps firing critical alerts to urgent messages on `critical`,
maps warnings to `homelab`, and publishes resolved messages at default priority. Watchdog
and alerts outside the critical/warning route remain on the null receiver.

Critical alerts repeat every four hours and warnings once a day. The limit comes from
the iOS wake-up path: ntfy.sh accepted about 250 wake-ups a day from this server and
answered the rest with HTTP 429. Those messages were still stored on the self-hosted
server, but the phone was not woken for them, and ntfy.sh does not exempt critical
messages. The bridge publishes one message per alert in each notification. During a
13-day node outage, about 50 alerts in 32 groups stayed firing with little change. At a
four-hour repeat they produced about 300 messages a day, so wake-ups were rejected
daily. At a daily warning repeat, the same set produces about 55 a day. Alerts that
join or resolve still re-send their group after the five-minute group interval, so a
flapping outage can produce more. An `upstream-access-token` for an ntfy.sh account would raise the limit, but
it adds an external credential and is not configured.

Seerr is the only direct media producer. Its managed notification mask writes exactly
the **Media Available**, **Request Processing Failed**, and **Issue Reported** event
classes to `media`. Direct integrations from Plex, qBittorrent, the `*arr` applications,
and Tautulli were rejected because each would create another notification policy
surface without shared silences. Flux and platform health use Prometheus rules instead
of routine Flux event notifications.

## Observability and validation

A ServiceMonitor scrapes the unexposed metrics port once per minute. Gatus checks the
in-cluster health response. Prometheus alerts independently cover service failure,
missing Gatus telemetry, and loss of the retained claim. Homepage uses its dedicated
read-only token to show the latest critical notification.

Offline validation checks storage, security, checked-in configuration, Secret
projection boundaries, ACL registry invariants, routes, network policies, monitoring,
and Alertmanager receiver configuration. Read-only live verification checks workload
and claim readiness, health, authentication and ACL behavior, scrape health, the
Alertmanager connection, and receiver state. Producer-specific synchronization remains
separate because it changes application-owned runtime configuration.

These checks establish service health and authorization, not mobile delivery. Positive
and negative ACL tests prove who can read or publish, and a retained-cache check can
prove normal persistence. Only a real client test can prove APNs wake-up and retrieval
while off-site over the private path; an in-cluster HTTP request cannot satisfy that
acceptance gate. Because monitoring and delivery share the same cluster failure domain,
independent external or dead-man monitoring also remains outside this design.

## Rejected alternatives

- A public ntfy endpoint was unnecessary once Tailscale supplied a private off-site
  path.
- Raw Alertmanager webhook delivery was rejected because the payload is not a useful
  user notification and failures would be harder to surface.
- An asynchronous bridge was rejected because it could acknowledge delivery before ntfy
  accepted the message.
- Multiple direct producer integrations were rejected because they bypass Alertmanager
  lifecycle controls and fragment credential and notification policy.

Attachments, email or phone delivery, payments, PostgreSQL, multiple replicas, browser
push, and an interactive SSO layer that native clients cannot use are intentionally
outside the current service. Optional direct producers and new topics are also deferred
until the existing path is quiet and reliable. A new producer must add a signal with
clear value, preserve credential separation, and account for duplicate delivery,
silences, and Alertmanager ownership before it is admitted.

## Consequences

The service has one recoverable writer and is not horizontally available. Failure of
ntfy interrupts mobile delivery but does not stop Prometheus or Alertmanager from
evaluating alerts. Least-privilege identities limit a compromised producer to its own
topics, and private exposure avoids making the message service an Internet application.

Reconsider public access only when private Tailscale retrieval cannot meet an actual
client requirement and a separately designed Internet trust boundary is justified.
Reconsider direct application publishing only for event-shaped information whose value
outweighs the loss of the single Alertmanager lifecycle. Routine health, Flux events,
and application-status changes remain on the existing Prometheus path.

Current credential, client, producer, verification, and rotation procedure belongs in
`docs/specs/007-ntfy-notification-architecture.md`.

## Credential lifecycle and reconstruction

The guarded `mise exec -- just repo ntfy-identity` workflow owns registry reconciliation
and encrypted updates; help and [its implementation](../../scripts/secrets/ntfy-identity.sh)
own syntax/guards. Under operator SOPS custody, establish the subscriber password, then
reconcile all active identities before bootstrap. Reconciliation preserves active
credentials and rejects undeclared Secret state. Retire via a registry tombstone before
reconciliation; deleting the registry entry first leaves unauthorized unknown state.

Git-managed consumers rotate with their encrypted mirrors and rollout stamps. API-managed
Seerr and n8n consumers require this ordering:

1. Stage one pending token and deploy the encrypted change so ntfy accepts old and new.
2. Run guarded `mise exec -- just kube ntfy-consumer-sync <consumer>` from the authorized
   deployed-source checkout. Synchronization prefers the pending token. Seerr tests before
   saving managed fields; n8n updates its exact named private API credential while preserving
   its ID. This is application mutation and does not import or publish workflows.
3. Require real delivery acceptance before finalizing the token, then deploy finalization
   to revoke the old token. An accepted credential API write alone is insufficient.

On failure preserve the old token, repair sync/delivery, and reuse the existing pending
rotation. Do not stage a second token or print credentials for manual copying. n8n's
handler contract belongs to [specification 023](023-n8n-workflow-automation-platform.md).
Subscriber password updates preserve service tokens and require client login updates.

For lost ntfy state, restore/reconcile canonical ciphertext before using the existing
guarded suspended-main bootstrap. Tailscale dependencies must already be ready. Start
ntfy before a separately suspended bridge; successful verification then permits durable
activation through Git. Ordinary rotation/restarts do not use exceptional bootstrap.
A failed bootstrap preserves claims/Secrets and re-suspends reconciliation.

## Failure interpretation

Isolate failures from client toward producer: private URL/Tailscale reachability, server
health, subscriber ACL, deployed ntfy verification, then bridge or application sync.
Direct publish success with integration failure points upstream of ntfy. For iOS-only
failure inspect upstream HTTPS, notification permissions, canonical server/subscriptions,
and Tailscale availability; do not open anonymous topics or public access as a shortcut.
An ntfy log line `Unable to publish poll request ... 429 Too Many Requests` means the
daily wake-up limit was reached: messages are cached but the phone is not woken. Find
what is repeating, rather than adding producers or topics.

The registered Flux delivery test requires attributable firing and resolved cache messages;
handset receipt remains separate. Homepage shows the latest cached critical message,
including resolved messages, rather than active-alert state. Monitoring and delivery share
cluster fate, so these controls cannot provide independent dead-man monitoring.
