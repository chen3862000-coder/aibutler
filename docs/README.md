# AIButler Documentation

This directory contains all AIButler project documentation. The root [`README.md`](../README.md) is the external entry point; use the index below for design, operations, and verification details.

## Design

- [Architecture](ARCHITECTURE.md): target system architecture, component responsibilities, multi-tenancy, identity, metering, deployment profiles, and security principles.
- [Implementation Plan](IMPLEMENTATION_PLAN.md): staged milestones M0-M11, deliverables, acceptance criteria, and exit gates.
- [Implementation Status](IMPLEMENTATION_STATUS.md): verified scope, live-cluster evidence, and explicit non-claims for the current research implementation.
- [Decision Records](decisions/): architecture decision records for gateway routing and the local operator stack.

## Operations

- [Local Setup](LOCAL_SETUP.md): macOS/Docker Desktop prerequisites, model artifacts, host runtime, and cluster installation.
- [KServe Installation](KSERVE.md): version-pinned KServe Standard installation and in-cluster model samples.
- [Runbook](RUNBOOK.md): health checks, alerts, common failure modes, and recovery procedures.
- [RBAC](RBAC.md): system and tenant role definitions.
- [Verify Tenant Setup](VERIFY_TENANT_SETUP.md): end-to-end tenant, model-grant, and authorization verification.
- [Tenant Isolation Options](TENANT_ISOLATION_OPTIONS.md): shared-gateway, per-tenant backend, and dedicated-gateway isolation profiles with trade-offs.

## Diagrams

Architecture and sequence diagrams live in [`diagrams/`](diagrams/). The PNGs are rendered from `diagrams/render-diagrams.swift` on macOS:

```sh
swift docs/diagrams/render-diagrams.swift docs/diagrams
```

## Source of Truth

Executable configuration, pinned versions, and automated tests take precedence over prose as the repository evolves. Planned capabilities are kept separate from the verified behavior recorded in [Implementation Status](IMPLEMENTATION_STATUS.md).
