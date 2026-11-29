# PRGuard Architecture

PRGuard is an autonomous, self-healing PR review and sandboxed CI/CD agent. GitHub `pull_request.opened` and `pull_request.synchronize` webhooks trigger asynchronous validation. PR code is untrusted: it is tested in an isolated Docker sandbox, a bounded automated repair is attempted when tests fail, and a final review is posted as a GitHub PR comment.

PRGuard never commits, pushes, or merges agent changes. Output is a PR comment only.

## Core Decisions

- **PostgreSQL is the source of truth.** The accepted job and a transactional outbox event are committed before `202 Accepted` is returned.
- **Redis is a dispatch queue, not a durable record.** An outbox dispatcher enqueues the job ID into Redis, and an ARQ worker consumes it. Workers must tolerate duplicate delivery.
- **Trusted code and untrusted code are separated.** The worker fetches the exact PR head SHA on the host. The sandbox runs with `--network none`, so it cannot clone code or download dependencies. Repository credentials stay in the trusted host/worker.
- **Test failures and infrastructure failures are different.** Deterministic test failures consume patch attempts (max 3). Infrastructure failures follow a separate bounded retry policy and never consume patch attempts.
- **One sandbox job at a time** until load testing proves more is safe.

## Components

- **GitHub**: sends webhooks, receives the final PR comment via REST API.
- **Nginx**: public HTTPS ingress and TLS termination.
- **FastAPI**: verifies `X-Hub-Signature-256` (HMAC-SHA256 over the raw body), validates the event, deduplicates on `X-GitHub-Delivery`, persists job and outbox, returns `202 Accepted`.
- **PostgreSQL**: jobs, outbox, retries, execution metrics, token usage, audit events, report and publication status.
- **Outbox dispatcher**: moves committed outbox events into Redis/ARQ.
- **Redis**: ARQ dispatch queue.
- **ARQ worker (trusted)**: checks out the PR head SHA, runs sandboxes, drives the LangGraph workflow, publishes the comment.
- **Docker sandbox (untrusted)**: fresh, ephemeral container per test run or patch verification. Force-removed after execution.
- **LangGraph agents**: Code Reviewer (tests pass), Analyzer, Patch Generator, and Verifier (tests fail).
- **External LLM APIs**: used by the agents so no local model is hosted.

## Sandbox Policy

| Control | Setting |
|---|---|
| Network | `--network none` |
| Memory | `--memory="256m"` |
| CPU | `--cpus="0.5"` |
| Filesystem | `--read-only`, writable bounded `/tmp` |
| Privileges | all Linux capabilities dropped, `no-new-privileges` |
| Docker socket | not mounted |
| Secrets | not mounted or injected |
| Lifecycle | fresh container per run, force-removed afterwards |

**Diagram legend:** 🔵 trusted application services · 🟡 persistent data · 🟠 queue · 🟣 AI agents · 🔴 untrusted sandbox · 🟢 outcome · ⚫ external systems

## 1. Main System Architecture

