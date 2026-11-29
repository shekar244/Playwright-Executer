# Amplify QEA

A multi-tenant, server-deployable platform for running, reporting, and managing **Playwright + pytest** test suites — with user authentication, isolated workspaces, and admin controls.

Deployable on **Docker**, **OpenShift**, **Render.com**, or any container platform. Each user registers, gets their own workspace, and runs tests without interfering with others.

---

## Features

| Tab | What it does |
|---|---|
| **Executor** | Clone repos via Git, create venvs, pip install, run pytest with full control: browser, suite, file, test filter (-k), marker (-m), workers (-n), headed/headless, extra args |
| **Reporting Dashboard** | Every test run in one view — Grid runs and your local Executor runs together. Filter by source, test environment, browser, pod, test status, test name and time frame; see consolidated KPIs, charts (distribution, by browser, by environment, daily trend), compact Pods, Runs and Test reports sections. The grouped test table is searchable, and each run can be drilled into for pods, logs and view/share/download report links |
| **Grid** | Run tests on distributed Playwright runner pods (OpenShift): pick tests, browsers and admin-configured pytest arguments, start a run, and watch live pod status and per-test results. The tests run from a snapshot of the Executor's selected repo at its committed `HEAD` (uncommitted changes are not included and the tab says so). When pytest-playwright tracing or video is enabled, the runner retains those artifacts and Reporting Dashboard shows their count, size and in-app viewer links; admins can delete just the traces/videos. Needs a coordinator: an admin sets it in **Admin Panel → Grid Coordinator** (or via `GRID_COORDINATOR_URL`) |
| **Scheduler** | View shared Grid schedules and recent triggers, with the creator shown beside **Run now**. Only the owner can edit, delete or manually run a schedule or rotate its hook. Pick tests, browsers and pytest arguments, run on several weekdays and times in an IANA time zone, trigger overlapping schedules independently, or call a per-schedule authenticated pipeline hook. Optional completion emails support multiple recipients and always/success/failure delivery; SMTP is configured centrally by an admin |
| **Test Data** | Browse the active cloned repository with a collapsible folder tree, upload local files of any type to a selected folder, replace existing files with the same name, and delete files. Uploads stay inside the user's workspace and never expose or modify `.git` internals |
| **Test Management** | Full Zephyr for Jira Cloud — import tests, bulk upload results, view/mark executions, hierarchical metrics |
| **File Manager** | **Admins only.** Browse and edit `.json`, `.yaml`, `.env`, `.csv`, `.xlsx` files with dedicated editors per format. It reaches any path on the server (including the saved Jira / Zephyr / Grid secrets), so its tab is shown to admins only and its endpoints reject everyone else |
| **AI Studio** | AI-powered test assistance |
| **Jira Hub** | Streamlit-based reporting — pull Jira issues with JQL, build pivot reports and charts, or a **Table** report of just the columns you pick (downloadable as CSV and Excel; the **Key** column links to the issue in Jira). **Sprint Reports** include stories and defects carried forward out of each sprint, and KPI tiles can be plain, full colour or gradient (runs on port 8501) |
| **Config** | Repository config, features/scripts, git commands, CLI tools, Allure settings, JFrog Artifactory, field mappings |
| **Admin Panel** | Tabbed admin portal: Overview, Users, Server Config, Grid, Tab Visibility, Jira Hub and Activity. Includes user management, password resets, shared credentials, product name and logo, Grid settings, and server-wide UI visibility controls |

---

## Architecture

```
┌──────────────────────────────────────────────────────┐
│  Amplify QEA Server                                  │
│                                                      │
│  Flask (gunicorn) ──── port 8080                     │
│  Streamlit (Jira Hub) ── port 8501              │
│                                                      │
│  /app/data/ (persistent volume)                      │
│    ├── amplify.db            (SQLite: users, sessions,│
│    │                          activity log)           │
│    ├── server_config.json    (Jira/Zephyr secrets)   │
│    └── workspaces/                                   │
│        ├── 1/  (user 1)                              │
│        │   ├── config/config.json                    │
│        │   ├── history/report_history.json           │
│        │   ├── repos/  (cloned git repos)            │
│        │   └── jira_insights/  (datasets, reports)   │
│        ├── 2/  (user 2, fully isolated)              │
│        └── ...                                       │
└──────────────────────────────────────────────────────┘
```

---

## Quick Start

### Docker (recommended)

```bash
docker build -t amplify-qea-grid .
docker run -p 8080:8080 -p 8501:8501 \
  -e JWT_SECRET_KEY="$(openssl rand -base64 32)" \
  -e CONTAINER=1 \
  -v amplify-data:/app/data \
  amplify-qea-grid
```

Open `http://localhost:8080/register` to create your account. The first registered user is automatically promoted to admin.

### Docker Hub

```bash
docker pull shekar244/amplify-qea-grid:latest
docker run -p 8080:8080 -p 8501:8501 \
  -e JWT_SECRET_KEY="$(openssl rand -base64 32)" \
  -e CONTAINER=1 \
  -v amplify-data:/app/data \
  shekar244/amplify-qea-grid:latest
```

### Local Development

```bash
bash amplify.sh
```

On first run the launcher creates `./venv` (Python 3.13 preferred), installs `amplify-requirements.txt` into it — including the Jira Hub dependencies — initializes the database and opens http://amplify-qea-grid:7777. Jira Hub starts from its tab using the same venv. To run without the launcher:

