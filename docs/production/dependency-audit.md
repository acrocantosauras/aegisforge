# Dependency and Image Audit (updated 2026-11-21)

## Current state (2026-12-05): final image rc6

Image `aegisforge-api:rc6`, id `sha256:f214baa81adc72a0c9c68836413b5ec37390e31df7c3d38e6e5f71c360d8938b`, 417 MB, built from the final working tree. Evidence: `test_output/overnight4/image_rc6/` and `verify_rc6.log` (`scripts/verify_image.sh`, overall PASS).

| Check | Result | Status |
|---|---|---|
| Base | `python:3.12-slim@sha256:5b5fe805…` (Python 3.12.16, Debian 13.8), pinned by digest | VERIFIED |
| Installed closure vs `constraints-runtime.txt` | 71 == 71 | VERIFIED |
| Build tooling in runtime | none (no gcc/binutils/libc-dev); pip, setuptools, wheel absent | VERIFIED |
| User | non-root `aegisforge` (uid 999) | VERIFIED |
| pip-audit (installed closure) | no known vulnerabilities | VERIFIED |
| SBOM (CycloneDX) | written; subject matches image id | VERIFIED |
| Trivy language packages | **0** findings (previous image: 6, all pip) | VERIFIED |
| Trivy OS packages | 193: HIGH 47, MEDIUM 62, LOW 72, UNKNOWN 12; **CRITICAL 0; fixable 0** (185 affected, 8 fix_deferred) | see below |

**Fixed:** all 6 Python findings (pip removed), ~1,059 OS findings (build tooling removed), zlib fix applied via base update.
**Unfixed upstream (ACCEPTED RISK, G-33):** 193 OS findings with no Debian fix available; not individually triaged for reachability. Mitigation: non-root, no shell tooling needed at runtime, rebuild and re-verify on each base update.
**Suppressed:** none.

_Sections below are earlier history, kept for traceability._

## Summary

