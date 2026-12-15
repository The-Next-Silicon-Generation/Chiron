# Chiron frontend image: static dashboard (index.html) served by unprivileged nginx,
# reverse proxy to the backend. Single stage on purpose: there is nothing to build (D9).
FROM nginxinc/nginx-unprivileged:1.30.6-alpine3.24

# BACKEND_UPSTREAM: host:port of the backend inside the compose network.
# NGINX_ENTRYPOINT_LOCAL_RESOLVERS: the entrypoint exports NGINX_LOCAL_RESOLVERS from
# /etc/resolv.conf (Docker and Podman DNS) for the `resolver` directive of the template.
ENV BACKEND_UPSTREAM=backend:8001 \
    NGINX_ENTRYPOINT_LOCAL_RESOLVERS=1

COPY nginx.conf.template /etc/nginx/templates/default.conf.template
COPY index.html /usr/share/nginx/html/index.html

# The base image already runs as the non-root user nginx (uid 101) and listens on 8080.
USER 101
EXPOSE 8080

HEALTHCHECK --interval=10s --timeout=3s --start-period=5s --retries=3 \
    CMD ["wget", "-q", "-O", "/dev/null", "http://127.0.0.1:8080/healthz"]