```bash
python3 -m venv venv && venv/bin/pip install -r amplify-requirements.txt
venv/bin/python -m amplify_server.server
```

### Render.com

1. Use image: `docker.io/shekar244/amplify-qea-grid:latest`
2. Set env var: `JWT_SECRET_KEY` = (generate with `openssl rand -base64 32`)
3. Set env var: `CONTAINER` = `1`
4. Add disk: mount path `/app/data`
5. Deploy

### OpenShift

See [opns/README.md](opns/README.md) for full deployment guide with JFrog Artifactory integration.

### Kubernetes

See [k8s/README.md](k8s/README.md) — Ingress + Kustomize manifests for any cluster with an NGINX ingress (`kubectl apply -k k8s/`).

### Azure Pipelines

[azure-pipelines.yml](azure-pipelines.yml) builds and pushes only changed components:

- **QEA** — `src/amplify_server/`, shared requirements and `Dockerfile`
- **Jira Hub** — its package plus the Amplify modules it imports
- **Coordinator** — `src/coordinator/`, its requirements and Dockerfile
- **Runners** — `src/runner/`, `src/gridtest/`, sample tests, requirements and Dockerfile

Queue the pipeline with `deploymentTarget` set to `none`, `openshift`, or `kubernetes`.
`none` builds changed images on PR/push without touching a cluster. PRs build changed images but never push or deploy.
For a deployment, also select the OpenShift/Kubernetes namespace. `forceBuildAll` rebuilds every image;
`forceDeployAll` redeploys every component with `fallbackImageTag` (default `latest`).

Required pipeline credentials:

- Docker service connection named by `jfrogDockerServiceConnection` (default `jfrog-docker-connection`).
- OpenShift: pipeline variables `OC_SERVER` and secret `OC_TOKEN`; the agent needs `oc`.
- Kubernetes: secure file `kubeconfig` (override `KUBECONFIG_SECURE_FILE`); the agent needs `kubectl`.

Manifest-only changes deploy without rebuilding the unchanged image. Source changes deploy the image tagged with
the Azure `Build.BuildId`, not `latest`. Path classification is implemented in
[detect_changed_components.py](scripts/ci/detect_changed_components.py), and component deployment is centralized in
[deploy_component.sh](scripts/ci/deploy_component.sh).

---

## Authentication & Multi-Tenancy

### User Registration & Login

- Register at `/register` with username, password, optional email
- Login at `/login` — JWT token issued (24-hour expiration, httpOnly cookie)
- First registered user is auto-promoted to admin
- Disabled accounts are blocked from login
- **Change your password** any time: user menu → **Change password** (asks for your current password). Passwords are 6–72 bytes.
- **After an admin reset** the password is temporary: the user is sent to the Change password page when they sign in and can't use anything else until they choose their own. The requirement applies at once, even to sessions they already had open, and the Admin Panel marks them "Must change password" until they do.

### User Isolation

Every user gets a completely isolated workspace:
- **Config** — separate `config.json` per user
- **History** — separate `report_history.json` per user
- **Repos** — cloned repos stored in the user's workspace, `/app/data/workspaces/<user id>/repos/<name>` (Amplify's data folder: the `amplify-data` volume locally, the `amplify-data-pvc` PVC in OpenShift; runner pods never see it — a Grid run sends them a snapshot of the committed code). Managed in the **Repository** tab: the active repo (what the Executor runs and the Grid snapshots) loads when the tab opens, along with its branch and last commit; pull, switch branch, view the user's other clones, or clone a new one. Hide the Executor in Admin → Tab Visibility and users land on the Repository tab
- **Access tokens (PATs)** — saved per repo in `repo_configs.json` (mode 0600), never returned to a browser and never written into a repo's `.git/config` (tests run inside that folder): git gets the token for each call from its environment. Config → Git commands get it (and the repo's certificate choice) the same way. Clones made by older versions kept the token in their remote URL; it is moved into the saved settings and the URL cleaned the first time the Repository tab, the repo status or the saved repos are read
- **Jira Hub** — datasets and reports per user
- No cross-user data visibility

### Admin Panel (`/admin`)

Accessible only to admin users (via user dropdown menu):

| Feature | Description |
|---|---|
| **User Management** | List all users with role, status, last login, disk usage |
| **Password Reset** | Set a temporary password for any user; they must choose their own at next sign-in |
| **Enable/Disable** | Toggle account active status |
| **Promote/Demote** | Grant or revoke admin role |
| **Delete User** | Remove user and their entire workspace |
| **Metrics** | Total users, active today/week, events, disk usage |
| **Activity Log** | Who did what, when, from which IP |
| **Server Secrets** | Configure Jira/Zephyr credentials (admin only) |
| **Grid** | Set the Grid coordinator URL and API token for every user, define pytest arguments passed to runner pods, and decide which arguments appear in Grid and Scheduler. Saving checks the coordinator connection. The token is write-only. Saved coordinator values override `GRID_COORDINATOR_URL` / `GRID_API_TOKEN` |
| **Tab Visibility** | Choose which main tabs and Config sub-tabs every user sees, and which tab they **land on** after signing in or reloading (default: Executor; if the chosen tab is later hidden, users land on the first visible tab). Server-wide, admin only |
| **Jira Hub Options** | Choose which Insights sidebar options (JQL / Zephyr / Sprint / Upload, Excluded fields, Colour theme) and views (Dashboard, Sprint Reports, Report Builder, Explorer, Data) every user sees. Hidden options are not rendered at all |

