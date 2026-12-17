FROM node:20.20.2-alpine@sha256:fb4cd12c85ee03686f6af5362a0b0d56d50c58a04632e6c0fb8363f609372293

RUN apk add --no-cache curl bash

WORKDIR /app

# Create non-root user
RUN addgroup -S sutra && adduser -S sutra -G sutra && chown sutra:sutra /app

# Exactly the versions in package-lock.json
COPY package.json package-lock.json ./
RUN npm ci && chown -R sutra:sutra node_modules

# .dockerignore keeps keys and build output out of this
COPY --chown=sutra:sutra . .
RUN chmod +x start.sh

ENV NEXT_TELEMETRY_DISABLED=1

USER sutra

EXPOSE 3001
ENTRYPOINT ["./start.sh"]
