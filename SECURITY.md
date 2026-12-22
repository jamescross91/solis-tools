# Security policy

## Supported versions

Security fixes are made for the latest released version. Users should upgrade
with Homebrew or install the latest source release before reporting an issue.

## Reporting a vulnerability

Do not open a public issue for a suspected vulnerability. Use
[GitHub private vulnerability reporting](https://github.com/jamescross91/solis-tools/security/advisories/new)
to share:

- the affected version and platform
- reproduction steps or a proof of concept
- the expected impact
- any suggested mitigation

The maintainer will acknowledge a report as soon as practical, investigate it
privately and coordinate disclosure and a release when necessary. Please avoid
publishing details until a fix or agreed disclosure date is available.

Telemetry is read-only by default. Dynamic Grid Voltage Control is off by
default and introduces one tightly constrained write capability: the typed
import actuator may write raw holding-register PDU address 43488 with FC06 after
the user explicitly enables the feature. It captures the live value first,
verifies every write with FC03 and ownership-checks before restoring the
baseline. The typed export actuator for 43074 is present but runtime writes are
blocked until this installation is live-validated.

Baseline restoration also requires fresh, recovered telemetry. Writes are
journalled durably before transmission and ambiguous responses are reconciled
before further commands. Endpoint-scoped journals and an operating-system lock
prevent conflicting controller instances using the same host/port/unit spelling;
the lock does not coordinate other Modbus software or alternative host aliases.
Invalid or unidentified recovery records must not be discarded to bypass checks.

There is no general-purpose Modbus writer. A report that shows writes to any
other address, writes while control is disabled, bypass of the export gate,
exposure of credentials, or execution of untrusted output should be treated as
security-sensitive.

Hub mode in the menu bar keeps the hub's token and any Cloudflare Access
credentials in the Keychain. A report that shows either reaching a log,
`UserDefaults` or a host the user did not choose, or Hub mode starting a local
poller, should be treated as security-sensitive. The hub server is maintained
separately; report hub vulnerabilities through the same private channel.

Over an http address, Hub mode sends the token, and anything typed into a
sign-in form, only after the hub at that numeric address has proved it holds
the token and has named that address as its own. A report that shows either
sent to a device that has not, other than in the cases below, should be treated
as security-sensitive. These are known limits:

- http is not encrypted. The token crosses the home network in clear with every
  request, and the Hypervolt password and Octopus key do while signing in.
  Someone who can listen in on that network, or put themselves in the middle of
  it, can read them, and can use the token from anywhere through the hub's
  public address. https or Tailscale avoids this. If the token may have been
  read, make a new one on the hub with `solis-hub token new`.
- A hub not yet updated proves only that it holds the token, not where it is. At
  a typed address that is accepted, so a hostile network that owns the address
  and passes the question on to that hub is still sent the token. Update the
  hub.
- A compromised device inside the home can obtain a proof for the hub's address
  and pass it to a network elsewhere that uses the same address.
- A tunnel, port forward or reverse proxy on another machine that adds no
  forwarding headers looks to the hub like a caller at home. Publish the hub
  only through something that adds `X-Forwarded-For`, or that runs on the hub's
  own machine and dials 127.0.0.1.
- A check is reused for up to 10 seconds, or until the network is seen to
  change. The stream is checked every time it connects.
