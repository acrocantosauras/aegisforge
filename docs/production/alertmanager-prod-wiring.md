# Alertmanager production wiring (draft, 2026-12-06)

Status: **config written; `amtool check-config` of `deploy/alerting/alertmanager.yml` PASSED on 2026-12-06** (prom/alertmanager:v0.28.1, placeholder webhook secret file: 1 route, 1 inhibit rule, 1 receiver). Real delivery to your chosen receiver is still unverified. The compose overlay merges with the dev compose (`docker compose ... config` lists the `alertmanager` service). The delivery pipeline itself (Prometheus rules, Alertmanager, webhook, firing and resolved) was verified on 2026-12-05 with the same routing; see `observability-guide.md` and `test_output/alert_drill/`.

What is provided: `deploy/alerting/alertmanager.yml` (routing, grouping, `APIDown` inhibit rule, webhook receiver reading its URL from a **secret file**), `deploy/alerting/docker-compose.alerting.yml` (pinned `prom/alertmanager:v0.28.1`, UI on 127.0.0.1:9093 only, persistent silences volume), `.gitignore` entry for `deploy/alerting/secrets/`.

What only you can provide: **the receiver**. Write its URL (Slack/Teams/PagerDuty Events/your webhook gateway) to `deploy/alerting/secrets/webhook_url`. For email or PagerDuty, replace `webhook_configs` using the commented examples in `observability/alertmanager.yml.example`.

Steps:
1. Validate: `docker run --rm -v "$PWD/deploy/alerting/alertmanager.yml:/a.yml:ro" -v "<file>:/run/secrets/webhook_url:ro" --entrypoint amtool prom/alertmanager:v0.28.1 check-config /a.yml`
2. Add to `observability/prometheus.yml` (top level): `alerting: {alertmanagers: [{static_configs: [{targets: ["alertmanager:9093"]}]}]}` (not applied automatically).
3. `docker compose -f docker-compose.yml -f deploy/alerting/docker-compose.alerting.yml --profile observability up -d`, reload Prometheus.
4. Prove it: confirm `GET :9090/api/v1/alertmanagers` shows it active, stop the API or post a test alert (`amtool alert add`), and check that **both the firing and the resolved** notification arrive at your destination.
5. `docker-compose.prod.yml` has no Prometheus today; production needs a Prometheus (or your hosted one) pointing at the same Alertmanager.
