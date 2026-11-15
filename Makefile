.PHONY: clients check-clients

clients:
	scripts/generate_clients.sh

check-clients:
	scripts/check_clients.sh
