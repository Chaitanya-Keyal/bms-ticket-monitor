# Optional backup route through Cloudflare WARP, for the monitor only.
#
# wireproxy is a userspace WireGuard client that offers the tunnel as a local SOCKS5
# proxy, so it needs no tun device, capabilities or root, and only the processes that
# share its network namespace (the monitor) can use it. The free WARP account and its
# WireGuard profile come from wgcf (the "tools" stage). Both are built from source at
# pinned versions; Go checks every module against the public checksum database.
FROM golang:1.26-alpine@sha256:ecb67f987aa1a57794c91d19ade7ae0209f2f0f5496aaef9e6ae85ddf92d02ab AS tools
ENV CGO_ENABLED=0 GOFLAGS=-trimpath
RUN go install -ldflags="-s -w" github.com/windtf/wireproxy/cmd/wireproxy@v1.1.3 \
 && go install -ldflags="-s -w" github.com/ViRb3/wgcf/v2@v2.3.1
WORKDIR /work

FROM scratch
COPY --from=tools /go/bin/wireproxy /wireproxy
USER 65534:65534
ENTRYPOINT ["/wireproxy", "-c", "/etc/wireproxy/wireproxy.conf"]
