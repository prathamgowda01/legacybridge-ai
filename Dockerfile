FROM golang:1.22-bookworm AS go-stage

FROM python:3.11-slim-bookworm

# Copy Go toolchain into Python container so `go build` works inside the app
COPY --from=go-stage /usr/local/go /usr/local/go
ENV PATH="/usr/local/go/bin:${PATH}"
ENV GOCACHE="/tmp/go-cache"
ENV GOMEMLIMIT="256MiB"
ENV GOGC="50"

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

EXPOSE 10000
CMD ["sh", "-c", "gunicorn --workers 1 --threads 4 --timeout 180 --bind 0.0.0.0:${PORT:-10000} app:app"]