### Admin Bootstrap (for platforms without shell access)

Set env var `ADMIN_BOOTSTRAP_TOKEN`, then:

```bash
curl -X POST https://your-app.com/api/admin/bootstrap \
  -H "Content-Type: application/json" \
  -d '{"username": "your-user", "token": "your-bootstrap-token"}'
```

---

## Git Clone Workflow (Server Mode)

Since the server runs in Docker, users clone repos instead of browsing local files:

1. **Config → Repo** — save repo URL, branch, and access token
2. **Executor → Clone Repository** — clone into user workspace
3. **Environment** — create `.venv`, pip install dependencies
4. **Branch** — switch branches from dropdown
5. **Discover Tests** — find suites and test files
6. **Run** — execute pytest as usual

Supports GitHub, GitLab, Bitbucket with PAT authentication. JFrog Artifactory pip.ini auto-generated if configured.

---

## Server Secrets (Jira / Zephyr)

Credentials are managed at the server level — users never see or configure them:

**Priority:** Environment variables → `server_config.json` → not configured

| Environment Variable | Description |
|---|---|
| `JIRA_URL` | Jira instance URL |
| `JIRA_USERNAME` | Atlassian email |
| `JIRA_API_TOKEN` | Atlassian API token |
| `ZEPHYR_ACCESS_KEY` | Zephyr for Jira Cloud access key |
| `ZEPHYR_SECRET_KEY` | Zephyr for Jira Cloud secret key |
| `ZEPHYR_ACCOUNT_ID` | Atlassian account ID |

Or configure from Admin Panel → Server Secrets section.

Non-admin users see only that Jira is configured and the project key — no credentials, not even masked.

---

## Themes

8 built-in color themes, selectable from the header dropdown:

| Theme | Type | Description |
|---|---|---|
| Light | Light | Default white theme |
| Dark | Dark | Apple-style dark |
| Midnight | Dark | Deep navy blue |
| Nord | Dark | Cool blue-gray |
| Solarized | Light | Warm cream |
| Rosé | Dark | Pink/mauve |
| Forest | Dark | Emerald green |
| Ocean Blue | Light | Soft blue |

Theme persists across pages and sessions via localStorage.

---

## Mobile Responsive

The UI adapts to phone and tablet screens:
- Executor panels stack vertically
- Dashboard cards reflow (4 → 2 → 1 columns)
- Tables scroll horizontally
- Compact header and nav
- 16px inputs prevent iOS zoom

---

## Requirements

| Dependency | Version | Notes |
|---|---|---|
| Python | 3.10+ | 3.13 recommended |
| Flask | 3.0+ | Web server |
| bcrypt | 4.1+ | Password hashing |
| PyJWT | 2.8+ | JWT authentication |
| gunicorn | 21+ | Production WSGI server |
| openpyxl | 3.1+ | Excel file editing |
| pyyaml | 6.0+ | YAML file editing |

Jira Hub additionally requires: `streamlit`, `pygwalker`, `plotly`, `pandas`

```bash
pip install -r amplify-requirements.txt
```

---

## Project Layout

```
amplify-qea-grid/
├── amplify.sh / amplify.bat         # Local launchers
├── amplify-requirements.txt / coordinator-requirements.txt / runner-requirements.txt   # Python deps of each image
├── Dockerfile
├── opns/                            # OpenShift manifests (Routes, OpenShift registry)
│   ├── amplify-deployment.yaml / amplify-deployment-insights.yaml
│   ├── amplify-service.yaml / amplify-route.yaml / amplify-route-insights.yaml
│   ├── amplify-pvc.yaml / amplify-secrets.yaml
│   ├── amplify-jfrog-deploy.sh      # Build + push + deploy script
│   └── grid-01-postgres.yaml … grid-04-keda-scaledjob.yaml   # Grid backend: PostgreSQL, coordinator, runner job, KEDA
├── k8s/                             # Plain Kubernetes manifests (Ingress, Kustomize)
│   ├── kustomization.yaml           # kubectl apply -k k8s/  (Amplify)
│   ├── amplify-deployment.yaml / amplify-deployment-insights.yaml / amplify-service.yaml
│   ├── amplify-ingress.yaml / amplify-pvc.yaml / amplify-namespace.yaml
│   ├── amplify-secrets.example.yaml # template — create the real secret with kubectl
│   ├── grid-secrets.example.yaml    # template — Grid database URL and API tokens
│   └── grid-coordinator/ grid-postgres/ grid-runners/   # Grid backend, one kustomize base each
└── src/amplify_server/                         # Application package
    ├── server.py                    # Flask app — registers blueprints, auth middleware
    ├── auth_utils.py                # JWT, @require_auth, @require_admin
    ├── server_secrets.py            # Server-level Jira/Zephyr credential resolution
    ├── storage.py                   # User workspace path management
    ├── user_config_reader.py        # User-scoped config reader
    ├── config_reader.py             # Base config reader
    ├── command_builder.py           # pytest command builder
    ├── runner.py                    # Subprocess + SSE streaming
    ├── test_discovery.py            # Suite and test file discovery
    ├── models/
    │   ├── db.py                    # SQLite schema, migrations
    │   └── user.py                  # User model, ActivityLog
    ├── config/
    │   └── settings.py              # App settings (DB path, JWT, workspaces)
    ├── routes/
    │   ├── auth.py                  # Register, login, logout, refresh
    │   ├── admin.py                 # User management, metrics, server config
    │   ├── admin_bootstrap.py       # One-time admin promotion endpoint
    │   ├── repo.py                  # Git clone, pull, branch, venv, pip
    │   ├── executor.py              # Test runs, discovery, features, venv
    │   ├── config.py                # Config read/write
    │   ├── dashboard.py             # Results, history, reports
    │   ├── testdata.py              # Test Data upload/list/delete
    │   ├── zephyr.py                # Zephyr/Jira integration
    │   ├── filemanager.py           # File browse/read/write
    │   ├── git.py                   # Git commands
    │   ├── studio.py                # AI Studio
    │   ├── insights.py              # Jira Hub launcher
    │   ├── history.py               # Run history persistence
    │   └── state.py                 # Shared run state
    ├── templates/
    │   ├── base.html                # Main app shell
    │   ├── login.html               # Login page
    │   ├── register.html            # Registration page
    │   ├── admin.html               # Admin panel
    │   └── partials/                # Tab partials
    ├── static/
    │   ├── css/amplify.css          # Design system (8 themes, responsive)
    │   └── js/                      # Per-tab JavaScript
├── src/jira_insights/               # Separate Streamlit package (port 8501)
├── src/coordinator/                 # FastAPI Grid coordinator
├── src/runner/                      # Grid runner pod package
├── src/gridtest/                    # pytest-Playwright runner framework
└── tests/
    ├── amplify_server/              # Flask and Jira Hub tests by feature
    ├── coordinator/                 # Coordinator tests
    ├── runner/                      # Runner tests
    └── sample/                      # Playwright sample suite
```

