FROM golang:1.22-bookworm AS go-stage

FROM python:3.11-slim-bookworm

COPY --from=go-stage /usr/local/go /usr/local/go
ENV PATH="/usr/local/go/bin:${PATH}"
ENV GOCACHE="/app/.go-cache"
ENV CGO_ENABLED="0"
ENV GOMEMLIMIT="256MiB"
ENV GOGC="50"

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Pre-warm Go standard library cache during build so runtime compilation takes ~2 seconds
RUN mkdir -p /tmp/warmup /app/.go-cache && \
    printf 'module warmup\n\ngo 1.21\n' > /tmp/warmup/go.mod && \
    printf 'package main\nimport ("encoding/json";"fmt";"io";"math";"net/http";"os";"sort";"strconv";"strings";"sync";"time")\nfunc main(){_=json.Marshal;_=fmt.Println;_=io.ReadAll;_=math.Round;_=http.ListenAndServe;_=os.Stdin;_=sort.Strings;_=strconv.Atoi;_=strings.ToUpper;var m sync.Mutex;_=m;_=time.Now}\n' > /tmp/warmup/main.go && \
    cd /tmp/warmup && go build -o /tmp/warmup/bin main.go && \
    rm -rf /tmp/warmup

COPY . .

EXPOSE 10000
CMD ["sh", "-c", "gunicorn --workers 1 --threads 4 --timeout 240 --bind 0.0.0.0:${PORT:-10000} app:app"]