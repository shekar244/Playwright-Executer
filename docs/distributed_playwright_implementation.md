# Implementation Plan: Distributed Pytest-Playwright (Microsoft Edge) on OpenShift (SQL-Backed)
> **Superseded in part.** Sections 1-3 are the original, pre-feature specification, kept for background. Where they differ from the section **Test code delivery and Allure reports** below, that section wins: the coordinator is several modules (`artifacts.py`, `tar_limits.py`, ...) rather than one `coordinator.py`, it also stores code snapshots and Allure results, runners run a chunk from a delivered snapshot, and the manifests in `opns/` (OpenShift) and `k8s/` (Kubernetes) are authoritative, not the YAML embedded here.
>
> **Terminology: runners, not workers.** The pods that lease and execute chunks are **runners**; earlier revisions of this plan, the code and the database called them *workers*. Everything now uses the new name: the `src/runner/` folder and `Dockerfile.grid-runner`, the API (`/api/runner/lease`, `/api/runners/{id}/heartbeat`, `/api/runners/{id}/exit`; JSON fields `runner_id`, `assigned_runner`), the `runners` table, the `RUNNER_ID` / `RUNNER_STALE_SECONDS` / `RUNNER_POD_SELECTOR` environment variables, the `app=playwright-runner` pod label and the `playwright-runner-<browser>` images. An existing coordinator database is renamed in place the first time the new coordinator starts (rows are kept); this is one-way, so redeploy the coordinator, the runner images and Amplify together. pytest-xdist's own "workers" are a different thing and keep their name.
## 1. Architecture Overview

This project implements a multi-tier, distributed test automation execution framework running on **Red Hat OpenShift**, utilizing a **standard SQL database (PostgreSQL)** for both atomic test chunk queuing and durable test result storage.

### Core Architectural Tiers:

1. **Test Seeder (CI/CD or Local Trigger):** Discovers all `pytest` test cases, chunks them into batches of **3 tests**, and pushes them to the Central Coordination API.
2. **Central Coordination Tier (`coordinator`):** Lightweight Python FastAPI deployment backed by **PostgreSQL**. Uses atomic `FOR UPDATE SKIP LOCKED` SQL transactions to safely lease chunks to concurrent runners without race conditions, and persists execution telemetry.
3. **Ephemeral Runner Tier (`runner`):** Heavyweight container pods pre-baked with **Microsoft Edge (`microsoft-edge-stable`)**, `pytest`, and `playwright`. Each runner pod leases 3 tests, executes them in parallel across 3 headless Edge instances, posts results back to the coordinator, and terminates gracefully once the queue is empty.
4. **Autoscaling (KEDA / OpenShift Jobs):** Dynamically scales runner pods based on pending rows in the SQL `test_queue` table.

---

## 2. Directory Structure

Scaffold the repository with the following exact layout:

```text
distributed-playwright-openshift/
├── Dockerfile.coordinator
├── Dockerfile.grid-runner
├── coordinator-requirements.txt
├── runner-requirements.txt
├── src/coordinator/
│   └── coordinator.py
├── src/runner/
│   ├── runner_client.py
│   ├── chunk_runner.py
│   └── pytest_args.py
├── tests/
│   ├── coordinator/
│   ├── runner/
│   └── sample/
├── scripts/
│   └── seed_tests.py
├── tests/
│   └── test_sample.py
└── opns/
    ├── grid-01-postgres.yaml
    ├── grid-02-coordinator.yaml
    ├── grid-03-runner-job.yaml
    └── grid-04-keda-scaledjob.yaml
```

---

## 3. Step-by-Step Implementation Specifications

### Step 1: Central Coordination Tier (`src/coordinator/`)

#### `coordinator-requirements.txt`

```text
fastapi==0.115.6
uvicorn==0.32.1
sqlalchemy==2.0.36
psycopg2-binary==2.9.10
pydantic==2.10.2
```

#### `Dockerfile.coordinator`

Use a lightweight slim image since the coordinator does not require browser binaries.

```dockerfile
FROM python:3.12-slim

WORKDIR /app
COPY coordinator-requirements.txt .
RUN pip install --no-cache-dir -r coordinator-requirements.txt

COPY src/coordinator/ /app/src/coordinator/
ENV PYTHONPATH=/app/src

# OpenShift Restricted SCC compliance (non-root user)
RUN useradd -u 1001 -ms /bin/bash appuser && chown -R appuser:appuser /app
USER 1001

EXPOSE 8000
CMD ["uvicorn", "coordinator.coordinator:app", "--host", "0.0.0.0", "--port", "8000"]
```

#### `src/coordinator/coordinator.py`

Implements SQLAlchemy models and atomic row-level locking (`SELECT ... FOR UPDATE SKIP LOCKED`) so concurrent runner pods never collide when leasing chunks.

```python
from fastapi import FastAPI, HTTPException, Depends
from pydantic import BaseModel
from typing import List, Dict, Any, Optional
from datetime import datetime, timezone
from sqlalchemy import create_engine, Column, String, JSON, DateTime, text
from sqlalchemy.orm import declarative_base, sessionmaker, Session
import os

DATABASE_URL = os.getenv(
    "DATABASE_URL",
    "postgresql://testuser:testpassword@postgres-service:5432/testdb"
)

engine = create_engine(DATABASE_URL, pool_pre_ping=True)
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
Base = declarative_base()

# --- Database Models ---
class TestChunkRecord(Base):
    __tablename__ = "test_queue"

    chunk_id = Column(String, primary_key=True, index=True)
    status = Column(String, default="pending", index=True)  # pending, running, completed
    tests = Column(JSON, nullable=False)
    assigned_runner = Column(String, nullable=True)
    results = Column(JSON, nullable=True)
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))
    updated_at = Column(
        DateTime,
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc)
    )

# Auto-create tables on startup
Base.metadata.create_all(bind=engine)

app = FastAPI(title="Central Test Coordination Pod (SQL-Backed)")

def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()

# --- Pydantic Schemas ---
class TestChunk(BaseModel):
    chunk_id: str
    tests: List[str]

class TestResultSubmission(BaseModel):
    chunk_id: str
    runner_id: str
    results: List[Dict[str, Any]]

# --- Endpoints ---
@app.get("/health")
def health_check():
    return {"status": "healthy"}

@app.post("/api/queue/push")
def push_tests(chunk: TestChunk, db: Session = Depends(get_db)):
    record = TestChunkRecord(
        chunk_id=chunk.chunk_id,
        status="pending",
        tests=chunk.tests
    )
    db.add(record)
    db.commit()
    return {"status": "queued", "chunk_id": chunk.chunk_id}

@app.get("/api/runner/lease")
def lease_chunk(runner_id: str, db: Session = Depends(get_db)):
    # Atomic row-level lock skipping rows already locked by other runners
    query = text("""
        UPDATE test_queue
        SET status = 'running',
            assigned_runner = :runner_id,
            updated_at = NOW()
        WHERE chunk_id = (
            SELECT chunk_id
            FROM test_queue
            WHERE status = 'pending'
            ORDER BY created_at ASC
            LIMIT 1
            FOR UPDATE SKIP LOCKED
        )
        RETURNING chunk_id, tests;
    """)
    row = db.execute(query, {"runner_id": runner_id}).fetchone()
    db.commit()

    if not row:
        raise HTTPException(status_code=404, detail="No tests available in queue")

    return {"chunk_id": row.chunk_id, "tests": row.tests}

@app.post("/api/results/submit")
def submit_results(payload: TestResultSubmission, db: Session = Depends(get_db)):
    record = db.query(TestChunkRecord).filter(
        TestChunkRecord.chunk_id == payload.chunk_id
    ).first()

    if not record:
        raise HTTPException(status_code=404, detail="Chunk ID not found")

    record.status = "completed"
    record.assigned_runner = payload.runner_id
    record.results = payload.results
    db.commit()

    return {"status": "recorded", "chunk_id": payload.chunk_id}

@app.get("/api/results/summary")
def get_summary(db: Session = Depends(get_db)):
    pending = db.query(TestChunkRecord).filter(TestChunkRecord.status == "pending").count()
    running = db.query(TestChunkRecord).filter(TestChunkRecord.status == "running").count()
    completed_records = db.query(TestChunkRecord).filter(TestChunkRecord.status == "completed").all()

    details = {
        rec.chunk_id: {
            "runner_id": rec.assigned_runner,
            "results": rec.results
        }
        for rec in completed_records
    }

    return {
        "pending_chunks": pending,
        "running_chunks": running,
        "completed_chunks": len(completed_records),
        "details": details
    }
```