---

## API Reference

### Authentication

| Method | Route | Purpose |
|---|---|---|
| POST | `/api/auth/register` | Create new user |
| POST | `/api/auth/login` | Authenticate, issue JWT |
| POST | `/api/auth/logout` | Clear session |
| POST | `/api/auth/refresh` | Refresh JWT token |
| POST | `/api/auth/change-password` | Change your own password (`current_password`, `new_password`) |
| GET | `/api/auth/me` | Current user info (including `must_change_password`) |
| POST | `/api/admin/bootstrap` | One-time admin promotion |

### Admin (requires admin role)

| Method | Route | Purpose |
|---|---|---|
| GET | `/api/admin/users` | List all users + disk usage |
| GET | `/api/admin/users/<id>` | User detail + activity |
| POST | `/api/admin/users/<id>/reset` | Set a temporary password (the user must change it) |
| POST | `/api/admin/users/<id>/toggle` | Enable/disable account |
| POST | `/api/admin/users/<id>/promote` | Grant/revoke admin |
| DELETE | `/api/admin/users/<id>` | Delete user + workspace |
| GET | `/api/admin/metrics` | Usage stats |
| GET | `/api/admin/activity` | Activity log |
| GET/POST | `/api/admin/server-config` | Server secrets |

### Repository

| Method | Route | Purpose |
|---|---|---|
| GET | `/api/repo/workspace` | Where the repos live, each clone (remote, branch, last commit, uncommitted changes, whether a token is saved) and the saved repos |
| POST | `/api/repo/use` | Make one of the user's clones the active repo `{name}` |
| POST | `/api/repo/clone` | Clone or pull a git repo `{url, branch, token}`, or a saved one `{name}`; saves the repo and its token |
| POST | `/api/repo/pull` | Pull the active repo (or `{name}`) |
| GET / POST | `/api/repo/branches` | Branches of the active repo / of a remote `{url, token}` before cloning (the token never goes in a URL) |
| POST | `/api/repo/checkout` | Switch branch |
| GET | `/api/repo/status` | Active repo + venv status (remote, branch, last commit, `has_token`) |
| POST | `/api/repo/token` | Set or remove a repo's access token `{name, token \| clear_token}` |
| POST | `/api/repo/remove` | Delete a clone from the workspace `{name}` (its saved URL and token stay) |
| POST | `/api/repo/ssl-verify` | Check (`true`, default) or skip (`false`) the git server's TLS certificate for one repo `{name, ssl_verify}` — every git call for that repo then follows it (clone, pull, branch refresh, remote branch list, Config → Git commands). For a server whose corporate / self-signed CA can't be installed in the pod; the connection stays encrypted but unverified, so the token could be intercepted. Better: mount the CA file and set `GIT_SSL_CAINFO=<path>` on the Amplify deployment (git reads it itself; `GIT_SSL_NO_VERIFY=true` there skips the check for every repo) |
| POST | `/api/repo/venv/create` | Create .venv |
| POST | `/api/repo/venv/install` | pip install (SSE stream) |
| GET/POST/DELETE | `/api/repo/configs` | Saved repos (Config → Repo): `has_token`, never the token; an empty token on save keeps the saved one |

### Executor

| Method | Route | Purpose |
|---|---|---|
| POST | `/api/run` | Start pytest run (SSE stream) |
| POST | `/api/stop` | Cancel running process |
| GET | `/api/stream` | SSE event stream |
| GET | `/api/tests` | Discover suites + test files |
| GET | `/api/tests/names` | List test functions |
| POST | `/api/features/run` | Run a feature script |
| GET | `/api/venv/status` | Venv detection |
| POST | `/api/venv/install` | pip install (SSE stream) |

