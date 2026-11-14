# engawa-mcp fork (v0.2.2)
# Adds: Tavily news source, Beijing Planetarium APOD, an optional
# Bearer-token gate (ENGAWA_TOKEN) for the HTTP transport, and opt-in
# inline images (`with_image`) for apod / daily_art.
FROM python:3.13-slim

WORKDIR /app

# Install deps first so this layer is cached across rebuilds.
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Copy the (patched) source.
COPY engawa_mcp ./engawa_mcp

# Must listen on all interfaces so the platform can route traffic in.
ENV ENGAWA_HOST=0.0.0.0
ENV ENGAWA_PORT=8799

EXPOSE 8799

CMD ["python", "-m", "engawa_mcp", "--http"]
