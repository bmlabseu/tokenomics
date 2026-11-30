# Two stages: pnpm builds the bundle, nginx serves it and proxies the API.
#
# The SPA and the API share an origin in production. That is not a convenience
# -- the session cookie is SameSite=Lax and CSRF is checked against the origin,
# so splitting them onto two hostnames means a CORS-with-credentials
# arrangement that is strictly worse to reason about.

FROM node:22-alpine AS build
WORKDIR /app

RUN corepack enable

# Manifest first so a source-only change does not re-resolve the dependency
# graph.
COPY package.json pnpm-lock.yaml pnpm-workspace.yaml .npmrc ./
RUN pnpm install --frozen-lockfile

COPY . .
RUN pnpm build


FROM nginx:1.27-alpine AS runtime

COPY --from=build /app/dist /usr/share/nginx/html
COPY nginx.conf /etc/nginx/templates/default.conf.template

# Substituted into the template at container start, so one image serves a
# laptop, a VM and a cluster without a rebuild.
ENV API_UPSTREAM=http://web:8000
ENV NGINX_PORT=8080

EXPOSE 8080

# 127.0.0.1, not localhost: busybox wget tries ::1 first and nginx is IPv4-only.
HEALTHCHECK --interval=15s --timeout=3s --retries=5 \
  CMD wget --spider -q http://127.0.0.1:8080/healthz || exit 1
