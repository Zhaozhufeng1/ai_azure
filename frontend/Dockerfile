# Multi-stage build for the React SPA.
FROM node:20-alpine AS build
WORKDIR /app
COPY package.json ./
RUN npm install
COPY . .

# Vite bakes VITE_* values into the bundle at build time, so they must be
# build arguments (setting them as runtime environment has no effect).
ARG VITE_AAD_TENANT_ID=""
ARG VITE_AAD_CLIENT_ID=""
ARG VITE_API_SCOPE="api://stss-pilot-agents/agent_access"
ARG VITE_API_BASE_URL="/supervisor"
ENV VITE_AAD_TENANT_ID=$VITE_AAD_TENANT_ID \
    VITE_AAD_CLIENT_ID=$VITE_AAD_CLIENT_ID \
    VITE_API_SCOPE=$VITE_API_SCOPE \
    VITE_API_BASE_URL=$VITE_API_BASE_URL
RUN npm run build

FROM nginx:alpine
COPY nginx.conf /etc/nginx/conf.d/default.conf
COPY --from=build /app/dist /usr/share/nginx/html
EXPOSE 80
CMD ["nginx", "-g", "daemon off;"]
