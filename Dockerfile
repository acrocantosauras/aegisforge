# syntax=docker/dockerfile:1
# ---------------------------------------------------------------------------
# Stage 1 (builder): resolves and installs the pinned dependency closure.
# No compilers: every dependency must ship a binary wheel (the build fails loudly
# if one does not), so no arbitrary setup code is compiled or executed from sdists.
# ---------------------------------------------------------------------------
# Base pinned by digest (python:3.12-slim, Python 3.12.16, built 2026-11-24) so a rebuild
# cannot silently change what was scanned. Update deliberately, then re-run scripts/verify_image.sh.
FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016 AS builder

ENV PYTHONDONTWRITEBYTECODE=1     PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /build
# Package metadata + pinned closure first (layer cache: only re-install when deps change)
COPY pyproject.toml README.md constraints-runtime.txt ./
COPY src/ src/

# Install application + dependencies (non-editable) into an isolated prefix.
# constraints-runtime.txt pins the audited dependency closure.
RUN pip install --no-cache-dir --retries 5 --timeout 120 --prefix=/install -c constraints-runtime.txt .
# Fail the build if any installed distribution differs from the pinned closure.
RUN python - <<'PY'
import re, sys, importlib.metadata as md, pathlib
sys.path.insert(0, "/install/lib/python3.12/site-packages")
want = {}
for line in pathlib.Path("constraints-runtime.txt").read_text().splitlines():
    m = re.match(r"^([A-Za-z0-9_.\-]+)==(\S+)$", line.strip())
    if m:
        want[m.group(1).lower().replace("_", "-")] = m.group(2)
have = {d.metadata["Name"].lower().replace("_", "-"): d.version for d in md.distributions(path=["/install/lib/python3.12/site-packages"])}
have.pop("aegisforge", None)
bad = {k: (want.get(k), have.get(k)) for k in set(want) | set(have) if want.get(k) != have.get(k)}
if bad:
    sys.exit(f"installed closure differs from constraints-runtime.txt: {bad}")
print(f"closure verified: {len(have)} packages match constraints-runtime.txt")
PY

# ---------------------------------------------------------------------------
# Stage 2 (runtime): no compilers, no build headers.
# ---------------------------------------------------------------------------
FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016 AS runtime

ENV PYTHONDONTWRITEBYTECODE=1     PYTHONUNBUFFERED=1     PIP_DISABLE_PIP_VERSION_CHECK=1

# Apply all available Debian security fixes.
RUN apt-get update && apt-get -y --no-install-recommends upgrade     && rm -rf /var/lib/apt/lists/*
# pip is not needed at runtime (dependencies come pre-installed from the builder).
# Removing it, and the pip wheel bundled with ensurepip, removes pip's advisories and the
# setuptools/pkg_resources copy pip vendors from the shipped image, and shrinks the attack surface.
RUN python -m pip uninstall -y pip     && rm -rf /usr/local/lib/python3.12/ensurepip/_bundled /usr/local/bin/pip /usr/local/bin/pip3*

WORKDIR /app

COPY --from=builder /install /usr/local

# Remaining application files
COPY alembic/ alembic/
COPY alembic.ini ./
COPY docker/migrate.sh /app/docker/migrate.sh
RUN chmod +x /app/docker/migrate.sh

# Create a non-root user and switch to it
RUN groupadd -r aegisforge && useradd --no-log-init -r -g aegisforge aegisforge     && chown -R aegisforge:aegisforge /app
USER aegisforge

EXPOSE 8000

CMD ["uvicorn", "aegisforge.app:app", "--host", "0.0.0.0", "--port", "8000"]
