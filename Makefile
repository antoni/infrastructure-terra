.PHONY: setup deps check lint test rehearse rehearse-host rehearse-stack prewarm bench-tiles

# Controller: a virtualenv with Ansible and the test tools.
setup:
	python3 -m venv .venv
	.venv/bin/pip install -r requirements-dev.txt

# The roles and collections from requirements.yml. The shared roles are a private repository, fetched over
# SSH, so this needs your SSH key (CI does not run it).
deps:
	.venv/bin/ansible-galaxy role install -r requirements.yml -p .galaxy/roles --force
	.venv/bin/ansible-galaxy collection install -r requirements.yml -p .galaxy/collections --force

# mountain_tile_backend comes from the shared roles (make deps), so everything below needs them.
SHARED_ROLES := .galaxy/collections/ansible_collections/yourorg/shared_roles

$(SHARED_ROLES):
	@echo "the shared roles are missing: run 'make deps' (needs access to antoni/roles)"; exit 1

check: $(SHARED_ROLES)
	.venv/bin/ansible-playbook --syntax-check playbooks/mountain_tile_backend.yml
	.venv/bin/ansible-playbook --syntax-check playbooks/site.yml
	for inventory in inventory/staging.yml inventory/production.yml; do \
	  .venv/bin/ansible-inventory -i $$inventory --graph >/dev/null || exit 1; done
	git diff --check

lint:
	.venv/bin/yamllint .
	.venv/bin/ansible-lint --offline

test: $(SHARED_ROLES)
	.venv/bin/python -m unittest discover -s tests -v

# The tile backend's release lifecycle, against the role alone on this machine (a few minutes).
rehearse: $(SHARED_ROLES)
	.venv/bin/python -u tests/rehearsal.py

# The host base on a stand-in VPS in a container (docs/rehearsal.md; about 10 minutes).
rehearse-host: $(SHARED_ROLES)
	.venv/bin/python -u tests/stack_rehearsal.py --phases host

# The whole stack on stand-in hosts in containers: host base, tile backend, PostGIS, migrations, feed workers, API, web
# app, backups and the restore test, Cloudflare, monitoring (docs/rehearsal.md; needs terra's images and web build).
rehearse-stack: $(SHARED_ROLES)
	.venv/bin/python -u tests/stack_rehearsal.py

# Warm the CDN after a release: zooms 6-12 of every region for every free dataset, through the public tile hostname
# (docs/tiles-cdn.md). make prewarm BASE_URL=https://tiles.example.org [ARGS="--dry-run --concurrency 32"]
prewarm:
	@test -n "$(BASE_URL)" || { echo "BASE_URL is required, e.g. make prewarm BASE_URL=https://tiles.example.org"; exit 1; }
	python3 playbooks/files/prewarm_tiles.py --base-url '$(BASE_URL)' $(ARGS)

# The tile origin benchmark, pmtiles serve against Martin (docs/tiles-cdn.md, section 5). Needs a terrain-platform
# release, the shared roles' mountain_tile_backend directory and oha.
MARTIN_IMAGE ?= ghcr.io/maplibre/martin:1.16.1@sha256:59902019bf9038926ff0c71174237d6852e64c457830a6349abe7090be8818ca
bench-tiles:
	@test -n "$(RELEASE)" -a -n "$(ROLE)" -a -n "$(OHA)" || { echo "usage: make bench-tiles RELEASE=<release dir> ROLE=<mountain_tile_backend dir> OHA=<oha> [ARGS=...]"; exit 1; }
	.venv/bin/python -u tests/tile_origin_bench.py --release '$(RELEASE)' --role '$(ROLE)' --oha '$(OHA)' --martin-image '$(MARTIN_IMAGE)' --out .tilebench $(ARGS)
