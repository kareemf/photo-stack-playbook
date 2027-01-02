.PHONY: up down pull logs immich all caddy cloudflare watchtower monitoring tailscale share notion follow

STACK ?= all
STACK_TARGETS := immich all caddy cloudflare watchtower monitoring tailscale share notion

FIRST_GOAL := $(firstword $(MAKECMDGOALS))

ifneq ($(filter $(STACK_TARGETS),$(FIRST_GOAL)),)
override STACK := $(FIRST_GOAL)
override MAKECMDGOALS := $(filter-out $(FIRST_GOAL),$(MAKECMDGOALS))
endif

ENV_FILE ?= .env
COMPOSE_DIR := compose

COMPOSE_FILES_immich := $(COMPOSE_DIR)/immich.yml
COMPOSE_FILES_caddy := $(COMPOSE_DIR)/caddy.yml
COMPOSE_FILES_cloudflare := $(COMPOSE_DIR)/cloudflare.yml
COMPOSE_FILES_watchtower := $(COMPOSE_DIR)/watchtower.yml
COMPOSE_FILES_monitoring := $(COMPOSE_DIR)/monitoring.yml
COMPOSE_FILES_tailscale := $(COMPOSE_DIR)/tailscale.yml
COMPOSE_FILES_share := $(COMPOSE_DIR)/share.yml
COMPOSE_FILES_notion := $(COMPOSE_DIR)/notion.yml
COMPOSE_FILES_all := $(COMPOSE_FILES_immich) $(COMPOSE_FILES_caddy) $(COMPOSE_FILES_cloudflare) $(COMPOSE_FILES_watchtower) $(COMPOSE_FILES_monitoring) $(COMPOSE_FILES_tailscale) $(COMPOSE_FILES_share) $(COMPOSE_FILES_notion)

COMPOSE_FILES = $(COMPOSE_FILES_$(STACK))

DOCKER_COMPOSE = docker compose --env-file $(ENV_FILE)

TAIL ?= 100
FOLLOW ?= --follow

define compose_with
$(DOCKER_COMPOSE) $(foreach file,$(1),-f $(file))
endef

up:
	@echo "Starting $(STACK) stack..."
	@$(call compose_with,$(COMPOSE_FILES)) up -d

down:
	@echo "Stopping $(STACK) stack..."
	@$(call compose_with,$(COMPOSE_FILES)) down

pull:
	@echo "Pulling images for $(STACK) stack..."
	@$(call compose_with,$(COMPOSE_FILES)) pull

logs:
	@echo "Tailing logs for $(STACK) stack..."
	@$(call compose_with,$(COMPOSE_FILES)) logs --tail=$(TAIL) $(FOLLOW)

immich all caddy cloudflare watchtower monitoring tailscale notion:
	@true

follow:
	@true
