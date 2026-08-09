from __future__ import annotations

import sys


def main() -> int:
    if "--internal-codex-worker" in sys.argv:
        sys.argv.remove("--internal-codex-worker")
        from agent_workflow_sdk.desktop.codex_worker import main as worker_main

        return worker_main()
    if len(sys.argv) > 1 and sys.argv[1] == "desktop-app-server":
        from agent_workflow_sdk.desktop.app_server import main as app_server_main

        return app_server_main(sys.argv[2:])

    from agent_workflow_sdk.cli import main as cli_main

    return cli_main()


if __name__ == "__main__":
    raise SystemExit(main())