```mermaid
%%{init: {"theme": "base", "themeVariables": {"fontFamily": "Inter, Segoe UI, Helvetica, sans-serif", "fontSize": "14px", "lineColor": "#57606a"}, "flowchart": {"curve": "basis", "nodeSpacing": 45, "rankSpacing": 55}}}%%
flowchart TD
    classDef ext fill:#24292f,stroke:#0d1117,stroke-width:2px,color:#ffffff
    classDef edge fill:#0969da,stroke:#054da7,stroke-width:2px,color:#ffffff
    classDef app fill:#ddf4ff,stroke:#0969da,stroke-width:2px,color:#0a3069
    classDef data fill:#fff8c5,stroke:#bf8700,stroke-width:2px,color:#4d2d00
    classDef queue fill:#ffebe9,stroke:#cf222e,stroke-width:2px,color:#82071e
    classDef sandbox fill:#ffd8d3,stroke:#cf222e,stroke-width:3px,stroke-dasharray:6 4,color:#82071e
    classDef agent fill:#fbefff,stroke:#8250df,stroke-width:2px,color:#3b1b78
    classDef out fill:#dafbe1,stroke:#1a7f37,stroke-width:2px,color:#0a3622
    linkStyle default stroke:#57606a,stroke-width:2px

    GH(["🐙 GitHub<br/>pull_request opened / synchronize"]):::ext
    NGX["🔒 Nginx<br/>TLS termination"]:::edge
    API["⚡ FastAPI<br/>HMAC-SHA256 verification<br/>event validation · delivery-ID dedup"]:::app
    PG[("🐘 PostgreSQL<br/>jobs · outbox · audit<br/>metrics · reports")]:::data
    DISP["📤 Outbox dispatcher"]:::app
    RQ[("🟥 Redis<br/>ARQ queue")]:::queue
    W["⚙️ ARQ worker<br/>trusted · one job at a time"]:::app
    CO["📥 Trusted checkout<br/>exact PR head SHA"]:::app
    SB{{"🧪 Ephemeral Docker sandbox<br/>--network none · pytest"}}:::sandbox

    subgraph LG["🤖 LangGraph agents"]
        REV["🔍 Code Reviewer"]:::agent
        ANA["🧠 Analyzer"]:::agent
        PAT["🩹 Patch Generator"]:::agent
        VER["✅ Verifier"]:::agent
    end

    SB2{{"🧪 Fresh sandbox<br/>patch verification"}}:::sandbox
    PUB(["💬 GitHub REST API<br/>PR comment"]):::out

    GH ==>|"HTTPS webhook"| NGX
    NGX ==> API
    API ==>|"job + outbox, one transaction"| PG
    API -.->|"202 Accepted"| GH
    PG ==> DISP
    DISP ==>|"enqueue job ID"| RQ
    RQ ==> W
    W ==> CO
    CO ==> SB
    SB -.->|"test result"| W
    W ==>|"tests pass"| REV
    W ==>|"tests fail"| ANA
    ANA ==> PAT
    PAT ==> VER
    VER ==> SB2
    SB2 -.->|"verification result"| VER
    REV -->|"findings"| PG
    VER -->|"verified diff or failure"| PG
    PG -->|"report"| W
    W ==> PUB
    PUB -.-> GH

    style LG fill:#f6f0ff,stroke:#8250df,stroke-width:2px,stroke-dasharray:5 4,color:#3b1b78
```

## 2. Deployment and Trust Boundaries

