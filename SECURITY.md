# Security Policy

## Supported versions

The latest released 1.x. Fixes are issued from `main`; there are no
long-lived maintenance branches.

## Reporting a vulnerability

Use GitHub's private reporting:
[Report a vulnerability](https://github.com/nohchang/transactional-boundary/security/advisories/new).
Please do not open a public issue first.

Expect an acknowledgement within a week. This is a single-maintainer project,
so a fix timeline comes with the acknowledgement rather than before it.

## What is in scope

This package sits on the transaction boundary, so the failures worth reporting
are ones about **data integrity**, not only about code execution:

- A write that commits when the boundary rules say it must not, or is
  discarded when they say it must survive.
- A `read_only=True` boundary that lets a write through.
- A boundary that adopts uncommitted state it did not create.
- A static checker rule that stays silent on a violation it claims to catch —
  a false negative, which is the shape that lets a real defect ship.

A false *positive* from the checker is a bug, but a normal one: open a regular
issue for it.
