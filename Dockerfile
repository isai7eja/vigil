FROM ghcr.io/stefanprodan/podinfo:6.9.2
COPY --chown=app:app entrypoint.sh /home/app/entrypoint.sh
ENV LEAK=off CPU_BURN=on APP_VERSION=2.1.0
ENTRYPOINT ["/bin/sh", "/home/app/entrypoint.sh"]