### Grid

| Method | Route | Purpose |
|---|---|---|
| GET | `/api/grid/status` · `/config` · `/pods` | Coordinator reachable? · environments and browsers · runner pods |
| GET | `/api/grid/runs` · `/api/grid/runs/<id>` · `/api/grid/chunks/<id>` | Runs, one run's chunks, a chunk's pytest output |
| POST | `/api/grid/runs/<id>/cancel` | Cancel a **queued or running** run (a **✕ Cancel** button in the Grid tab). Only the person who started it, or an admin, may. Queued chunks are dropped at once; active runner pods stop pytest and its browser processes on their next heartbeat (every 5 seconds), then exit cleanly. Finished chunks keep their results. Requires updated coordinator and runner images; no database migration is needed. The run then shows as *cancelled* in the Grid tab and dashboard |
| GET | `/api/grid/test-tree` | The New run test picker: the active repo's `tests/` as folders → files → tests (read with `ast`, never imported). A ticked folder or file sends whole files; a file expanded to single tests sends their node ids (`tests/x/test_a.py::TestA::test_b`). Every section of the Grid tab collapses (expanded by default, remembered per browser) |
| GET | `/api/grid/pytest-args` | The visible pytest arguments an admin configured (Admin Panel → Grid → *Pod pytest arguments*): Grid and Scheduler show each selectable dropdown or checkbox and preview the words (`Pod arguments: --env qa3 -m smoke`). Hidden rows apply their saved defaults. `POST /api/grid/runs` takes the picks as `pytest_args: {option: value \| true/false}`, checked against that list, and the runner passes them to pytest before the test ids |
| GET | `/api/grid/pods/<pod>/view`, `/api/grid/pods/<pod>/vnc` (WebSocket) | **Live view** of a runner pod's browser (a **👁 Live** button on live pods in the Grid tab's pod list and on running chunks in the run detail; opens a view-only noVNC popup). Only the person who started the run the pod is executing, or an admin. Pods must run with `GRID_LIVE_VIEW=1` (headed browser on Xvfb, x11vnc on port 5900); Amplify relays the viewer to the pod, so users never reach a pod directly |
| GET | `/api/grid/pods/<pod>/logs` | **Live Logs** beside Live for running chunks on live-view pods. The run owner or an admin can see the most recent 20,000 characters; pytest capture can delay output. Requires updated Amplify, coordinator, and runner images |
| POST | `/api/grid/runs` | Start a run `{tests, browsers, chunk_size[, repo_path, pytest_args]}`. `pytest_args` contains per-run choices for admin-configured pytest options, including an ordinary selectable `--env` argument when configured. With `repo_path` (the Executor's repo, its top-level folder) the answer also has `repo`, `sha`, `dirty` and `code_source`, and `warning` when the coordinator did not confirm them. A body or field of the wrong type is a JSON `400` |

### Scheduler

| GET | `/api/scheduler/jobs` | Shared schedule summaries with creator, ownership and next-run time. Full configuration and token hints are returned only to the owner |
| POST / PUT | `/api/scheduler/jobs[/<id>]` | Create or, as the owner, update a weekly calendar and/or external-hook schedule with selected tests, repo, browsers, chunk size and pytest arguments. A new hook secret is returned only once |
| DELETE | `/api/scheduler/jobs/<id>` | The owner deletes the schedule and its trigger history |
| POST | `/api/scheduler/jobs/<id>/run` | The owner queues the saved Grid configuration immediately |
| POST | `/api/scheduler/jobs/<id>/hook/rotate` | The owner revokes the old external hook and receives its replacement URL once |
| POST | `/api/scheduler/hooks/trigger` | Unauthenticated-by-cookie pipeline trigger; send the random secret in `X-Scheduler-Token`, never in the URL. Send `{ "inputs": { ... } }` only for fields the schedule's owner enabled. A fresh `Idempotency-Key` answers `202` with `reused:false`; retrying it answers `200` with the same execution's current status, run id and outcome plus `reused:true` |
| GET | `/api/scheduler/hooks/executions/<execution_id>` | Poll a hook-created execution with the same `X-Scheduler-Token`. While the run/report is pending it returns `report_status:pending` and `Retry-After:5`. Once ready it returns `report_status:ready`, an anonymous HTML `report_url`, `report_download_url` and `report_expires_at` |
| GET | `/api/scheduler/executions` | Shared recent trigger summaries; private error details and trigger keys are returned only to the owner |

Schedules and execution history live in Amplify's SQLite database on the `amplify-data` volume. All authenticated users can see schedule and trigger summaries, but only the owner (including when another user is an admin) can change, delete, manually run or rotate a schedule's hook. Repository paths, test ids, pytest arguments, notification settings and errors remain owner-only; scheduled runs use the owner's workspace. A background scheduler polls enabled weekly entries, atomically claims each time slot, and can run up to four due configurations concurrently. Pipeline hooks store only a SHA-256 token hash; secret tokens are shown once at creation/rotation and are sent in a header so they do not enter access logs. They do not expose repository paths, and can override only `tests`, `browsers`, `pytest_args` or `chunk_size` when the owner enables those inputs.
Scheduler tracks the actual coordinator run after launching. Once it is completed or cancelled, an optional completion email is sent to the schedule's configured recipients. The email report title can be set per schedule; it falls back to the schedule name. Messages are multipart: a table-based HTML summary includes the environment, browser(s), result metrics, run details, executed test-case names and report buttons, plus a plain-text fallback. Configure SMTP centrally in **Admin Panel → Server Config → Scheduler Email** (or `SMTP_HOST`, `SMTP_PORT`, `SMTP_USERNAME`, `SMTP_PASSWORD`, `SMTP_FROM_EMAIL`, `SMTP_FROM_NAME`, `SMTP_SECURITY`, `SMTP_TIMEOUT`, `AMPLIFY_PUBLIC_URL`). Delivery status is shared, while SMTP errors appear only to the owner; neither changes the Grid run result.

**How a Grid run gets its code and test data.** With `repo_path`, Amplify finds the repo's git top-level (it must be a git work tree, and not inside Amplify's data directory — except your own clones in your workspace), takes `HEAD`'s `sha`, builds `git archive --format=tar.gz <sha>` (at most 100 MiB and 100,000 entries — the runners' limits; committed symlinks are refused) and delivers it: unpacked into `GRID_CODE_DIR/<repo>/<sha>/` when that shared volume is set (`code_source: "volume"`), otherwise sent to the coordinator (`"coordinator"`, or `"cached"` when it already had that commit). The run carries `(repo, sha)`; each pod runs its tests from that immutable snapshot. Uncommitted and untracked files are never included (`dirty: true` warns). The pods run the snapshot with the Python packages baked into the runner image (`runner-requirements.txt`): a repo's own `requirements.txt` is not installed, so a package a test repo needs goes into that file and the runner images are rebuilt. Without `repo_path` the pods run the tests baked into their image, as before. The Test Data tab can switch between repository folders and a separate per-user `<workspace>/grid_test_data` folder. Whenever that Grid folder is non-empty, Amplify snapshots it at run start, the coordinator stores that run-specific archive, and each runner extracts it to the fixed path **`/tmp/grid_test_data`** before its chunk. Files left or modified there by test code are removed after the chunk and the next chunk starts from a fresh extraction. Pass that literal path as a folder in a test repo's own pytest argument when needed; Amplify deliberately does not rewrite pytest arguments.

