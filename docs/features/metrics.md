# Prometheus Metrics

Orb can expose aggregate generation counts, durations, and token usage for a
Prometheus-compatible monitoring system.

## Enable metrics

Set `ORB_METRICS_ENABLED=1` before starting Orb to expose `GET /metrics` in
Prometheus text format. Metrics are disabled by default; without the flag the
route does not exist. Restart Orb after changing the flag. For example:

```bash
ORB_METRICS_ENABLED=1 ./run_unix.sh
```

On Windows, set the variable as described for `ORB_HOST` in
[Network access](../getting-started.md#network-access).

## Exposed metrics

| Metric | Labels | Meaning |
|---|---|---|
| `orb_generations_total` | `role`, `outcome` | Logical completion calls; outcomes are `ok`, `error`, and `cancelled` |
| `orb_generation_duration_seconds` | `role` | Histogram of elapsed call time, including admission waits and internal retries, for all outcomes |
| `orb_tokens_total` | `role`, `direction` | Provider-reported input (`in`) and output (`out`) tokens |

Roles are explicitly attributed as `writer`, `director`, or `editor`. Coverage
includes conversation writing and continuation, Director calls and lorebook
selection, and Editor auditing, recast, and rewrite calls. HTTP chat and native
text-completion transports are included. Judge, CLI transports, document and
assistant generation, feedback, state updates, and other auxiliary calls are
excluded. Queue depth and browser presence are not collected.

## Collection and counting

Participating passes explicitly pass their role through the shared completion
wrapper to the HTTP client. The role stays local and is never sent to the
provider. Completion counts and durations are recorded at that boundary; token
counts come from usage in terminal completion events.

One call can make several HTTP attempts through internal retries; it contributes
one outcome and one duration. An Editor loop making several completions counts
each call. `ok` means a terminal model response arrived, even if validation, an
Editor, or a later swipe rejects it. Stops, skips, and interrupted consumers count as
`cancelled`; transport failures count as `error`.

Tokens include cached input when the provider reports it. Missing usage is not
estimated, so stopped or failed streams may contribute no tokens. Counts measure
reported processing volume, not billing. Durations measure individual calls,
not complete turn latency. All metrics reset when Orb restarts and are intended
for Orb's single-process server.

## Privacy

Only these aggregate metrics and the Prometheus client's associated histogram
and creation-time series are exposed. Labels never include prompts, character
names, conversation IDs, or model names. Default Python/process collectors are
not exposed.

## Access and scraping

The endpoint follows Orb's existing access controls. If **Settings → Password**
is set, `/metrics` requires a valid browser session cookie; unauthenticated
requests receive the same sign-in page and HTTP 401 as other routes. Without a
configured password, the endpoint follows Orb's normal open access and host
checks. Dedicated scraper authentication is deferred; HTTP Basic authentication
and API keys are not supported.

Example Prometheus configuration for a local Orb server without a configured
password:

```yaml
scrape_configs:
  - job_name: orb
    static_configs:
      - targets: ['127.0.0.1:8899']
```

