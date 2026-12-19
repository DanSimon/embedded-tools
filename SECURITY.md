<!-- Security policy: how to report a vulnerability in Embedded Tools (pytest-hwi, probectl, boardspec,
boardspec-macros and edeploy), and what counts as one. -->

# Security policy

## Supported versions

Only the latest release gets fixes.

## Reporting a vulnerability

Report it privately through
[GitHub's private vulnerability reporting](https://github.com/DanSimon/embedded-tools/security/advisories/new)
(**Report a vulnerability** on the repository's Security tab). Please don't open a public issue for it. This is a
hobby project, so there is no promised response time.

## Scope

The tools drive real hardware with the permissions of the user who runs them: by design, they flash and erase boards,
run `probe-rs` and `cargo`, and run the commands they are given (`probectl run`, the tests under pytest). Leases are
`flock`ed files that keep one user's own clients from using a board at the same time; they don't protect a board from
other users of the machine. `probectl serve` has no authentication: anything that can reach the address it listens
on can use its page (see probectl's README, "Web UI"). None of that is a vulnerability.

A tool doing something its user didn't ask for is one. For example:

- writing or deleting files outside the inventory, the lock directory and the outputs it was asked for (a result
  file, a build directory)
- sending a token to a host other than its own: `hwi publish` sends `GH_TOKEN` / `GITHUB_TOKEN` only to
  `api.github.com`, and `GH_ENTERPRISE_TOKEN` / `GITHUB_ENTERPRISE_TOKEN` only to the host `HWI_GITHUB_API` names
- `probectl serve` acting on a request that a page on another site sent through the user's browser
- data it reads (a board spec, the inventory, a lock file, a probe's answers) making it run a command its user
  didn't give, rather than only filling in the values of the build, flash or test it was asked for