| Question | Answer | Status |
|---|---|---|
| Python closure of the image built with PyJWT: known vulnerabilities? | `pip-audit` on its 62 installed packages: none. | VERIFIED (that image only) |
| Same image, scanned with Trivy (OS and Python)? | **No: 1,252 OS findings (69 HIGH) and 6 Python findings (all in the base image's `pip 25.0.1`).** `pip-audit` had missed pip because `pip freeze` omits it. | VERIFIED (findings real; exit code 0 does not mean clean) |
| Is the hardened multi-stage image built, pinned and re-scanned? | **No. Its build had not completed** (see below), so none of the remediation is verified. | NOT VERIFIED |

## Findings of the image scan (the build before multi-stage hardening)

Scanned: `aegisforge-api:latest`, image id `sha256:cf423c5b72e5...`, created 2026-11-17T16:34Z, base Debian 13.7. Reports in `test_output/overnight3/`: `trivy-api.json` (vulnerabilities), `sbom-api.cdx.json` (CycloneDX). The SBOM was produced from the same image reference immediately before the scan; its subject was not independently re-compared with `docker inspect` after the fact.

**Python packages (6, all `pip 25.0.1` from the base image, fixed in pip 26.x):** CVE-2025-8869, CVE-2026-13346, CVE-2026-3219, CVE-2026-6357, CVE-2026-8643 (MEDIUM) and CVE-2026-1703 (LOW). Reachability: pip runs only at build time; at runtime it would matter only to an attacker who already controls the container and can install packages from an index. Remediation written: the runtime stage runs `pip install --upgrade "pip>=26.2"`.

**OS packages (1,252):** 750 LOW, 420 MEDIUM, 69 HIGH, 13 UNKNOWN. Only **2** have a fixed version available (`zlib1g`: CVE-2026-85091 HIGH, CVE-2026-27171 MEDIUM, fixed by `1:1.3.dfsg+really1.3.1-1+deb13u1`); 1,241 are `affected` with no fix, 8 `fix_deferred`, 1 `will_not_fix`.
- About two thirds come from **build tooling that should not be in a runtime image**: `linux-libc-dev` (293 findings, 18 HIGH), the `binutils` family (9 packages x 69), `libc-dev`, `gcc`/`cpp-14`, `perl`. They were installed by `build-essential` in the single-stage Dockerfile.
- The rest are runtime libraries (`libc6` 24, `util-linux` family, `libsqlite3-0` 14, `libsystemd0`, `libncurses`, `login`/`mount`, `zlib1g`). The HIGH items here (for example `util-linux` CVE-2026-76642/78408/78409/78410, `libsqlite3-0` CVE-2026-119373/4/9, `libsystemd0` CVE-2026-16742) have no upstream fix. Reachability and exploitability of each were **not** individually analysed; the application does not call these utilities directly, and the container runs as a non-root user, but that is reasoning, not proof.

Comparison with the earlier source-level audit: that audit scanned the developer environment (150 packages, 62 advisories in 10 packages) and overstated the Python risk of the shipped artifact, while missing the OS-package and pip findings entirely. The image scan is the authoritative one.

## python-jose: reviewed separately and removed

Advisory PYSEC-2026-4298 (CVE-2026-85394): HMAC key validation accepts DER-encoded public keys, enabling HS256 forgery by someone who holds the service's public key; no patched release. `ecdsa` (CVE-2024-23342, Minerva timing, no fix) came in through it, with `rsa` and `pyasn1`. Review of actual use: `jose` was imported in one file (`auth/security.py`), only `jwt.encode`/`jwt.decode` with `algorithms=["HS256"]` and a symmetric secret. The attack needs an asymmetric public key used as the HMAC secret, which does not occur here, so it was **not exploitable as configured**. It was removed anyway rather than dismissed: the library is effectively unmaintained, the advisory class cannot be fixed by upgrading, and any future key-handling change could reopen it. Replaced by PyJWT (`PyJWT>=2.8,<3`, installed 2.15.1).
Verification: 17 tests (`tests/test_jwt_backend.py`) for round trip, expiry, wrong secret, tampered payload, `alg=none`, RS256/ES256/HS384/HS512 tokens with a valid HMAC rejected, a hand-built standard HS256 token (what the old library issued) still accepted, public-key-as-secret refused at signing, and garbage input; plus the security, tenant and adversarial suites. In the rebuilt image the packages `python-jose`, `ecdsa`, `rsa`, `pyasn1`, `cffi`, `cryptography`, `pycparser` and `six` are gone (62 packages versus 69) and `jose` cannot be imported. Note: PyJWT warns (`InsecureKeyLengthWarning`) for test secrets under 32 bytes; production already requires 32 or more.

## Pinning

All runtime dependencies in `pyproject.toml` are `>=` ranges and there was no lock, so every build resolved the newest versions. `constraints-runtime.txt` now records the audited 62-package closure and the Dockerfile installs with `-c constraints-runtime.txt`. **Whether a build from it reproduces the same closure is NOT verified** (the pinned build has not finished). It pins versions, not hashes.

## State of the hardened build

The multi-stage Dockerfile (builder with compilers; runtime with `apt-get upgrade`, upgraded pip, no compilers, installed packages copied from the builder) was written and started three times. The first two attempts failed on network timeouts (Debian mirror DNS, then PyPI read timeout); the third was **deliberately stopped** while still installing build tools, because PyPI throughput from this host was about 600 bytes/s and the 62-package install could not complete. **Not done (unattempted to completion):** image digest and package count of the hardened image, `pip-audit` on its closure, Trivy re-scan, comparison of OS finding counts. Expectation (not a result): removing build tooling should remove most of the 1,252 findings and `apt upgrade` should clear the two fixable `zlib1g` items; the unfixed runtime-library findings will remain and need a base-image or distro decision.

## Frontend

`npm audit --omit=dev`: 0 vulnerabilities (Next.js 15.5.28, React 18.3.1). `npm audit` including dev: 8 moderate, all in development tooling (`vitest`, `minimatch` via `@typescript-eslint`). `images.unoptimized: true` was added to `next.config.js` (the app uses no `next/image`). Whether a newer Next.js (15.5.29 or 16) is needed was not checked against official advisories; no audit finding requires it.