- **Select the repo's top-level folder.** The pods unpack the whole repo and run from its top-level, so a sub-folder is refused with a `400` that names the top-level folder to select (the Grid tab shows the message).
- **The coordinator must be current.** Before packaging, Amplify asks the coordinator's `GET /api/config` for `features` and needs `"code-delivery"` in it, else `502` *"The Grid coordinator is too old for code delivery — update it"*. After `POST /api/runs` the coordinator must echo the same `repo` and `sha`; if not, the answer carries a `warning` and the tab shows it (the pods may then run their image's tests).

### Test Data

| Method | Route | Purpose |
|---|---|---|
| GET | `/api/testdata/tree?space=repo\|grid&folder=<folder>` | List folders and files in the active repository or the signed-in user's `grid_test_data` space |
| POST | `/api/testdata/upload` | Upload local files as `multipart/form-data` (`space`, `folder`, `files`); existing files are replaced atomically |
| DELETE | `/api/testdata/file` | Delete a named file from the validated repository or Grid test-data space |

**Shared volume (`GRID_CODE_DIR`).** Back it with a **ReadWriteMany** volume (an RWX PVC) mounted read-write in Amplify at `GRID_CODE_DIR` and **read-only** in every runner at its `GRID_CODE_ROOT` (the same folder). Amplify's uid needs write access to it (set the pod's `fsGroup`/`runAsUser` accordingly); the runners may run as any uid — Amplify creates `<repo>/` and each snapshot folder `0755` (files `0644`, or `0755` if executable) regardless of its umask, so they can read everything. A snapshot is up to 1 GiB unpacked and one is kept per distinct commit, so size the volume for the commits you expect inside the retention window. **Retention:** each run that uses a snapshot touches its folder, and after every delivery Amplify removes snapshot folders nobody has used for `GRID_CODE_RETENTION_DAYS` (default 30; `0` keeps them for ever) and half-extracted `.<sha>-*.tmp` folders older than a day. The pruning is bounded (at most 10 folders and 5 seconds per delivery, so a backlog clears over several runs), never touches the snapshot just used, never follows a symlink, and never leaves `GRID_CODE_DIR`.

### Dashboard

