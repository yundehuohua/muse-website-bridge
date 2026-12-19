"""Allow `python3 -m server` execution."""
from server.relay_server import main

if __name__ == "__main__":
    raise SystemExit(main())
