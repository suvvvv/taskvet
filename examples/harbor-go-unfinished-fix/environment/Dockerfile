FROM golang:1.23-alpine
RUN apk add --no-cache bash git
ENV GOTOOLCHAIN=local CGO_ENABLED=0
WORKDIR /app
COPY app /app
RUN go build ./...
