# Agent brief: agience-crystal

Read this before changing anything here. [CONTRIBUTING.md](CONTRIBUTING.md) is the same guide for
people.

## What this repository is

Crystal is the gateway: it maps a request, by its content type, to the service that owns it, and
carries identity, topology, the type registry and the MCP client. [README.md](README.md) says how
to install and run it. `pip install agience-crystal` is the contract alone; the `[service]` extra
is what a running gateway needs.

## Run the tests

No keys, accounts or services are needed.

```bash
python -m venv .venv && . .venv/bin/activate    # Windows: py -m venv .venv; .venv\Scripts\activate
pip install -e '.[service,ontology,dev]' agience-mantle agience-ember
python -m pytest -q src tests
```

A few tests check Crystal against a real Mantle store and the agent runtime (`agience-ember`); the
install line adds both, as neither is a dependency of the package itself.

## Where the design lives

The specification is in [agience-pharos](https://github.com/Agience/agience-pharos):

- `design/architecture.md` and `design/components.md`: what each part of Agience is for.
- `features/routing-tenancy-and-docs.md`: how a call reaches a service, and for whom.
- `features/prism-protocol.md`: how a service and its callers speak.
- `features/transport-bound-auth.md`: how a caller proves who it is.

A change that disagrees with the design changes the design document in the same pull request, or
says why the design is wrong.

## Rules for a change

- A fix comes with a test that fails before it and passes after.
- Prefer removing or generalizing the code that failed over adding a special case for one input.
- The base install stays the contract: a module outside the `[service]` line imports only
  `agience-prism` and the standard library.
- Docstrings and comments say what the code does now, not how it got there.
- Plain language and short sentences, in code, docs and commit messages.
- No secrets, keys, tokens, email addresses, host names or personal data in code, tests, fixtures
  or logs. Tests use generated keys and made-up names.
- Sign off each commit (`git commit -s`) for the [DCO](https://developercertificate.org/).
