# Frontend image: build with Node, serve with nginx.
#
# The runtime stage carries no Node, no npm, no source and no node_modules —
# only static files and nginx. That is what keeps it ~50MB instead of ~1.2GB,
# and it removes the entire npm supply chain from the running container.

# --- build -------------------------------------------------------------------
FROM node:22-alpine AS build

WORKDIR /app

# Manifests first, on their own layer. Docker reuses the install layer on every
# rebuild where dependencies did not change — editing a component then costs a
# ~2s bundle instead of a ~60s reinstall.
COPY package.json package-lock.json ./

# `npm ci` (not `install`) installs exactly the lockfile: reproducible, and it
# skips dependency resolution entirely.
# The cache mount keeps the npm cache OUT of the image layer while still
# persisting it across builds.
RUN --mount=type=cache,target=/root/.npm \
    npm ci --no-audit --no-fund

COPY . .

# Vite inlines env vars at build time, so the API origin is a build argument,
# not a runtime one. Empty is correct for the default deployment: the browser
# calls same-origin /api and nginx proxies it.
ARG VITE_API_BASE=""
ENV VITE_API_BASE=$VITE_API_BASE

RUN npm run build


# --- runtime -----------------------------------------------------------------
FROM nginx:1.27-alpine AS runtime

# Drop nginx's default site so it cannot shadow ours.
RUN rm -f /etc/nginx/conf.d/default.conf

# Files in /etc/nginx/templates are run through envsubst by the base image's
# entrypoint at container start, so the API upstream is a runtime setting —
# the same image works against a host uvicorn or a compose service.
COPY nginx.conf.template /etc/nginx/templates/aid.conf.template
COPY --from=build /app/dist /usr/share/nginx/html

ENV AID_API_UPSTREAM=host.docker.internal:8000

# nginx:alpine ships an unprivileged `nginx` user. Give it only what it needs
# to write, then drop to it — a static file server has no reason to run as root.
RUN touch /var/run/nginx.pid \
 && chown -R nginx:nginx /var/run/nginx.pid /var/cache/nginx \
                         /etc/nginx/conf.d /usr/share/nginx/html

USER nginx
EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=3s --start-period=5s --retries=3 \
    CMD wget -qO- http://127.0.0.1:8080/healthz || exit 1

CMD ["nginx", "-g", "daemon off;"]
