MAKEFILE_FLAGS += --always-make
GUIX ?= .guix-profile/guix/bin/guix

profile:
	mkdir -p .guix-profile
	guix pull --allow-downgrades --disable-authentication --channels=./channels.scm --profile=.guix-profile/guix

build:
	$(GUIX) build -L .guix/modules -f guix.scm -K

install:
	$(GUIX) install -L .guix/modules snakemake-guix-remote-execution

test:
	pytest -q deployment/tests
	pytest -q -c executor/pyproject.toml executor/tests
	pytest -q -c grist/pyproject.toml grist/tests

development-shell:
	$(GUIX) shell -L .guix/modules -D --file=guix.scm
