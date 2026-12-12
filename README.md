<div align="center">

# 🧾 GSTR-2B Reconciler

### Automated GST input-tax-credit reconciliation with a self-retraining match engine

Matches a client's purchase register against their **GSTR-2B** (the government's auto-generated ITC statement), explains every mismatch, drafts follow-up notes for vendors, and learns from the accountant's review decisions.

<br/>

[![CI](https://github.com/Paradox-73/GSTR-2B-Reconciler/actions/workflows/ci.yml/badge.svg)](https://github.com/Paradox-73/GSTR-2B-Reconciler/actions/workflows/ci.yml)
![Python](https://img.shields.io/badge/Python-3.12-3776AB?logo=python&logoColor=white)
![FastAPI](https://img.shields.io/badge/FastAPI-009688?logo=fastapi&logoColor=white)
![React](https://img.shields.io/badge/React-18-61DAFB?logo=react&logoColor=black)
![Docker](https://img.shields.io/badge/Docker-Compose-2496ED?logo=docker&logoColor=white)
![Kubernetes](https://img.shields.io/badge/Kubernetes-HPA-326CE5?logo=kubernetes&logoColor=white)

![Jenkins](https://img.shields.io/badge/Jenkins-Declarative-D24939?logo=jenkins&logoColor=white)
![Ansible](https://img.shields.io/badge/Ansible-7_roles-EE0000?logo=ansible&logoColor=white)
![Vault](https://img.shields.io/badge/Vault-KV_%7C_Transit-FFEC6E?logo=vault&logoColor=black)
![MLflow](https://img.shields.io/badge/MLflow-Registry_%2B_Gate-0194E2?logo=mlflow&logoColor=white)
![ELK](https://img.shields.io/badge/ELK-Filebeat→Kibana-005571?logo=elasticstack&logoColor=white)
![Trivy](https://img.shields.io/badge/Trivy-CVE_gate-1904DA?logo=aqua&logoColor=white)

*CSE 816 — Software Production Engineering · Capstone 2026-27*

</div>

---

## Table of contents

- [What it does](#what-it-does)
- [Architecture](#architecture)
- [CI/CD pipeline](#cicd-pipeline)
- [Repository layout](#repository-layout)
- [Quick start (local stack)](#quick-start-local-stack)
- [Running the tests](#running-the-tests)
- [Full infrastructure (Kubernetes, Jenkins, Ansible)](#full-infrastructure-kubernetes-jenkins-ansible)
- [How we work](#how-we-work)
- [Documentation](#documentation)

---

## What it does

Every month an Indian business registered for GST matches its purchase register against GSTR-2B, the statement the government builds from its suppliers' filings. Input tax credit can only be claimed for invoices that appear in GSTR-2B, so **every missing or mismatched invoice is money at stake**. Small CA firms still do this by hand in Excel, one client at a time.

The app takes a client's GSTR-2B JSON and purchase register (`.xlsx`/`.csv`), then:

1. **Matches** invoices and sorts each into a category — *matched, probable match, needs review, mismatch, missing in 2B, missing in books, ITC not available* — with reason codes.
2. **Explains** every mismatch (typo in the invoice number, a wrong GSTIN character, rounding, a shifted date).
3. **Drafts** a follow-up note for each supplier.
4. **Learns**: the accountant's accept/reject clicks become training labels; a nightly job retrains an XGBoost model and promotes it **only if it clears a quality gate**.

Exact matching handles the clean pairs; the model scores the leftovers. Real client data is confidential, so `datagen/` generates paired datasets with planted errors and known answers — a fixed-seed run is the **golden set** the pipeline tests against on every commit.

---

## Architecture

```mermaid
flowchart LR
    subgraph CICD[CI/CD]
        GH[GitHub] -- webhook --> J[Jenkins]
        J -- images tagged :git-sha --> DH[Docker Hub]
    end
    subgraph MK[minikube]
        subgraph APP[namespace: gstr2b]
            ING[Ingress] --> FE[frontend: React + Nginx]
            ING -- /api --> API[api: FastAPI · HPA 2-4]
            API --> RD[(Redis queue)]
            RD --> W[worker: matcher · HPA 1-5]
            API --> PG[(PostgreSQL)]
            W --> PG
            W -- polls every 60s --> MLF[MLflow registry]
            TR[trainer CronJob] --> MLF
        end
        V[Vault: KV · Transit · K8s auth]
        subgraph OBS[observability]
            FB[Filebeat] --> LS[Logstash] --> ES[(Elasticsearch)] --> KB[Kibana]
            PR[Prometheus] --> GF[Grafana]
        end
    end
    J -- Ansible deploy --> APP
    DH -- image pull --> APP
    V -. secrets + upload encryption .-> APP
    APP -. JSON logs .-> FB
    PR -. scrapes /metrics .-> APP
```

| Service | Why it is a separate process |
|---|---|
| **api** | Thin and fast: auth, uploads, run status, results. Parsing runs in a child process so a large `.xlsx` can't block health checks. |
| **worker** | The heavy part (matching + model scoring). It is what needs to scale, so it has its own HPA. |
| **trainer** | Runs on a schedule, never touches live traffic. |
| **frontend** | Static React build served by Nginx, which also proxies `/api`. |

`api`, `worker` and `trainer` are three targets of one `Dockerfile` (they share all their Python code); each is still built, scanned, pushed and rolled out on its own.

---

## CI/CD pipeline

A push to `main` fires the Jenkins job through the GitHub webhook (*GitHub hook trigger for GITScm polling*). **Tests run before the image is ever pushed**, so a failing test never reaches Docker Hub or the cluster.

```mermaid
flowchart LR
    A[Checkout] --> B[Lint + unit tests]
    B --> C[Golden-set test]
    C --> D[Model quality gate]
    D --> E[Build 4 images]
    E --> F[Trivy scan + SBOM]
    F --> G[Push to Docker Hub]
    G --> H[Ansible deploy]
    H --> I[Smoke test]
    I -- fail --> R[Auto rollback]
```

| Stage | Tool | Fails the build when |
|---|---|---|
| Lint + unit tests | ruff, pytest, Vitest | any test fails |
| Golden-set test | pytest + datagen | any category count differs from the known answer |
| Model quality gate | trainer eval | precision < 0.98 or recall < 0.95 on the model's pairs |
| Build | Docker buildx | build error |
| Scan | Trivy + CycloneDX SBOM | a fixable CRITICAL CVE in any image |
| Push | Docker Hub | push error (token read from Vault, not stored in Jenkins) |
| Deploy | Ansible `app_deploy` | migrations Job fails or a rollout isn't healthy in time |
| Smoke test | `scripts/smoke_test.py` | login, upload or a 20-invoice reconciliation fails or is wrong |
| Rollback | `kubectl rollout undo` | only after a failed smoke test, only on deployments this build changed |

The same tests also run on every pull request in GitHub Actions, alongside `kubectl kustomize`, `ansible-playbook --syntax-check` and `docker compose config` on the infra files.

---

## Repository layout

| Folder | What's in it |
|---|---|
| `matcher/` | GSTIN checks, normalisers, parsers, matching engine |
| `datagen/` | synthetic data generator (real client data is confidential) |
| `api/` | FastAPI service |
| `trainer/` | retraining from review decisions, quality gate, MLflow publishing |
| `frontend/` | React + Vite UI, served by Nginx |
| `config/` | tolerances, thresholds, model quality gate |
| `tests/` | unit tests, the golden set, and k6 load tests under `tests/load/` |
| `docs/` | design notes, report, runtime contract (ports, env vars, images) |
| `deploy/` | Docker Compose, Kubernetes (kustomize), Ansible, Jenkins-as-code, ELK, monitoring |
| `scripts/` | smoke test |

---

## Quick start (local stack)

```bash
cp deploy/.env.example deploy/.env      # put random values in it
docker compose -f deploy/docker-compose.yml up -d --build
```

| What | Where |
|---|---|
| **App** (login = `ADMIN_EMAIL` / `ADMIN_PASSWORD` from `deploy/.env`) | http://localhost:8080 (`FRONTEND_PORT` changes it) |
| API | http://localhost:8000/api/v1 · health at `/healthz`, `/readyz` |
| MLflow (model registry) | http://localhost:5000 |
| Vault (dev mode) | http://localhost:8200 |

Generate test files to upload:

```bash
python -m datagen --seed 1 --invoices 200 --out somedir --xlsx
# then upload gstr2b.json and books.xlsx for period 2025-04
```

Useful extras:

```bash
# end-to-end check against a running stack
SMOKE_EMAIL=... SMOKE_PASSWORD=... python scripts/smoke_test.py --base-url http://127.0.0.1:8080

# retrain from review decisions now (nightly it skips under 50 new decisions)
docker compose -f deploy/docker-compose.yml run trainer --force

# logs + Kibana dashboards (needs ~3 GB more RAM); Kibana on http://localhost:5601
docker compose -f deploy/docker-compose.yml -f deploy/docker-compose.elk.yml up -d
```

---

## Running the tests

```bash
python -m venv .venv && source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -r requirements-dev.txt
ruff check .
pytest
```

---

## Full infrastructure (Kubernetes, Jenkins, Ansible)

One `ansible-playbook deploy/ansible/site.yml` brings a fresh Ubuntu 24.04 machine from bare to running: roles `common`, `docker`, `k8s_cluster` (minikube), `vault`, `elk`, `monitoring`, `app_deploy`. Every role is idempotent — a second run reports `changed=0`.

- **Kubernetes:** `deploy/k8s/` (kustomize base) + `deploy/k8s-vault/` (Vault overlay). Rolling updates with `maxUnavailable: 0`, readiness probes, `preStop` drain, HPA on api and worker (frontend runs a fixed 2 replicas).
- **Jenkins-as-code:** `deploy/jenkins/` — image + Configuration-as-Code, so one `docker compose up` gives a working Jenkins with the job and credentials already set.
- **Load tests:** `tests/load/` (k6) — zero-downtime rollout and HPA spike.

Full walkthrough: [`docs/demo.md`](docs/demo.md). Design rationale: [`DESIGN.md`](DESIGN.md).

---

## How we work

See [`CONTRIBUTING.md`](CONTRIBUTING.md). Short version: every change starts as an issue, goes on a branch, and lands through a reviewed pull request. `main` is protected — nothing merges without a green CI run and a review.

---

## Documentation

| Document | What it covers |
|---|---|
| [`DESIGN.md`](DESIGN.md) | Full system design and the reasoning behind each choice |
| [`docs/report.md`](docs/report.md) | Final project report (architecture, pipeline, results, challenges) |
| [`docs/demo.md`](docs/demo.md) | Step-by-step demo / deployment guide |
| [`docs/gstr2b-schema.md`](docs/gstr2b-schema.md) | GSTR-2B domain and schema notes |
| [`docs/runtime-contract.md`](docs/runtime-contract.md) | Ports, env vars, image names |
| [`docs/contribution-statement.md`](docs/contribution-statement.md) | Signed individual-contribution statement |
</content>
