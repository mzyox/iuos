"""Launch the IUOS kernel HTTP server."""

from argparse import ArgumentParser
from pathlib import Path

from .config import load_config
from .container import build_runtime
from .http_api import create_http_server


def main():
    parser = ArgumentParser(description="Start the IUOS kernel")
    parser.add_argument("--config", type=Path, help="Path to the kernel TOML configuration")
    parser.add_argument("--static-dir", type=Path, help="Directory containing the built desktop UI")
    args = parser.parse_args()
    static_dir = args.static_dir
    if static_dir is None and Path("desktop/ui/dist").is_dir():
        static_dir = Path("desktop/ui/dist")
    runtime = build_runtime(load_config(args.config))
    try:
        with create_http_server(runtime, static_dir=static_dir) as server:
            print(f"IUOS kernel listening on {server.server_name}:{server.server_port}", flush=True)
            server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        runtime.close()


if __name__ == "__main__":
    main()