```mermaid
%%{init: {"theme": "base", "themeVariables": {"fontFamily": "Inter, Segoe UI, Helvetica, sans-serif", "fontSize": "14px", "lineColor": "#57606a"}, "flowchart": {"curve": "basis", "nodeSpacing": 45, "rankSpacing": 55}}}%%
flowchart TD
    classDef ext fill:#24292f,stroke:#0d1117,stroke-width:2px,color:#ffffff
    classDef edge fill:#0969da,stroke:#054da7,stroke-width:2px,color:#ffffff
    classDef app fill:#ddf4ff,stroke:#0969da,stroke-width:2px,color:#0a3069
    classDef data fill:#fff8c5,stroke:#bf8700,stroke-width:2px,color:#4d2d00
    classDef queue fill:#ffebe9,stroke:#cf222e,stroke-width:2px,color:#82071e
    classDef sandbox fill:#ffd8d3,stroke:#cf222e,stroke-width:3px,stroke-dasharray:6 4,color:#82071e
    classDef secret fill:#fff1e5,stroke:#bc4c00,stroke-width:2px,color:#4d2d00
    classDef engine fill:#eaeef2,stroke:#57606a,stroke-width:2px,color:#24292f
    linkStyle default stroke:#57606a,stroke-width:2px

    GH(["🐙 GitHub"]):::ext
    NET(["🌐 Public internet"]):::ext
    LLM(["🧠 External LLM APIs"]):::ext

    subgraph HOST["☁️ AWS EC2 host · 1 GB t2.micro / t3.micro class"]
        subgraph PUBLIC["🌍 Public ingress"]
            NGX["🔒 Nginx<br/>443 HTTPS"]:::edge
        end

        subgraph PRIVATE["🔐 Docker Compose private network · no public ports"]
            API["⚡ FastAPI"]:::app
            DISP["📤 Outbox dispatcher"]:::app
            W["⚙️ ARQ worker<br/>trusted"]:::app
            RQ[("🟥 Redis")]:::queue
            PG[("🐘 PostgreSQL")]:::data
        end

        SEC["🔑 Secrets<br/>webhook secret · GitHub credentials<br/>LLM API keys"]:::secret
        DE["🐳 Host Docker Engine"]:::engine

        subgraph ISO["🚫 Isolation boundary · untrusted"]
            SB{{"🧪 Ephemeral sandbox<br/>--network none<br/>256 MB · 0.5 CPU · read-only<br/>no Docker socket · no secrets"}}:::sandbox
        end
    end

    GH ==>|"webhook over HTTPS"| NET
    NET ==> NGX
    NGX ==> API
    API ==> PG
    DISP --> PG
    DISP ==> RQ
    RQ ==> W
    W --> PG
    SEC -.->|"injected into"| API
    SEC -.->|"injected into"| W
    W ==>|"create / remove containers"| DE
    DE ==>|"runs"| SB
    W -->|"agent calls"| LLM
    W ==>|"REST comment"| GH

    style HOST fill:#f6f8fa,stroke:#57606a,stroke-width:2px,color:#24292f
    style PUBLIC fill:#ddf4ff,stroke:#0969da,stroke-width:2px,stroke-dasharray:5 4,color:#0a3069
    style PRIVATE fill:#eef9ff,stroke:#0969da,stroke-width:2px,stroke-dasharray:5 4,color:#0a3069
    style ISO fill:#fff0ee,stroke:#cf222e,stroke-width:3px,stroke-dasharray:8 4,color:#82071e
```

Secrets are available only to the trusted FastAPI and worker services. The sandbox receives neither secrets nor the Docker socket, and has no network path out. The worker controls the Docker Engine and is therefore a trusted, root-equivalent component.

## 3. LangGraph Agent Workflow

```mermaid
%%{init: {"theme": "base", "themeVariables": {"fontFamily": "Inter, Segoe UI, Helvetica, sans-serif", "fontSize": "14px", "lineColor": "#57606a", "primaryColor": "#ddf4ff", "primaryBorderColor": "#0969da", "primaryTextColor": "#0a3069", "noteBkgColor": "#fff8c5", "noteBorderColor": "#bf8700", "noteTextColor": "#4d2d00"}}}%%
stateDiagram-v2
    classDef work fill:#ddf4ff,stroke:#0969da,stroke-width:2px,color:#0a3069
    classDef agent fill:#fbefff,stroke:#8250df,stroke-width:2px,color:#3b1b78
    classDef infra fill:#fff1e5,stroke:#bc4c00,stroke-width:2px,color:#4d2d00
    classDef done fill:#dafbe1,stroke:#1a7f37,stroke-width:2px,color:#0a3622

    state "📥 Checkout PR head SHA" as Checkout
    state "🧪 Initial pytest run" as InitialTests
    state "🔍 Code Reviewer" as CodeReview
    state "🧠 Analyzer" as Analyzer
    state "🩹 Patch Generator" as PatchGen
    state "✅ Verifier · fresh sandbox" as Verifier
    state "🔁 Infrastructure retry" as InfraRetry
    state "💬 Publish PR comment" as Publish
    state AttemptCheck <<choice>>

    [*] --> Checkout
    Checkout --> InitialTests

    InitialTests --> CodeReview: tests pass
    CodeReview --> Publish: security and quality findings

    InitialTests --> Analyzer: deterministic test failure
    Analyzer --> PatchGen
    PatchGen --> Verifier: unified diff accepted
    Verifier --> AttemptCheck: verification result

    AttemptCheck --> Publish: verified diff
    AttemptCheck --> Analyzer: still failing and attempts below 3
    AttemptCheck --> Publish: still failing at 3 attempts, report unverified

    InitialTests --> InfraRetry: infrastructure failure
    Verifier --> InfraRetry: infrastructure failure
    InfraRetry --> InitialTests: retry initial run
    InfraRetry --> Verifier: retry verification
    InfraRetry --> Publish: infra retries exhausted, report infra failure

    Publish --> [*]

    note right of InfraRetry
        Separate bounded retry policy.
        Does not consume patch attempts
        and is not treated as a code failure.
    end note

    note right of AttemptCheck
        Maximum 3 patch-verification attempts.
    end note

    class Checkout,InitialTests work
    class CodeReview,Analyzer,PatchGen,Verifier agent
    class InfraRetry infra
    class Publish done
```

