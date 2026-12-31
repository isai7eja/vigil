FROM ghcr.io/stefanprodan/podinfo:6.9.2
COPY --chown=app:app entrypoint.sh /home/app/entrypoint.sh
ENV LEAK=on CPU_BURN=off APP_VERSION=4.3.0
ENTRYPOINT ["/bin/sh", "/home/app/entrypoint.sh"]