---

### Step 2: Ephemeral Runner Tier (`src/runner/`)

#### `runner-requirements.txt`

```text
pytest==8.3.4
pytest-xdist==3.6.1
playwright==1.49.0
requests==2.32.3
allure-pytest==2.16.2
python-dotenv==1.2.4
pytest-playwright==0.10.0
pytest-html==4.2.0
pymysql==1.2.4
pyyaml==6.0.4
anthropic==2.12.0
openai==3.57.0
trcli==1.16.0
allure-combine==1.0.11
python-dateutil==4.0.0
faker==40.63.0
```

The runner image is the test setup, ready before any pod starts: the browser, Python 3.12 and every package the test repos import are baked in, and nothing is installed when a chunk runs. A repo's own `requirements.txt` is **not** read on the pods; when a test repo needs another package, add it (pinned) to `runner-requirements.txt` and rebuild and push the runner images.

#### `Dockerfile.grid-runner`

Installs **Microsoft Edge (`microsoft-edge-stable`)** only, configures `dumb-init` to prevent zombie browser processes, and sets non-root permissions for OpenShift SCC compatibility.

```dockerfile
FROM ubuntu:22.04

ENV DEBIAN_FRONTEND=noninteractive

# Install Python 3.12, curl, gnupg, dumb-init, and base browser dependencies
RUN apt-get update && apt-get install -y --no-install-recommends \
    software-properties-common \
    curl \
    gnupg \
    ca-certificates \
    dumb-init \
    && add-apt-repository ppa:deadsnakes/ppa \
    && apt-get update && apt-get install -y --no-install-recommends \
    python3.12 \
    python3.12-venv \
    python3-pip \
    && rm -rf /var/lib/apt/lists/*

# Set Python 3.12 as default
RUN update-alternatives --install /usr/bin/python python /usr/bin/python3.12 1 && \
    update-alternatives --install /usr/bin/python3 python3 /usr/bin/python3.12 1

# Install official Microsoft Edge stable binary
RUN curl -sSL https://packages.microsoft.com/keys/microsoft.asc | gpg --dearmor > /usr/share/keyrings/microsoft-archive-keyring.gpg \
    && echo "deb [arch=amd64 signed-by=/usr/share/keyrings/microsoft-archive-keyring.gpg] https://packages.microsoft.com/repos/edge stable main" > /etc/apt/sources.list.d/microsoft-edge.list \
    && apt-get update && apt-get install -y --no-install-recommends \
    microsoft-edge-stable \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY runner-requirements.txt .
RUN python -m pip install --no-cache-dir --upgrade pip && \
    python -m pip install --no-cache-dir -r runner-requirements.txt

# Install Playwright OS system dependencies without downloading extra browsers
RUN playwright install-deps chromium

# Copy runner scripts and test suite
COPY src/runner/ /app/src/runner/
COPY src/gridtest/ /app/src/gridtest/
COPY pytest.ini .
COPY tests/sample/ /app/tests/sample/
ENV PYTHONPATH=/app/src

# OpenShift Restricted SCC compliance (non-root user)
RUN useradd -u 1001 -ms /bin/bash testrunner && \
    chown -R testrunner:testrunner /app
USER 1001

ENV HOME=/home/testrunner
ENTRYPOINT ["dumb-init", "--"]
CMD ["python", "-m", "runner.runner_client"]
```

#### `tests/runner/conftest.py`

Configures Playwright to launch the installed Microsoft Edge binary with shared memory flags safe for OpenShift containers.

```python
import pytest
from playwright.sync_api import sync_playwright

@pytest.fixture(scope="function")
def page():
    with sync_playwright() as p:
        browser = p.chromium.launch(
            channel="msedge",
            headless=True,
            args=[
                "--no-sandbox",
                "--disable-dev-shm-usage",
                "--disable-gpu"
            ]
        )
        context = browser.new_context(viewport={"width": 1920, "height": 1080})
        page = context.new_page()
        yield page
        context.close()
        browser.close()
```

#### `src/runner/runner_client.py`

Leases chunks of 3 tests and executes them **in parallel** inside the pod using `pytest -n 3` (`pytest-xdist`), spinning up 3 concurrent Edge browser instances per pod.

```python
import os
import subprocess
import requests
import socket
import time

COORDINATOR_URL = os.getenv("COORDINATOR_URL", "http://central-coordinator-svc:8000")
RUNNER_ID = socket.gethostname()

def run_assigned_tests(tests: list[str]) -> list[dict]:
    # Execute up to 3 tests concurrently in separate Edge browser instances via pytest-xdist
    runner_count = min(len(tests), 3)
    test_args = ["pytest", "-v", f"-n={runner_count}"] + tests
    
    start_time = time.time()
    result = subprocess.run(test_args, capture_output=True, text=True)
    duration = round(time.time() - start_time, 2)
    
    return [{
        "tests": tests,
        "success": result.returncode == 0,
        "duration_seconds": duration,
        "stdout": result.stdout,
        "stderr": result.stderr
    }]

def poll_and_execute():
    print(f"[{RUNNER_ID}] Runner initialized. Polling {COORDINATOR_URL}...")
    while True:
        try:
            resp = requests.get(
                f"{COORDINATOR_URL}/api/runner/lease",
                params={"runner_id": RUNNER_ID},
                timeout=10
            )
            if resp.status_code == 404:
                print(f"[{RUNNER_ID}] Queue empty. Terminating runner pod cleanly.")
                break
            
            resp.raise_for_status()
            data = resp.json()
            chunk_id = data["chunk_id"]
            tests = data["tests"]
            
            print(f"[{RUNNER_ID}] Leased {chunk_id}: {tests}")
            results = run_assigned_tests(tests)
            
            requests.post(
                f"{COORDINATOR_URL}/api/results/submit",
                json={
                    "chunk_id": chunk_id,
                    "runner_id": RUNNER_ID,
                    "results": results
                },
                timeout=10
            )
            print(f"[{RUNNER_ID}] Submitted results for {chunk_id}.")
            
        except requests.exceptions.ConnectionError:
            print(f"[{RUNNER_ID}] Coordinator unreachable. Retrying in 3s...")
            time.sleep(3)
        except Exception as e:
            print(f"[{RUNNER_ID}] Unexpected error: {e}")
            break

if __name__ == "__main__":
    poll_and_execute()
```

