.PHONY: build launcher packages up down reset test test-go test-web static smoke logs native native-down native-smoke native-status

packages: VERSION = 0.0.0
packages:
	python3 tools/build_packages.py $(VERSION)

build:
	docker compose build

up:
	docker compose up -d

down:
	docker compose down

reset:
	docker compose down -v

test:
	python3 -m unittest discover -s tests -v
	$(MAKE) test-go
	$(MAKE) test-web

test-go:
	cd computer-mcp && go test ./... && go vet ./...

test-web:
	node --test tests/web-clipboard.test.mjs tests/web-desktop-keyboard.test.mjs tests/web-embed.test.mjs tests/web-evidence.test.mjs tests/web-files.test.mjs tests/web-handoff.test.mjs tests/web-idle-control.test.mjs tests/web-previews.test.mjs tests/web-profile.test.mjs tests/web-session.test.mjs tests/web-shell.test.mjs tests/web-ticket.test.mjs tests/web-zoom.test.mjs

launcher:
	cd computer-mcp && CGO_ENABLED=0 go build -trimpath -ldflags='-s -w' -o ../dist/virdes ./cmd/virdes

static:
	./tests/static-checks.sh

smoke:
	./tests/container-smoke.sh

native:
	./desktop/scripts/run-native.sh start

native-down:
	./desktop/scripts/run-native.sh stop

native-status:
	./desktop/scripts/run-native.sh status

native-smoke:
	./desktop/scripts/run-native.sh smoke

logs:
	docker compose logs --no-color desktop
