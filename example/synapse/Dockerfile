# syntax=docker/dockerfile:1
# Synapse with the synapse-age-gate module installed from PyPI.
ARG SYNAPSE_IMAGE
FROM ${SYNAPSE_IMAGE}
RUN pip install --no-cache-dir synapse-age-gate==0.1.0
