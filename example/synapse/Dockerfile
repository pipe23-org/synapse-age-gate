# syntax=docker/dockerfile:1
# Synapse with the synapse-age-gate module installed from this checkout.
ARG SYNAPSE_IMAGE
FROM ${SYNAPSE_IMAGE}
COPY pyproject.toml README.md LICENSE /module/
COPY src /module/src
RUN pip install --no-cache-dir /module
