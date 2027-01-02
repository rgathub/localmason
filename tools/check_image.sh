#!/bin/sh
# check_image.sh IMAGE: does a built server image start, refuse strangers, serve its page,
# let an admin sign in, and run a real build that cannot reach this machine?
# It needs Docker, and a folder that Docker sees at the same path (CHECK_DATA, or a new temporary one).
set -eu
image=$1
name=localmason-check-$$
parent=${CHECK_DATA:-$(mktemp -d)}
data=$parent/$name
client() { docker exec -w /tmp/project -e LOCALMASON_URL=http://127.0.0.1:8090 -e LOCALMASON_KEY="$key" "$name" localmason "$@"; }
clean() {
  docker rm -f "$name" >/dev/null 2>&1 || true
  docker ps -aq --filter "name=^localmason-build-.*-check$$\$" | xargs -r docker rm -f >/dev/null || true
  docker run --rm --name "$name-clean" -v "$parent:/mnt" --entrypoint rm "$image" -rf "/mnt/$name" || true   # it belongs to root
  [ "${CHECK_DATA:-}" ] || rmdir "$parent"
}
trap clean EXIT

docker pull -q python:3.13-alpine >/dev/null
mkdir -p "$data/config" "$data/data"
cat > "$data/config/localmason.toml" <<TOML
instance = "check$$"
host_data_dir = "$data/data"

[limits]
total_cpus = 1.5
total_memory = "1g"
server_cpus = 0.5
server_memory = "512m"
max_running = 1
min_free_disk = "1g"

[projects.check]
image = "$(docker image inspect -f '{{.Id}}' python:3.13-alpine)"
cpus = 1
memory = "512m"
TOML

# Also published at Docker's own address of this machine, which only containers and this machine reach.
gateway=$(docker network inspect -f '{{(index .IPAM.Config 0).Gateway}}' bridge)
[ "$gateway" ] || { echo "Docker does not tell the gateway of its network"; exit 1; }
docker run -d --init --name "$name" -p "$gateway::8090" --cpus 0.5 --memory 512m -v /var/run/docker.sock:/var/run/docker.sock \
  -v "$data/data:/data" -v "$data/config:/config:ro" "$image" >/dev/null
for _ in $(seq 60); do
  if docker exec "$name" python -c "import urllib.request as u; u.urlopen('http://127.0.0.1:8090/api/v1/health', timeout=5)" 2>/dev/null; then ready=1; break; fi
  sleep 1
done
[ "${ready:-}" ] || { docker logs "$name"; echo "the server did not start"; exit 1; }

docker exec "$name" sh -c 'mkdir /tmp/project && cd /tmp/project && git init -q && echo hello > file.txt'
key=wrong
code=0; client list >/dev/null 2>&1 || code=$?
[ "$code" = 123 ] || { echo "a wrong key gave code $code"; exit 1; }
key=$(docker exec "$name" localmason-admin key create check --user admin 2>/dev/null | grep -oE 'lm_[A-Za-z0-9_-]+' | head -n 1)
# Without a key, each file of the page as it is in the package. With the key, the queue.
docker exec -e CHECK_KEY="$key" "$name" python -c '
import json, os, urllib.request as u
from localmason.server.pages import FILES, FOLDER
server = "http://127.0.0.1:8090"
for path, (name, kind) in FILES.items():
    with u.urlopen(server + path, timeout=10) as answer:
        assert answer.read() == (FOLDER / name).read_bytes(), path
        assert answer.headers["Content-Type"] == kind, path
        assert "Content-Security-Policy" in answer.headers, path
assert {name for name, _ in FILES.values()} == {file.name for file in FOLDER.iterdir()}
key = {"Authorization": "Bearer " + os.environ["CHECK_KEY"]}
queue = json.load(u.urlopen(u.Request(server + "/api/v1/queue", headers=key), timeout=10))
assert (queue["paused"], queue["running"], queue["queued"], queue["server"]) == (False, [], [], None), queue
' || { docker logs "$name"; echo "the page or the queue is not served"; exit 1; }
# With the default password. This also shows that hashing one works in this image within its memory.
docker exec "$name" python -c '
import json, sys, urllib.request as u
body = json.dumps({"name": "admin", "password": "localmason"}).encode()
request = u.Request("http://127.0.0.1:8090/api/v1/session", body, {"Content-Type": "application/json"})
answer = json.load(u.urlopen(request, timeout=60))
session = answer["session"]
sys.exit(not (answer["token"].startswith("lms_") and session["role"] == "admin" and session["must_change_password"]))
' || { docker logs "$name"; echo "the admin could not sign in"; exit 1; }
client run --project check --files . -- python -c "print(open('file.txt').read())" > "$data/out.txt" || { cat "$data/out.txt"; echo "the build did not pass"; exit 1; }
cat "$data/out.txt"
grep -qx hello "$data/out.txt"
code=0; client run --project check --files . -- python -c "raise SystemExit(7)" >/dev/null 2>&1 || code=$?
[ "$code" = 7 ] || { echo "a failed build gave code $code"; exit 1; }
# From an ordinary container the server answers at both of its addresses, and from a build at neither.
knock='
import socket, sys
for place in sys.argv[1:]:
    address, port = place.split(":")
    try:
        socket.create_connection((address, int(port)), 5).close()
        print("connected to", place)
    except OSError as error:
        print("refused by", place, error)
'
host=$gateway:$(docker port "$name" 8090 | head -n 1 | sed 's/.*://')
server=$(docker inspect -f '{{.NetworkSettings.Networks.bridge.IPAddress}}' "$name"):8090
docker run --rm --name "$name-knock" python:3.13-alpine python -c "$knock" "$host" "$server" > "$data/out.txt"
[ "$(grep -c '^connected to' "$data/out.txt")" = 2 ] || { cat "$data/out.txt"; echo "the home network cannot be tried out here"; exit 1; }
client run --project check --files . -- python -c "$knock" "$host" "$server" > "$data/out.txt" || { cat "$data/out.txt"; echo "the build did not pass"; exit 1; }
[ "$(grep -c '^refused by' "$data/out.txt")" = 2 ] || { cat "$data/out.txt"; echo "a build reached this machine"; exit 1; }
echo "the image works"