---

### Step 3: Test Discovery & Queue Seeder (`scripts/seed_tests.py`)

```python
import os
import uuid
import requests
import pytest
from typing import List

COORDINATOR_URL = os.getenv("COORDINATOR_URL", "http://localhost:8000")

class TestItemExtractor:
    def __init__(self):
        self.tests: List[str] = []

    def pytest_collection_modifyitems(self, items):
        for item in items:
            self.tests.append(item.nodeid)

def discover_pytest_tests(test_dir: str = "tests") -> List[str]:
    extractor = TestItemExtractor()
    pytest.main(["--collect-only", "-q", test_dir], plugins=[extractor])
    return extractor.tests

def chunk_list(lst: List[str], chunk_size: int = 3) -> List[List[str]]:
    return [lst[i:i + chunk_size] for i in range(0, len(lst), chunk_size)]

def seed_queue(chunks: List[List[str]]):
    endpoint = f"{COORDINATOR_URL}/api/queue/push"
    for chunk in chunks:
        chunk_id = f"chunk-{uuid.uuid4().hex[:8]}"
        payload = {"chunk_id": chunk_id, "tests": chunk}
        resp = requests.post(endpoint, json=payload, timeout=5)
        resp.raise_for_status()
        print(f"Queued {chunk_id} -> {chunk}")

if __name__ == "__main__":
    tests = discover_pytest_tests()
    print(f"Discovered {len(tests)} tests.")
    chunks = chunk_list(tests, chunk_size=3)
    seed_queue(chunks)
    print(f"Successfully seeded {len(chunks)} chunks into coordinator.")
```

---

### Step 4: Sample Test Suite (`tests/test_sample.py`)

```python
def test_example_title(page):
    page.goto("https://example.com")
    assert "Example Domain" in page.title()

def test_example_heading(page):
    page.goto("https://example.com")
    heading = page.locator("h1").inner_text()
    assert heading == "Example Domain"

def test_example_link(page):
    page.goto("https://example.com")
    link = page.locator("a")
    assert link.is_visible()
```

---

### Step 5: OpenShift Deployment Manifests (`opns/`)

#### `opns/grid-01-postgres.yaml`

*(Note: If connecting to an existing external enterprise database, skip this file and pass your existing connection string into `DATABASE_URL` in `grid-02-coordinator.yaml`.)*

```yaml
apiVersion: apps/v1
kind: Deployment
metadata:
  name: postgres-db
spec:
  replicas: 1
  selector:
    matchLabels:
      app: postgres-db
  template:
    metadata:
      labels:
        app: postgres-db
    spec:
      containers:
      - name: postgres
        image: postgres:16-alpine
        ports:
        - containerPort: 5432
        env:
        - name: POSTGRES_USER
          value: "testuser"
        - name: POSTGRES_PASSWORD
          value: "testpassword"
        - name: POSTGRES_DB
          value: "testdb"
        - name: PGDATA
          value: "/var/lib/postgresql/data/pgdata"
        volumeMounts:
        - name: pg-storage
          mountPath: /var/lib/postgresql/data
      volumes:
      - name: pg-storage
        emptyDir: {}
---
apiVersion: v1
kind: Service
metadata:
  name: postgres-service
spec:
  ports:
  - port: 5432
    targetPort: 5432
  selector:
    app: postgres-db
```

#### `opns/grid-02-coordinator.yaml`

```yaml
apiVersion: apps/v1
kind: Deployment
metadata:
  name: central-coordinator
spec:
  replicas: 1
  selector:
    matchLabels:
      app: central-coordinator
  template:
    metadata:
      labels:
        app: central-coordinator
    spec:
      containers:
      - name: coordinator
        image: <ARTIFACTORY_REGISTRY>/playwright-coordinator:latest
        ports:
        - containerPort: 8000
        env:
        - name: DATABASE_URL
          value: "postgresql://testuser:testpassword@postgres-service:5432/testdb"
---
apiVersion: v1
kind: Service
metadata:
  name: central-coordinator-svc
spec:
  ports:
  - port: 8000
    targetPort: 8000
  selector:
    app: central-coordinator
```

#### `opns/grid-03-runner-job.yaml` (Manual Batch Trigger)

Includes `/dev/shm` memory mount required for 3 parallel Microsoft Edge instances.

```yaml
apiVersion: batch/v1
kind: Job
metadata:
  name: playwright-edge-runners
spec:
  parallelism: 4
  completions: 4
  ttlSecondsAfterFinished: 300
  template:
    spec:
      restartPolicy: Never
      containers:
      - name: edge-runner
        image: <ARTIFACTORY_REGISTRY>/playwright-edge-runner:latest
        env:
        - name: COORDINATOR_URL
          value: "http://central-coordinator-svc:8000"
        resources:
          requests:
            cpu: "1500m"
            memory: "3Gi"
          limits:
            cpu: "3000m"
            memory: "6Gi"
        volumeMounts:
        - mountPath: /dev/shm
          name: dshm
      volumes:
      - name: dshm
        emptyDir:
          medium: Memory
          sizeLimit: 2Gi
```

#### `opns/grid-04-keda-scaledjob.yaml` (Optional: Event-Driven Auto-Scaling via OpenShift Custom Metrics Autoscaler)

Automatically queries the PostgreSQL `test_queue` table for pending chunks and spins up 1 runner pod per pending chunk (up to `maxReplicaCount`), scaling down to 0 when idle.

```yaml
apiVersion: keda.sh/v1alpha1
kind: ScaledJob
metadata:
  name: playwright-edge-autoscaler
spec:
  jobTargetRef:
    parallelism: 1
    completions: 1
    template:
      spec:
        restartPolicy: Never
        containers:
        - name: edge-runner
          image: <ARTIFACTORY_REGISTRY>/playwright-edge-runner:latest
          env:
          - name: COORDINATOR_URL
            value: "http://central-coordinator-svc:8000"
          resources:
            requests:
              cpu: "1500m"
              memory: "3Gi"
            limits:
              cpu: "3000m"
              memory: "6Gi"
          volumeMounts:
          - mountPath: /dev/shm
            name: dshm
        volumes:
        - name: dshm
          emptyDir:
            medium: Memory
            sizeLimit: 2Gi
  pollingInterval: 10
  successfulJobsHistoryLimit: 5
  failedJobsHistoryLimit: 5
  maxReplicaCount: 20
  triggers:
  - type: postgresql
    metadata:
      connection: "postgresql://testuser:testpassword@postgres-service:5432/testdb?sslmode=disable"
      query: "SELECT COUNT(*) FROM test_queue WHERE status = 'pending';"
      targetQueryValue: "1"
```

---

## Test code delivery and Allure reports

A run can carry the code it tests and yields one Allure 3 report. The coordinator logic lives under `src/coordinator/`; `coordinator.py` wraps the artifact, tar, report and environment modules as API endpoints.

**Flow**

