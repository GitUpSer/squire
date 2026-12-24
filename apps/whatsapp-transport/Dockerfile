FROM golang:1.27.3-bookworm AS wacli
WORKDIR /build
RUN git init . && git remote add origin https://github.com/openclaw/wacli.git \
    && git fetch --depth 1 origin 535a8b969cc83c3aad57f66be77e8fd4a7fcaaa3 \
    && git checkout --detach FETCH_HEAD \
    && test "$(git rev-parse HEAD)" = 535a8b969cc83c3aad57f66be77e8fd4a7fcaaa3
COPY apps/whatsapp-transport/patches/0001-durable-message-origin.patch /tmp/origin.patch
COPY apps/whatsapp-transport/patches/0002-delegate-live-group-info.patch /tmp/group-info.patch
COPY apps/whatsapp-transport/patches/0003-delegate-exact-read-receipts.patch /tmp/read-receipts.patch
COPY apps/whatsapp-transport/patches/0004-record-outbound-wire-expiry.patch /tmp/outbound-expiry.patch
COPY apps/whatsapp-transport/patches/squire_origin_test.go internal/store/squire_origin_test.go
COPY apps/whatsapp-transport/patches/squire_expiry_store_test.go internal/store/squire_expiry_store_test.go
COPY apps/whatsapp-transport/patches/squire_expiry_app_test.go internal/app/squire_expiry_app_test.go
COPY apps/whatsapp-transport/patches/squire_expiry_wa_test.go internal/wa/squire_expiry_wa_test.go
COPY apps/whatsapp-transport/patches/squire_expiry_cli_test.go cmd/wacli/squire_expiry_cli_test.go
COPY apps/whatsapp-transport/patches/squire_group_info_test.go cmd/wacli/squire_group_info_test.go
COPY apps/whatsapp-transport/patches/squire_read_receipt_app_test.go internal/app/squire_read_receipt_app_test.go
RUN echo 'e51a043ca961f3cf872309dc520546194fa562d5663fe134de6059c4f3a22db2  /tmp/origin.patch' | sha256sum -c - \
    && echo '1c4e44e1b56763a066b6acb9cf12318fd463cf631e580de2852f8d6387d95ee5  /tmp/group-info.patch' | sha256sum -c - \
    && echo 'f68328df38cfaa0e4a43d680de81b30c2c23a73a2f0a503cc0f8d9de98cbcf9b  /tmp/read-receipts.patch' | sha256sum -c - \
    && echo '22b8d0614cd12105065b26c118dfd167f03a6c0837db72fd977174e629e5e631  /tmp/outbound-expiry.patch' | sha256sum -c - \
    && git apply --check /tmp/origin.patch && git apply /tmp/origin.patch \
    && git apply --check /tmp/group-info.patch && git apply /tmp/group-info.patch \
    && git apply --check /tmp/read-receipts.patch && git apply /tmp/read-receipts.patch \
    && git apply --check /tmp/outbound-expiry.patch && git apply /tmp/outbound-expiry.patch \
    && go test -tags sqlite_fts5 ./internal/store ./internal/wa ./internal/app ./cmd/wacli -run 'TestSquire|TestArchiveIncomingConcurrentWriters|TestUnpacedRefusesExpiredCallerDeadlineWithFreeSlot' \
    && CGO_ENABLED=1 go build -tags sqlite_fts5 -trimpath -ldflags '-s -w -X main.version=0.26.0-squire.5' -o /usr/local/bin/wacli ./cmd/wacli

FROM python:3.12-slim-bookworm
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 PORT=8080 TRANSPORT_DATA_DIR=/data PYTHONPATH=/opt/backup
WORKDIR /app
COPY --from=wacli /usr/local/bin/wacli /usr/local/bin/wacli
COPY apps/whatsapp-transport/pyproject.toml apps/whatsapp-transport/requirements.lock ./
COPY apps/whatsapp-transport/src ./src
COPY apps/whatsapp-transport/wacli-release.json ./
COPY apps/whatsapp-transport/scripts/entrypoint.py /usr/local/bin/transport-entrypoint.py
COPY infra/install_age.py /tmp/install_age.py
# The service drops to uid 10001; a private (0600) checkout would break nightly backups. 0755, as --chmod also sets the new directory.
COPY --chmod=0755 infra/migrate_personal_agent.py infra/pilot_inventory.py infra/reconnect_whatsapp.py /opt/backup/
RUN python /tmp/install_age.py && pip install --no-cache-dir -r requirements.lock && pip install --no-cache-dir --no-deps . \
    && useradd --uid 10001 --create-home transport && mkdir /data && chown transport:transport /data \
    && setpriv --reuid=10001 --regid=10001 --clear-groups python -c 'import migrate_personal_agent, pilot_inventory, reconnect_whatsapp' \
    && wacli --version
USER root
EXPOSE 8080
ENTRYPOINT ["python", "/usr/local/bin/transport-entrypoint.py"]
