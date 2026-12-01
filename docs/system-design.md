# System design notes

Why the system is shaped the way it is, what each choice costs, and where it breaks first. Each
section answers one of the design questions from the project brief: sync vs async, SQL vs NoSQL,
storage vs caching, read/write balancing, traffic changes, message queues, and a real cloud
deployment. Numbers are measured, not guessed. Where we found a flaw while writing this, the fix is
linked.

Load profile this has to handle: GST filing is monthly. GSTR-2B for a month shows up on the 14th
and GSTR-3B is due on the 20th, so a CA firm uploads and reconciles most of its clients in about a
week, then barely touches the app. So the design question is mostly about spikes, not steady load:
handle the 14th-20th spike, then scale back down and cost almost nothing.

## Request paths at a glance

| what the CA does | path | sync / async | typical time |
|---|---|---|---|
| log in, clients, mapping, review decisions | api -> Postgres | sync | ms |
| upload books / 2B | api -> parser child process -> Postgres + encrypted file | sync, CPU work off the GIL | 50k-row xlsx 4.8s, csv 1.1s, 2B json 1.2s |
| start a reconciliation | api -> Postgres (`runs`) -> Redis -> worker | **async**, 202 + poll | 2k invoices ~1-3s, 20k ~6s |
| results pages | api -> Postgres | sync, paged (max 500) | ms |
| vendor notes / Excel export | api -> Postgres -> build in process | sync | 20k-invoice run: notes 2.1s, export 8.2s (was 331s, #94) |
| retraining | trainer CronJob -> Postgres + MLflow | batch | off the request path |
| model update | worker poll thread -> MLflow, swap by reference | background | next job uses it, no restart |

## (a) Synchronous vs asynchronous

**Async where the work is long, CPU-bound, or has to survive a restart: reconciliation.** A run is
CPU-heavy (fuzzy candidates + XGBoost scoring), takes 1-8s, and in filing week many arrive at
once. The api saves a `runs` row, puts the run id on a Redis queue and answers 202. Workers pull
from the queue, and the UI polls `GET /runs/{id}` every 1.5s. That keeps the api's latency flat no
matter how many runs are queued, and the workers scale on their own (HPA 1-5).

**Sync where the CA needs the answer right away to decide what to do next: uploads.** "This 2B is
for a different GSTIN", "your register's columns don't match the mapping" or "row 812 has no
invoice number" are answers the CA has to act on there and then, so the upload is validated before
the request returns. Parsing is pure CPU and holds the GIL, though: in a thread it stalled every
other request, health checks included. So it runs in a separate process, and a busy pod now says
"busy, try again" (503 + `Retry-After`) instead of timing out on a good file (#102).

**Sync, but bounded, for exports and vendor notes.** These are built from the stored results each
time (same input, same output, and never stale after a review decision). They were fine for small
runs, but the export was quadratic, 331s for 20k invoices, so past ~8k invoices it was a guaranteed
504 behind the 120s proxy timeout. Write-only openpyxl made it linear (8.2s for 20k, #94). If runs
get another 10x bigger, the export should become a job like reconciliation (worker writes the file
to object storage, UI gets a link). At today's sizes that would only add moving parts.

**Polling, not WebSockets/SSE, for run status.** One poll is one primary-key lookup. 100 CAs
watching runs is ~67 req/s of the cheapest query we have. A push channel would hold a connection
per browser through the ingress and give us reconnect logic to maintain, to save a few ms.

**Background threads, not requests, for housekeeping:** the worker's poll loop (model hot-swap,
stuck-run reaper, lost-run requeue #96) and the api's hourly upload retention purge.

## (b) SQL vs NoSQL

**PostgreSQL for everything the business depends on.** The data is relational by nature: user ->
clients -> uploads -> invoices, runs -> match results -> review decisions, with foreign keys
between every level. We need:
- transactions: a run's results are written in one commit, or the run is marked failed. The run
  claim (`queued -> running`, #96) is a conditional UPDATE, which only works with atomic writes
- exact money: `NUMERIC(14,2)`, never floats
- ad-hoc queries the CA's work actually needs: results by run and category (indexed), latest upload
  per period and kind, decisions per result

The parts that are genuinely schemaless sit in JSON columns of the same database
(`column_mapping`, `summary`, `unreconciled`, `reason_codes`). That gives us document-store
flexibility without a second database to run, back up and keep consistent.

**NoSQL where it fits better:**
- **Redis (key-value)** as the job queue: in-memory, ephemeral, fast list push/pop. Nothing in Redis
  is the only copy of anything (see (f))
- **Elasticsearch (document store)** for logs: append-only, schema-light JSON lines, full-text
  search and aggregations for Kibana. Logs in Postgres would bloat the database we back up and
  compete with real queries
- **Prometheus (time-series)** for metrics

We didn't pick a document DB (MongoDB etc.) for the main data. Joins across invoices, results and
decisions, plus multi-row transactions, are exactly what document stores make hard, and our
volume (tens of thousands of rows per client per month) is nowhere near what a single Postgres
handles.

## (c) Persistent storage vs cache vs in-memory

| data | where | why |
|---|---|---|
| clients, invoices, runs, results, decisions | Postgres (PVC) | the record; must survive anything |
| uploaded files | encrypted (Vault Transit) on a PVC, deleted after `RETENTION_DAYS` (90) | audit trail; parsed rows are already in Postgres, so the files are only kept as originals |
| model artifacts and registry | MLflow (SQLite + artifacts on a PVC) | versioned, promotable, rollback-able |
| current model | **in-memory** per worker, swapped by reference | loading per job would add seconds; a reference swap is atomic, so a job in flight keeps its model |
| settings | in-memory (`lru_cache`) | read once at start |
| DB connections | in-memory pool per process (`pool_pre_ping`) | TCP + auth handshake per request would dominate small queries |
| parser child process | kept warm, one per api pod | otherwise every upload pays for a fresh Python start and a pandas import |
| job queue | Redis, no volume | transport only; Postgres is the record (#96) |

**What we deliberately don't cache (and why):**
- **Results, vendor notes, exports.** Results don't change after a run, but notes and exports
  depend on the latest review decisions, so a cache would need invalidation on every decision.
  Each is generated a handful of times per client per month, so the hit rate would be close to
  zero. Fixing the actual cost (#94) was worth more than hiding it.
- **Run status for polling.** It's one primary-key lookup. A Redis copy of the status would be a second
  source of truth that can disagree with Postgres.
- **The authenticated user.** JWT checks are stateless; `current_user` is one PK lookup. An
  in-process user cache would delay a disabled account taking effect.

When a cache would start to pay: a dashboard of all clients' last-run summaries for a large firm
(read on every page view, changes once per run). That is a good fit for a Redis cache keyed by
client, written by the worker when a run finishes.

## (d) Load balancing reads and writes

**Today (one node, demo scale):**
- **api:** stateless, 2-4 replicas behind a ClusterIP Service + ingress-nginx, round-robin. Any
  replica can serve any request because the JWT carries the identity and nothing lives in memory
  between requests
- **workers:** competing consumers on one Redis list. Each job goes to exactly one free worker, so
  the queue *is* the load balancer, and a slow job never blocks other workers
- **Postgres:** a single primary serves reads and writes. Connection budget: SQLAlchemy pool 5 +
  overflow 10 per process; 4 api pods (60) + 5 workers (~10 in practice) + trainer stays under
  Postgres's default `max_connections` of 100

**Read/write split when one primary isn't enough (master-slave):**
- primary takes every write: uploads (bulk insert of invoices), run results (one bulk commit per
  run), review decisions
- a streaming replica takes the heavy reads: result pages, export, vendor notes. They're the
  biggest reads, and they're for finished runs, so a second of replica lag doesn't matter
- reads that must see your own write stay on the primary: run status right after "run", the
  result you just decided on
- in code that's a second engine (`DATABASE_READ_URL`) and a `get_read_db` dependency on those
  three routes; nothing else changes
- PgBouncer (transaction pooling) in front once api replicas grow, so connections don't scale with
  pods

**Why not peer-to-peer / multi-master (Cassandra style)?** Those trade consistency for write
availability across regions. Our writes are money and audit decisions that need transactions and
read-after-write, our write volume is small, and the users are in one country. Master-slave with
automatic failover (e.g. RDS Multi-AZ, or Patroni on Kubernetes) fits better.

**Redis:** a single instance is fine for throughput (a few hundred jobs a day; LLEN/LPUSH are O(1)).
For availability it's Redis Sentinel (master + replica) or a managed Redis. Sharding isn't needed.

## (e) Traffic going up or down

**Going up (filing week):**
1. Upload spike: api pods scale 2 -> 4 on CPU 70%. Each pod parses one file at a time in a child
   process. When that's full, a request waits up to 60s for its turn, then gets 503 + `Retry-After`
   instead of a misleading "couldn't read this file" (#102)
2. Run spike: runs queue in Redis instead of failing. Workers scale 1 -> 5 on CPU 60%. On the test
   cluster the k6 spike took the HPA from 1 to 5. Compose with one worker: 211 runs of 2,000
   invoices, p95 run 3.05s, 0 failed
3. What CPU scaling can't see is runs that are still waiting: CPU only rises once a worker picks a
   job up. `reconcile_queue_depth` and `reconcile_queue_wait_seconds` (#100) now show the backlog
   on the dashboard. The next step is scaling workers on queue depth (KEDA's Redis list scaler, or
   prometheus-adapter plus an External metric), which reacts before CPU does
4. Rollouts during load: `maxUnavailable: 0`, readiness probes, and a `preStop` sleep so the
   ingress stops routing to a pod before it exits. k6 through a rollout: 0 failed of 4,131 UI
   requests (18 failed before the sleep)

**Going down (the rest of the month):**
- the HPA scales down after its default 5-minute stabilisation, to 1 worker and 2 api pods
- a worker being removed gets SIGTERM. rq finishes the job it's on (warm shutdown), and
  `terminationGracePeriodSeconds: 120` gives it time. A 20k-invoice run takes ~6s
- if a pod dies mid-job anyway: running runs older than 15 minutes are marked failed (`WorkerLost`),
  and queued runs Redis lost are sent again within ~3 minutes (#96)

**What breaks first, in order:**
1. one Postgres, no replica: every read and write goes through it ((d) above)
2. `ReadWriteOnce` upload volume: every api replica has to sit on one node. Workers no longer
   mount it (#98), so they spread freely; the api's fix is object storage ((g))
3. the upload size caps (50k rows, 20 MB) bound the per-request cost, so one huge client can't
   take a pod down

## (f) Message queue: whether, and which

**Whether:** yes, for reconciliation. Without a queue, a run would execute inside the api request:
one CA's 20k-invoice run would hold an api thread and its CPU for seconds, a spike of runs would
starve logins and page loads, and a deploy would kill runs in progress. The queue decouples
"accepted" from "done", absorbs bursts, and lets workers scale independently of the api.

**Which:**

| option | for | against | verdict |
|---|---|---|---|
| **Redis + RQ** | tiny, Python-native, one small pod, simple to run on a laptop cluster | no broker-side acks; Redis without persistence can drop jobs | **chosen**; job loss handled by the design below |
| Celery (Redis or RabbitMQ broker) | retries, scheduling, routing built in | heavier; its default prefork pool forks per worker process, the same pattern that deadlocked rq's forking worker once XGBoost and the poll thread were running | not worth it for one job type |
| RabbitMQ | durable queues, per-message acks, redelivery | another stateful service plus a management plane, on a RAM-starved demo laptop | right choice at larger scale on-prem |
| Kafka | replayable log, huge throughput, many consumers | built for event streams; we have hundreds of jobs a day with one consumer type | overkill |
| AWS SQS | managed, visibility-timeout redelivery, no servers | cloud-only | what we'd use on AWS ((g)) |

**How we get "never lose a run" from a queue that can lose jobs (#96):**
- Postgres is the record of what has to happen (`runs.status = queued`). Redis only carries it
- the rq job id *is* the run id, so "is this run still in Redis?" is one lookup
- every worker's poll loop re-sends queued runs whose job vanished (Redis restart) or never got
  there (Redis down when the CA clicked run; the api still answers 202)
- the consumer is idempotent: a job claims its run with `UPDATE ... WHERE status = 'queued'`, so a
  duplicate delivery does nothing

That is at-least-once delivery plus an idempotent consumer, so each run is reconciled exactly
once, while Redis stays an ephemeral, cheap pod with no persistence to tune.

## (g) Real-world cloud deployment

Region: **ap-south-1 (Mumbai)**. This is Indian taxpayers' financial data, and keeping it in India
is the safe default.

```mermaid
flowchart LR
    CA[CA's browser] --> CF[CloudFront + S3<br/>static React build]
    CA --> ALB[ALB ingress<br/>WAF, TLS]
    subgraph VPC["VPC, 2-3 AZs"]
        ALB --> API[api pods<br/>EKS, HPA]
        API --> RDS[(RDS PostgreSQL<br/>Multi-AZ primary)]
        RDS -.streaming.-> RR[(read replica)]
        API -.heavy reads.-> RR
        API --> Q[SQS or ElastiCache Redis]
        Q --> W[worker pods<br/>EKS spot nodes, scale on queue depth]
        W --> RDS
        W --> ML[MLflow<br/>RDS backend + S3 artifacts]
        TR[trainer CronJob] --> ML
        API --> S3[(S3 uploads<br/>SSE-KMS, lifecycle 90d)]
        V[Vault or Secrets Manager<br/>via External Secrets] -.-> API
        V -.-> W
    end
    API & W --> OBS[Prometheus/AMP + Grafana<br/>logs: OpenSearch or ELK]
```

What changes from the minikube setup, and why:

| minikube today | cloud | why |
|---|---|---|
| Postgres StatefulSet | RDS PostgreSQL Multi-AZ + read replica | managed backups, point-in-time restore, automatic failover; replica for (d) |
| uploads on a RWO PVC, Vault Transit | S3 with SSE-KMS (or keep Transit as envelope encryption), lifecycle rule for retention | any number of api pods on any node; no volume to size; retention becomes a bucket rule instead of a loop in every api pod |
| Redis StatefulSet | SQS (or ElastiCache Redis + Sentinel) | SQS redelivers after a visibility timeout, so lost jobs stop being our problem |
| HPA on CPU | KEDA on queue length for workers; HPA on CPU/RPS for the api | scale before the backlog builds; workers scale to zero-ish between filing weeks |
| one node | managed node groups across AZs; workers on spot instances | runs are retryable and idempotent (#96), so a reclaimed spot node only costs a requeue, and spot nodes cost much less |
| nginx serves the React build | S3 + CloudFront | static files from the edge; frontend pods go away |
| Vault dev mode | Vault HA (Raft, auto-unseal with KMS) or AWS Secrets Manager + External Secrets Operator | dev mode forgets everything on restart |
| ELK on the cluster | OpenSearch Service (or ELK on its own node group) | log storage shouldn't compete with the app for node RAM |

How the existing tools map onto it:
- **Docker:** unchanged. One multi-stage Dockerfile, images tagged with the git SHA, scanned by
  Trivy with an SBOM per image, pushed to Docker Hub (ECR in the cloud)
- **Jenkins:** unchanged pipeline (tests -> golden set -> model gate -> build -> Trivy -> push ->
  deploy -> smoke -> auto rollback). Add a staging namespace that every main build deploys to,
  and a manual approval before prod
- **Terraform (new) for cloud resources:** VPC, EKS, RDS, S3, SQS, IAM. Declarative state and plans
  are the right tool for creating infrastructure
- **Ansible for what runs on it:** cluster add-ons (Vault, monitoring, ELK) and the app deploy with
  `kubectl diff` deciding what changed. Same roles as today, pointed at a different kubeconfig
- **Kubernetes:** the same manifests via kustomize overlays (`base`, `vault`, plus `aws` for the
  S3/RDS/SQS settings), NetworkPolicies so only the api and workers can reach the database, and
  PodDisruptionBudgets so node upgrades keep at least one api pod up

## Flaws found while writing this

| issue | what was wrong | fix |
|---|---|---|
| #94 | Excel export quadratic: 331s for a 20k-invoice run, past the 120s proxy timeout | #95, write-only workbook: 8.2s |
| #96 | Redis restart or Redis down at "run" left runs queued for 2h; a job delivered twice wrote results twice | #97, requeue sweep + idempotent claim |
| #98 | worker mounted the RWO uploads volume (and could decrypt uploads) without using either, so it couldn't scale past one node | #99 |
| #100 | nothing showed the run backlog, so we couldn't tell whether CPU-based scaling kept up | #101, queue depth + queue wait metrics and a dashboard row |
| #102 | overlapping uploads: the timeout counted queue time, so good files failed as "unreadable", and a pool reset race gave 500s | #103, parser slot + 503 `Retry-After` |