1. The client (Amplify) makes an immutable snapshot of a repo at a commit available, then creates the run with `repo` + `sha` (`POST /api/runs`, both or neither, else 422; the response echoes `repo` and `sha`, null when absent). Before packaging, the client checks that `GET /api/config` lists `code-delivery` under `features` (other capabilities include `allure-reports` and `allure-history`), so an older coordinator is detected instead of silently ignoring `repo`/`sha`. Delivery is either a directory `<GRID_CODE_ROOT>/<repo>/<sha>/` on a shared read-only volume, or a gzip tarball (git archive layout) uploaded with `PUT /api/code/{repo}/{sha}`. A separate per-user `<workspace>/grid_test_data` folder is never mixed into the repository archive: when it contains files, Amplify makes a bounded run-specific tar.gz, uploads it with `PUT /api/test-data/{reference}`, and adds the opaque reference to the run. The coordinator advertises `test-data-delivery`; an older coordinator is refused before data is packaged.
   The Grid test picker uses the server-resolved active repository when no repository path is loaded in the page; a run started from that tree snapshots the same repository. Wait for the picker to finish loading, and reload it if the active repository changes. With no loaded tree or active repository, manually entered tests still run from the runner image.
2. `GET /api/runner/lease` returns `repo` and `sha` (null when the run has none), plus `has_test_data`. When true, the runner downloads `/api/chunks/{chunk_id}/test-data` with its pod token and the chunk's one-time lease token, verifies the SHA-256, safely extracts the archive to the fixed **`/tmp/grid_test_data`** path, and removes it after the chunk. Each chunk gets a fresh extraction, so modifications by one chunk cannot reach another. The runner then runs the leased tests from the code snapshot (volume first, else `GET /api/code/{repo}/{sha}`); no git, no pip on pods. A test repo chooses to pass `/tmp/grid_test_data` to its own pytest option; the runner does not rewrite pytest arguments.
3. After submitting results the runner uploads its raw allure-results (tar.gz of the directory contents) to `PUT /api/chunks/{chunk_id}/allure`. It also sends a separate bounded bundle to `PUT /api/chunks/{chunk_id}/playwright` containing every `trace.zip`, `.webm`, or `.mp4` produced below an isolated per-chunk pytest output folder. The runner supplies that folder with pytest-playwright's `--output`; the admin still enables `--tracing on|retain-on-failure` and `--video on|retain-on-failure` through the normal pytest arguments, unchanged. For a privately downloaded snapshot, the runner also collects new or changed ZIP files from `outputs/traces/` or the repository-root `traces/` and WebM/MP4 files from `outputs/videos/` before removing the snapshot, including nested files. Framework trace names are normalized to `trace.zip` in unique artifact folders for the viewer. Unchanged files and links are ignored; collection is limited to 20,000 files and 1 GiB and logs errors without failing the chunk. Shared snapshots are excluded to avoid mixing files from different runs; use downloaded snapshots when the framework writes relative output paths. Both uploads use the chunk's one-time lease token and are best-effort after the result was accepted.
4. The Dashboard reads trace/video counts and total bytes from the run detail. Choose any matching run using **Select a run** in the Runs bar (even while the table is collapsed), or open the latest run from a Test reports row; runs remain viewable when they have no artifacts. Reset the dashboard filters if the run you want is not listed. Trace/video links appear only when files are present, including next to the latest run's test reports; they open the run's artifacts, not necessarily a trace for every test in the chunk. The visible dashboard refreshes recently completed Grid runs every 15 seconds for 15 minutes while uploads may arrive. Recent run details use a 3-second cache and older details a 60-second cache, so uploads, deletion by another server and retention cleanup become visible on refresh. Traces open in the self-hosted Playwright Trace Viewer (bundled by the pinned `playwright` Python package) and videos in an in-app player through one-hour signed artifact URLs; the full coordinator token never reaches a browser or the viewer. The viewer's HEAD requests are answered using the coordinator's GET endpoint so existing coordinators remain compatible. Amplify's `GET /api/dashboard/playwright/{run_id}` lists safe files, and only an admin may call `DELETE /api/dashboard/playwright/{run_id}` to remove just the Playwright artifacts (the run, Allure results and report remain). The coordinator equivalents are `GET /api/runs/{run_id}/playwright`, `GET /api/chunks/{chunk_id}/playwright/file?path=...`, and `DELETE /api/runs/{run_id}/playwright`; the runner upload advertises the `playwright-artifacts` feature.
   As an alternative for a trace, select **Download**, then **Open web Trace Viewer**, and use **Select file** to open the downloaded ZIP. Amplify does not send the signed trace URL to the external viewer. According to [Playwright](https://playwright.dev/python/docs/trace-viewer#using-traceplaywrightdev), the web viewer processes selected traces in the browser without transmitting them externally. Downloading from Amplify still requires a trusted connection.
5. `GET /api/runs/{run_id}/report` merges all chunk archives of the run and builds ONE single-file report with the npm CLI: `allure awesome <results> --output <out> --single-file --report-name <run_id> --history-path <persistent history> --config <work>/environments.config.mjs` (Allure 3 only; no Allure 2, no Java). The result is cached and served with an `ETag`. Raw results, Playwright traces/videos and HTML reports stay in the coordinator's persistent `/data` volume for the configured retention; test history is separate from that retention.
   **History and export storage.** One JSONL history file is kept per Grid repository at `REPORT_DIR/history/<repo>/allure3-history.jsonl`, matching [Allure's history-file flow](https://allurereport.org/docs/how-it-works-history-files/). Each generated report reads previous entries and appends its run; regenerating a partial report replaces that same run's entry so one launch is not counted twice. The history directory is excluded from report retention cleanup. Generated single-file exports remain at `REPORT_DIR/<run>/<etag>.html`; Amplify downloads a per-run copy to `DATA_DIR/grid_reports/<run>/<etag>/report.html` (pruned after seven days). The coordinator copy is the durable source while within `ALLURE_RETENTION_DAYS`; the JSONL history survives report expiry. Reports have no public history link unless a persistent external report URL is introduced as Allure's `historyBaseUrl`. For a test to join its previous entries, it must keep a stable Allure `testCaseId` or `fullName` and stable parameters/environment across runs; `gridtest.allure_labels` supplies the browser label used by the report environment matcher.

   **Unauthenticated report sharing.** The dashboard's private in-app link remains session-bound. When it generates that link,
   it also stores an opaque, random share capability in Amplify's SQLite `report_shares` table. Only a SHA-256 token hash and
   the report directory are stored; the browser URL contains no user id or filesystem path. `/shared-report/<token>/...`
   serves the report without an Amplify login until the seven-day expiry, always with a sandboxed opaque origin and
   `noindex,nofollow,noarchive`. `/shared-report/<token>/download` creates a bounded ZIP of allowed web assets, excluding
   unsafe files and symlinks. A share is a bearer capability: anyone who receives it can view/download that report, but it
   cannot open another report or any other Amplify endpoint. Scheduler completion emails use this same share mechanism when
   `AMPLIFY_PUBLIC_URL` is configured.
   **Environments.** The config declares one [Allure environment](https://allurereport.org/docs/environments/) per browser found in the results' `browser` labels (the runner's `gridtest.allure_labels` plugin adds them), and lists the run's Grid environment (`qa`, ...) as the report variable *Test environment*. The report then has an **Environment** dropdown, groups results by browser and gives each test an **Environments** tab comparing its outcome across browsers. It replaces `--group-by browser` and is the native answer to a problem the runner otherwise works around: Allure 3 identifies a test by its name and parameters, so the same test on two browsers collapses into one with a hidden retry (and a wrong pass rate) unless the results carry a `browser` parameter, which `gridtest.allure_labels` still adds. The config is JavaScript that the CLI executes, so a browser name must be a valid environment id (`[A-Za-z0-9_-]{1,64}`, at most 20) and everything else is written as escaped JSON. It is passed only with `--config`, never named `allurerc.*` (the CLI loads that from its working directory unasked). Fail soft: if no result has a `browser` label, or the CLI rejects the config, it retries with `--group-by browser`, then with neither. Allure 3.16.0 supports `environments` but not `dynamicEnvironments`, which is why the browsers are listed explicitly.

**Endpoints** (all under `/api`, behind `X-API-Token`: the full token, or the pod token on the pod endpoints, see below)

| Endpoint | Behaviour |
|---|---|
| `PUT /code/{repo}/{sha}` | Raw gzip body + required `X-Content-SHA256`. 201 `stored`, 200 `exists` (same checksum), 400 bad checksum/names, 409 different content for the same commit, 413 over `MAX_CODE_BYTES`. |
| `GET`/`HEAD /code/{repo}/{sha}` | The archive (`application/gzip`) with `X-Content-SHA256`; 404 if absent. |
| `PUT /test-data/{reference}` | Full-token only. Upload one run-specific Grid test-data archive plus required `X-Content-SHA256`; validates path and archive limits before storage. |
| `DELETE /test-data/{reference}` | Full-token only. Removes an uploaded snapshot that was never attached to a run. |
| `GET`/`HEAD /chunks/{chunk_id}/test-data` | Pod-token endpoint, additionally protected by `X-Lease-Token`; serves only the running chunk's attached archive. |
| `PUT /chunks/{chunk_id}/allure` | Raw tar.gz. 404 unknown chunk, 409 not completed, 400 unsafe/corrupt archive, 413 over `MAX_ALLURE_BYTES`; overwriting (retry) is allowed. |
| `GET /runs/{run_id}/report/info` | Cheap, never generates: `available`, `chunks_with_allure`, `chunks_total`, `cached`. |
| `GET /runs/{run_id}/report` | `text/html`, `ETag`, `Cache-Control: no-store`, 304 on `If-None-Match`. 404 no Allure data, 503 CLI missing (or busy, with `Retry-After: 5`), 502 generation failed, 504 timeout. |
| `GET /runs`, `/runs/{id}` | Runs carry `repo`/`sha`; `chunk_details[*].has_allure` says whether a chunk's archive exists. Detail responses recover missing per-test outcomes from raw Allure archives (`allure-result-fallback` capability), marking the result batch `test_results_source:allure`. `chunk_details[*].test_results_pending` identifies completed chunks awaiting that upload. A run's `status` is `queued`, `running`, `completed` or `cancelled`; `chunks` counts `pending`, `running`, `completed` and `cancelled`. |
| `POST /runs/{run_id}/cancel` | **Full token only** (a pod cannot cancel). Every `pending` or `running` chunk of the run becomes `cancelled`; finished chunks keep their results, so a partly done run ends as `cancelled` with its counts. Answers `cancelled_chunks`, `shutdown_requested`, and the run summary. 404 unknown run. Idempotent: a finished or already cancelled run is unchanged. A cancelled chunk is never leased again (KEDA's pending count drops). Active runners receive their cancelled chunk id on their next heartbeat (every 5 seconds), kill the entire pytest process group including xdist processes and browsers, and exit cleanly without leasing another run or uploading cancelled results/artifacts. Heartbeat cancellation is limited to the pod's currently assigned cancelled chunk; a stale response cannot stop a different chunk. Late submissions remain refused with **403** `This chunk's run was cancelled`, before the lease-token check; legacy runners still drop these results and carry on. |
| `POST /runners/{runner_id}/heartbeat` | **Pod token.** Keeps the runner alive and returns `{"status": "ok"}`. Adds `cancelled_chunk` only when that busy runner's assigned chunk is cancelled. An updated runner stops that chunk and exits; unknown, idle, completed and unrelated assignments receive no shutdown request. |
| `DELETE /runs/{run_id}` | **Full token only**. Permanently deletes the run and its chunks, clears runner assignments for it, and removes that run's raw Allure and cached report directories. Amplify exposes this as an admin-only dashboard action; local runs remove only the selected entry from that admin's history. |

If cancellation races with pytest finishing before its next heartbeat, the runner also recognizes the cancelled
run's specific 403 result rejection and exits without leasing another run. Other stale-lease 403s still drop the
results and carry on.

Cancellation requires both the coordinator's `cancel-running` capability and updated runner images for every deployed
browser. Updating only Amplify or the coordinator does not change an already-running old container. Local runners
started with `--rm` are removed when they exit; Kubernetes/OpenShift Job pods become completed and are removed according
to their Job retention/TTL settings. On clusters without KEDA, runners deployed as a `Deployment` should set
`GRID_RUNNER_MODE=persistent` (and optional `GRID_POLL_INTERVAL_SECONDS`, default `5`): persistent runners sleep and
keep polling on an empty queue (`404`) instead of exiting `0` (preventing `CrashLoopBackOff`), retry transient `5xx`
coordinator responses, and stop cancelled pytest/browser process groups before returning to idle polling. No pod-delete
permission or database migration is required.

**Environment variables** (all optional; defaults shown)

| Variable | Default | Meaning |
|---|---|---|
| `SUPPORTED_BROWSERS`, `DEFAULT_BROWSER` | all five, `edge` | Comma list of the browsers the coordinator accepts and offers (`edge`, `chrome`, `chromium`, `firefox`, `webkit`; unknown names are ignored), and the one a run gets when none is chosen. Limit it to browsers that have runner images: a run for any other waits in the queue forever. The local Docker stack sets both to `chromium`. |
| `CODE_DIR` / `TEST_DATA_DIR` / `ALLURE_DIR` / `PLAYWRIGHT_DIR` / `REPORT_DIR` | `/data/code` / `/data/test-data` / `/data/allure` / `/data/playwright` / `/data/reports` | Stores, all on the coordinator-only `/data` volume. |
| `MAX_CODE_BYTES` | 104857600 | Largest code archive. |
| `MAX_TEST_DATA_BYTES` / `MAX_TEST_DATA_UNPACKED_BYTES` / `MAX_TEST_DATA_FILES` | 104857600 / 1073741824 / 100000 | Limits for each packed and unpacked run-specific Grid test-data archive. |
| `MAX_ALLURE_BYTES` | 52428800 | Largest per-chunk Allure archive. |
| `MAX_ALLURE_UNPACKED_BYTES`, `MAX_ALLURE_FILES` | 524288000, 20000 | Unpack limits for a whole run's report. |
| `MAX_PLAYWRIGHT_BYTES`, `MAX_PLAYWRIGHT_UNPACKED_BYTES`, `MAX_PLAYWRIGHT_FILES` | 209715200, 1073741824, 20000 | Limits for one chunk's compressed and safely extracted trace/video bundle. |
| `ALLURE3_BIN` | `allure` | The Allure 3 CLI: a command, `npx` (= `npx allure`), or the npm bin folder (`echo $(npm config get prefix)/bin`). |
| `REPORT_TIMEOUT_SECONDS`, `REPORT_CONCURRENCY` | 120, 1 | CLI timeout and wait-for-a-slot limit; at most this many generations at once. |
| `CODE_RETENTION_DAYS`, `TEST_DATA_RETENTION_DAYS`, `ALLURE_RETENTION_DAYS`, `PLAYWRIGHT_RETENTION_DAYS` | 30, 30, 14, 14 | Older code/test-data archives, Allure/report artifacts, and Playwright traces/videos are deleted (by mtime, swept hourly); reuse or a report build touches its files, so retention counts from last use. Deleting a run immediately removes all of its coordinator artifacts, including the attached test-data archive. |

**Extra pytest arguments** (Amplify's Admin Panel → Grid → *Pod pytest arguments*; chosen per run in the Grid tab)

An admin defines which pytest options a run passes to the pods and the values users may pick: *Pick from values* (a dropdown; optional unless *Required*) or *On/off switch* (the bare option). *Show in New run* controls whether users can select an argument; when hidden, its saved default is applied without a selector. Format *separate* gives `--env qa3`, *joined* gives `--env=qa3`. Nothing is passed until an admin defines it, and every option must exist in the test repo (its `conftest.py` or a plugin), or pytest stops with "unrecognized arguments". The coordinator does not validate or maintain an environment allow-list. For new runs it copies the selected value of `--env`, `--environment`, `--target-env`, or `--test-env` into reporting metadata; the pytest argument itself still travels unchanged to the runner. Existing runs are not backfilled.

For a checkbox that includes a value, choose *On/off with value*, write the option together with its value in
*pytest option* (`--env SIT`, or `--env=SIT` for the joined format; the Format and Value columns are greyed out and
not used), and set the desired default on/off state. In Grid and Scheduler, checking it sends the complete `--env SIT`
argument (or `--env=SIT`); unchecking omits both the option and its value, even when its
saved default is on. API and scheduler hook selections use `{"pytest_args": {"--env": true}}` to include it and
`{"pytest_args": {"--env": false}}` to omit it. Admins can edit the configured value without changing it to a
bare-flag switch. Existing dropdowns and bare-flag switches retain their behavior.

Admins can mark one or more options **Use in reporting environment**. New Grid and scheduled runs use their chosen values (including hidden defaults) as the Dashboard environment. Only the values are used, never the option names: `--env qa3` gives `qa3`, and several are joined with `-` (no spaces), for example `qa3-green` for `--env qa3` and `--color green`. An enabled switch contributes its label; omitted choices and disabled switches contribute nothing. If marked options are all omitted, the environment is blank. The combined value is limited to 200 characters and a run exceeding that limit is rejected. With no marked options the existing automatic environment detection remains in effect. These values are visible in run metadata, the Dashboard and scheduler emails, so do not mark secrets. The toggle does not change runner arguments or Allure's result-label-based environments; the coordinator must advertise `report-environment`. Existing runs retain their recorded values.

- `POST /api/runs` takes `pytest_args: [{"flag", "style": "separate"|"joined"|"switch", "value"}]` (at most 100, each option once). The coordinator stores them on the run and on every chunk, stores the selected environment option as run metadata, returns both with `GET /runs`, `/runs/{id}` and returns `pytest_args` in the lease (`[]` when none). It announces the `pytest-args` feature; Amplify refuses to start a run with arguments on a coordinator without it, rather than have them dropped. The Admin table preloads the runner-native options listed below with blank/off defaults and **Show in New run** unchecked, preserving the runner command until an admin changes one.
- The runner places the words after its own options and before the `--` that precedes the test ids. A chunk whose arguments break the rules fails with the reason instead of running without them.
- The same rules are applied in `src/amplify_server/grid_args.py`, `src/coordinator/pytest_args.py` and `src/runner/pytest_args.py` (a test keeps them identical): an option is `-x` or `--name`; values are 1-200 printable characters and, in the separate style, cannot start with `-`; short options cannot be joined; a switch has no value. Runner-native options are configurable too, including `-p`, `-n`, `--numprocesses`, `--maxprocesses`, `--dist`, `--alluredir`, `-o`, `--override-ini`, `--headed`, `--basetemp`, `--rootdir`, `--confcutdir`, `--pyargs`, `-h`/`--help`, and `-V`/`--version`. They are passed after runner defaults and can be shown or hidden in New run like other admin-defined arguments.
- The gridtest plugin no longer registers `--env` (a repo that defines `--env` itself, like p13n-mktg-exp-qe-automation, failed at start-up with a conflicting option); the baked sample suite registers it in its own `tests/sample/conftest.py`.

**Grid Scheduler**

The Scheduler tab shows every authenticated user a shared list of schedules and recent trigger summaries, with the
creator's username beside **Run now**. Only the owner can edit or delete a schedule, run it manually, or rotate its hook;
this restriction also applies to admins. Other users see its calendar and status, but not its repository path, test ids,
pytest arguments, notification settings, hook token details or execution errors. The full configuration remains in
Amplify's SQLite database and executions use the owner's workspace. A job contains its active repository path, selected
pytest node ids, browsers, chunk size and the same per-run pytest argument selection as Grid → New run. It may have one
or both trigger sources:

- **Calendar:** one IANA time zone, any weekdays, and any number of `HH:MM` times. The background scheduler checks slots
  every five seconds with a two-minute recovery window. `scheduler_executions(job_id, trigger_key)` claims every calendar
  minute atomically, so duplicate gunicorn requests or overlapping poll ticks cannot launch the same slot twice.
- **External hook:** a stable `/api/scheduler/hooks/trigger` endpoint and a high-entropy token sent in the
  `X-Scheduler-Token` header. Its SHA-256 hash is stored, and the token is returned only at creation or
  rotation. A pipeline may allow only configured inputs (`tests`, `browsers`, `pytest_args`, `chunk_size`), cannot override
  `repo_path`, and may send `Idempotency-Key` so retries resolve to the same execution. A new claim answers `202`
  with `reused:false`; a replay answers `200` with that Scheduler execution's current `status`, `run_id`, Grid
  `run_status` and `outcome`, plus `reused:true`. Both responses contain a token-protected `status_url`. Poll it with
  the same `X-Scheduler-Token` at `GET /api/scheduler/hooks/executions/<execution_id>`. While tests or Allure upload
  are still settling, the answer has `report_status:pending` and `Retry-After:5`; once ready it includes the direct
  anonymous HTML `report_url`, `report_download_url` and `report_expires_at`, created through the same bounded public
  share capability used by Dashboard and completion emails.
  Responses also include `email_status:pending` while the execution is queued or running, or while missing
  per-test results await an Allure upload within the 15-minute artifact grace period. Once ready,
  `email_status:ready` includes `email: {subject, body, html, warning}` using the same composer and portable
  embedded-logo HTML as **Copy email**. This works for successful and failed executions even when SMTP or the
  schedule's email notification is disabled. The HTML includes one test-result table without a duplicate test-case list.
  A failed launch also produces an email with its execution error. If composition fails, the response explicitly
  returns `email_status:error` and `email_error`, without an incomplete email. Report readiness is independent:
  an email can be ready while `report_status:pending`; its `warning` explains omitted links. Poll again if links
  are needed. Trigger and status responses use `Cache-Control:no-store`; token rotation invalidates polling too.

Calendar, manual and hook executions use the exact same Amplify `start_run_for_user` path as Grid → New run, including
snapshot validation, coordinator feature checks and pytest-argument validation. Due executions are submitted to a
four-thread pool, so multiple schedules at the same time can start independently. Status, coordinator run id and errors
are persisted and shown in the Scheduler tab: **Execution ID** identifies the Scheduler record returned by a hook,
and **Grid run / report** opens the linked coordinator run in the Grid tab, where its report is available. This state is
part of Amplify's `amplify-data` volume/PVC; runner and
coordinator replicas do not own the schedule definitions. Database initialization adds the shared-history index
automatically; no new table is required.

Each schedule can enable an email completion notification with up to 50 recipients and a policy of **always**,
**success only**, or **failure/cancelled only**. The Scheduler waits for the coordinator's run to become terminal before
evaluating the policy. SMTP is configured server-wide in **Admin Panel → Server Config → Scheduler Email**, or through
`SMTP_*` / `AMPLIFY_PUBLIC_URL` environment variables. Sender credentials are stored only in `server_config.json` or the
environment and the password is masked in the Admin API. Email delivery is claimed independently in SQLite
(`notification_status = pending/sending/sent/failed`), so Grid run state and notification state cannot be confused; an
SMTP error is recorded without changing the actual test outcome. A schedule may set its own email report title; an empty
title falls back to the schedule name. Notifications are multipart email: inline table-based HTML provides a status
banner, environment, browser(s), result metrics, run details, executed test-case names and View/Download buttons; a
plain-text alternative keeps the message readable in clients that do not render HTML. Trigger and SMTP error details
are shown only to the schedule owner. Test lists are bounded for email size, with the full names remaining available in
the linked report.
One **Test case results** table shows each test's name, run environment, browser,
pass/fail/skip/error status and duration in seconds (three decimal places). The primary source is the Grid runner's
reported pytest results stored by the coordinator. For a completed chunk with no recorded individual outcomes,
the coordinator falls back to its uploaded raw Allure `*-result.json` files, not the rendered HTML report.
Existing runner outcomes always take precedence. Allure fallback names use `fullName` (or `name` when absent),
including a differing display name to distinguish parameterized cases; the latest attempt for each Allure
`historyId` is used. Allure `broken` maps to a pytest-style error. The runner's results plugin adds setup, call
and teardown durations; fallback durations instead use Allure's `stop - start` timestamps, converted from
milliseconds to seconds. A note in both email formats identifies recovered Allure results.
Missing or invalid durations show **Not recorded**, not zero.
The same test on different browsers has separate rows, so a passing browser does not hide
a failing one. Chunks with no usable results still list their selected test ids as **Not recorded**, never
inferring individual statuses from the run's totals, even when other chunks have results.
The fallback is generated when run detail is read, so it also works for older runs whose raw Allure archives
remain on the coordinator PVC; it does not backfill or overwrite PostgreSQL `test_queue.results` or its totals.
No new database table or migration is needed. A rendered report without its raw archives is insufficient.
Archives use the same path/type/member/expanded-size checks as report extraction; result JSON is limited to
1 MiB per file. Invalid records are logged and skipped, unsafe archives supply no fallback, and parsed results
are cached for eight archive revisions, refreshed after a replacement upload.
Deploy the updated coordinator and Amplify images for fallback and upload waiting; existing runners that already
upload Allure need no change for this recovery path. SMTP and hook emails wait up to the 15-minute artifact
grace period when the coordinator says a completed chunk still awaits fallback data, even without public report
links. After that, missing results remain **Not recorded**. Already sent emails are not retroactively changed.
The result table is limited to 200 rows with an explicit count and report link for the complete results.
Passed status cells are green, failed/broken/error cells red, and skipped cells yellow. Column widths, borders,
wrapping and colors are inline so long test names do not squeeze other columns into vertical text in HTML pastes.

For a failed email delivery, the schedule owner can select **Copy email** beside the failed status in Recent triggers.
The dialog reconstructs the subject and HTML email from the current schedule and Grid run; it is not an exact
snapshot of the original email. When available, it creates fresh read-only report links that expire after seven days.
The formatted email can be pasted into a rich-text email editor; the subject is shown separately.
The copy action provides formatted HTML and a plain-text alternative, never HTML source as the plain-text body.
Use a normal rich-text paste to retain the table and colors; a plain-text-only paste cannot retain formatting.
The dialog warns if
links cannot be included and allows manually selecting the preview when clipboard access is unavailable. Email clients
may handle embedded images and formatting differently. The centered preview keeps the copy button visible on smaller
screens.
Other users, including administrators who do not own the schedule, cannot access this content.

### Using the HTML email from an Azure DevOps pipeline

Create the schedule's external-hook token in Amplify and store it as an Azure DevOps **secret** variable
`schedulerToken`. Set `amplifyHookUrl` to the reachable Amplify trigger URL
`https://<your-amplify-host>/api/scheduler/hooks/trigger`, and configure Amplify's public URL so its `status_url`
and report links are reachable by the pipeline agent. A trigger is asynchronous: it cannot return final pass/fail
results before tests finish. This step triggers once, polls with the same token, and saves the returned email for
your existing email-sending task or process; it does not require Amplify SMTP and does not send email itself.

```yaml
steps:
- bash: |
    python3 - <<'PY'
    import json
    import os
    import time
    from pathlib import Path
    from urllib.request import Request, urlopen

    headers = {"X-Scheduler-Token": os.environ["SCHEDULER_TOKEN"],
               "Content-Type": "application/json",
               "Idempotency-Key": os.environ["BUILD_BUILDID"]}
    def read(url, body=None):
        request = Request(url, data=body, headers=headers)
        with urlopen(request, timeout=180) as response:
            return json.load(response)

    result = read(os.environ["SCHEDULER_TRIGGER_URL"], b"{}")
    deadline = time.monotonic() + 1800
    while result["email_status"] == "pending":
        if time.monotonic() >= deadline:
            raise SystemExit("Timed out waiting for the scheduled run email")
        time.sleep(5)
        result = read(result["status_url"])
    if result["email_status"] != "ready":
        raise SystemExit(result.get("email_error", "Scheduled email is unavailable"))
    email = result["email"]
    output = Path(os.environ["BUILD_ARTIFACTSTAGINGDIRECTORY"]) / "scheduler-email"
    output.mkdir(parents=True, exist_ok=True)
    (output / "email.html").write_text(email["html"], encoding="utf-8")
    (output / "subject.txt").write_text(email["subject"], encoding="utf-8")
    (output / "email.json").write_text(json.dumps(email), encoding="utf-8")
    print("Scheduler email saved for the pipeline email-sending step.")
    PY
  displayName: Trigger Amplify and retrieve formatted email
  env:
    SCHEDULER_TRIGGER_URL: $(amplifyHookUrl)
    SCHEDULER_TOKEN: $(schedulerToken)
```

Use `subject.txt` as the subject and `email.html` as the HTML body in the following sending step; `email.json`
also contains the plain-text body and any report-link warning. Do not print tokens, report capability URLs or
email bodies into pipeline logs. As with Copy email, content is reconstructed from the current schedule/run and
links are freshly generated rather than an archived snapshot of a previously sent message.

**Live view** (watching a pod's browser while its tests run; Amplify's Grid tab → **👁 Live**)

A runner started with `GRID_LIVE_VIEW=1` (the default in the runner manifests and in `scripts/local_pod_launcher.py`) starts `Xvfb :99` and `x11vnc` on port **5900**, view-only and behind a random 8-character password, then registers with the coordinator. pytest gets `DISPLAY=:99`, `HEADLESS=false` and, when pytest-playwright is installed, `--headed`, so the browser draws on that display. If Xvfb or x11vnc cannot start, or the registration is refused, the runner logs it and runs headless as before.

| Endpoint | Behaviour |
|---|---|
| `POST /runners/{runner_id}/view` | **Pod token.** Body `{"password": "<8-64 of A-Za-z0-9_->"}`. The coordinator records the address the request came **from** (never one in the body) and the fixed port 5900. 409 when another address registered a still-live runner of that name (all pods share the pod token); 400 when the caller has no IP address (e.g. a proxy in front of the coordinator rewrites it). |
| `GET /runners/{runner_id}/view` | **Full token only.** `host`, `port`, `password`, `status`, `browser`, `run_id`, `chunk_id`; 404 when the pod has no live view, exited (its address and password are cleared on exit) or stopped heartbeating. |
| `GET /pods` | Each pod carries `live_view` (true/false), never the address or password. |

Amplify (`src/amplify_server/routes/grid_live.py`) is the only client: `GET /api/grid/pods/<pod>/view` returns the password to the person who started the run the pod is executing, or to an admin (a pod between runs: admins only), and `GET /api/grid/pods/<pod>/vnc` is a WebSocket (subprotocol `binary`) that Amplify relays to the pod's 5900, after the same check, refusing other origins and any address that is not a plain unicast IP. The viewer is noVNC 1.7.0 (MPL-2.0), vendored under `src/amplify_server/static/vendor/novnc/`. Amplify settings: `GRID_LIVE_VIEW_MAX` (viewers at once, default 4; each holds a gunicorn thread, so the image runs 16) and `GRID_LIVE_VIEW_MAX_SECONDS` (default 3600). In a cluster Amplify must reach the runner pods on TCP 5900 (allow it in any NetworkPolicy); nothing else needs that port, and test code in other pods can reach it only with the password. With `pytest -n 3` the three browser windows share one display and overlap; the viewer shows the one on top.

**Live logs** appear beside **👁 Live** for a running chunk on a registered live-view pod. The runner sends the latest 20,000 characters of its messages and captured pytest stdout/stderr to the coordinator on its five-second heartbeat; the panel polls every three seconds. Pytest and xdist capture or buffer some output, so individual test prints may not appear until pytest releases them. The current run's owner and admins can view the logs; every poll rechecks access and the chunk, so a pod moving to another run closes the stream instead of exposing that run's output. Live logs are temporary and cleared when the chunk changes or the run ends; use the existing completed-chunk logs afterward. Log updates are accepted only from the registered pod address for its running chunk. This adds an idempotent `runners.live_log` PostgreSQL column; deploy updated coordinator, runner, and Amplify images together. Older runners cannot send live logs.

**Operation notes**

- The image installs Node and the pinned Allure CLI at build time (`--build-arg ALLURE_VERSION`, default 3.16.0); there is no npm at runtime. Report generation needs memory: the manifests give the pod 2Gi and set `NODE_OPTIONS=--max-old-space-size=1024`.
- Cache: `REPORT_DIR/<run_id>/<key>.html`, where `key` is a SHA-256 over the sorted (chunk id, size, mtime) of the run's archives (read after the retention touch above), so a late chunk or a retried upload yields a fresh report. The CLI runs with an argument list, a clean environment (no tokens) and its own process group, killed on timeout.
- Names are validated before any path is built (`repo` `^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$`, `sha` `^[0-9a-f]{40}$`). Extraction accepts only regular files and directories, refuses absolute paths, `..`, links and devices, caps member count and unpacked bytes, and unpacks into a temp directory renamed into place only on success. Memory is bounded too (`tar_limits.py`): tar extension headers (GNU long name/link, PAX) over 64 KiB are refused before they are read, as are more than 8 chained ones and GNU sparse members, and the decompressed stream is capped at `members*2048 + MAX_ALLURE_UNPACKED_BYTES + 1 MiB`, so a tiny gzip cannot inflate in RAM; every refusal is a 400 (a 502 when a stored archive fails during a report build).
- The volume is `ReadWriteOnce` and only the coordinator mounts it, so the Deployment uses `strategy: Recreate`.

### Pod token and lease secrets

Test code runs inside the runner pods and can read their environment, so whatever token a pod holds is effectively public to a hostile test repo. The blast radius is limited instead (`schemas.py`, `leasing.py`):

- **Pod token.** `POD_API_TOKEN` (optional, secret key `pod-api-token`) is a second `X-API-Token` that opens only what a pod legitimately calls: `GET /api/runner/lease`, `POST /api/results/submit`, `PUT /api/chunks/{id}/allure`, `POST /api/chunks/{id}/release`, `POST /api/runners/{id}/heartbeat`, `POST /api/runners/{id}/exit`, `GET`/`HEAD /api/code/{repo}/{sha}`. Every other `/api` endpoint takes the full `API_TOKEN` only (so a new endpoint is full-only unless it is put on the `pod_api` router). An unknown token is 401 as before; a valid pod token on a full-only endpoint is 403 `This token is not allowed to call that endpoint`. `/health` and `/ready` stay open. Unset: pods use the full token as before; `API_TOKEN` unset (auth off) or `POD_API_TOKEN == API_TOKEN`: no change. Give the runners' `GRID_API_TOKEN` the pod token; Amplify and the seeder keep the full one.
- **Lease secret.** `GET /api/runner/lease?lease_tokens=1` stores `secrets.token_hex(16)` on the chunk (`test_queue.lease_token`, nullable, added by `_MIGRATIONS`) and returns it as `lease_token`. While a chunk has one, `POST /api/results/submit` (for that chunk), `PUT /api/chunks/{id}/allure` and `POST /api/chunks/{id}/release` need it in `X-Lease-Token`, else 403 `Invalid lease token for this chunk` (any API token). It is kept after completion (the Allure upload follows the submit; a retried submit works) and cleared when the chunk returns to pending (release, reaper requeue), so a stale pod cannot write to a re-leased chunk. It appears in no response but the lease response and in no log. Without `lease_tokens=1` (old runners) no token exists and nothing is enforced for that chunk.
- **Limit.** A chunk with no token (pending, or leased by an old runner) is still writable with the pod token, so the protection is complete only once every runner sends `lease_tokens=1`. Roll out coordinator first, then runners.

---

## 4. Instructions for Claude Code Execution

Run the following prompt in your terminal inside your project root to have Claude Code generate all files and verify the structure:

```bash
claude "Read implementation_plan.md and scaffold the entire directory structure, Python scripts, Dockerfiles, and OpenShift YAML manifests exactly as specified."
```