| Method | Route | Purpose |
|---|---|---|
| GET | `/api/dashboard` | Results, summaries, history (single repo) |
| GET | `/api/dashboard/overview` | Grid + local runs consolidated: KPIs, charts, pods, runs and `test_reports` grouped by test name across the filtered executions. Filters: `source`, `env`, `browser`, `pod`, `days` or `from`/`to`, `tz` |
| GET | `/api/dashboard/run/<source>/<id>` | One run's chunks, pods and per-test results (`source` = `grid` or `local`) |
| POST | `/api/dashboard/report-link` | Signed link to view a run's HTML report in the dashboard: `{source: "local" (default) or "grid", run_id, uid}` — a local run's (or test's) report, or a Grid run's Allure report |
| GET | `/rv/<token>/<file>` | Serves that report (signed, per-user, expires after an hour) |
| GET | `/api/report` | Report paths |
| GET | `/api/report/history` | History records |
| POST | `/api/report/history/clear` | Clear history |

**How the consolidated dashboard works.** Grid runs come from the coordinator configured in Admin Panel → Grid Coordinator (the same data as the Grid tab); local runs come from your Executor history. Filters apply to *chunks*, so choosing a browser or a pod counts only what that browser or pod executed, and a run stays in the view while any of its chunks matches. Finished Grid runs are cached; runs in flight refresh every few seconds. If the coordinator is unreachable the dashboard still shows your local runs and says why Grid data is missing. Logs are what each pod's pytest printed. HTML reports exist for local runs (Allure or single-file) and for Grid runs once any chunk has uploaded its Allure results: the coordinator builds one single-file Allure 3 report per run on first request (the first click can take a while — the button says *Generating report…*); it has one Allure *environment* per browser, so an **Environment** dropdown filters it and each test's **Environments** tab compares it across browsers. Amplify keeps what it downloaded in `<data dir>/grid_reports/<run>/<etag>/report.html`, asks again with the cached ETag so an unchanged report is not downloaded twice, and deletes entries unused for 7 days. Reports open in an in-page viewer through short-lived private links. The report viewer also offers **Copy share link** and **Download ZIP**. Share links are opaque, expire after seven days, contain no user id or server path, and can be opened by anyone without signing in. The ZIP includes only report web assets and excludes unsafe files/symlinks. A copied share link does not grant access to the rest of Amplify.

### Zephyr / Jira

| Method | Route | Purpose |
|---|---|---|
| GET | `/api/zephyr/config` | View config status (server-managed) |
| GET | `/api/zephyr/statuses` | Dynamic status list |
| GET | `/api/zephyr/projects` | List Jira projects |
| GET | `/api/zephyr/versions` | List versions |
| GET | `/api/zephyr/cycles` | List cycles |
| POST | `/api/zephyr/cycle` | Create cycle |
| GET | `/api/zephyr/folders` | List folders |
| POST | `/api/zephyr/folder` | Create folder |
| POST | `/api/zephyr/executions/add` | Add tests to cycle |
| GET | `/api/zephyr/executions` | List executions |
| POST | `/api/zephyr/bulk-results` | Bulk status update |

### File Manager (admins only — 403 for everyone else)

| Method | Route | Purpose |
|---|---|---|
| GET | `/api/fm/browse` | List directory |
| GET | `/api/fm/read` | Read file |
| POST | `/api/fm/save` | Write file |

### Jira Hub

| Method | Route | Purpose |
|---|---|---|
| GET | `/api/insights/status` | Streamlit process status |
| POST | `/api/insights/start` | Start Streamlit |
| POST | `/api/insights/stop` | Stop Streamlit |
| GET | `/api/insights/open` | Sign the current user in to Insights and redirect there (embedded tab and **↗ New tab**) |
| GET | `/api/insights/options` | Which Insights options/views the admin enabled (read-only, for a separately deployed Insights) |

**Key links, carry-forward and card colours.**
- **Key links.** In a Table report (builder preview, dashboard, full screen) and in the Data view, the **Key** column is a link to the issue: the dataset's Jira URL, a `/` and the key (`/browse` is added unless the URL already ends with it). It is an ordinary link in your own browser: it opens Jira in a new tab on your machine and never goes back to the Insights server. Nothing is linked when the dataset has no Jira URL (an uploaded export), when it isn't a plain `http(s)` address, or when a "Key" column holds anything but issue keys. CSV and Excel keep the plain keys.
- **Carry-forward by sprint.** An issue lists every sprint it has been in, oldest first; it was carried forward out of each of them except the last. Insights derives a multi-value column **Carried Forward From** from that (also for datasets pulled earlier, without a re-pull), so counting by it puts an issue under every sprint it left. **Sprint Reports** gets two reports from it, *Stories carried forward, by sprint* and *Defects carried forward, by sprint* (bugs and defects), added once to each workspace; in the Report Builder the column works like any other, e.g. with *Issue Type* as the series. A dataset on a custom board picks them up through **🧩 Reports**. An issue's last sprint is never counted (nothing follows it yet), and sprints are taken in the order Jira lists them.
- **Card colours.** Under **✎ Edit tiles** each KPI tile has a **Colour** and a **Card style**: *Plain* (the neutral card, the colour only tints the icon; every existing tile), *Full colour* or *Gradient* (the card is filled with the colour). On a filled card the figure, label and icon take white or near-black, whichever reads better on that fill, so the number is never the colour of its box.

**How sign-in to Insights works.** Insights never trusts its URL for identity. Opening it — embedded or in a new tab — goes through `/api/insights/open`: QEA checks your session and redirects to Insights with a signed token (`?sso=…`) that is valid for 60 seconds, usable once, and removed from the address bar on arrival. Two things follow: QEA and Insights must share `JWT_SECRET_KEY` (see below), and **refreshing a New tab returns to Insights' own sign-in form**, because the link it opened with was single-use — reopen it from QEA, or sign in there.

---

## Environment Variables

| Variable | Required | Default | Description |
|---|---|---|---|
| `JWT_SECRET_KEY` | **Yes** (in containers) | generated | Signing key for sessions and for the Jira Hub sign-in link. Set it explicitly in any real deployment. If unset, a random key is generated once and stored in the data directory, so QEA and Insights on the same host or volume agree automatically. **Insights deployed separately must be given the same value as QEA**, otherwise sign-in from QEA is refused |
| `INSIGHTS_PUBLIC_URL` | When Insights has its own address | `http(s)://<host>:8501` | Browser-facing URL of Jira Hub — where the Insights tab and **↗ New tab** send the user: a full URL, or a path on QEA's own host such as `/jira-hub` (OpenShift/Kubernetes manifests) |
| `INSIGHTS_INTERNAL_URL` | When Insights is its own pod | — | Where QEA reaches the Insights service, e.g. `http://jira-hub:8501/jira-hub`. Set, QEA only checks its health there and never starts a Streamlit process of its own |
| `STREAMLIT_SERVER_BASE_URL_PATH` | On the Jira Hub pod, under a path | — | e.g. `jira-hub`: Jira Hub serves its pages, assets, WebSocket and health check under `/jira-hub/` |
| `CONTAINER` | Yes | `1` | Set by Dockerfile |
| `PORT` | No | `8080` | Flask listen port |
| `ALLURE3_BIN` | No | `/usr/local/bin` (image) | Where the Allure 3 CLI is: the folder `npm install -g allure` installs into (what `echo $(npm config get prefix)/bin` prints) or the executable. The image ships Node, npm and the CLI and sets this. It is the default for each user's **Allure 3 binary path** (`allure3_bin`, Config → Allure) when that is empty; a path saved there wins. Where it is set, Allure 3 is also the default report format for new users (Allure 2 needs Java, which the image does not include). |
| `JIRA_URL` | No | — | Jira instance URL |
| `JIRA_USERNAME` | No | — | Atlassian email |
| `JIRA_API_TOKEN` | No | — | Atlassian API token |
| `ZEPHYR_ACCESS_KEY` | No | — | Zephyr access key |
| `ZEPHYR_SECRET_KEY` | No | — | Zephyr secret key |
| `ZEPHYR_ACCOUNT_ID` | No | — | Atlassian account ID |
| `ADMIN_BOOTSTRAP_TOKEN` | No | — | One-time admin promotion token |
| `INSIGHTS_PORT` | No | `8501` | Streamlit port |
| `QEA_API_URL` | No | — | Set on a separately deployed Insights service (own disk, e.g. Render) to the QEA base URL. Insights then signs users in through QEA and reads the admin's Insights option settings from it. Not needed when both share a data volume |
| `GRID_COORDINATOR_URL` | No | — | Default for the distributed grid coordinator, e.g. `http://central-coordinator-svc:8000`; enables the Grid tab. A URL saved in Admin Panel → Grid Coordinator overrides it |
| `GRID_API_TOKEN` | No | — | Default shared secret sent to the coordinator as `X-API-Token`; a token saved in the Admin Panel overrides it |
| `GRID_CODE_DIR` | No | — | The shared tests-store volume, mounted read-write in Amplify and read-only on the Grid runners (their `GRID_CODE_ROOT`). Snapshots of a repo's committed state are unpacked into `<dir>/<repo>/<sha>/`. If unset, Amplify uploads snapshots to the coordinator instead. Per-run Grid test-data snapshots do not use this volume; runners download them from the coordinator to `/tmp/grid_test_data`. |
| `GRID_CODE_RETENTION_DAYS` | No | `30` | Snapshots in `GRID_CODE_DIR` that no run has used for this many days are deleted (opportunistically, after each delivery). `0` keeps them for ever. See *Shared volume* under Grid |
| `SMTP_HOST` / `SMTP_PORT` | No | — / `587` | Scheduler SMTP server and port. Admin Panel → Server Config can override these |
| `SMTP_USERNAME` / `SMTP_PASSWORD` | No | — | Optional SMTP login |
| `SMTP_FROM_EMAIL` / `SMTP_FROM_NAME` | No | — / `<project name> Scheduler` | Sender identity for schedule completion messages |
| `AMPLIFY_PROJECT_NAME` | No | `Amplify QEA Grid` | Initial project name when Admin Panel → Server Config has not saved one. Admin-saved branding takes precedence |
| `SMTP_SECURITY` | No | `starttls` | `starttls`, `ssl`, or `none` |
| `SMTP_TIMEOUT` | No | `20` | SMTP timeout in seconds (`5`–`120`) |
| `AMPLIFY_PUBLIC_URL` | No | — | Optional public base URL used for Amplify and shared-report links in completion emails |

---

## Security

- **Passwords**: bcrypt with 12 rounds; 6–72 bytes. Changing one needs the current password. Existing sign-in sessions are *not* ended by a change (tokens are stateless and last 24 hours) — except that a reset immediately restricts them to changing the password
- **Tokens**: JWT (HS256, 24-hour expiration, httpOnly cookies)
- **User isolation**: filesystem-level workspace separation
- **Credentials**: server-level only, never in user config, masked in API responses
- **Disabled accounts**: rejected at auth middleware level
- **Admin-only**: credential management, user management, activity log
- **Activity logging**: all logins, registrations, and admin actions recorded with IP

### Product branding

An admin can set the project name and upload a PNG, JPEG, or WebP logo under **Admin Panel → Server Config → Product branding**. The setting is global: QEA's sign-in and app pages, dynamic browser titles, Jira Hub, and Scheduler email use it. Uploaded files are limited to 2 MiB and 4096 × 4096 pixels. Both `server_config.json` and the logo under `/app/data/branding/` must remain on the persistent Amplify volume; QEA and Jira Hub use the same data volume in the provided deployment manifests.

---

## Deployment Guides

- [OpenShift with JFrog Artifactory](opns/README.md)
- [Kubernetes](k8s/README.md)
- [Docker guide](docs/DOCKER.md)

---

## Licence

MIT
