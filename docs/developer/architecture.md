# Architecture

## Deployment overview

```mermaid
%%{init: {"themeVariables": {"fontSize": "18px"}, "flowchart": {"nodeSpacing": 30, "rankSpacing": 35}}}%%
flowchart TB
    LMS["Learning management system"]
    JH["JupyterHub"]

    subgraph User["User environment"]
        Lab["JupyterLab extension"]
        Server["Jupyter Server extension"]
        Files[("User workspace")]

        Lab -->|"local API"| Server
        Server <-->|"files"| Files
    end

    BG["BitsyGrader service"]
    State[("Database and assignment assets")]
    Executor["Isolated executor"]

    LMS -->|"LTI 1.3 launch"| JH
    JH -->|"starts user server"| Server
    Server -->|"authenticated requests"| BG
    BG <-->|"rosters and grades"| LMS
    BG <-->|"persistent state"| State
    BG <-->|"grading jobs and results"| Executor
```

The browser never calls the central service directly. Requests go through the Jupyter Server extension, which authenticates them with the JupyterHub service token and performs workspace file operations locally.


## Components

### JupyterLab extension

The TypeScript extension contributes course and assignment widgets, Zustand-backed client state, an assignment wizard, and an overlay for editing nbgrader cell metadata. It calls the local Jupyter Server rather than the central service directly.

### Jupyter Server extension

The lab extension is both a proxy and a workspace adapter. It forwards JSON operations using the JupyterHub service token. Fetch operations unpack the service’s tar.gz bundle into the current workspace; creation and submission operations read selected local files and upload them as multipart requests.

### Central service

The Tornado service authenticates requests through `HubAuthenticated`. Repositories create a short-lived SQLAlchemy session for each operation. Alembic upgrades the database at startup when `DatabaseConfig.auto_migrate` is enabled.

### Autograding

The API enqueues a grading job in the database. Consumers claim a job with a renewable lease. Each attempt has a fresh token in `grading_jobs.locked_by`, even when the same worker reclaims a job. Completion checks that token and the active lease before replacing grades. The job transition, cell grades, submission status, and optional LTI outbox entry commit together. A late result cannot revive an archived submission or change a replacement attempt’s grades.

The combined service and standalone worker use the same scheduler and grading code. See [process configuration](../user/configuration.md#separate-api-and-worker-processes).
