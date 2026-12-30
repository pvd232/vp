# Regional latency service

The VP CLI uses the standard library. Install the service dependencies only in a separate test environment. From the repository root, run

```sh
python -m pip install -r telemetry/requirements.txt
python -m unittest telemetry.test_service tests.test_telemetry
docker build -f telemetry/Dockerfile -t vp-latency .
```

The tests replace Firestore with an in-memory stand-in and never require cloud credentials.

## Deployment review

The proposed service is `vp-latency` in `us-central1`. The client URL is in `vp/telemetry.py`. Before rollout, confirm the endpoint, create a dedicated Firestore Native database named `vp-latency`, and grant its runtime identity read and write access only there. Keep the database private. Use a separate staging database for verification.

Clients carry no shared secret. Treat all observations as untrusted. Apply rate limits at the public edge, restrict Cloud Run ingress to the load balancer, disable direct public bypass and set the client URL to the protected HTTPS hostname before release. Set an instance ceiling and billing alerts. Limit request log retention and exclude identifying request metadata where possible. The default Cloud Run URL in this branch is a proposed destination, not a provisioned edge.

Each process allows 300 reads and 60 writes per minute, with six writes per route. These counters reset on restart. They protect storage only within one process. Anonymous clients can still submit fabricated measurements. Three accepted sessions can come from the same client. Shared data affects only a bounded preference, never the price, capacity advice or zone eligibility.

## Verification

1. POST JSON such as `{"region":"us-west4","ms":72}` to `/v1/us-east4` on staging. Check that only the route aggregate is stored. GET the same path and confirm the route appears after three observations.
2. Check rejection of unexpected fields, invalid regions and oversized requests. Verify throttling and that the underlying service cannot bypass the edge.
3. Confirm plans work with the endpoint unavailable and with `VP_TELEMETRY=0`. Direct local observations take priority.
4. After 30 days without a new observation, a route is omitted from responses and reset on its next write. Inactive aggregate fields may remain in Firestore. No per-session log is kept by the application.
