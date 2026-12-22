# Production VPN architecture

## Request and payment path

1. An administrator registers a node through the control plane. Registration checks credentials, the single VLESS/REALITY inbound, the advertised public host, and TCP reachability. Registration leaves the node in staging; it does not make it available for paid users.
2. The deployment converges the node to the pinned standalone Xray runtime. A fresh random client credential is then used for a real tunnel test to multiple HTTPS destinations. The node becomes selectable only after this end-to-end proof; the proof expires after 15 minutes.
3. A payment webhook is signature-checked and matched to the stored payment amount, provider, currency, and payment ID. The payment is first recorded as paid, then fulfillment runs idempotently under a database row lock. Paid but unfulfilled orders are retried by the scheduler.
4. Activation creates one key per distinct selectable node, up to the tariff's `max_keys`. Each node must have recent E2E proof, capacity, and a passing direct-Xray check. If some node fails, the user is activated with the key(s) that succeeded and an operator alert reports degraded redundancy. If every node fails, the paid order remains recoverable and activation retries.
5. The key-delivery outbox is committed with the activation. Telegram delivery retries independently and does not create another key or repeat the payment. The bot sends all active keys plus an auto-updating subscription URL. The subscription endpoint publishes all active keys for unexpired subscriptions.
6. Renewal verifies an existing remote key before extending access. It preserves working keys and tries to fill missing backup slots. Remote disable failures remain in an error state and are queued for retry instead of being recorded as safely revoked.

## Node admission and health

A node is usable for new allocations only when all of these are true:

- status is active and the administrator/deployment marked it selectable;
- it is a standalone direct-Xray node, not the control-plane host;
- it has capacity and its circuit breaker is closed;
- its real HTTPS-over-VPN test succeeded within 15 minutes.

The five-minute health watcher tests a synthetic key, including external HTTPS egress. Where a paid key exists it checks that route too. An idle node uses a private canary credential. Failure removes the node from new allocations and raises an operator alert. Existing customers' keys remain in the database so recovery or migration can preserve them.

A fresh proof only shows that the path worked at test time from the control-plane host. It cannot prove a particular user's ISP, phone, client app, DNS resolver, or future route is working.

## One and multiple nodes

With one admitted node, a tariff can only receive one working route. The subscription URL makes profile updates easier, but cannot provide failover to a missing node.

With two or more admitted nodes and `max_keys >= 2`, activation attempts distinct nodes and publishes each successful key. A compatible client can then switch to another profile. This is profile redundancy, not seamless packet-level failover: established connections can stop and the client may require a manual or automatic reconnect. Nodes on one provider, ASN, region, or shared control plane still share failure risks.

To target high availability, use at least two independently operated nodes and providers/ASNs, then validate each route from real customer networks. A single control-plane host or shared DNS/IP can remain a common dependency.

## Blocking resistance and its limits

The primary route is VLESS/TCP with REALITY/Vision on TCP 443. REALITY makes the initial handshake resemble TLS to its configured public SNI. It does not conceal the node IP, prevent IP/ASN reputation blocks, make the route indistinguishable to every DPI system, or guarantee a resource will never be blocked.

A second profile can use ordinary TLS/WebSocket through the control-plane HTTPS endpoint and a relay to a VPN node. It is published only for paid UUIDs after a full probe verifies the tunnel's public egress. The health marker is valid for at most 12 minutes; missing or stale proof hides the fallback from newly generated profiles. The fallback shares the control-plane host, address, certificate, and provider, so it is not an independent ingress if those are blocked or unavailable. The configured WebSocket path and traffic volume may also be identifiable to the operator of that endpoint.

No code can guarantee that external services, providers, app stores, hosting companies, ISPs, or VPN-detection systems will not block a resource or IP. Resilience against ordinary route blocking requires independently hosted ingress IPs/domains and tested client profiles per route, along with current DNS/certificate operations. Do not treat SNI camouflage or a TLS certificate as a guarantee of invisibility.

## Operational release rule

Deploy from the main server using the repository's supported production updater:

```bash
cd /opt/private-line
bash update.sh --force-nodes
```

A successful deployment must include the fresh synthetic and paid-key E2E checks. After deployment, test an issued key from the target customer network and supported client. A server-side probe cannot substitute for that test.