## 4. End-to-End Sequence

```mermaid
%%{init: {"theme": "base", "themeVariables": {"fontFamily": "Inter, Segoe UI, Helvetica, sans-serif", "fontSize": "14px", "actorBkg": "#ddf4ff", "actorBorder": "#0969da", "actorTextColor": "#0a3069", "actorLineColor": "#8c959f", "signalColor": "#57606a", "signalTextColor": "#57606a", "noteBkgColor": "#fff8c5", "noteBorderColor": "#bf8700", "noteTextColor": "#4d2d00", "activationBkgColor": "#ddf4ff", "activationBorderColor": "#0969da"}}}%%
sequenceDiagram
    autonumber

    box rgba(87,96,106,0.18) ⚫ External
        participant GH as 🐙 GitHub
    end
    box rgba(9,105,218,0.14) 🔵 Public ingress
        participant NGX as 🔒 Nginx
    end
    box rgba(26,127,55,0.12) 🟢 Trusted services
        participant API as ⚡ FastAPI
        participant PG as 🐘 PostgreSQL
        participant DISP as 📤 Outbox dispatcher
        participant RQ as 🟥 Redis / ARQ
        participant W as ⚙️ Worker
        participant AG as 🤖 LangGraph agents
    end
    box rgba(207,34,46,0.14) 🔴 Untrusted
        participant SB as 🧪 Docker sandbox
    end

    rect rgba(9,105,218,0.08)
        Note over GH,PG: Accept
        GH->>NGX: pull_request opened or synchronize (HTTPS)
        NGX->>API: forward request
        API->>API: verify X-Hub-Signature-256 (HMAC-SHA256, raw body)
        API->>API: validate event and check X-GitHub-Delivery
        API->>PG: commit job + outbox event (one transaction)
        API-->>GH: 202 Accepted
    end

    rect rgba(191,135,0,0.08)
        Note over DISP,W: Dispatch
        DISP->>PG: read pending outbox events
        DISP->>RQ: enqueue job ID
        RQ->>W: deliver job ID (duplicates tolerated)
        W->>PG: load job, mark running
    end

    rect rgba(207,34,46,0.07)
        Note over W,SB: Execute
        W->>W: fetch exact PR head SHA (outside sandbox)
        W->>SB: run pytest (network none, resource limits)
        SB-->>W: test result
        W->>PG: persist metrics and audit events
    end

    rect rgba(130,80,223,0.08)
        Note over W,AG: Review or repair
        alt tests pass
            W->>AG: Code Reviewer
            AG-->>W: security and quality findings
        else deterministic test failure
            loop up to 3 patch-verification attempts
                W->>AG: Analyzer then Patch Generator
                AG-->>W: unified diff
                W->>SB: verify diff in fresh sandbox
                SB-->>W: verification result
            end
            AG-->>W: verified diff or unverified failure report
        else infrastructure failure
            W->>W: bounded infra retry (no patch attempt consumed)
        end
    end

    rect rgba(26,127,55,0.08)
        Note over W,GH: Report
        W->>PG: persist report, token usage, status
        W->>GH: post PR comment (GitHub REST API)
        W->>PG: record publication status
    end
```

## Operational Constraints

- Initial target: one EC2 `t2.micro`/`t3.micro`-class 1 GB host running Docker Compose with Nginx, FastAPI, Redis, PostgreSQL, and one ARQ worker.
- Concurrency is limited to one sandbox job until load testing shows more is safe.
- Cost is not zero by default. AWS Free Tier eligibility and AWS/external LLM charges depend on account, region, and usage.