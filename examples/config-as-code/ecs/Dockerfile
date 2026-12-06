# FirstResponder with this repository's settings and workflows baked in.
# Built by .github/workflows/deploy-ecs.yml; BASE_IMAGE is FirstResponder at FIRSTRESPONDER_REF.
# The files are owned by root and read-only to the app user: with managed_by.source
# set to git, settings change only through a pull request and a new image.
ARG BASE_IMAGE
FROM ${BASE_IMAGE}
COPY firstresponder.yaml /config/firstresponder.yaml
COPY workflows/ /config/workflows/
