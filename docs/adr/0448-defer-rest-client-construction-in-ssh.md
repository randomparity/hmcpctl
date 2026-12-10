# ADR 0448 — Load the REST client when SSH selectors construct it

## Status

Accepted.

## Context

SSH console capture reads its client's configuration. SSH name resolution can borrow a
client or accept an HMC configuration and own a REST session. Importing either SSH module
formerly loaded the concrete REST implementation even for callers parsing console bytes.

## Decision

Use postponed client annotations in the console and selector modules. Import the concrete
constructor inside the existing configuration branches for UUID lookup and named-partition
hold verification. Those branches continue to own session entry and exit. A borrowed client
stays with its caller. A selector with enough information to return immediately needs no
REST session.

## Consequences

The SSH modules can be imported independently of the concrete client. Configuration-based
calls still use the same constructor, identity lookup and transport fallback. Hold checks
continue at the boundaries established by [ADR 0193](0193-host-handoff-external-management-hold.md).

A new client protocol would duplicate methods already typed on the identity helpers. The
postponed annotations keep their static signatures. Tests that substitute the constructor
patch it in the client module that defines it.
