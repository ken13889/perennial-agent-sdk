FROM python:3.13-slim AS wheels
ENV PIP_DISABLE_PIP_VERSION_CHECK=1 PIP_NO_CACHE_DIR=1
WORKDIR /build
COPY pyproject.toml README.md LICENSE THIRD_PARTY_NOTICES.md ./
COPY vendor/vscode/LICENSE.txt ./vendor/vscode/LICENSE.txt
COPY src ./src
RUN python -m pip wheel --wheel-dir /wheels '.[postgres,test,s3,responses,claude-code]'

FROM python:3.13-slim AS runtime
# responses: the server of the administration page. Add claude-code for Claude
# subscriptions (docs/vendors.md).
ARG PERENNIAL_EXTRAS=postgres,responses
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 PIP_DISABLE_PIP_VERSION_CHECK=1
RUN groupadd --gid 10001 agent && useradd --uid 10001 --gid agent --create-home agent \
    && install -d -o agent -g agent /home/agent/.perennial
COPY --from=wheels /wheels /wheels
RUN python -m pip install --no-cache-dir --no-index --find-links=/wheels "perennial-agent-sdk[${PERENNIAL_EXTRAS}]" && rm -rf /wheels
WORKDIR /app
USER 10001:10001
CMD ["python", "-m", "perennial_agent.manage", "check"]

FROM runtime AS test
USER root
COPY --from=wheels /wheels /wheels
RUN python -m pip install --no-cache-dir --no-index --find-links=/wheels 'perennial-agent-sdk[test,s3]' && rm -rf /wheels
COPY --chown=10001:10001 tests /app/tests
COPY --chown=10001:10001 examples /app/examples
COPY --chown=10001:10001 scripts /app/scripts
COPY --chown=10001:10001 docs /app/docs
COPY --chown=10001:10001 pyproject.toml /app/pyproject.toml
COPY --chown=10001:10001 vendor /app/vendor
# Release validation runs inside this stage too, and it must not depend on the host
# checkout: without the manifest the distribution contract check cannot run at all.
COPY --chown=10001:10001 RELEASE_MANIFEST.json /app/RELEASE_MANIFEST.json
# The tests must resolve the installed wheel, not a copied source tree. Copying `src`
# here let packaging defects pass because the import silently preferred the copy.
RUN mkdir -p /app/reports && chown -R 10001:10001 /app
USER 10001:10001
# The Redis admission adapter needs `essential-rate-limiter`, which is not published on
# PyPI and therefore cannot be installed into this image. Those two files are excluded
# here rather than left to skip silently; docs/operations.md has the separate gate that
# runs them against a real Redis with the extra installed. The model probe is a
# separate explicit live gate requiring MODEL_* credentials.
CMD ["python", "-m", "pytest", "-q", "--cov=perennial_agent", "--cov-fail-under=85", "--cov-report=term-missing", "--junitxml=reports/junit.xml", "--ignore=tests/integration/test_admission_redis.py", "--ignore=tests/integration/test_admission_fair_redis.py", "--ignore=tests/integration/test_synthetic_delivery_live.py"]
