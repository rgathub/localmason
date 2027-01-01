#!/bin/sh
# check_image.sh IMAGE: does a built server image start, refuse strangers, let an admin sign in, and run a real build?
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
  docker run --rm -v "$parent:/mnt" --entrypoint rm "$image" -rf "/mnt/$name" || true   # it belongs to root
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

docker run -d --init --name "$name" --cpus 0.5 --memory 512m -v /var/run/docker.sock:/var/run/docker.sock \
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
key=$(docker exec "$name" localmason-admin key create check 2>/dev/null | grep -oE 'lm_[A-Za-z0-9_-]+' | head -n 1)
# The first admin gets the key, which has to go on working below. Signing in shows that hashing a password works in
# this image within its memory. The password goes in on standard input, and neither it nor the token is printed.
password=$(docker exec "$name" localmason-admin user create check-admin --admin)
printf '%s' "$password" | docker exec -i "$name" python -c '
import json, sys, urllib.request as u
body = json.dumps({"name": "check-admin", "password": sys.stdin.read()}).encode()
request = u.Request("http://127.0.0.1:8090/api/v1/session", body, {"Content-Type": "application/json"})
answer = json.load(u.urlopen(request, timeout=60))
sys.exit(not (answer["token"].startswith("lms_") and answer["session"]["role"] == "admin"))
' || { docker logs "$name"; echo "the admin could not sign in"; exit 1; }
client run --project check --files . -- python -c "print(open('file.txt').read())" > "$data/out.txt" || { cat "$data/out.txt"; echo "the build did not pass"; exit 1; }
cat "$data/out.txt"
grep -qx hello "$data/out.txt"
code=0; client run --project check --files . -- python -c "raise SystemExit(7)" >/dev/null 2>&1 || code=$?
[ "$code" = 7 ] || { echo "a failed build gave code $code"; exit 1; }
echo "the image works"
